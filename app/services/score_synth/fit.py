"""按目标时长改写乐谱规格的小节数（截断或重复延长）。

为什么需要：任务链把配乐文件直接交给混音，**不做循环**（见
:mod:`app.services.video` 里对 ``bgm_file_override`` 的处理），所以内置离线配乐必须
自己覆盖视频时长。规格里的小节数决定音乐长度，而任务链只知道实际视频时长。

怎么改写：

* 不动 —— 原曲（音乐 + 尾音）已经覆盖目标时长、且没有明显超出时**不改写**。配乐略长
  只会在混音时被裁掉（见 :mod:`app.services.video` 对 ``bgm_file_override`` 的处理），
  而截断会丢掉音乐内容与段落，所以只有明显超出才截断（阈值
  :data:`DEFAULT_MAX_OVERSHOOT_RATIO`）。
* 截断 —— 原曲明显长于目标时，保留前 N 小节，丢弃超出范围的音符、和弦与拍号变化，
  段落按顺序裁剪并保证各段小节数之和仍然等于全曲小节数。
* 延长 —— 目标时长比原曲长时，**重复整曲**（loop）到足够的小节数，音符、和弦、拍号
  变化与段落一起按小节偏移复制，段落与音符 id 加后缀保证唯一。重复不是新写的乐句，
  这一点必须如实告诉用户。

诚实边界：

* 时长按书面速度估算，算法与 music-skill 的 ``Clock`` 一致（速度按 MIDI 微秒量化、
  分段恒定），但**不含 rubato**（``performance`` 里的渐慢渐快），因此估算只用来决定
  小节数，渲染后的实际长度仍以母带为准。
* 只改写按小节定位的结构（``bars`` / ``sections`` / ``harmony`` / ``meters`` /
  ``tempo`` / 各声部 ``notes``）。``brief`` / ``plan`` / ``style`` / ``decisions`` /
  ``expression`` 等说明与表情字段**原样保留**，它们可能仍在描述改写前的结构。
* 结果恒需人试听：数值对齐不等于好听。
"""

from __future__ import annotations

import bisect
import copy
from dataclasses import dataclass, field
from typing import Any

from .spec import _DEFAULT_METER, _DEFAULT_TAIL_SECONDS, _beats_per_bar

# spec.normalize_spec 的硬上限：超过它规范化就会拒绝，不能靠改写绕过。
MAX_BARS = 4096
# spec._normalize_meters 的硬上限：拍号变化太多时改写结果无法通过校验。
MAX_METERS = 64
# spec._token 的长度上限（``^[a-z][a-z0-9_]{0,47}$``）。
_MAX_TOKEN_LENGTH = 48
# bars_for_seconds 按“每一遍完全相同”估算；重复后同拍位的速度点会被丢弃，实际可能
# 略短，fit 主体用改写后的真实曲线向上校正，最多这么多小节。
_MAX_BAR_CORRECTIONS = 8
# 原曲音乐部分超过目标时长的这么多倍才截断。配乐略长只会在混音时被裁掉，截断反而
# 会丢掉音乐内容与段落（包括 spec.plan 里点名的高潮段），所以默认宁可不动。
DEFAULT_MAX_OVERSHOOT_RATIO = 1.5

ACTION_UNCHANGED = "unchanged"
ACTION_TRUNCATED = "truncated"
ACTION_EXTENDED = "extended"


class ScoreFitError(ValueError):
    """无法按目标时长改写这份规格（例如拍号变化会超过规格自身的上限）。"""


