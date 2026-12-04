"""内置配乐资产到位检测的单元测试。

这些用例全部在临时目录里完成，不依赖真实的音色库与 FluidSynth，也**不哈希任何大文件**——
"轻量探测不哈希"本身就是被断言的行为之一。深度检测通过打桩 :func:`toolchain.doctor` 覆盖。
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from app.services.score_synth import downloads, status, toolchain

# 三项资产的最小替身：size_bytes 与 sha256 都留空，探测就只剩"文件在不在"和 NumPy 版本。
# 用替身而不是清单里的真资产，是因为真音色库要写 80 多 MB 到临时目录。
_FAKE_ASSETS = {
    "soundfont": downloads.Asset(
        key="soundfont",
        title="音色库",
        archive="fake-soundfont.zip",
        extract_to="banks",
        expect="banks/fake.sf3",
        sha256="",
        size_bytes=0,
        license="MIT",
        source="test",
    ),
    "fluidsynth": downloads.Asset(
        key="fluidsynth",
        title="FluidSynth",
        archive="fake-fluidsynth.zip",
        extract_to="fs",
        expect="fs/bin/fluidsynth.exe",
        sha256="",
        size_bytes=0,
        license="LGPL-2.1-or-later",
        source="test",
    ),
    "numpy": downloads.Asset(
        key="numpy",
        title="NumPy 目录包",
        archive="fake-numpy.zip",
        extract_to="numpy",
        expect="numpy/numpy/version.py",
        sha256="",
        size_bytes=0,
        license="BSD-3-Clause",
        source="test",
    ),
}


def _fake_select(key, platform_=None, tag=None):
    return _FAKE_ASSETS.get(key)


def _layout(root: Path) -> tuple[Path, Path]:
    """脚本就位、资产全无的一套布局：用户刚装好主程序、还没去官网下载。"""
    skill_root = root / "skill"
    runtime_root = root / "runtime"
    studio = skill_root / toolchain.STUDIO_RELATIVE
    studio.parent.mkdir(parents=True)
    studio.write_text("# studio", encoding="utf-8")
    return skill_root, runtime_root


def _place_assets(runtime_root: Path, *, numpy_version: str = toolchain.NUMPY_VERSION) -> None:
    """按替身清单摆出三项资产。"""
    for asset in _FAKE_ASSETS.values():
        path = asset.expect_path(runtime_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        if asset.key == "numpy":
            path.write_text(f'version = "{numpy_version}"\n', encoding="utf-8")
        else:
            path.write_bytes(b"placeholder")


class _ProbeCase(unittest.TestCase):
    """统一打桩候选布局与资产清单，让探测只看临时目录。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.skill_root, self.runtime_root = _layout(self.root)
        self._layouts = patch.object(
            toolchain,
            "_candidate_layouts",
            return_value=[("test", self.skill_root, self.runtime_root)],
        )
        self._select = patch.object(downloads, "select", side_effect=_fake_select)
        self._layouts.start()
        self._select.start()
        self.addCleanup(self._layouts.stop)
        self.addCleanup(self._select.stop)


class TestLightProbe(_ProbeCase):
    def test_missing_assets_report_download_guidance(self):
        """什么都没下载时必须说清缺什么、去哪下、放到哪，而不是只说"不可用"。"""
        result = status.probe()
        self.assertEqual(result["state"], status.STATE_MISSING_ASSETS)
        self.assertFalse(result["ready"])
        self.assertEqual(
            [entry["key"] for entry in result["missing"]], list(downloads.REQUIRED_KEYS)
        )
        self.assertTrue(all(not asset["present"] for asset in result["assets"]))
        self.assertIn(str(self.runtime_root), result["guidance"])
        self.assertIn(_FAKE_ASSETS["soundfont"].archive, result["guidance"])

    def test_all_assets_present_is_ready_but_not_hash_verified(self):
        """轻量就绪只代表文件在位；没跑深度检测就不能声称与清单一致。"""
        _place_assets(self.runtime_root)
        result = status.probe()
        self.assertEqual(result["state"], status.STATE_READY)
        self.assertTrue(result["ready"])
        self.assertFalse(result["hash_verified"])
        self.assertIsNone(result["verified"])
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["guidance"], "")

    def test_wrong_numpy_version_is_not_ready(self):
        """目录包版本对不上时，注入的 NumPy 就不是验证过的那一套，必须判缺失。"""
        _place_assets(self.runtime_root, numpy_version="2.4.4")
        result = status.probe()
        self.assertFalse(result["ready"])
        reasons = {entry["key"]: entry["reason"] for entry in result["missing"]}
        self.assertIn("numpy", reasons)
        self.assertIn(toolchain.NUMPY_VERSION, reasons["numpy"])

    def test_platform_without_published_package(self):
        """官网没有本环境的包时如实说"暂无包"，不能给一个下不下来的地址。"""
        with patch.object(downloads, "select", return_value=None):
            result = status.probe()
        self.assertEqual(result["state"], status.STATE_UNAVAILABLE_PLATFORM)
        self.assertFalse(result["ready"])
        self.assertTrue(all(not entry["available"] for entry in result["missing"]))
        self.assertIn("暂无", result["guidance"])

    def test_light_probe_never_hashes(self):
        """设置页与总览矩阵会频繁调用轻量探测，绝不能每次都读 80 多 MB 的音色库。"""
        _place_assets(self.runtime_root)

        def _explode(path):  # noqa: ARG001 - 断言它不被调用
            raise AssertionError("light probe must not hash files")

        with patch.object(toolchain, "sha256_of", side_effect=_explode):
            result = status.probe()
        self.assertTrue(result["ready"])

    def test_missing_skill_scripts_is_unavailable(self):
        """连随主程序分发的脚本都找不到时，状态是"不可用"而不是"缺资产"。"""
        with patch.object(toolchain, "_candidate_layouts", return_value=[]):
            result = status.probe()
        self.assertEqual(result["state"], status.STATE_UNAVAILABLE)
        self.assertFalse(result["ready"])
        self.assertFalse(result["skill_present"])

    def test_half_configured_env_is_broken_not_raised(self):
        """环境变量只给一半是配置错误：如实报告，绝不让设置页抛异常。"""
        with patch.object(
            toolchain,
            "_candidate_layouts",
            side_effect=toolchain.ToolchainError("必须同时设置"),
        ):
            result = status.probe()
        self.assertEqual(result["state"], status.STATE_BROKEN)
        self.assertIn("必须同时设置", result["error"])

    def test_is_ready_matches_probe(self):
        _place_assets(self.runtime_root)
        self.assertEqual(status.is_ready(), status.probe()["ready"])


