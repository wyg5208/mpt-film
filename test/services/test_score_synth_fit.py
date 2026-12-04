"""按目标时长改写乐谱规格的单元测试。

这些用例不依赖渲染链：只验证改写后的规格仍然合法（交给
:func:`app.services.score_synth.spec.normalize_spec` 校验）、时长估算与 music-skill 的
时钟一致，以及改写结论如实说明做了什么。
"""

import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from app.services.score_synth import fit, spec  # noqa: E402

EXAMPLES_DIR = (
    Path(__file__).resolve().parent.parent.parent / "app" / "services" / "score_synth" / "examples"
)


def _tide_runner() -> dict:
    """随包样例：8 小节、96 BPM、4/4、尾音 4 秒（音乐 20 秒）。"""
    return spec.load_spec(EXAMPLES_DIR / "tide_runner.json")


def _curve_spec(**overrides) -> dict:
    """带速度曲线、拍号变化、段落、和弦与音符 id 的规格（4 小节共 14 拍）。"""
    data = {
        "title": "Curve",
        "bars": 4,
        "tempo": [[0, 90], [8, 120]],
        "meter": [4, 4],
        "meters": [[3, [3, 4]]],
        "tail_seconds": 2,
        "sections": [{"id": "a", "bars": 2}, {"id": "b", "bars": 2, "intent": "answer"}],
        "harmony": [{"bar": 1, "beat": 1, "symbol": "C"}, {"bar": 4, "beat": 1, "symbol": "G"}],
        "tracks": [
            {
                "id": "lead",
                "role": "melody",
                "notes": [
                    {"bar": 1, "beat": 1, "pitch": 60, "beats": 1.0, "id": "n1"},
                    {"bar": 4, "beat": 1, "pitch": 62, "beats": 1.0, "id": "n4"},
                ],
            }
        ],
    }
    data.update(overrides)
    return data


def _tiny_spec(**overrides) -> dict:
    """1 小节、120 BPM、尾音 4 秒（音乐 2 秒）。"""
    data = {
        "title": "Tiny",
        "bars": 1,
        "tempo": 120,
        "tail_seconds": 4,
        "tracks": [
            {
                "id": "lead",
                "role": "melody",
                "notes": [{"bar": 1, "beat": 1, "pitch": 60, "beats": 1.0}],
            }
        ],
    }
    data.update(overrides)
    return data


class TestSpecSeconds(unittest.TestCase):
    def test_matches_written_tempo(self):
        """8 小节 4/4、96 BPM = 32 拍 × 0.625s = 20 秒；尾音单列。"""
        self.assertEqual(fit.spec_seconds(_tide_runner()), (20.0, 4.0))

    def test_tempo_is_quantized_like_midi(self):
        """速度按 MIDI 整数微秒量化：111 BPM 是 540541 微秒/拍，不是 60/111。"""
        seconds, tail = fit.spec_seconds(_tiny_spec(tempo=111, tail_seconds=0))
        self.assertAlmostEqual(seconds, 4 * 0.540541, places=9)
        self.assertEqual(tail, 0.0)

    def test_meters_change_bar_lengths(self):
        """第 3 小节起变 3/4：前两小节 4 拍、后两小节 3 拍，共 14 拍。"""
        seconds, _ = fit.spec_seconds(_curve_spec(tempo=60, tail_seconds=0))
        self.assertAlmostEqual(seconds, 14.0, places=9)

    def test_tempo_points_past_the_last_beat_are_ignored(self):
        """超出全曲拍数的速度点被丢掉（music-skill 的 effective_tempo 也跳过）。"""
        beyond = _tiny_spec(bars=2, tempo=[[0, 60], [8, 240], [64, 30]], tail_seconds=0)
        seconds, _ = fit.spec_seconds(beyond)
        self.assertAlmostEqual(seconds, 8.0, places=9)

    def test_default_tempo_meter_and_tail(self):
        """不写速度、拍号与尾音时按规格自己的默认值估算（120 BPM、4/4、4 秒）。"""
        seconds, tail = fit.spec_seconds(
            {"title": "Bare", "bars": 1, "tracks": [{"id": "x", "role": "melody", "notes": []}]}
        )
        self.assertAlmostEqual(seconds, 2.0, places=9)
        self.assertEqual(tail, 4.0)

    def test_spec_without_bars_is_rejected(self):
        with self.assertRaises(fit.ScoreFitError):
            fit.spec_seconds({"title": "No bars"})


