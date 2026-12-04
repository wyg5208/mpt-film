"""乐谱规格：把调用方给的数据校验、补齐成一份规范化的 spec。

spec 是**纯数据**（JSON 对象），不是代码：本模块只做白名单校验和默认值补齐，从不
import 调用方的东西，也从不执行 spec 里的任何字符串。这样上游（WebUI、API、Agent、
CLI）都可以把 spec 当成不可信输入来对待。

规范化后的 spec 由 :mod:`app.services.score_synth.vendor.build_project` 在隔离解释器里
翻译成 music-skill 的工程文件；深层校验（小节、拍位、采样覆盖、和声符号是否可读）仍由
music-skill 的 builder 与 ``studio.py validate`` 负责，本模块只拦那些能在这里说清楚的
错误，好让报错落在调用方能改的地方。

音高写 MIDI 数字或音名（C4 是 60）；小节和拍从 1 计，一拍是一个四分音符。
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

# music-skill 的 model.ROLES。角色不在表里时，演奏会被当成 texture、混音走 ensemble
# 总线，analyze 也永远不会把它当成旋律（0.12 的行为），所以这里直接拒绝，而不是留成
# 一条等到验收阶段才暴露的警告。
ROLES = (
    "melody",
    "countermelody",
    "accent",
    "harmony",
    "rhythm",
    "texture",
    "bass",
    "drums",
    "effect",
)

_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_PITCH_NAME_PATTERN = re.compile(r"^[A-Ga-g][#b]?-?[0-9]+$")

_TOP_LEVEL_KEYS = frozenset(
    {
        "title",
        "bars",
        "tempo",
        "meter",
        "meters",
        "tail_seconds",
        "performance",
        "mix",
        "brief",
        "plan",
        "style",
        "association",
        "loop",
        "authorship",
        "revision_history",
        "sections",
        "harmony",
        "tracks",
        "decisions",
        "expression",
    }
)
# song.part() 的具名参数之外，直接写进工程文件的轨道字段（musiclib.model 的 track 字段集
# 里除 id/role/engine/notes/performance/mix/range 之外的那些）。
_TRACK_KEYS = frozenset({"id", "role", "instrument", "engine", "keys", "mix", "performance", "fields", "notes"})
_TRACK_FIELD_KEYS = frozenset(
    {
        "name",
        "description",
        "comment",
        "reverse",
        "strings",
        "key_map",
        "synth",
        "surge",
        "kit",
        "program",
        "bank",
        "drums",
        "soundfont",
    }
)
_NOTE_KEYS = frozenset(
    {
        "bar",
        "beat",
        "beats",
        "pitch",
        "pitches",
        "string",
        "fret",
        "frets",
        "velocity",
        "gate",
        "timing_ms",
        "id",
        "mute",
        "fields",
    }
)
# 一个音符自己的标注字段（musiclib.model 的 note 字段集里除 id/on/duration/pitch 之外的）。
_NOTE_FIELD_KEYS = frozenset({"phrase", "articulation", "comment"})
_SECTION_KEYS = frozenset({"id", "bars", "intent"})
_HARMONY_KEYS = frozenset({"bar", "beat", "symbol"})
_DECISION_KEYS = frozenset({"id", "text"})
_EXPRESSION_KEYS = frozenset({"enabled", "seed", "drift", "overrides"})

_DEFAULT_TEMPO = 120.0
_DEFAULT_METER = (4, 4)
_DEFAULT_TAIL_SECONDS = 4.0
_DEFAULT_VELOCITY = 80
_MAX_METERS = 64


class ScoreSpecError(ValueError):
    """乐谱规格不合法。消息里带出错位置（``tracks[1].notes[3].beat`` 这样的路径）。"""


def _fail(where: str, message: str) -> None:
    raise ScoreSpecError(f"{where}: {message}")


def _mapping(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(where, f"必须是对象（JSON object），实际是 {type(value).__name__}")
    return value


def _sequence(value: Any, where: str) -> list[Any]:
    if not isinstance(value, list):
        _fail(where, f"必须是数组（JSON array），实际是 {type(value).__name__}")
    return value


def _reject_unknown(mapping: dict[str, Any], allowed: frozenset[str], where: str) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        _fail(where, f"不认识的字段 {', '.join(unknown)}；可用字段：{', '.join(sorted(allowed))}")


def _text(value: Any, where: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        _fail(where, f"必须是字符串，实际是 {type(value).__name__}")
    if not allow_empty and not value.strip():
        _fail(where, "不能为空")
    return value


def _integer(value: Any, where: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(where, f"必须是整数，实际是 {value!r}")
    if minimum is not None and value < minimum:
        _fail(where, f"不能小于 {minimum}，实际是 {value}")
    if maximum is not None and value > maximum:
        _fail(where, f"不能大于 {maximum}，实际是 {value}")
    return value


def _number(
    value: Any,
    where: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    exclusive_minimum: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(where, f"必须是数字，实际是 {value!r}")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        _fail(where, f"必须是有限数字，实际是 {value!r}")
    if minimum is not None and number < minimum:
        _fail(where, f"不能小于 {minimum}，实际是 {value!r}")
    if exclusive_minimum is not None and number <= exclusive_minimum:
        _fail(where, f"必须大于 {exclusive_minimum}，实际是 {value!r}")
    if maximum is not None and number > maximum:
        _fail(where, f"不能大于 {maximum}，实际是 {value!r}")
    return number


def _pitch(value: Any, where: str) -> int | str:
    """音高：MIDI 数字（0-127）或音名（``C4``、``F#3``、``Bb2``）。原样返回，交给 builder 解析。"""
    if isinstance(value, bool):
        _fail(where, f"音高是 MIDI 数字或音名，实际是 {value!r}")
    if isinstance(value, int):
        if not 0 <= value <= 127:
            _fail(where, f"MIDI 音高 {value} 超出 0-127")
        return value
    if isinstance(value, str):
        if not _PITCH_NAME_PATTERN.match(value.strip()):
            _fail(where, f"{value!r} 不是音名；写成 C4、F#3 或 Bb2（C4 是 MIDI 60）")
        return value.strip()
    _fail(where, f"音高是 MIDI 数字或音名，实际是 {type(value).__name__}")
    raise AssertionError("unreachable")