@dataclass(frozen=True)
class FitReport:
    """一次时长对齐的结论：改了什么、改成多少、哪些事实必须告诉用户。"""

    original_bars: int
    fitted_bars: int
    action: str
    target_seconds: float
    original_seconds: float
    fitted_seconds: float
    tail_seconds: float
    dropped_notes: int = 0
    repeated_bars: int = 0
    facts: tuple[str, ...] = field(default_factory=tuple)

    @property
    def changed(self) -> bool:
        return self.action != ACTION_UNCHANGED

    def as_dict(self) -> dict[str, Any]:
        """给日志、API 与警告用的 JSON 友好视图。"""
        return {
            "original_bars": self.original_bars,
            "fitted_bars": self.fitted_bars,
            "action": self.action,
            "target_seconds": round(self.target_seconds, 3),
            "original_seconds": round(self.original_seconds, 3),
            "fitted_seconds": round(self.fitted_seconds, 3),
            "tail_seconds": round(self.tail_seconds, 3),
            "dropped_notes": self.dropped_notes,
            "repeated_bars": self.repeated_bars,
            "changed": self.changed,
            "facts": list(self.facts),
        }


def _raw_tempo_points(raw: dict[str, Any]) -> list[tuple[float, float]]:
    """书面速度点 ``[(拍, BPM), ...]``，按拍升序；恒定速度视为 ``[(0, BPM)]``。"""
    value = raw.get("tempo")
    if value is None:
        return [(0.0, 120.0)]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [(0.0, float(value))]
    points = sorted(
        ((float(item[0]), float(item[1])) for item in value), key=lambda pair: pair[0]
    )
    if not points:
        raise ScoreFitError("spec.tempo: 速度曲线至少要有一个点")
    return points


def _effective_tempo_points(
    points: list[tuple[float, float]], total_beats: float
) -> list[tuple[float, float]]:
    """丢掉超出全曲拍数的速度点。

    music-skill 的 ``effective_tempo`` 对拍数之外的点直接跳过，所以这里也丢掉，
    重复整曲时才能保证每一遍的速度与第一遍完全一致。
    """
    kept = [pair for pair in points if pair[0] <= total_beats + 1e-9]
    return kept or points[:1]


def _clock(points: list[tuple[float, float]]) -> tuple[list[float], list[float], list[float]]:
    """与 music-skill ``Clock`` 同算法的时间轴：拍位、每拍秒数（微秒量化）、累计秒。"""
    beats = [pair[0] for pair in points]
    # MIDI 速度是整数微秒；渲染与音频共用同一时钟，估算必须跟着量化才不会有偏差。
    seconds_per_beat = [round(60_000_000 / pair[1]) / 1_000_000 for pair in points]
    times = [0.0]
    for index in range(1, len(beats)):
        times.append(
            times[-1] + (beats[index] - beats[index - 1]) * seconds_per_beat[index - 1]
        )
    return beats, seconds_per_beat, times


def _seconds_at(
    beat: float, beats: list[float], seconds_per_beat: list[float], times: list[float]
) -> float:
    index = max(0, bisect.bisect_right(beats, beat) - 1)
    return times[index] + (beat - beats[index]) * seconds_per_beat[index]


def _meter_of(raw: dict[str, Any]) -> list[int]:
    meter = raw.get("meter")
    if meter is None:
        return list(_DEFAULT_METER)
    return [int(meter[0]), int(meter[1])]


def _meters_of(raw: dict[str, Any]) -> list[list[Any]] | None:
    meters = raw.get("meters")
    if not meters:
        return None
    return [[int(item[0]), [int(item[1][0]), int(item[1][1])]] for item in meters]


def _bar_lengths(
    bars: int, orig_bars: int, meter: list[int], meters: list[list[Any]] | None
) -> list[float]:
    """每一小节的拍数。

    重复结构下第 ``b`` 小节取原曲第 ``((b - 1) % orig_bars) + 1`` 小节的拍号，
    这样估算与改写后的 ``meters`` 完全一致（改写会把拍号变化按小节偏移复制）。
    """
    return [
        _beats_per_bar(index % orig_bars + 1, meter, meters) for index in range(bars)
    ]


def _per_bar_seconds(
    lengths: list[float], points: list[tuple[float, float]]
) -> tuple[list[float], float]:
    """逐小节秒数与全曲拍数。"""
    beats, seconds_per_beat, times = _clock(points)
    out: list[float] = []
    beat = 0.0
    for length in lengths:
        end = beat + length
        out.append(_seconds_at(end, beats, seconds_per_beat, times) - _seconds_at(beat, beats, seconds_per_beat, times))
        beat = end
    return out, beat