class TestDeepVerification(_ProbeCase):
    def test_successful_doctor_marks_hash_verified(self):
        _place_assets(self.runtime_root)
        checks = [toolchain.ToolchainCheck("pinned_hashes", True, "ok")]
        with patch.object(toolchain, "doctor", return_value=(True, checks)):
            result = status.probe(verify=True)
        self.assertTrue(result["verified"])
        self.assertTrue(result["hash_verified"])
        self.assertEqual([check["name"] for check in result["checks"]], ["pinned_hashes"])

    def test_failed_doctor_turns_ready_into_broken(self):
        """轻量就位但深度检测不过（如哈希被换过）时，不能继续显示"可用"。"""
        _place_assets(self.runtime_root)
        checks = [toolchain.ToolchainCheck("pinned_hashes", False, "哈希不符")]
        with patch.object(toolchain, "doctor", return_value=(False, checks)):
            result = status.probe(verify=True)
        self.assertEqual(result["state"], status.STATE_BROKEN)
        self.assertFalse(result["ready"])
        self.assertIn("哈希不符", result["error"])

    def test_deep_missing_assets_override_the_light_result(self):
        """深度检测发现资产对不上时，缺失清单与指引以深度结论为准。"""
        _place_assets(self.runtime_root)
        missing = [
            downloads.describe_missing(
                "soundfont", self.runtime_root, reason="SHA-256 与清单不符"
            )
        ]
        error = toolchain.MissingAssetsError(
            "缺少 1 项资产", runtime_root=self.runtime_root, missing=missing
        )
        with patch.object(toolchain, "doctor", side_effect=error):
            result = status.probe(verify=True)
        self.assertEqual(result["state"], status.STATE_MISSING_ASSETS)
        self.assertFalse(result["ready"])
        self.assertEqual([entry["key"] for entry in result["missing"]], ["soundfont"])
        self.assertIn("SHA-256", result["missing"][0]["reason"])
        self.assertTrue(result["guidance"])

    def test_toolchain_error_is_reported_as_broken(self):
        _place_assets(self.runtime_root)
        with patch.object(
            toolchain, "doctor", side_effect=toolchain.ToolchainError("找不到 FFmpeg")
        ):
            result = status.probe(verify=True)
        self.assertEqual(result["state"], status.STATE_BROKEN)
        self.assertIn("找不到 FFmpeg", result["error"])


class TestModelBrief(_ProbeCase):
    def test_unavailable_capability_is_not_promised(self):
        """资产没到位时，注入大模型的事实必须明确"不可用、不要规划"。"""
        brief = status.model_brief(status.probe())
        self.assertIn("NOT AVAILABLE", brief)
        self.assertIn("do not plan for", brief)
        self.assertIn("never add a background-music field", brief)

    def test_available_capability_still_requires_audition(self):
        _place_assets(self.runtime_root)
        brief = status.model_brief(status.probe())
        self.assertIn("AVAILABLE", brief)
        self.assertIn("listening pass", brief)
        self.assertIn("never add a background-music field", brief)

    def test_audition_is_always_required(self):
        self.assertTrue(status.probe()["audition_required"])
        _place_assets(self.runtime_root)
        self.assertTrue(status.probe()["audition_required"])


class TestWiring(unittest.TestCase):
    def test_catalog_declares_the_local_music_platform(self):
        """服务商总览要能看到这个本地平台，且能力只声明真实接线的音乐。"""
        from app.models import service_catalog

        platform = service_catalog.SERVICE_PLATFORMS_BY_ID["score_synth"]
        self.assertEqual(platform.group, service_catalog.GROUP_LOCAL)
        self.assertEqual(platform.capabilities, (service_catalog.CAP_MUSIC,))
        self.assertEqual(platform.music_ids, ("score_synth",))

    def test_status_endpoint_is_registered(self):
        from app.controllers.v1 import score_synth as controller

        paths = {route.path for route in controller.router.routes}
        self.assertIn("/api/v1/score-synth/status", paths)

    def test_plan_prompt_injects_music_capability_facts(self):
        """方案 prompt 必须带上配乐能力事实，否则模型会承诺一个用不了的配乐。"""
        from app.services import llm

        prompt = llm.build_script_plan_prompt("咖啡", target_duration=60)
        self.assertIn("Background music capability", prompt)
        self.assertIn("never add a background-music field", prompt)

    def test_plan_prompt_survives_a_failing_probe(self):
        """能力探测本身出错时，方案生成照常进行，只是给出保守结论。"""
        from app.services import llm

        with patch.object(
            status, "probe", side_effect=RuntimeError("probe exploded")
        ):
            prompt = llm.build_script_plan_prompt("咖啡", target_duration=60)
        self.assertIn("UNKNOWN", prompt)
        self.assertIn("never add a background-music field", prompt)