def _token(value: Any, where: str) -> str:
    ident = _text(value, where)
    if not _ID_PATTERN.match(ident):
        _fail(where, f"{ident!r} 不是合法标识：小写字母开头，只含小写字母、数字和下划线，最长 48 字符")
    return ident


def _optional_mapping(value: Any, where: str) -> dict[str, Any] | None:
    if value is None:
        return None
    return copy.deepcopy(_mapping(value, where))


def _normalize_tempo(value: Any, where: str) -> float | list[list[float]]:
    """速度：恒定 BPM，或 ``[[拍, BPM], ...]`` 的速度曲线（拍从 0 计）。"""
    if value is None:
        return _DEFAULT_TEMPO
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _number(value, where, exclusive_minimum=0.0, maximum=1000.0)
    points: list[list[float]] = []
    for index, item in enumerate(_sequence(value, where)):
        pair = _sequence(item, f"{where}[{index}]")
        if len(pair) != 2:
            _fail(f"{where}[{index}]", "速度点是 [拍, BPM] 两个数字")
        points.append(
            [
                _number(pair[0], f"{where}[{index}][0]", minimum=0.0),
                _number(pair[1], f"{where}[{index}][1]", exclusive_minimum=0.0, maximum=1000.0),
            ]
        )
    if not points:
        _fail(where, "速度曲线至少要有一个点")
    return points


def _normalize_meter(value: Any, where: str) -> list[int]:
    if value is None:
        return list(_DEFAULT_METER)
    meter = _sequence(value, where)
    if len(meter) != 2:
        _fail(where, "拍号是 [每小节拍数, 拍子单位] 两个整数，例如 [4, 4]")
    return [
        _integer(meter[0], f"{where}[0]", minimum=1, maximum=64),
        _integer(meter[1], f"{where}[1]", minimum=1, maximum=64),
    ]


