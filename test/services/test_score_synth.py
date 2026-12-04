"""离线配乐渲染封装的单元测试。

这些用例**不依赖真实的渲染链**：规格校验、验收门槛和清单哈希都在内存与临时目录里完成。
真正拉起 FluidSynth 的端到端渲染由 ``SCORE_SYNTH_INTEGRATION=1`` 守卫，默认跳过——它要
读 80 多 MB 的音色库并合成整段音频，不适合放进常规测试。
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from app.services.score_synth import acceptance, downloads, spec, toolchain
from app.services.score_synth.pipeline import DEFAULT_TIMEOUTS, ScoreSynthError, _merge_timeouts

EXAMPLES_DIR = Path(__file__).resolve().parent.parent.parent / "app" / "services" / "score_synth" / "examples"


def _minimal_spec(**overrides):
    """一份最小的合法规格：一个声部、两个音符。"""
    data = {
        "title": "Tiny",
        "bars": 4,
        "tracks": [
            {
                "id": "lead",
                "role": "melody",
                "instrument": "default 0:0",
                "notes": [
                    {"bar": 1, "beat": 1, "pitch": 60, "beats": 2.0},
                    {"bar": 2, "beat": 1, "pitch": "C4", "beats": 2.0, "velocity": 70},
                ],
            }
        ],
    }
    data.update(overrides)
    return data


def _good_reports():
    """一份全部达标的报告四件套，测试里逐项破坏它。"""
    validation = {"tracks": 1, "notes": 2, "bars": 4, "seconds": 10.0, "sections": 1, "warnings": []}
    review = {"questions": [], "answered": [], "cannot_render": []}
    report = {
        "status": "TECHNICAL_PASS_AUDITION_PENDING",
        "draft": False,
        "checks": {"finite": True, "no_clipping": True, "true_peak_ceiling": True},
        "master": {"integrated_lufs": -14.0, "true_peak_dbtp": -2.0, "clipped_samples": 0},
        "mastering": {"target_lufs": -14.0, "true_peak_ceiling_dbtp": -1.0},
        "direct_audio_listening_performed": False,
        "perceptual_quality": "Not certified by numeric checks; user audition pending",
    }
    analysis = {
        "sections": [{"section": "main", "mono_sum_change_db": -1.5}],
        "lead_presence": [{"section": "main", "masked_share_pct": 0.7}],
        "warnings": [],
    }
    delivery = {name: True for name in acceptance.DELIVERY_FILES}
    return validation, review, report, analysis, delivery


def _evaluate(validation, review, report, analysis, delivery=None, **kwargs):
    return acceptance.evaluate(
        validation, review, report, analysis, delivery=delivery, **kwargs
    )


def _gate(verdict, name):
    return next(gate for gate in verdict.gates if gate.name == name)


class TestSpecNormalization(unittest.TestCase):
    def test_defaults_are_filled_in(self):
        """不写段落、拍号、速度时必须补齐，而不是把工程交给渲染链去猜。"""
        normalized = spec.normalize_spec(_minimal_spec())
        self.assertEqual(normalized["tempo"], 120.0)
        self.assertEqual(normalized["meter"], [4, 4])
        self.assertEqual(normalized["tail_seconds"], 4.0)
        self.assertEqual(normalized["performance"], {"version": 2})
        self.assertEqual(normalized["sections"], [{"id": "main", "bars": 4, "intent": None}])
        self.assertEqual(normalized["harmony"], [])
        self.assertEqual(normalized["decisions"], [])
        self.assertEqual(normalized["expression"], {"enabled": True, "seed": 1, "drift": "notes", "overrides": {}})
        # 默认力度必须落到每个音符上，builder 才不用猜。
        self.assertEqual([note["velocity"] for note in normalized["tracks"][0]["notes"]], [80, 70])

    def test_input_is_not_mutated(self):
        """调用方的 dict 不能被规范化改写，否则重试时会带上一次的默认值。"""
        raw = _minimal_spec()
        spec.normalize_spec(raw)
        self.assertEqual(raw["tracks"][0]["notes"][0], {"bar": 1, "beat": 1, "pitch": 60, "beats": 2.0})

    def test_unknown_top_level_key_is_rejected(self):
        with self.assertRaises(spec.ScoreSpecError) as caught:
            spec.normalize_spec(_minimal_spec(tempoo=90))
        self.assertIn("tempoo", str(caught.exception))

    def test_unknown_track_key_is_rejected(self):
        raw = _minimal_spec()
        raw["tracks"][0]["level"] = -20
        with self.assertRaises(spec.ScoreSpecError) as caught:
            spec.normalize_spec(raw)
        self.assertIn("spec.tracks[0]", str(caught.exception))

    def test_unknown_note_key_is_rejected(self):
        raw = _minimal_spec()
        raw["tracks"][0]["notes"][0]["duration"] = 1.0
        with self.assertRaises(spec.ScoreSpecError) as caught:
            spec.normalize_spec(raw)
        self.assertIn("spec.tracks[0].notes[0]", str(caught.exception))

    def test_sections_must_cover_the_whole_piece(self):
        with self.assertRaises(spec.ScoreSpecError) as caught:
            spec.normalize_spec(_minimal_spec(sections=[{"id": "a", "bars": 3}]))
        self.assertIn("必须等于全曲 4 小节", str(caught.exception))

    def test_duplicate_track_id_is_rejected(self):
        raw = _minimal_spec()
        raw["tracks"].append(dict(raw["tracks"][0]))
        with self.assertRaises(spec.ScoreSpecError) as caught:
            spec.normalize_spec(raw)
        self.assertIn("重复", str(caught.exception))

    def test_duplicate_section_id_is_rejected(self):
        with self.assertRaises(spec.ScoreSpecError):
            spec.normalize_spec(
                _minimal_spec(sections=[{"id": "a", "bars": 2}, {"id": "a", "bars": 2}])
            )

    def test_track_id_must_be_a_safe_token(self):
        for bad in ("Lead", "1lead", "lead-x", "", "a" * 49):
            raw = _minimal_spec()
            raw["tracks"][0]["id"] = bad
            with self.assertRaises(spec.ScoreSpecError):
                spec.normalize_spec(raw)

    def test_role_must_be_known(self):
        """未知角色会被渲染链当成 texture 并永远不会被当成旋律，必须在入口就拦住。"""
        raw = _minimal_spec()
        raw["tracks"][0]["role"] = "lead"
        with self.assertRaises(spec.ScoreSpecError) as caught:
            spec.normalize_spec(raw)
        self.assertIn("melody", str(caught.exception))

    def test_track_without_notes_is_rejected(self):
        raw = _minimal_spec()
        raw["tracks"][0]["notes"] = []
        with self.assertRaises(spec.ScoreSpecError):
            spec.normalize_spec(raw)

    def test_note_kinds_are_detected(self):
        raw = _minimal_spec()
        raw["tracks"][0]["notes"] = [
            {"bar": 1, "beat": 1, "pitch": 60, "beats": 1.0},
            {"bar": 1, "beat": 2, "pitches": [60, 64, 67], "beats": 1.0},
            {"bar": 2, "beat": 1, "string": 2, "fret": 3, "beats": 1.0},
            {"bar": 2, "beat": 2, "frets": [[1, 0], [2, 2]], "beats": 1.0},
        ]
        kinds = [note["kind"] for note in spec.normalize_spec(raw)["tracks"][0]["notes"]]
        self.assertEqual(kinds, ["pitch", "pitches", "string", "frets"])

    def test_note_must_have_exactly_one_kind(self):
        for notes in (
            [{"bar": 1, "beat": 1, "beats": 1.0}],
            [{"bar": 1, "beat": 1, "pitch": 60, "pitches": [60], "beats": 1.0}],
        ):
            raw = _minimal_spec()
            raw["tracks"][0]["notes"] = notes
            with self.assertRaises(spec.ScoreSpecError):
                spec.normalize_spec(raw)

    def test_chord_cannot_take_a_single_note_id(self):
        raw = _minimal_spec()
        raw["tracks"][0]["notes"] = [
            {"bar": 1, "beat": 1, "pitches": [60, 64], "beats": 1.0, "id": "x"}
        ]
        with self.assertRaises(spec.ScoreSpecError) as caught:
            spec.normalize_spec(raw)
        self.assertIn("不能指定单个音符 id", str(caught.exception))

    def test_bar_and_beat_bounds_are_checked(self):
        for note in (
            {"bar": 5, "beat": 1, "pitch": 60, "beats": 1.0},
            {"bar": 0, "beat": 1, "pitch": 60, "beats": 1.0},
            {"bar": 1, "beat": 5, "pitch": 60, "beats": 1.0},
            {"bar": 1, "beat": 0.5, "pitch": 60, "beats": 1.0},
        ):
            raw = _minimal_spec()
            raw["tracks"][0]["notes"] = [note]
            with self.assertRaises(spec.ScoreSpecError):
                spec.normalize_spec(raw)

    def test_beat_bound_follows_the_meter_of_that_bar(self):
        """2/4 的小节只有 2 拍；按全曲的 4/4 判会放过一个渲染时才炸的拍位。"""
        base = {
            "id": "lead",
            "role": "melody",
            "instrument": "default 0:0",
        }
        # 第 1 小节还是 4/4，第 3 拍合法；第 3 小节变成 2/4，第 3 拍就越界了。
        raw = _minimal_spec(
            meters=[[3, [2, 4]]],
            tracks=[{**base, "notes": [{"bar": 1, "beat": 3, "pitch": 60, "beats": 0.5}]}],
        )
        self.assertEqual(spec.normalize_spec(raw)["tracks"][0]["notes"][0]["beat"], 3.0)

        raw = _minimal_spec(
            meters=[[3, [2, 4]]],
            tracks=[{**base, "notes": [{"bar": 3, "beat": 3, "pitch": 60, "beats": 0.5}]}],
        )
        with self.assertRaises(spec.ScoreSpecError) as caught:
            spec.normalize_spec(raw)
        self.assertIn("第 3 小节只有 2 拍", str(caught.exception))

    def test_pitch_accepts_numbers_and_names(self):
        raw = _minimal_spec()
        raw["tracks"][0]["notes"] = [
            {"bar": 1, "beat": 1, "pitch": 60, "beats": 1.0},
            {"bar": 1, "beat": 2, "pitch": "F#3", "beats": 1.0},
            {"bar": 1, "beat": 3, "pitch": "Bb2", "beats": 1.0},
        ]
        pitches = [note["pitch"] for note in spec.normalize_spec(raw)["tracks"][0]["notes"]]
        self.assertEqual(pitches, [60, "F#3", "Bb2"])

    def test_bad_pitch_is_rejected(self):
        for bad in (128, -1, "H4", "C", 60.5, True):
            raw = _minimal_spec()
            raw["tracks"][0]["notes"] = [{"bar": 1, "beat": 1, "pitch": bad, "beats": 1.0}]
            with self.assertRaises(spec.ScoreSpecError):
                spec.normalize_spec(raw)

    def test_velocity_gate_and_timing_bounds(self):
        for field, value in (("velocity", 0), ("velocity", 128), ("gate", 0.01), ("gate", 2.0), ("timing_ms", 200)):
            raw = _minimal_spec()
            raw["tracks"][0]["notes"] = [
                {"bar": 1, "beat": 1, "pitch": 60, "beats": 1.0, field: value}
            ]
            with self.assertRaises(spec.ScoreSpecError):
                spec.normalize_spec(raw)

    def test_tempo_curve_and_meters(self):
        normalized = spec.normalize_spec(
            _minimal_spec(tempo=[[0, 90.0], [8, 120.0]], meters=[[3, [7, 8]]])
        )
        self.assertEqual(normalized["tempo"], [[0.0, 90.0], [8.0, 120.0]])
        self.assertEqual(normalized["meters"], [[3, [7, 8]]])

    def test_duplicate_harmony_position_is_rejected(self):
        with self.assertRaises(spec.ScoreSpecError):
            spec.normalize_spec(
                _minimal_spec(
                    harmony=[
                        {"bar": 1, "beat": 1, "symbol": "Am"},
                        {"bar": 1, "beat": 1, "symbol": "C"},
                    ]
                )
            )

    def test_decisions_accept_plain_text_and_answers(self):
        normalized = spec.normalize_spec(
            _minimal_spec(decisions=["a treatment", {"id": "pushes", "text": "kept on the grid"}])
        )
        self.assertEqual(
            normalized["decisions"],
            [{"id": None, "text": "a treatment"}, {"id": "pushes", "text": "kept on the grid"}],
        )

    def test_decision_id_cannot_hold_colon_space(self):
        with self.assertRaises(spec.ScoreSpecError):
            spec.normalize_spec(_minimal_spec(decisions=[{"id": "a: b", "text": "x"}]))

    def test_expression_accepts_bool_and_object(self):
        self.assertFalse(spec.normalize_spec(_minimal_spec(expression=False))["expression"]["enabled"])
        shaped = spec.normalize_spec(_minimal_spec(expression={"seed": 7, "drift": "time"}))
        self.assertEqual(shaped["expression"], {"enabled": True, "seed": 7, "drift": "time", "overrides": {}})
        with self.assertRaises(spec.ScoreSpecError):
            spec.normalize_spec(_minimal_spec(expression={"seed": 7, "drift": "bars"}))

    def test_load_spec_reads_a_file_and_rejects_garbage(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "spec.json"
            good.write_text(json.dumps(_minimal_spec()), encoding="utf-8")
            self.assertEqual(spec.load_spec(good)["title"], "Tiny")

            broken = Path(tmp) / "broken.json"
            broken.write_text("{not json", encoding="utf-8")
            with self.assertRaises(spec.ScoreSpecError):
                spec.load_spec(broken)

            listed = Path(tmp) / "list.json"
            listed.write_text("[]", encoding="utf-8")
            with self.assertRaises(spec.ScoreSpecError):
                spec.load_spec(listed)

            with self.assertRaises(spec.ScoreSpecError):
                spec.load_spec(Path(tmp) / "missing.json")

    def test_bundled_example_normalizes(self):
        """内置样例必须始终合法，否则 selftest 会在用户面前直接失败。"""
        normalized = spec.normalize_spec(EXAMPLES_DIR / "tide_runner.json")
        self.assertEqual(normalized["title"], "Tide Runner")
        self.assertEqual([track["id"] for track in normalized["tracks"]], ["piano", "lead", "bass", "drums"])
        self.assertEqual(sum(len(track["notes"]) for track in normalized["tracks"]), 208)
        self.assertEqual(normalized["expression"]["seed"], 20261204)
        self.assertEqual(normalized["decisions"][0]["id"], "pushes")
        self.assertEqual(len(normalized["sections"]), 2)
        self.assertEqual(len(normalized["harmony"]), 8)


class TestAcceptance(unittest.TestCase):
    def test_all_gates_pass_on_a_clean_render(self):
        verdict = _evaluate(*_good_reports())
        self.assertTrue(verdict.passed, [gate.name for gate in verdict.failures])
        self.assertEqual(verdict.failures, ())

    def test_audition_is_always_required(self):
        """数值全过也不等于听过：audition_required 恒为真，listening_performed 恒为假。"""
        verdict = _evaluate(*_good_reports())
        self.assertTrue(verdict.audition_required)
        self.assertFalse(verdict.listening_performed)
        self.assertTrue(verdict.as_dict()["audition_required"])
        self.assertIn("audition pending", verdict.perceptual_quality)

    def test_validation_warning_fails(self):
        validation, review, report, analysis, delivery = _good_reports()
        validation["warnings"] = ["lead role: unknown"]
        self.assertFalse(_gate(_evaluate(validation, review, report, analysis, delivery), "validation_warnings").passed)

    def test_open_review_question_fails(self):
        validation, review, report, analysis, delivery = _good_reports()
        review["questions"] = [{"id": "pushes", "text": "no push"}]
        self.assertFalse(_gate(_evaluate(validation, review, report, analysis, delivery), "review_open_questions").passed)

    def test_cannot_render_fails(self):
        validation, review, report, analysis, delivery = _good_reports()
        review["cannot_render"] = ["no sample for C8"]
        self.assertFalse(_gate(_evaluate(validation, review, report, analysis, delivery), "review_cannot_render").passed)

    def test_render_status_without_pass_fails(self):
        validation, review, report, analysis, delivery = _good_reports()
        report["status"] = "TECHNICAL_FAIL"
        verdict = _evaluate(validation, review, report, analysis, delivery)
        self.assertFalse(_gate(verdict, "render_status").passed)
        self.assertFalse(_gate(verdict, "full_render").passed)

    def test_failed_render_check_fails(self):
        validation, review, report, analysis, delivery = _good_reports()
        report["checks"]["no_clipping"] = False
        gate = _gate(_evaluate(validation, review, report, analysis, delivery), "render_checks")
        self.assertFalse(gate.passed)
        self.assertIn("no_clipping", gate.detail)

    def test_missing_render_checks_fail(self):
        validation, review, report, analysis, delivery = _good_reports()
        report["checks"] = {}
        self.assertFalse(_gate(_evaluate(validation, review, report, analysis, delivery), "render_checks").passed)

    def test_draft_is_not_a_delivery(self):
        validation, review, report, analysis, delivery = _good_reports()
        report["draft"] = True
        report["status"] = "DRAFT_PASS"
        verdict = _evaluate(validation, review, report, analysis, delivery)
        self.assertFalse(_gate(verdict, "full_render").passed)

    def test_draft_call_skips_the_full_render_gate(self):
        """调用方明确要草稿时，不该因为"不是全量渲染"而判失败。"""
        validation, review, report, analysis, delivery = _good_reports()
        report["draft"] = True
        report["status"] = "DRAFT_PASS"
        verdict = _evaluate(validation, review, report, analysis, delivery, draft=True)
        self.assertTrue(_gate(verdict, "full_render").passed)
        self.assertNotIn("delivery_files", [gate.name for gate in verdict.gates])

    def test_missing_delivery_file_fails(self):
        validation, review, report, analysis, delivery = _good_reports()
        delivery["preview.mp3"] = False
        gate = _gate(_evaluate(validation, review, report, analysis, delivery), "delivery_files")
        self.assertFalse(gate.passed)
        self.assertIn("preview.mp3", gate.detail)

    def test_loudness_deviation_fails(self):
        validation, review, report, analysis, delivery = _good_reports()
        report["master"]["integrated_lufs"] = -13.5
        self.assertFalse(_gate(_evaluate(validation, review, report, analysis, delivery), "loudness").passed)

    def test_true_peak_above_ceiling_fails(self):
        validation, review, report, analysis, delivery = _good_reports()
        report["master"]["true_peak_dbtp"] = -0.5
        self.assertFalse(_gate(_evaluate(validation, review, report, analysis, delivery), "true_peak").passed)

    def test_clipped_samples_fail(self):
        validation, review, report, analysis, delivery = _good_reports()
        report["master"]["clipped_samples"] = 12
        self.assertFalse(_gate(_evaluate(validation, review, report, analysis, delivery), "no_clipped_samples").passed)

    def test_missing_master_measurements_fail(self):
        validation, review, report, analysis, delivery = _good_reports()
        report["master"] = {}
        verdict = _evaluate(validation, review, report, analysis, delivery)
        self.assertFalse(_gate(verdict, "loudness").passed)
        self.assertFalse(_gate(verdict, "true_peak").passed)

    def test_lead_masking_fails(self):
        validation, review, report, analysis, delivery = _good_reports()
        analysis["lead_presence"] = [{"section": "run", "masked_share_pct": 18.0}]
        gate = _gate(_evaluate(validation, review, report, analysis, delivery), "lead_masking")
        self.assertFalse(gate.passed)
        self.assertEqual(gate.measured, 18.0)

    def test_piece_without_a_lead_skips_masking(self):
        validation, review, report, analysis, delivery = _good_reports()
        analysis["lead_presence"] = []
        gate = _gate(_evaluate(validation, review, report, analysis, delivery), "lead_masking")
        self.assertTrue(gate.passed)
        self.assertIsNone(gate.measured)

    def test_mono_incompatibility_fails(self):
        validation, review, report, analysis, delivery = _good_reports()
        analysis["sections"] = [{"section": "run", "mono_sum_change_db": -9.0}]
        self.assertFalse(_gate(_evaluate(validation, review, report, analysis, delivery), "mono_compatibility").passed)

    def test_analysis_warning_fails(self):
        validation, review, report, analysis, delivery = _good_reports()
        analysis["warnings"] = ["lead not found"]
        self.assertFalse(_gate(_evaluate(validation, review, report, analysis, delivery), "analysis_warnings").passed)

    def test_limits_can_be_overridden(self):
        validation, review, report, analysis, delivery = _good_reports()
        analysis["lead_presence"] = [{"section": "run", "masked_share_pct": 18.0}]
        verdict = _evaluate(
            validation, review, report, analysis, delivery, limits={"max_lead_masked_share_pct": 20.0}
        )
        self.assertTrue(_gate(verdict, "lead_masking").passed)

    def test_unknown_limit_is_rejected(self):
        with self.assertRaises(acceptance.AcceptanceLimitsError):
            acceptance.merge_limits({"max_loudness": 1})
        self.assertEqual(acceptance.merge_limits(None), acceptance.DEFAULT_LIMITS)

    def test_garbage_reports_do_not_crash(self):
        """报告缺字段时必须给出"不通过"，而不是抛异常把调用方带进另一条错误路径。"""
        verdict = acceptance.evaluate(None, None, None, None)
        self.assertFalse(verdict.passed)
        self.assertTrue(verdict.audition_required)


def _fake_assets(paths: dict[str, Path]) -> tuple[downloads.Asset, ...]:
    """一份只在测试里存在的清单：三个键齐全，FluidSynth 与音色库的哈希取自临时文件本身。"""
    return (
        downloads.Asset(
            key="soundfont",
            title="音色库",
            archive="bank.zip",
            extract_to="banks",
            expect="banks/bank.sf3",
            sha256=toolchain.sha256_of(paths["soundfont"]),
            size_bytes=paths["soundfont"].stat().st_size,
            license="MIT",
            source="test",
            platforms=downloads.PLATFORM_KEYS,
        ),
        downloads.Asset(
            key="fluidsynth",
            title="FluidSynth",
            archive="fs.zip",
            extract_to="fs",
            expect="fs/fluidsynth.exe",
            sha256=toolchain.sha256_of(paths["fluidsynth"]),
            size_bytes=paths["fluidsynth"].stat().st_size,
            license="LGPL-2.1-or-later",
            source="test",
            platforms=downloads.PLATFORM_KEYS,
        ),
        downloads.Asset(
            key="numpy",
            title="NumPy 目录包",
            archive="numpy.zip",
            extract_to="numpy",
            expect="numpy/numpy/version.py",
            sha256="",
            size_bytes=0,
            license="BSD-3-Clause",
            source="test",
            platforms=downloads.PLATFORM_KEYS,
        ),
    )


class TestToolchain(unittest.TestCase):
    def _fake_toolchain(self, root: Path) -> toolchain.Toolchain:
        self._paths: dict[str, Path] = {}
        for name, key in (
            ("bank.sf3", "soundfont"),
            ("fluidsynth.exe", "fluidsynth"),
            ("ffmpeg.exe", "ffmpeg"),
        ):
            path = root / name
            path.write_bytes(name.encode("utf-8"))
            self._paths[key] = path
        return toolchain.Toolchain(
            layout="test",
            skill_root=root / "skill",
            runtime_root=root / "runtime",
            python=Path(sys.executable),
            numpy_dir=root / "runtime" / "numpy",
            studio=root / "studio.py",
            fluidsynth=self._paths["fluidsynth"],
            ffmpeg=self._paths["ffmpeg"],
            soundfont=self._paths["soundfont"],
            ffmpeg_origin="imageio",
        )

    def test_sha256_of_matches_hashlib(self):
        import hashlib

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "blob.bin"
            payload = b"score-synth" * 4096
            path.write_bytes(payload)
            self.assertEqual(toolchain.sha256_of(path), hashlib.sha256(payload).hexdigest())
            # 同一进程内第二次读取走缓存，结果必须一致。
            self.assertEqual(toolchain.sha256_of(path), hashlib.sha256(payload).hexdigest())

    def test_build_config_writes_the_pinned_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chain = self._fake_toolchain(root)
            assets = _fake_assets(self._paths)
            with patch.object(downloads, "ASSETS", assets):
                config = toolchain.build_config(chain, root / "out")
            written = json.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(sorted(written), ["ffmpeg", "fluidsynth", "soundfont"])
            for asset in assets:
                if asset.key == "numpy":
                    continue  # 目录包不进渲染器配置
                entry = written[asset.key]
                self.assertEqual(entry["sha256"], asset.sha256)
                self.assertEqual(entry["license"], asset.license)
                self.assertEqual(entry["source"], asset.source)

    def test_build_config_refuses_a_swapped_binary(self):
        """清单一旦失去约束力，换过的音色库就会静默渲染出另一套声音。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chain = self._fake_toolchain(root)
            assets = _fake_assets(self._paths)
            chain.soundfont.write_bytes(b"a different soundfont")
            with patch.object(downloads, "ASSETS", assets):
                with self.assertRaises(toolchain.ToolchainError) as caught:
                    toolchain.build_config(chain, root / "out")
            self.assertIn("soundfont", str(caught.exception))
            self.assertIn("SHA-256", str(caught.exception))

    def test_ffmpeg_hash_is_recorded_instead_of_pinned(self):
        """FFmpeg 由主程序提供、不钉哈希；但实际哈希必须写进配置，报告里才追得回去。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chain = self._fake_toolchain(root)
            assets = _fake_assets(self._paths)
            chain.ffmpeg.write_bytes(b"a newer ffmpeg build")
            with patch.object(downloads, "ASSETS", assets):
                config = toolchain.build_config(chain, root / "out")
            written = json.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(written["ffmpeg"]["sha256"], toolchain.sha256_of(chain.ffmpeg))
            self.assertIn("imageio", written["ffmpeg"]["source"])

    def test_env_injects_the_numpy_directory_first(self):
        """钉死的 NumPy 必须排在 PYTHONPATH 最前面，否则解释器会拿到主程序环境里的那个。"""
        with tempfile.TemporaryDirectory() as tmp:
            chain = self._fake_toolchain(Path(tmp))
            with patch.dict(os.environ, {"PYTHONPATH": "already-there"}):
                env = chain.env()
            self.assertEqual(
                env["PYTHONPATH"], os.pathsep.join([str(chain.numpy_dir), "already-there"])
            )
            self.assertEqual(env["PYTHONIOENCODING"], "utf-8")

    def test_timeouts_reject_unknown_steps(self):
        self.assertEqual(_merge_timeouts(None), DEFAULT_TIMEOUTS)
        self.assertEqual(_merge_timeouts({"render": 60}), {**DEFAULT_TIMEOUTS, "render": 60})
        with self.assertRaises(ScoreSynthError):
            _merge_timeouts({"render_all": 10})


class TestDownloadManifest(unittest.TestCase):
    def test_manifest_covers_every_required_key_once(self):
        keys = [asset.key for asset in downloads.ASSETS]
        self.assertEqual(sorted(keys), sorted(downloads.REQUIRED_KEYS))
        self.assertEqual(len(keys), len(set(keys)))

    def test_manifest_entries_are_well_formed(self):
        for asset in downloads.ASSETS:
            self.assertTrue(asset.title and asset.archive and asset.extract_to and asset.expect)
            self.assertTrue(asset.license and asset.source)
            # 目录包（NumPy）没有解压后的整目录哈希，其余必须是完整的 SHA-256。
            self.assertRegex(asset.sha256, r"^(|[0-9a-f]{64})$")
            # 压缩包本身的校验值必须齐备：用户下载后要先核对再解压。
            self.assertRegex(asset.archive_sha256, r"^[0-9a-f]{64}$")
            self.assertGreater(asset.archive_size_bytes, 0)
            for platform_ in asset.platforms:
                self.assertIn(platform_, downloads.PLATFORM_KEYS)
            for tag in asset.python_tags:
                self.assertRegex(tag, r"^cp3\d\d$")

    def test_default_base_is_the_verified_media_host(self):
        """默认下载地址必须指向已核实可用的媒体域，而不是官网裸域下会 404 的路径。"""
        asset = downloads.SOUNDFONT_ASSET
        with patch.dict(os.environ):
            os.environ.pop(downloads.DOWNLOAD_BASE_ENV, None)
            self.assertEqual(asset.url(), f"{downloads.DEFAULT_DOWNLOAD_BASE}/{asset.archive}")
        self.assertTrue(downloads.DEFAULT_DOWNLOAD_BASE.startswith("https://media.changovideo.com/"))

    def test_url_can_be_overridden_or_disabled(self):
        asset = downloads.SOUNDFONT_ASSET
        with patch.dict(os.environ, {downloads.DOWNLOAD_BASE_ENV: "https://example.com/dl/"}):
            self.assertEqual(asset.url(), f"https://example.com/dl/{asset.archive}")
        # 显式设成空串表示"暂不提供下载地址"，不能凭空拼一个地址。
        with patch.dict(os.environ, {downloads.DOWNLOAD_BASE_ENV: ""}):
            self.assertIsNone(asset.url())

    def test_unverified_platform_is_reported_as_unavailable(self):
        entry = downloads.describe_missing(
            "fluidsynth", Path("runtime"), reason="", platform_="macos-arm64", tag="cp311"
        )
        self.assertFalse(entry["available"])
        self.assertIsNone(entry["url"])
        self.assertIn("macos-arm64", entry["reason"])

    def test_guidance_names_the_directory_and_never_fakes_a_url(self):
        runtime_root = Path("D:/rt")
        entries = [downloads.describe_missing("soundfont", runtime_root, reason="没有找到 x")]
        with patch.dict(os.environ, {downloads.DOWNLOAD_BASE_ENV: ""}):
            text = downloads.guidance_text(entries, runtime_root)
        self.assertIn(str(runtime_root), text)
        self.assertIn(downloads.DOWNLOAD_BASE_ENV, text)
        self.assertIn(downloads.SOUNDFONT_ASSET.sha256, text)
        self.assertIn(downloads.SOUNDFONT_ASSET.archive_sha256, text)

    def test_guidance_prints_the_real_download_url_by_default(self):
        runtime_root = Path("D:/rt")
        entries = [downloads.describe_missing("soundfont", runtime_root, reason="没有找到 x")]
        with patch.dict(os.environ):
            os.environ.pop(downloads.DOWNLOAD_BASE_ENV, None)
            text = downloads.guidance_text(entries, runtime_root)
        self.assertIn(f"{downloads.DEFAULT_DOWNLOAD_BASE}/{downloads.SOUNDFONT_ASSET.archive}", text)


class TestMissingAssets(unittest.TestCase):
    def _layout(self, root: Path) -> tuple[Path, Path]:
        """脚本就位、资产全无的一套布局：用户刚装好主程序、还没去官网下载。"""
        skill_root = root / "skill"
        runtime_root = root / "runtime"
        studio = skill_root / toolchain.STUDIO_RELATIVE
        studio.parent.mkdir(parents=True)
        studio.write_text("# studio", encoding="utf-8")
        return skill_root, runtime_root

    def test_absent_runtime_assets_raise_with_guidance(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_root, runtime_root = self._layout(Path(tmp))
            with patch.object(
                toolchain, "_candidate_layouts", return_value=[("test", skill_root, runtime_root)]
            ):
                with self.assertRaises(toolchain.MissingAssetsError) as caught:
                    toolchain.resolve_toolchain()
            exc = caught.exception
            self.assertEqual(
                [entry["key"] for entry in exc.missing], list(downloads.REQUIRED_KEYS)
            )
            self.assertIn(str(runtime_root), exc.guidance())
            self.assertEqual(exc.as_dict()["error"], "MissingAssetsError")

    def test_a_wrong_soundfont_is_reported_as_a_download_problem(self):
        """哈希不符不是"渲染链坏了"，而是"下的包不对"，必须走同一条下载指引。"""
        with tempfile.TemporaryDirectory() as tmp:
            skill_root, runtime_root = self._layout(Path(tmp))
            bank = runtime_root / downloads.SOUNDFONT_ASSET.expect
            bank.parent.mkdir(parents=True)
            bank.write_bytes(b"not the soundfont")
            with patch.object(
                toolchain, "_candidate_layouts", return_value=[("test", skill_root, runtime_root)]
            ):
                with self.assertRaises(toolchain.MissingAssetsError) as caught:
                    toolchain.resolve_toolchain()
            reasons = {entry["key"]: entry["reason"] for entry in caught.exception.missing}
            self.assertIn("soundfont", reasons)
            self.assertIn("SHA-256", reasons["soundfont"])


@unittest.skipUnless(
    os.environ.get("SCORE_SYNTH_INTEGRATION") == "1",
    "需要真实渲染链；设置 SCORE_SYNTH_INTEGRATION=1 才运行",
)
class TestIntegration(unittest.TestCase):
    def test_selftest_example_renders_and_passes(self):
        from app.services.score_synth import render_score

        result = render_score(EXAMPLES_DIR / "tide_runner.json")
        self.assertTrue(result.ok, [gate.name for gate in result.acceptance.failures])
        self.assertTrue(result.audition_required)
        self.assertTrue(result.master_wav.is_file())
        self.assertTrue(result.master_flac.is_file())
        self.assertTrue(result.preview_mp3.is_file())


class TestCoerceSpec(unittest.TestCase):
    def test_dict_passes_through(self):
        data = _minimal_spec()
        self.assertIs(spec.coerce_spec(data), data)

    def test_json_text_is_parsed(self):
        """创作面板贴的是 JSON 文本，不能当成文件路径去读。"""
        data = _minimal_spec()
        self.assertEqual(spec.coerce_spec(json.dumps(data)), data)

    def test_file_path_is_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "spec.json"
            target.write_text(json.dumps(_minimal_spec()), encoding="utf-8")
            self.assertEqual(spec.coerce_spec(str(target))["title"], "Tiny")
            self.assertEqual(spec.coerce_spec(target)["title"], "Tiny")

    def test_unusable_values_are_rejected(self):
        for value in ("", "   ", 123, None, ["a"]):
            with self.subTest(value=value):
                with self.assertRaises(spec.ScoreSpecError):
                    spec.coerce_spec(value)

    def test_broken_json_text_is_rejected(self):
        with self.assertRaises(spec.ScoreSpecError):
            spec.coerce_spec('{"title": ')

    def test_unreadable_path_is_rejected(self):
        with self.assertRaises(spec.ScoreSpecError):
            spec.coerce_spec("/no/such/spec.json")


if __name__ == "__main__":
    unittest.main()