class TestBarsForSeconds(unittest.TestCase):
    def test_returns_the_smallest_bar_count_that_covers_the_target(self):
        """20 秒原曲 + 4 秒尾音：24 秒刚好够，25 秒要多一小节。"""
        raw = _tide_runner()
        self.assertEqual(fit.bars_for_seconds(raw, 24.0), 8)
        self.assertEqual(fit.bars_for_seconds(raw, 24.1), 9)
        self.assertEqual(fit.bars_for_seconds(raw, 10.0), 3)

    def test_non_positive_target_needs_one_bar(self):
        self.assertEqual(fit.bars_for_seconds(_tide_runner(), 0), 1)
        self.assertEqual(fit.bars_for_seconds(_tide_runner(), -5.0), 1)

    def test_caps_at_the_spec_limit(self):
        self.assertEqual(fit.bars_for_seconds(_tiny_spec(), 100000.0), fit.MAX_BARS)


class TestUnchanged(unittest.TestCase):
    def test_covered_piece_is_left_alone(self):
        """原曲已覆盖目标且没有明显超出时不改写：截断只会白丢内容。"""
        raw = _tide_runner()
        fitted, report = fit.fit_spec_to_duration(raw, 20.0)
        self.assertEqual(report.action, fit.ACTION_UNCHANGED)
        self.assertFalse(report.changed)
        self.assertEqual(fitted, raw)
        self.assertEqual(report.fitted_bars, 8)
        self.assertTrue(any("未改写" in fact for fact in report.facts))

    def test_covered_piece_within_the_overshoot_ratio_is_left_alone(self):
        """18 秒目标对 20 秒原曲：没超过 1.5 倍，不截断。"""
        _, report = fit.fit_spec_to_duration(_tide_runner(), 18.0)
        self.assertEqual(report.action, fit.ACTION_UNCHANGED)
        self.assertEqual(report.dropped_notes, 0)

    def test_small_ratio_forces_truncation(self):
        """把阈值调小可以强制截到刚好覆盖，供明确要求“配乐不许比视频长”时使用。"""
        _, report = fit.fit_spec_to_duration(_tide_runner(), 20.0, max_overshoot_ratio=0.1)
        self.assertEqual(report.action, fit.ACTION_TRUNCATED)
        self.assertEqual(report.fitted_bars, 7)


class TestTruncation(unittest.TestCase):
    def test_truncates_and_stays_normalizable(self):
        raw = _tide_runner()
        fitted, report = fit.fit_spec_to_duration(raw, 10.0)
        self.assertEqual(report.action, fit.ACTION_TRUNCATED)
        self.assertEqual(report.fitted_bars, 3)
        self.assertGreater(report.dropped_notes, 0)
        self.assertEqual(report.repeated_bars, 0)
        normalized = spec.normalize_spec(fitted)
        self.assertEqual(normalized["bars"], 3)
        self.assertEqual(sum(section["bars"] for section in normalized["sections"]), 3)

    def test_sections_are_trimmed_in_order(self):
        """段落按顺序裁剪，最后一段被截短；被整段裁掉的段落不再出现。"""
        fitted, _ = fit.fit_spec_to_duration(_tide_runner(), 10.0)
        self.assertEqual([(s["id"], s["bars"]) for s in fitted["sections"]], [("swell", 3)])

    def test_entries_past_the_new_end_are_dropped(self):
        fitted, _ = fit.fit_spec_to_duration(_curve_spec(), 1.0, max_overshoot_ratio=0.1)
        self.assertEqual([entry["bar"] for entry in fitted["harmony"]], [1])
        self.assertEqual([note["bar"] for note in fitted["tracks"][0]["notes"]], [1])

    def test_track_left_without_notes_is_rejected(self):
        """截断后声部没有音符时必须在这里说清楚，而不是让规范化报一个模糊错误。"""
        late = {
            "title": "Late",
            "bars": 4,
            "tracks": [
                {"id": "lead", "role": "melody", "notes": [{"bar": 4, "beat": 1, "pitch": 60, "beats": 1.0}]}
            ],
        }
        with self.assertRaises(fit.ScoreFitError) as caught:
            fit.fit_spec_to_duration(late, 1.0)
        self.assertIn("lead", str(caught.exception))

    def test_facts_name_the_dropped_notes(self):
        _, report = fit.fit_spec_to_duration(_tide_runner(), 10.0)
        self.assertTrue(any("截断" in fact and "丢弃" in fact for fact in report.facts))