def _normalize_meters(value: Any, where: str, bars: int) -> list[list[Any]] | None:
    """按小节变化的拍号：``[[小节, [拍数, 单位]], ...]``。"""
    if value is None:
        return None
    pairs: list[list[Any]] = []
    seen: set[int] = set()
    for index, item in enumerate(_sequence(value, where)):
        pair = _sequence(item, f"{where}[{index}]")
        if len(pair) != 2:
            _fail(f"{where}[{index}]", "每一项是 [小节, [拍数, 单位]]")
        bar = _integer(pair[0], f"{where}[{index}][0]", minimum=1, maximum=bars)
        if bar in seen:
            _fail(f"{where}[{index}][0]", f"第 {bar} 小节的拍号写了两次")
        seen.add(bar)
        pairs.append([bar, _normalize_meter(pair[1], f"{where}[{index}][1]")])
    if len(pairs) > _MAX_METERS:
        _fail(where, f"拍号变化最多 {_MAX_METERS} 处")
    return sorted(pairs, key=lambda pair: pair[0])


def _beats_per_bar(bar: int, meter: list[int], meters: list[list[Any]] | None) -> float:
    """第 ``bar`` 小节有多少个四分音符拍。"""
    current = meter
    for start_bar, start_meter in meters or []:
        if start_bar <= bar:
            current = start_meter
    return current[0] * 4 / current[1]


def _normalize_sections(value: Any, where: str, bars: int) -> list[dict[str, Any]]:
    if value is None:
        # 不写段落时补一个覆盖全曲的段落：review 会按段落问"这一段和上一段有什么不同"，
        # 没有段落就没有可问的地方，但工程本身仍然合法。
        return [{"id": "main", "bars": bars, "intent": None}]
    sections: list[dict[str, Any]] = []
    seen: set[str] = set()
    total = 0
    for index, item in enumerate(_sequence(value, where)):
        path = f"{where}[{index}]"
        raw = _mapping(item, path)
        _reject_unknown(raw, _SECTION_KEYS, path)
        ident = _token(raw.get("id"), f"{path}.id")
        if ident in seen:
            _fail(f"{path}.id", f"段落 id {ident!r} 重复")
        seen.add(ident)
        length = _integer(raw.get("bars"), f"{path}.bars", minimum=1, maximum=bars)
        total += length
        intent = raw.get("intent")
        sections.append(
            {
                "id": ident,
                "bars": length,
                "intent": _text(intent, f"{path}.intent") if intent is not None else None,
            }
        )
    if total != bars:
        _fail(where, f"各段小节数之和是 {total}，必须等于全曲 {bars} 小节")
    return sections


def _normalize_harmony(value: Any, where: str, bars: int, meter: list[int], meters: list[list[Any]] | None) -> list[dict[str, Any]]:
    if value is None:
        return []
    entries: list[dict[str, Any]] = []
    seen: set[tuple[int, float]] = set()
    for index, item in enumerate(_sequence(value, where)):
        path = f"{where}[{index}]"
        raw = _mapping(item, path)
        _reject_unknown(raw, _HARMONY_KEYS, path)
        bar = _integer(raw.get("bar"), f"{path}.bar", minimum=1, maximum=bars)
        beat = _number(raw.get("beat", 1), f"{path}.beat", minimum=1.0)
        per_bar = _beats_per_bar(bar, meter, meters)
        if beat >= 1 + per_bar:
            _fail(f"{path}.beat", f"第 {bar} 小节只有 {per_bar:g} 拍（从 1 计，不含 {1 + per_bar:g}）")
        key = (bar, round(beat, 6))
        if key in seen:
            _fail(path, f"第 {bar} 小节第 {beat:g} 拍已经写过一个和弦")
        seen.add(key)
        entries.append({"bar": bar, "beat": beat, "symbol": _text(raw.get("symbol"), f"{path}.symbol")})
    return entries


