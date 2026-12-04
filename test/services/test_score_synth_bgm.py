"""内置离线配乐适配器（任务链的配乐来源）的单元测试。

不拉起真实渲染链：``render_score`` 一律替换成内存里的假结果，只验证本模块自己的
职责——规格取值、按视频实际时长对齐、把失败收敛成同一个领域异常。
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from app.services.score_synth import bgm, fit, toolchain  # noqa: E402

EXAMPLES_DIR = (
    Path(__file__).resolve().parent.parent.parent / "app" / "services" / "score_synth" / "examples"
)


def _tide_runner() -> dict:
    """随包样例：8 小节、96 BPM、尾音 4 秒（音乐 20 秒）。"""
    return json.loads((EXAMPLES_DIR / "tide_runner.json").read_text(encoding="utf-8"))


def _result(master: Path, *, ok: bool = True, failures=()):
    return SimpleNamespace(
        ok=ok,
        acceptance=SimpleNamespace(failures=list(failures)),
        master_wav=master,
        job_dir=master.parent,
        audition_required=True,
    )


class _Recorder:
    """记录 render_score 收到的规格，并返回一个假结果。"""

    def __init__(self, master: Path, **kwargs):
        self.master = master
        self.kwargs = kwargs
        self.specs: list = []

    def __call__(self, spec, **kwargs):
        self.specs.append(spec)
        return _result(self.master, **self.kwargs)


class TestSpecAndDurationGuards(unittest.TestCase):
    def test_missing_spec_is_reported(self):
        for value in (None, "", "   "):
            with self.subTest(value=value):
                with self.assertRaises(bgm.ScoreSynthBgmError) as caught:
                    bgm.generate_bgm(
                        video_path="v.mp4", output_path="o.wav", video_duration=10.0, spec=value
                    )
                self.assertIn("乐谱规格", str(caught.exception))

    def test_unusable_duration_is_reported(self):
        """没有可信的时长就无法对齐：宁可降级到备用来源，也不拿长度不对的配乐充数。"""
        for value in (0, -1.0, float("nan"), float("inf"), True, "10"):
            with self.subTest(value=value):
                with self.assertRaises(bgm.ScoreSynthBgmError) as caught:
                    bgm.generate_bgm(
                        video_path="v.mp4",
                        output_path="o.wav",
                        video_duration=value,
                        spec=_tide_runner(),
                    )
                self.assertIn("实际时长", str(caught.exception))

    def test_invalid_spec_is_reported_with_the_field_path(self):
        with self.assertRaises(bgm.ScoreSynthBgmError) as caught:
            bgm.generate_bgm(
                video_path="v.mp4",
                output_path="o.wav",
                video_duration=10.0,
                spec={"title": "x", "bars": 4},
            )
        self.assertIn("不合法", str(caught.exception))
        self.assertIn("spec.tracks", str(caught.exception))

    def test_spec_that_cannot_be_fitted_is_reported(self):
        """截断后声部没有音符时属于“无法对齐”，不是“渲染失败”。"""
        late = {
            "title": "Late",
            "bars": 4,
            "tracks": [
                {"id": "lead", "role": "melody", "notes": [{"bar": 4, "beat": 1, "pitch": 60, "beats": 1.0}]}
            ],
        }
        with self.assertRaises(bgm.ScoreSynthBgmError) as caught:
            bgm.generate_bgm(
                video_path="v.mp4", output_path="o.wav", video_duration=1.0, spec=late
            )
        self.assertIn("无法对齐视频时长", str(caught.exception))


class TestFitting(unittest.TestCase):
    def test_spec_is_fitted_to_the_video_duration(self):
        raw = _tide_runner()
        with tempfile.TemporaryDirectory() as tmp:
            master = Path(tmp) / "master.wav"
            master.write_bytes(b"master")
            recorder = _Recorder(master)
            reports: list = []
            with patch.object(bgm, "render_score", recorder):
                output = bgm.generate_bgm(
                    video_path="v.mp4",
                    output_path=str(Path(tmp) / "bgm.wav"),
                    video_duration=60.0,
                    spec=raw,
                    on_fit=reports.append,
                )

            self.assertEqual(len(recorder.specs), 1)
            self.assertEqual(recorder.specs[0]["bars"], 23)
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0].action, fit.ACTION_EXTENDED)
            self.assertEqual(reports[0].fitted_bars, 23)
            self.assertEqual(Path(output).read_bytes(), b"master")

    def test_covered_spec_is_passed_through_unchanged(self):
        raw = _tide_runner()
        with tempfile.TemporaryDirectory() as tmp:
            master = Path(tmp) / "master.wav"
            master.write_bytes(b"master")
            recorder = _Recorder(master)
            reports: list = []
            with patch.object(bgm, "render_score", recorder):
                bgm.generate_bgm(
                    video_path="v.mp4",
                    output_path=str(Path(tmp) / "bgm.wav"),
                    video_duration=20.0,
                    spec=raw,
                    on_fit=reports.append,
                )

            self.assertEqual(recorder.specs[0], raw)
            self.assertEqual(reports[0].action, fit.ACTION_UNCHANGED)

    def test_on_fit_is_optional(self):
        with tempfile.TemporaryDirectory() as tmp:
            master = Path(tmp) / "master.wav"
            master.write_bytes(b"master")
            with patch.object(bgm, "render_score", _Recorder(master)):
                output = bgm.generate_bgm(
                    video_path="v.mp4",
                    output_path=str(Path(tmp) / "bgm.wav"),
                    video_duration=60.0,
                    spec=_tide_runner(),
                )
            self.assertTrue(Path(output).is_file())

    def test_spec_may_be_json_text(self):
        raw = _tide_runner()
        with tempfile.TemporaryDirectory() as tmp:
            master = Path(tmp) / "master.wav"
            master.write_bytes(b"master")
            recorder = _Recorder(master)
            with patch.object(bgm, "render_score", recorder):
                bgm.generate_bgm(
                    video_path="v.mp4",
                    output_path=str(Path(tmp) / "bgm.wav"),
                    video_duration=20.0,
                    spec=json.dumps(raw, ensure_ascii=False),
                )
            self.assertEqual(recorder.specs[0], raw)

    def test_spec_may_be_a_file_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            master = Path(tmp) / "master.wav"
            master.write_bytes(b"master")
            recorder = _Recorder(master)
            with patch.object(bgm, "render_score", recorder):
                bgm.generate_bgm(
                    video_path="v.mp4",
                    output_path=str(Path(tmp) / "bgm.wav"),
                    video_duration=20.0,
                    spec=str(EXAMPLES_DIR / "tide_runner.json"),
                )
            self.assertEqual(recorder.specs[0]["title"], "Tide Runner")

    def test_fit_report_reaches_the_caller_before_rendering(self):
        """对齐结论必须在渲染前交出去：渲染失败时用户仍然要知道改写过小节数。"""
        raw = _tide_runner()
        reports: list = []
        with patch.object(bgm, "render_score", side_effect=toolchain.ToolchainError("boom")):
            with self.assertRaises(bgm.ScoreSynthBgmError):
                bgm.generate_bgm(
                    video_path="v.mp4",
                    output_path="o.wav",
                    video_duration=60.0,
                    spec=raw,
                    on_fit=reports.append,
                )
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0].action, fit.ACTION_EXTENDED)


class TestRenderingFailures(unittest.TestCase):
    def test_missing_assets_are_reported_as_a_download_problem(self):
        error = toolchain.MissingAssetsError(
            "缺资产", runtime_root=Path("/tmp/runtime"), missing=[{"key": "soundfont"}]
        )
        with patch.object(bgm, "render_score", side_effect=error):
            with self.assertRaises(bgm.ScoreSynthBgmError) as caught:
                bgm.generate_bgm(
                    video_path="v.mp4",
                    output_path="o.wav",
                    video_duration=20.0,
                    spec=_tide_runner(),
                )
        self.assertIn("资产未到位", str(caught.exception))

    def test_failed_acceptance_names_the_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            master = Path(tmp) / "master.wav"
            master.write_bytes(b"master")
            recorder = _Recorder(
                master, ok=False, failures=[SimpleNamespace(name="loudness_tolerance")]
            )
            with patch.object(bgm, "render_score", recorder):
                with self.assertRaises(bgm.ScoreSynthBgmError) as caught:
                    bgm.generate_bgm(
                        video_path="v.mp4",
                        output_path=str(Path(tmp) / "bgm.wav"),
                        video_duration=20.0,
                        spec=_tide_runner(),
                    )
        self.assertIn("未通过数值验收", str(caught.exception))
        self.assertIn("loudness_tolerance", str(caught.exception))

    def test_missing_master_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nope.wav"
            with patch.object(bgm, "render_score", _Recorder(missing)):
                with self.assertRaises(bgm.ScoreSynthBgmError) as caught:
                    bgm.generate_bgm(
                        video_path="v.mp4",
                        output_path=str(Path(tmp) / "bgm.wav"),
                        video_duration=20.0,
                        spec=_tide_runner(),
                    )
        self.assertIn("没有产出母带", str(caught.exception))


class TestIsEnabled(unittest.TestCase):
    def test_follows_asset_readiness(self):
        with patch.object(bgm.score_status, "is_ready", return_value=True):
            self.assertTrue(bgm.is_enabled())
        with patch.object(bgm.score_status, "is_ready", return_value=False):
            self.assertFalse(bgm.is_enabled())

    def test_prompt_length_is_not_limited(self):
        """离线渲染不看提示词，任务链因此不会按供应商上限拒绝长提示词。"""
        self.assertEqual(bgm.MAX_PROMPT_LENGTH, 0)


if __name__ == "__main__":
    unittest.main()