class TestExtension(unittest.TestCase):
    def test_repeats_the_whole_piece_and_stays_normalizable(self):
        raw = _tide_runner()
        fitted, report = fit.fit_spec_to_duration(raw, 60.0)
        self.assertEqual(report.action, fit.ACTION_EXTENDED)
        self.assertEqual(report.fitted_bars, 23)
        self.assertEqual(report.repeated_bars, 15)
        self.assertEqual(report.dropped_notes, 0)
        normalized = spec.normalize_spec(fitted)
        self.assertEqual(normalized["bars"], 23)
        self.assertEqual(sum(section["bars"] for section in normalized["sections"]), 23)

    def test_result_covers_the_target(self):
        """延长后音乐 + 尾音必须不短于目标时长。"""
        raw = _tide_runner()
        for target in (26.0, 60.0, 200.0):
            _, report = fit.fit_spec_to_duration(raw, target)
            self.assertGreaterEqual(report.fitted_seconds + report.tail_seconds, target - 1e-6)

    def test_sections_repeat_with_unique_ids(self):
        fitted, _ = fit.fit_spec_to_duration(_tide_runner(), 60.0)
        ids = [section["id"] for section in fitted["sections"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn("swell_r2", ids)
        for ident in ids:
            self.assertRegex(ident, r"^[a-z][a-z0-9_]{0,47}$")

    def test_section_ids_stay_within_the_token_limit(self):
        """48 字符的段落 id 重复后仍然合法（后缀必须挤进长度上限）。"""
        long_id = "s" + "x" * 47
        raw = _curve_spec(sections=[{"id": long_id, "bars": 4}])
        fitted, _ = fit.fit_spec_to_duration(raw, 40.0)
        ids = [section["id"] for section in fitted["sections"]]
        self.assertEqual(len(ids), len(set(ids)))
        spec.normalize_spec(fitted)
        for ident in ids:
            self.assertLessEqual(len(ident), 48)

    def test_note_ids_are_made_unique(self):
        """复制的音符 id 加后缀：表情覆盖按 id 生效，冲突会静默改错音符。"""
        fitted, _ = fit.fit_spec_to_duration(_curve_spec(), 40.0)
        notes = fitted["tracks"][0]["notes"]
        ids = [note["id"] for note in notes]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn("n1_r2", ids)
        self.assertEqual([note["bar"] for note in notes][:4], [1, 4, 5, 8])

    def test_harmony_and_notes_shift_by_bars(self):
        fitted, _ = fit.fit_spec_to_duration(_curve_spec(), 40.0)
        self.assertEqual([entry["bar"] for entry in fitted["harmony"]], [1, 4, 5, 8, 9, 12, 13, 16, 17])

    def test_meters_repeat_with_the_first_bar_meter(self):
        """原曲没有从第 1 小节生效的拍号变化时，每一遍开头必须补回该遍第一小节的拍号。"""
        fitted, _ = fit.fit_spec_to_duration(_curve_spec(), 40.0)
        self.assertEqual(
            fitted["meters"],
            [
                [3, [3, 4]],
                [5, [4, 4]],
                [7, [3, 4]],
                [9, [4, 4]],
                [11, [3, 4]],
                [13, [4, 4]],
                [15, [3, 4]],
                [17, [4, 4]],
            ],
        )
        spec.normalize_spec(fitted)

    def test_tempo_curve_repeats_by_beat_offset(self):
        """速度点按**拍**偏移复制（原曲 14 拍），不是按小节。"""
        fitted, _ = fit.fit_spec_to_duration(_curve_spec(), 40.0)
        self.assertEqual(
            fitted["tempo"],
            [[0.0, 90.0], [8.0, 120.0], [14.0, 90.0], [22.0, 120.0], [28.0, 90.0], [36.0, 120.0],
             [42.0, 90.0], [50.0, 120.0], [56.0, 90.0], [64.0, 120.0]],
        )
        spec.normalize_spec(fitted)

    def test_tail_tempo_point_stays_only_at_the_new_end(self):
        """原曲末尾的速度点只设定尾音速度；重复时不能让它占住下一遍起点的拍位。"""
        raw = _tiny_spec(bars=2, tempo=[[0, 120], [8, 60]], tail_seconds=0)
        fitted, report = fit.fit_spec_to_duration(raw, 20.0)
        self.assertEqual(report.fitted_bars, 10)
        self.assertEqual(
            fitted["tempo"],
            [[0.0, 120.0], [8.0, 120.0], [16.0, 120.0], [24.0, 120.0], [32.0, 120.0], [40.0, 60.0]],
        )
        spec.normalize_spec(fitted)

    def test_tail_tempo_point_is_dropped_when_truncated(self):
        """截断后末尾点落在新全曲之外，不能留着（music-skill 会跳过它，但写进规格就是噪声）。"""
        raw = _tiny_spec(bars=2, tempo=[[0, 120], [8, 60]], tail_seconds=0)
        fitted, _ = fit.fit_spec_to_duration(raw, 2.0, max_overshoot_ratio=0.1)
        self.assertEqual(fitted["tempo"], [[0.0, 120.0]])

    def test_constant_tempo_is_not_turned_into_a_curve(self):
        """恒定速度保持数字写法，不因为延长而变成曲线。"""
        fitted, _ = fit.fit_spec_to_duration(_tide_runner(), 60.0)
        self.assertEqual(fitted["tempo"], 96.0)

    def test_facts_admit_the_repetition(self):
        """重复不是新写的乐句，必须如实告诉用户。"""
        _, report = fit.fit_spec_to_duration(_tide_runner(), 60.0)
        self.assertTrue(any("重复整曲" in fact for fact in report.facts))
        self.assertTrue(any("不是新写的乐句" in fact for fact in report.facts))
        self.assertTrue(any("未改写" in fact for fact in report.facts))


class TestLimits(unittest.TestCase):
    def test_too_many_meter_changes_are_rejected(self):
        """重复后拍号变化超过规格上限时拒绝，而不是生成一份规范化会拒的规格。"""
        meters = [[bar, [3, 4] if bar % 2 else [4, 4]] for bar in range(1, 21)]
        raw = _curve_spec(bars=20, meters=meters, tempo=240, tail_seconds=0)
        raw["sections"] = [{"id": "all", "bars": 20}]
        raw["harmony"] = []
        raw["tracks"][0]["notes"] = [{"bar": 1, "beat": 1, "pitch": 60, "beats": 1.0}]
        with self.assertRaises(fit.ScoreFitError) as caught:
            fit.fit_spec_to_duration(raw, 500.0)
        self.assertIn(str(fit.MAX_METERS), str(caught.exception))

    def test_bar_cap_reports_the_shortfall(self):
        """到规格上限仍不够时如实报告“配乐仍短于目标时长”，绝不假装覆盖住了。"""
        _, report = fit.fit_spec_to_duration(_tiny_spec(), 100000.0)
        self.assertEqual(report.fitted_bars, fit.MAX_BARS)
        self.assertTrue(any("仍短于目标时长" in fact for fact in report.facts))

    def test_bar_cap_result_is_still_normalizable(self):
        fitted, _ = fit.fit_spec_to_duration(_tiny_spec(), 100000.0)
        self.assertEqual(spec.normalize_spec(fitted)["bars"], fit.MAX_BARS)

    def test_non_dict_spec_is_rejected(self):
        with self.assertRaises(fit.ScoreFitError):
            fit.fit_spec_to_duration("not a spec", 10.0)  # type: ignore[arg-type]

    def test_spec_without_bars_is_rejected(self):
        with self.assertRaises(fit.ScoreFitError):
            fit.fit_spec_to_duration({"title": "No bars"}, 10.0)

    def test_invalid_target_is_rejected(self):
        raw = _tiny_spec()
        for target in (True, "10", None, float("nan"), float("inf")):
            with self.subTest(target=target):
                with self.assertRaises(fit.ScoreFitError):
                    fit.fit_spec_to_duration(raw, target)  # type: ignore[arg-type]

    def test_invalid_overshoot_ratio_is_rejected(self):
        raw = _tiny_spec()
        for ratio in (True, "1.5", 0, -1.0, float("nan")):
            with self.subTest(ratio=ratio):
                with self.assertRaises(fit.ScoreFitError):
                    fit.fit_spec_to_duration(raw, 10.0, max_overshoot_ratio=ratio)  # type: ignore[arg-type]


class TestReportAndInput(unittest.TestCase):
    def test_input_spec_is_not_mutated(self):
        raw = _curve_spec()
        before = copy.deepcopy(raw)
        fit.fit_spec_to_duration(raw, 40.0)
        self.assertEqual(raw, before)

    def test_report_is_json_friendly(self):
        _, report = fit.fit_spec_to_duration(_tide_runner(), 60.0)
        payload = json.loads(json.dumps(report.as_dict(), ensure_ascii=False))
        self.assertEqual(payload["action"], fit.ACTION_EXTENDED)
        self.assertEqual(payload["original_bars"], 8)
        self.assertEqual(payload["fitted_bars"], 23)
        self.assertTrue(payload["changed"])
        self.assertIsInstance(payload["facts"], list)

    def test_shipped_example_stays_normalizable_at_many_durations(self):
        """随包样例在截断、不动、延长三种情形下都必须仍是一份合法规格。"""
        raw = _tide_runner()
        actions = set()
        for target in (10.0, 20.0, 24.0, 26.0, 60.0, 200.0):
            fitted, report = fit.fit_spec_to_duration(raw, target)
            spec.normalize_spec(fitted)
            actions.add(report.action)
        self.assertEqual(actions, {fit.ACTION_TRUNCATED, fit.ACTION_UNCHANGED, fit.ACTION_EXTENDED})


if __name__ == "__main__":
    unittest.main()