def _normalize_note(raw: Any, where: str, bars: int, meter: list[int], meters: list[list[Any]] | None) -> dict[str, Any]:
    note = _mapping(raw, where)
    _reject_unknown(note, _NOTE_KEYS, where)

    kinds = [key for key in ("pitch", "pitches", "string", "frets") if note.get(key) is not None]
    if len(kinds) != 1:
        _fail(
            where,
            "一个音符必须恰好是 pitch（单音）、pitches（和弦）、string+fret（按弦）或 frets（按弦和弦）之一，"
            f"实际命中 {kinds or '无'}",
        )
    kind = kinds[0]

    bar = _integer(note.get("bar"), f"{where}.bar", minimum=1, maximum=bars)
    beat = _number(note.get("beat", 1), f"{where}.beat", minimum=1.0)
    per_bar = _beats_per_bar(bar, meter, meters)
    if beat >= 1 + per_bar:
        _fail(f"{where}.beat", f"第 {bar} 小节只有 {per_bar:g} 拍（从 1 计，不含 {1 + per_bar:g}）")
    beats = _number(note.get("beats"), f"{where}.beats", exclusive_minimum=0.0, maximum=1024.0)

    normalized: dict[str, Any] = {"kind": kind, "bar": bar, "beat": beat, "beats": beats}
    if "velocity" in note and note["velocity"] is not None:
        normalized["velocity"] = _integer(note["velocity"], f"{where}.velocity", minimum=1, maximum=127)
    else:
        normalized["velocity"] = _DEFAULT_VELOCITY
    if "gate" in note and note["gate"] is not None:
        normalized["gate"] = _number(note["gate"], f"{where}.gate", minimum=0.05, maximum=1.6)
    if "timing_ms" in note and note["timing_ms"] is not None:
        normalized["timing_ms"] = _number(note["timing_ms"], f"{where}.timing_ms", minimum=-100.0, maximum=100.0)
    if "mute" in note and note["mute"] is not None:
        mute = _text(note["mute"], f"{where}.mute")
        if mute not in ("palm", "dead"):
            _fail(f"{where}.mute", "mute 只能是 \"palm\" 或 \"dead\"")
        normalized["mute"] = mute

    if kind == "pitch":
        normalized["pitch"] = _pitch(note["pitch"], f"{where}.pitch")
    elif kind == "pitches":
        pitches = _sequence(note["pitches"], f"{where}.pitches")
        if not pitches:
            _fail(f"{where}.pitches", "和弦至少要有一个音")
        normalized["pitches"] = [_pitch(item, f"{where}.pitches[{i}]") for i, item in enumerate(pitches)]
    elif kind == "string":
        normalized["string"] = _integer(note["string"], f"{where}.string", minimum=1, maximum=12)
        normalized["fret"] = _integer(note["fret"], f"{where}.fret", minimum=0, maximum=24)
    else:
        frets = _sequence(note["frets"], f"{where}.frets")
        if not frets:
            _fail(f"{where}.frets", "按弦和弦至少要有一根弦")
        pairs: list[list[int]] = []
        for index, item in enumerate(frets):
            pair = _sequence(item, f"{where}.frets[{index}]")
            if len(pair) != 2:
                _fail(f"{where}.frets[{index}]", "每一项是 [弦, 品]")
            pairs.append(
                [
                    _integer(pair[0], f"{where}.frets[{index}][0]", minimum=1, maximum=12),
                    _integer(pair[1], f"{where}.frets[{index}][1]", minimum=0, maximum=24),
                ]
            )
        normalized["frets"] = pairs

    if "id" in note and note["id"] is not None:
        # 和弦与按弦和弦一次写多个音，builder 不给它们单独的 id；给了也只会让其中第一个音用上。
        if kind != "pitch":
            _fail(f"{where}.id", f"{kind} 一次写多个音，不能指定单个音符 id")
        normalized["id"] = _text(note["id"], f"{where}.id")

    fields = note.get("fields")
    if fields is not None:
        field_map = _mapping(fields, f"{where}.fields")
        _reject_unknown(field_map, _NOTE_FIELD_KEYS, f"{where}.fields")
        normalized["fields"] = {key: _text(value, f"{where}.fields.{key}") for key, value in field_map.items()}
    return normalized