def _tail_of(raw: dict[str, Any]) -> float:
    value = raw.get("tail_seconds")
    return _DEFAULT_TAIL_SECONDS if value is None else float(value)


def _prefix(values: list[float]) -> list[float]:
    out = [0.0]
    for value in values:
        out.append(out[-1] + value)
    return out


def spec_seconds(spec: dict[str, Any]) -> tuple[float, float]:
    """返回 ``(音乐秒数, 尾音秒数)``；音乐秒数不含尾音。

    只按书面速度估算，不含 rubato；实际长度以渲染母带为准。
    """
    raw = spec if isinstance(spec, dict) else {}
    orig_bars = int(raw.get("bars") or 0)
    if orig_bars < 1:
        raise ScoreFitError("spec.bars: 至少要有一个小节")
    meter = _meter_of(raw)
    meters = _meters_of(raw)
    lengths = _bar_lengths(orig_bars, orig_bars, meter, meters)
    points = _effective_tempo_points(_raw_tempo_points(raw), sum(lengths))
    per_bar, _ = _per_bar_seconds(lengths, points)
    return sum(per_bar), _tail_of(raw)


def bars_for_seconds(spec: dict[str, Any], target_seconds: float) -> int:
    """覆盖 ``target_seconds`` 所需的最小小节数（音乐 + 尾音不短于目标）。

    按“每一遍与第一遍完全相同”估算；:func:`fit_spec_to_duration` 会用改写后的真实
    速度曲线校正。小节数受 :data:`MAX_BARS` 限制；即使到上限仍不够时返回上限，由
    调用方如实报告“配乐短于视频”，绝不假装覆盖住了。
    """
    raw = spec if isinstance(spec, dict) else {}
    orig_bars = int(raw.get("bars") or 0)
    if orig_bars < 1:
        raise ScoreFitError("spec.bars: 至少要有一个小节")
    meter = _meter_of(raw)
    meters = _meters_of(raw)
    lengths = _bar_lengths(orig_bars, orig_bars, meter, meters)
    total_beats = sum(lengths)
    points = _effective_tempo_points(_raw_tempo_points(raw), total_beats)
    per_bar, _ = _per_bar_seconds(lengths, points)
    prefix = _prefix(per_bar)
    full = prefix[orig_bars]
    tail = _tail_of(raw)

    target = float(target_seconds)
    if target <= 0:
        return 1
    for bars in range(1, MAX_BARS + 1):
        repeats, remainder = divmod(bars, orig_bars)
        music = repeats * full + prefix[remainder]
        if music + tail >= target:
            return bars
    return MAX_BARS


def _unique_token(base: str, suffix: str, taken: set[str]) -> str:
    """在长度上限内给标识加后缀，并保证不与已有标识冲突。"""
    room = _MAX_TOKEN_LENGTH - len(suffix)
    candidate = f"{base[:room]}{suffix}"
    counter = 2
    while candidate in taken:
        extra = f"_{counter}"
        room = _MAX_TOKEN_LENGTH - len(suffix) - len(extra)
        candidate = f"{base[:room]}{suffix}{extra}"
        counter += 1
    taken.add(candidate)
    return candidate


def _unique_note_id(base: str, suffix: str, taken: set[str]) -> str:
    candidate = f"{base}{suffix}"
    counter = 2
    while candidate in taken:
        candidate = f"{base}{suffix}_{counter}"
        counter += 1
    taken.add(candidate)
    return candidate