def _normalize_track(raw: Any, where: str, bars: int, meter: list[int], meters: list[list[Any]] | None) -> dict[str, Any]:
    track = _mapping(raw, where)
    _reject_unknown(track, _TRACK_KEYS, where)

    role = _text(track.get("role"), f"{where}.role")
    if role not in ROLES:
        _fail(f"{where}.role", f"{role!r} 不是 music-skill 认识的角色；可用：{', '.join(ROLES)}")

    engine = track.get("engine")
    if engine is not None:
        engine = _text(engine, f"{where}.engine")
    instrument = track.get("instrument")
    if instrument is not None:
        instrument = _text(instrument, f"{where}.instrument")
    if instrument is not None and engine not in (None, "soundfont"):
        _fail(f"{where}.instrument", f"engine={engine!r} 的声部用自己字段描述音色，不能再写 instrument")

    keys = track.get("keys")
    if keys is not None:
        pair = _sequence(keys, f"{where}.keys")
        if len(pair) != 2:
            _fail(f"{where}.keys", "keys 是 [最低音, 最高音] 两个音高")
        keys = [_pitch(pair[0], f"{where}.keys[0]"), _pitch(pair[1], f"{where}.keys[1]")]

    fields = track.get("fields")
    normalized_fields: dict[str, Any] = {}
    if fields is not None:
        field_map = _mapping(fields, f"{where}.fields")
        _reject_unknown(field_map, _TRACK_FIELD_KEYS, f"{where}.fields")
        for key, value in field_map.items():
            if key in ("name", "description", "comment"):
                normalized_fields[key] = _text(value, f"{where}.fields.{key}")
            elif key == "strings":
                strings = _sequence(value, f"{where}.fields.strings")
                if not strings:
                    _fail(f"{where}.fields.strings", "至少要有一根弦")
                normalized_fields[key] = [
                    _pitch(item, f"{where}.fields.strings[{i}]") for i, item in enumerate(strings)
                ]
            else:
                normalized_fields[key] = copy.deepcopy(value)

    notes_raw = track.get("notes")
    notes: list[dict[str, Any]] = []
    if notes_raw is not None:
        for index, item in enumerate(_sequence(notes_raw, f"{where}.notes")):
            notes.append(_normalize_note(item, f"{where}.notes[{index}]", bars, meter, meters))
    if not notes:
        # 没有音符的声部渲染不出任何采样，review 也会把它当成空轨问一堆问题。
        _fail(f"{where}.notes", "声部至少要有一个音符")

    return {
        "id": _token(track.get("id"), f"{where}.id"),
        "role": role,
        "instrument": instrument,
        "engine": engine,
        "keys": keys,
        "mix": _optional_mapping(track.get("mix"), f"{where}.mix"),
        "performance": _optional_mapping(track.get("performance"), f"{where}.performance"),
        "fields": normalized_fields,
        "notes": notes,
    }


def _normalize_decisions(value: Any, where: str) -> list[dict[str, str | None]]:
    if value is None:
        return []
    decisions: list[dict[str, str | None]] = []
    for index, item in enumerate(_sequence(value, where)):
        path = f"{where}[{index}]"
        if isinstance(item, str):
            decisions.append({"id": None, "text": _text(item, path)})
            continue
        raw = _mapping(item, path)
        _reject_unknown(raw, _DECISION_KEYS, path)
        ident = raw.get("id")
        if ident is not None:
            ident = _text(ident, f"{path}.id")
            if ": " in ident:
                _fail(f"{path}.id", "问题标识里不能出现冒号加空格")
        decisions.append({"id": ident, "text": _text(raw.get("text"), f"{path}.text")})
    return decisions


def _normalize_expression(value: Any, where: str) -> dict[str, Any]:
    """演奏表情：``true``/``false``，或 ``{"enabled", "seed", "drift", "overrides"}``。"""
    if value is None:
        value = True
    if isinstance(value, bool):
        return {"enabled": value, "seed": 1, "drift": "notes", "overrides": {}}
    raw = _mapping(value, where)
    _reject_unknown(raw, _EXPRESSION_KEYS, where)
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        _fail(f"{where}.enabled", f"必须是布尔值，实际是 {enabled!r}")
    drift = raw.get("drift", "notes")
    if drift not in ("notes", "time"):
        _fail(f"{where}.drift", "drift 只能是 \"notes\" 或 \"time\"")
    overrides = raw.get("overrides") or {}
    return {
        "enabled": enabled,
        "seed": _integer(raw.get("seed", 1), f"{where}.seed", minimum=0, maximum=2**31 - 1),
        "drift": drift,
        "overrides": copy.deepcopy(_mapping(overrides, f"{where}.overrides")),
    }