def _repeat_meters(
    meter: list[int], meters: list[list[Any]] | None, orig_bars: int, bars: int
) -> list[list[Any]] | None:
    """按小节偏移复制拍号变化；每一遍开头补上该遍第一小节实际生效的拍号。

    原曲若没有从第 1 小节生效的拍号变化，复制出的新一遍会沿用上一遍末尾的拍号，
    与“重复整曲”不符，因此这里显式补一条。
    """
    if not meters:
        return None
    base_meter = _meter_of_bar(1, meter, meters)
    has_first = any(item[0] == 1 for item in meters)
    out: list[list[Any]] = []
    repeats = -(-bars // orig_bars)
    for repeat in range(repeats):
        offset = repeat * orig_bars
        if repeat > 0 and not has_first and offset + 1 <= bars:
            out.append([offset + 1, list(base_meter)])
        for bar, pair in meters:
            shifted = bar + offset
            if shifted <= bars:
                out.append([shifted, list(pair)])
    if len(out) > MAX_METERS:
        raise ScoreFitError(
            f"按目标时长重复后拍号变化达到 {len(out)} 处，超过规格上限 {MAX_METERS}；"
            "请简化 spec.meters 或改用固定拍号"
        )
    return out or None


def _meter_of_bar(bar: int, meter: list[int], meters: list[list[Any]] | None) -> list[int]:
    current = list(meter)
    for start_bar, start_meter in meters or []:
        if start_bar <= bar:
            current = list(start_meter)
    return current


def _repeat_tempo(
    points: list[tuple[float, float]], orig_total_beats: float, bars_total_beats: float
) -> list[list[float]]:
    """按拍偏移复制速度曲线；超出新全曲拍数的点丢弃。

    原曲末尾的速度点（拍位恰在全曲拍数上）在 music-skill 里只用来设定**尾音**的速度。
    重复时如果把它也复制到后面每一遍，它会占住下一遍起点的拍位，而 music-skill 对
    同拍位的两个书面点会丢掉后者，于是从第 2 遍起全曲都沿用末尾速度——那就不是
    “重复整曲”了。所以末尾点只保留落在**新全曲末尾**的那一个。
    """
    out: list[list[float]] = []
    if orig_total_beats <= 0:
        return [[beat, bpm] for beat, bpm in points]
    body = [pair for pair in points if pair[0] < orig_total_beats - 1e-9]
    tail_points = [pair for pair in points if pair[0] >= orig_total_beats - 1e-9]
    repeats = max(1, int(-(-bars_total_beats // orig_total_beats))) if bars_total_beats > 0 else 1
    for repeat in range(repeats):
        offset = repeat * orig_total_beats
        for beat, bpm in body:
            shifted = beat + offset
            if shifted <= bars_total_beats + 1e-9:
                out.append([shifted, bpm])
    last_offset = (repeats - 1) * orig_total_beats
    for beat, bpm in tail_points:
        if abs(beat + last_offset - bars_total_beats) <= 1e-6:
            out.append([beat + last_offset, bpm])
            break
    out.sort(key=lambda pair: pair[0])
    return out or [[points[0][0], points[0][1]]]


def _fit_sections(
    sections: list[dict[str, Any]] | None, bars: int
) -> list[dict[str, Any]] | None:
    """裁剪或重复段落，保证各段小节数之和等于 ``bars`` 且 id 唯一。"""
    if not sections:
        return None
    out: list[dict[str, Any]] = []
    taken: set[str] = set()
    remaining = bars
    index = 0
    while remaining > 0:
        source = sections[index % len(sections)]
        take = min(int(source["bars"]), remaining)
        entry = dict(source)
        entry["bars"] = take
        if index >= len(sections):
            repeat = index // len(sections) + 1
            entry["id"] = _unique_token(str(source["id"]), f"_r{repeat}", taken)
        else:
            taken.add(str(source["id"]))
        out.append(entry)
        remaining -= take
        index += 1
    return out


def fit_spec_to_duration(
    spec: dict[str, Any],
    target_seconds: float,
    *,
    max_overshoot_ratio: float = DEFAULT_MAX_OVERSHOOT_RATIO,
) -> tuple[dict[str, Any], FitReport]:
    """把规格改写到覆盖 ``target_seconds``，返回 ``(改写后的规格, 结论)``。

    输入不会被修改；返回值仍需交给 :func:`app.services.score_synth.spec.normalize_spec`
    校验，改写本身不做规范化。

    :param max_overshoot_ratio: 原曲音乐部分超过目标时长的多少倍才截断；原曲已覆盖
        目标且没超出这么多倍时保持不动。传一个很小的值可以强制截到刚好覆盖。
    """
    if not isinstance(spec, dict):
        raise ScoreFitError("spec 必须是 JSON 对象")
    if isinstance(target_seconds, bool) or not isinstance(target_seconds, (int, float)):
        raise ScoreFitError(f"目标时长必须是数字（秒），实际是 {target_seconds!r}")
    target_seconds = float(target_seconds)
    if target_seconds != target_seconds or target_seconds in (float("inf"), float("-inf")):
        raise ScoreFitError("目标时长必须是有限数字（秒）")
    if isinstance(max_overshoot_ratio, bool) or not isinstance(max_overshoot_ratio, (int, float)):
        raise ScoreFitError(f"max_overshoot_ratio 必须是数字，实际是 {max_overshoot_ratio!r}")
    max_overshoot_ratio = float(max_overshoot_ratio)
    if (
        max_overshoot_ratio != max_overshoot_ratio
        or max_overshoot_ratio <= 0
        or max_overshoot_ratio in (float("inf"), float("-inf"))
    ):
        raise ScoreFitError("max_overshoot_ratio 必须是有限正数")
    raw = copy.deepcopy(spec)
    orig_bars = int(raw.get("bars") or 0)
    if orig_bars < 1:
        raise ScoreFitError("spec.bars: 至少要有一个小节")

    meter = _meter_of(raw)
    meters = _meters_of(raw)
    orig_lengths = _bar_lengths(orig_bars, orig_bars, meter, meters)
    orig_total_beats = sum(orig_lengths)
    points = _effective_tempo_points(_raw_tempo_points(raw), orig_total_beats)
    orig_per_bar, _ = _per_bar_seconds(orig_lengths, points)
    orig_music = sum(orig_per_bar)
    tail = _tail_of(raw)

    covered = orig_music + tail >= target_seconds - 1e-6
    too_long = orig_music > target_seconds * max_overshoot_ratio
    bars = orig_bars if covered and not too_long else bars_for_seconds(raw, target_seconds)
    fitted_lengths = _bar_lengths(bars, orig_bars, meter, meters)
    # 估算必须用**重复后**的速度曲线：改写会把速度点按拍偏移复制，用原曲线外推会
    # 算出与渲染不一致的时长。
    fitted_points = _repeat_tempo(points, orig_total_beats, sum(fitted_lengths))
    fitted_music = sum(_per_bar_seconds(fitted_lengths, fitted_points)[0])
    corrections = 0
    while (
        fitted_music + tail < target_seconds - 1e-6
        and bars < MAX_BARS
        and corrections < _MAX_BAR_CORRECTIONS
    ):
        bars += 1
        corrections += 1
        fitted_lengths = _bar_lengths(bars, orig_bars, meter, meters)
        fitted_points = _repeat_tempo(points, orig_total_beats, sum(fitted_lengths))
        fitted_music = sum(_per_bar_seconds(fitted_lengths, fitted_points)[0])

    facts: list[str] = []
    dropped_notes = 0
    repeated_bars = 0

    if bars == orig_bars:
        action = ACTION_UNCHANGED
        if covered:
            facts.append(
                f"原曲 {orig_music:.2f}s 加尾音 {tail:.2f}s 已覆盖目标 "
                f"{target_seconds:.2f}s，未改写小节数"
            )
    else:
        action = ACTION_TRUNCATED if bars < orig_bars else ACTION_EXTENDED
        repeated_bars = max(0, bars - orig_bars)
        raw["bars"] = bars

        fitted_meters = _repeat_meters(meter, meters, orig_bars, bars)
        if fitted_meters is None:
            raw.pop("meters", None)
        else:
            raw["meters"] = fitted_meters

        if isinstance(raw.get("tempo"), list):
            raw["tempo"] = [list(pair) for pair in fitted_points]

        sections = _fit_sections(raw.get("sections"), bars)
        if sections is not None:
            raw["sections"] = sections

        harmony = raw.get("harmony")
        if harmony:
            raw["harmony"] = _shift_bar_entries(harmony, orig_bars, bars, id_key=None)

        tracks = raw.get("tracks") or []
        for track in tracks:
            notes = track.get("notes") or []
            track["notes"], dropped = _shift_notes(notes, orig_bars, bars)
            dropped_notes += dropped
            if not track["notes"]:
                # 规范化会直接拒绝没有音符的声部；在这里说清楚是截断造成的。
                raise ScoreFitError(
                    f"截断到 {bars} 小节后声部 {track.get('id')!r} 没有剩下任何音符；"
                    "请让目标时长更长，或把该声部的音符挪到前几小节"
                )

        if action == ACTION_TRUNCATED:
            facts.append(
                f"按目标时长 {target_seconds:.2f}s 截断：{orig_bars} 小节 -> {bars} 小节，"
                f"丢弃 {dropped_notes} 个超出范围的音符"
            )
        else:
            facts.append(
                f"按目标时长 {target_seconds:.2f}s 延长：{orig_bars} 小节 -> {bars} 小节"
                f"（重复整曲，新增 {repeated_bars} 小节）；重复段落不是新写的乐句"
            )
        facts.append(
            "brief / plan / style / decisions / expression / loop 等说明与表情字段未改写，"
            "可能仍在描述改写前的结构"
        )

    if fitted_music + tail < float(target_seconds) - 1e-6:
        facts.append(
            f"小节数已达规格上限 {MAX_BARS}，配乐（{fitted_music + tail:.2f}s）"
            f"仍短于目标时长 {float(target_seconds):.2f}s"
        )

    report = FitReport(
        original_bars=orig_bars,
        fitted_bars=bars,
        action=action,
        target_seconds=float(target_seconds),
        original_seconds=orig_music,
        fitted_seconds=fitted_music,
        tail_seconds=tail,
        dropped_notes=dropped_notes,
        repeated_bars=repeated_bars,
        facts=tuple(facts),
    )
    return raw, report


def _shift_bar_entries(
    entries: list[dict[str, Any]], orig_bars: int, bars: int, *, id_key: str | None
) -> list[dict[str, Any]]:
    """按小节偏移复制 ``[{"bar": ...}]`` 结构，丢弃超出 ``bars`` 的条目。"""
    out: list[dict[str, Any]] = []
    repeats = -(-bars // orig_bars)
    for repeat in range(repeats):
        offset = repeat * orig_bars
        for entry in entries:
            bar = int(entry.get("bar", 0)) + offset
            if bar > bars:
                continue
            copied = dict(entry)
            copied["bar"] = bar
            if id_key and copied.get(id_key):
                copied[id_key] = f"{copied[id_key]}_r{repeat + 1}" if repeat else copied[id_key]
            out.append(copied)
    return out


def _shift_notes(
    notes: list[dict[str, Any]], orig_bars: int, bars: int
) -> tuple[list[dict[str, Any]], int]:
    """按小节偏移复制音符；返回 ``(新音符, 截断丢弃数)``。

    复制的音符 id 加后缀，避免与第一遍的 id 冲突（表情覆盖按 id 生效，冲突会静默
    改错音符）。
    """
    out: list[dict[str, Any]] = []
    taken: set[str] = set()
    dropped = 0
    repeats = -(-bars // orig_bars)
    for repeat in range(repeats):
        offset = repeat * orig_bars
        for note in notes:
            bar = int(note.get("bar", 0)) + offset
            if bar > bars:
                if repeat == 0:
                    dropped += 1
                continue
            copied = dict(note)
            copied["bar"] = bar
            note_id = copied.get("id")
            if note_id:
                if repeat == 0:
                    taken.add(str(note_id))
                else:
                    copied["id"] = _unique_note_id(str(note_id), f"_r{repeat + 1}", taken)
            out.append(copied)
    return out, dropped