def normalize_spec(spec: Any) -> dict[str, Any]:
    """校验并补齐一份乐谱规格，返回可直接序列化的规范化 spec。

    ``spec`` 可以是 dict，也可以是 JSON 文件路径（``str``/``Path``）。输入不会被修改。
    """
    if isinstance(spec, (str, Path)):
        spec = load_spec(spec)
    raw = copy.deepcopy(_mapping(spec, "spec"))
    _reject_unknown(raw, _TOP_LEVEL_KEYS, "spec")

    title = _text(raw.get("title"), "spec.title")
    bars = _integer(raw.get("bars"), "spec.bars", minimum=1, maximum=4096)
    meter = _normalize_meter(raw.get("meter"), "spec.meter")
    meters = _normalize_meters(raw.get("meters"), "spec.meters", bars)

    tracks_raw = raw.get("tracks")
    if tracks_raw is None:
        _fail("spec.tracks", "至少要有一个声部")
    tracks: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(_sequence(tracks_raw, "spec.tracks")):
        track = _normalize_track(item, f"spec.tracks[{index}]", bars, meter, meters)
        if track["id"] in seen_ids:
            _fail(f"spec.tracks[{index}].id", f"声部 id {track['id']!r} 重复")
        seen_ids.add(track["id"])
        tracks.append(track)

    performance = raw.get("performance")
    if performance is None:
        performance = {"version": 2}
    else:
        performance = copy.deepcopy(_mapping(performance, "spec.performance"))

    mix = raw.get("mix")
    normalized_mix = copy.deepcopy(_mapping(mix, "spec.mix")) if mix is not None else {}

    return {
        "title": title,
        "bars": bars,
        "tempo": _normalize_tempo(raw.get("tempo"), "spec.tempo"),
        "meter": meter,
        "meters": meters,
        "tail_seconds": _number(raw.get("tail_seconds", _DEFAULT_TAIL_SECONDS), "spec.tail_seconds", minimum=0.0, maximum=60.0),
        "performance": performance,
        "mix": normalized_mix,
        "brief": _text(raw["brief"], "spec.brief") if raw.get("brief") is not None else None,
        "plan": _optional_mapping(raw.get("plan"), "spec.plan"),
        "style": _optional_mapping(raw.get("style"), "spec.style"),
        "association": _optional_mapping(raw.get("association"), "spec.association"),
        "loop": _optional_mapping(raw.get("loop"), "spec.loop"),
        "authorship": _optional_mapping(raw.get("authorship"), "spec.authorship"),
        "revision_history": _optional_mapping(raw.get("revision_history"), "spec.revision_history"),
        "sections": _normalize_sections(raw.get("sections"), "spec.sections", bars),
        "harmony": _normalize_harmony(raw.get("harmony"), "spec.harmony", bars, meter, meters),
        "tracks": tracks,
        "decisions": _normalize_decisions(raw.get("decisions"), "spec.decisions"),
        "expression": _normalize_expression(raw.get("expression"), "spec.expression"),
    }


def load_spec(path: str | Path) -> dict[str, Any]:
    """从磁盘读一份 JSON 规格；文件不是 JSON 对象时报 :class:`ScoreSpecError`。"""
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ScoreSpecError(f"读不到乐谱规格 {target}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ScoreSpecError(f"{target} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ScoreSpecError(f"{target} 的顶层必须是 JSON 对象")
    return data


def coerce_spec(value: Any) -> dict[str, Any]:
    """把调用方给的东西变成一份 spec dict：JSON 对象、JSON 文本或 JSON 文件路径。

    创作面板贴的是 JSON 文本，CLI 与 API 可能传文件路径，两者都要能接；本函数只做
    取值，不做校验（校验仍由 :func:`normalize_spec` 负责）。
    """
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, Path)):
        text = str(value)
        if not text.strip():
            raise ScoreSpecError("乐谱规格不能为空")
        if isinstance(value, Path) or not text.lstrip().startswith("{"):
            # JSON 对象的顶层一定是 "{"，所以不以它开头的只可能是文件路径。
            return load_spec(value)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ScoreSpecError(f"乐谱规格不是合法 JSON：{exc}") from exc
        if not isinstance(data, dict):
            raise ScoreSpecError("乐谱规格的顶层必须是 JSON 对象")
        return data
    raise ScoreSpecError(
        f"乐谱规格必须是 JSON 对象、JSON 文本或文件路径，实际是 {type(value).__name__}"
    )
