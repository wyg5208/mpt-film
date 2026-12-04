"""内置离线配乐「乐谱规格」链路回归：大模型生成 + 两个规格端点。

三条硬约束在这里被断言：
- 生成结果必须是**原始**规格（用户可继续编辑），不是规范化结果——规范化会给音符补
  ``kind`` 字段，那份结果不能再喂回校验；
- 大模型写不合法时如实报错，绝不拿内置示例规格冒充用户的选择；
- 生成与校验都不渲染、不代试听：``audition_required`` 恒为 True。
"""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from fastapi.testclient import TestClient

from app import asgi
from app.config import config
from app.services import llm
from app.services.score_synth import status
from app.services.score_synth.spec import ScoreSpecError


def _spec() -> dict:
    """1 小节、120 BPM、无尾音的最小合法规格（音乐 2 秒）。"""
    return {
        "title": "Tiny",
        "bars": 1,
        "tempo": 120,
        "tail_seconds": 0,
        "tracks": [
            {
                "id": "lead",
                "role": "melody",
                "notes": [{"bar": 1, "beat": 1, "pitch": 60, "beats": 1.0}],
            }
        ],
    }


def _late_note_spec() -> dict:
    """2 小节、唯一的音符在第 2 小节：截断到 1 小节后声部会空掉。"""
    return {
        "title": "Late",
        "bars": 2,
        "tempo": 120,
        "tail_seconds": 0,
        "tracks": [
            {
                "id": "lead",
                "role": "melody",
                "notes": [{"bar": 2, "beat": 1, "pitch": 60, "beats": 1.0}],
            }
        ],
    }


class TestScoreSpecPrompt(unittest.TestCase):
    def test_prompt_carries_runtime_capability_facts(self):
        """资产没到位时，写规格的模型也不能把内置配乐说成可用。"""
        prompt = llm.build_score_spec_prompt("轻快的开场")
        self.assertIn("Runtime facts", prompt)
        self.assertIn("never add a background-music field", prompt)
        self.assertIn("allowed top-level keys", prompt)
        self.assertIn("auditioned", prompt)

    def test_prompt_survives_a_failing_probe(self):
        """能力探测本身出错时照常生成 prompt，只是给出保守结论。"""
        with patch.object(status, "probe", side_effect=RuntimeError("probe exploded")):
            prompt = llm.build_score_spec_prompt("轻快的开场")
        self.assertIn("UNKNOWN", prompt)
        self.assertIn("never add a background-music field", prompt)

    def test_prompt_states_the_length_rule_for_a_target(self):
        prompt = llm.build_score_spec_prompt("开场", target_seconds=60)
        self.assertIn("about 60.0 seconds", prompt)
        self.assertNotIn("8 to 32 bars", prompt)

    def test_prompt_falls_back_to_a_free_length_rule(self):
        prompt = llm.build_score_spec_prompt("开场")
        self.assertIn("8 to 32 bars", prompt)

    def test_overlong_brief_is_rejected_before_any_llm_call(self):
        """超长输入在本地就拒掉，不烧模型额度。"""
        with patch.object(llm, "_generate_response") as generate:
            with self.assertRaises(ValueError) as ctx:
                llm.generate_score_spec("词" * (llm.MAX_SCORE_SPEC_BRIEF_LENGTH + 1))
        self.assertIn("brief is too long", str(ctx.exception))
        generate.assert_not_called()

    def test_overlong_style_is_rejected(self):
        with patch.object(llm, "_generate_response") as generate:
            with self.assertRaises(ValueError) as ctx:
                llm.generate_score_spec("开场", style="风" * (llm.MAX_SCORE_SPEC_STYLE_LENGTH + 1))
        self.assertIn("style is too long", str(ctx.exception))
        generate.assert_not_called()


class TestGenerateScoreSpec(unittest.TestCase):
    def test_returns_the_raw_editable_spec(self):
        """返回原始规格：规范化结果带 kind，不能再编辑后回灌。"""
        spec = _spec()
        with patch.object(llm, "_generate_response", return_value=json.dumps(spec)):
            result = llm.generate_score_spec("开场")
        self.assertEqual(result, spec)
        self.assertNotIn("kind", result["tracks"][0]["notes"][0])

    def test_strips_a_markdown_code_fence(self):
        spec = _spec()
        fenced = f"```json\n{json.dumps(spec)}\n```"
        with patch.object(llm, "_generate_response", return_value=fenced):
            result = llm.generate_score_spec("开场")
        self.assertEqual(result, spec)

    def test_recovers_json_embedded_in_prose(self):
        spec = _spec()
        chatty = f"Sure, here is the spec:\n{json.dumps(spec)}\nHope it helps."
        with patch.object(llm, "_generate_response", return_value=chatty):
            result = llm.generate_score_spec("开场")
        self.assertEqual(result, spec)

    def test_invalid_first_attempt_is_retried_with_feedback(self):
        spec = _spec()
        responses = [json.dumps({"bars": 1}), json.dumps(spec)]
        with patch.object(llm, "_generate_response", side_effect=responses) as generate:
            result = llm.generate_score_spec("开场")
        self.assertEqual(result, spec)
        self.assertEqual(generate.call_count, 2)
        second_prompt = generate.call_args_list[1].kwargs["prompt"]
        self.assertIn("Previous attempt failed validation", second_prompt)
        self.assertIn("tracks", second_prompt)

    def test_never_fakes_a_spec_when_every_attempt_fails(self):
        """重试用完仍不合法时必须报错，不能悄悄塞一份示例规格。"""
        with patch.object(llm, "_generate_response", return_value="not json at all") as generate:
            with self.assertRaises(ScoreSpecError) as ctx:
                llm.generate_score_spec("开场")
        self.assertIn("大模型没有写出合法的乐谱规格", str(ctx.exception))
        self.assertEqual(generate.call_count, llm._max_retries)

    def test_empty_response_is_retried_not_accepted(self):
        with patch.object(llm, "_generate_response", return_value="") as generate:
            with self.assertRaises(ScoreSpecError) as ctx:
                llm.generate_score_spec("开场")
        self.assertIn("empty response", str(ctx.exception))
        self.assertEqual(generate.call_count, llm._max_retries)

    def test_provider_error_is_retried_not_accepted(self):
        with patch.object(llm, "_generate_response", return_value="Error: boom") as generate:
            with self.assertRaises(ScoreSpecError) as ctx:
                llm.generate_score_spec("开场")
        self.assertIn("Error: boom", str(ctx.exception))
        self.assertEqual(generate.call_count, llm._max_retries)

    def test_requests_json_mode(self):
        with patch.object(llm, "_generate_response", return_value=json.dumps(_spec())) as generate:
            llm.generate_score_spec("开场", app_config={"llm_provider": "openai"})
        self.assertTrue(generate.call_args.kwargs["json_mode"])
        self.assertEqual(generate.call_args.kwargs["app_config"], {"llm_provider": "openai"})


class _ApiCase(unittest.TestCase):
    def setUp(self):
        self.original_app_config = dict(config.app)
        config.app["api_key"] = ""
        self.client = TestClient(asgi.app)

    def tearDown(self):
        config.app.clear()
        config.app.update(self.original_app_config)


class TestGenerateEndpoint(_ApiCase):
    def test_generated_spec_comes_back_with_length_and_audition_flag(self):
        spec = _spec()
        with patch.object(llm, "generate_score_spec", return_value=spec) as generate:
            response = self.client.post(
                "/api/v1/score-synth/spec",
                json={"brief": "轻快的开场", "target_seconds": 30, "style": "轻快"},
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(data["spec"], spec)
        self.assertEqual(data["music_seconds"], 2.0)
        self.assertEqual(data["tail_seconds"], 0.0)
        # 数值估算全过也不等于好听：恒需人试听。
        self.assertTrue(data["audition_required"])
        self.assertEqual(generate.call_args.kwargs["target_seconds"], 30)

    def test_model_failure_is_reported_as_unavailable(self):
        """模型写不出合法规格时如实报 503，绝不回一份替身规格。"""
        with patch.object(
            llm,
            "generate_score_spec",
            side_effect=ScoreSpecError("大模型没有写出合法的乐谱规格：spec.tracks"),
        ):
            response = self.client.post(
                "/api/v1/score-synth/spec", json={"brief": "轻快的开场"}
            )
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertIn("大模型没有写出合法的乐谱规格", body["message"])
        self.assertNotIn("tracks", json.dumps(body.get("data") or {}))

    def test_overlong_brief_is_rejected_by_the_schema(self):
        response = self.client.post(
            "/api/v1/score-synth/spec",
            json={"brief": "词" * (llm.MAX_SCORE_SPEC_BRIEF_LENGTH + 1)},
        )
        self.assertEqual(response.status_code, 400)

    def test_empty_brief_is_rejected(self):
        response = self.client.post("/api/v1/score-synth/spec", json={"brief": ""})
        self.assertEqual(response.status_code, 400)

    def test_non_positive_target_is_rejected(self):
        response = self.client.post(
            "/api/v1/score-synth/spec", json={"brief": "开场", "target_seconds": 0}
        )
        self.assertEqual(response.status_code, 400)


class TestValidateEndpoint(_ApiCase):
    def test_valid_spec_reports_shape_and_length(self):
        response = self.client.post(
            "/api/v1/score-synth/spec/validate", json={"spec": _spec()}
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertTrue(data["ok"])
        self.assertEqual(data["bars"], 1)
        self.assertEqual(data["tracks"], 1)
        self.assertEqual(data["notes"], 1)
        self.assertEqual(data["music_seconds"], 2.0)
        self.assertEqual(data["tail_seconds"], 0.0)
        self.assertTrue(data["audition_required"])
        self.assertNotIn("fit", data)

    def test_invalid_spec_names_the_offending_field(self):
        response = self.client.post(
            "/api/v1/score-synth/spec/validate", json={"spec": {"title": "Tiny", "bars": 1}}
        )
        data = response.json()["data"]
        self.assertFalse(data["ok"])
        self.assertIn("spec.tracks", data["error"])

    def test_non_object_spec_is_rejected_without_raising(self):
        response = self.client.post("/api/v1/score-synth/spec/validate", json={"spec": 5})
        data = response.json()["data"]
        self.assertFalse(data["ok"])
        self.assertIn("乐谱规格", data["error"])

    def test_json_text_is_accepted(self):
        response = self.client.post(
            "/api/v1/score-synth/spec/validate", json={"spec": json.dumps(_spec())}
        )
        self.assertTrue(response.json()["data"]["ok"])

    def test_fit_preview_is_attached_for_a_target(self):
        response = self.client.post(
            "/api/v1/score-synth/spec/validate",
            json={"spec": _spec(), "target_seconds": 10},
        )
        data = response.json()["data"]
        self.assertTrue(data["ok"])
        self.assertNotIn("fit_error", data)
        fit = data["fit"]
        self.assertEqual(fit["action"], "extended")
        self.assertGreaterEqual(fit["fitted_bars"], 5)
        self.assertGreaterEqual(fit["fitted_seconds"], 10)

    def test_fit_failure_does_not_hide_the_valid_spec(self):
        """规格本身合法、只是对齐不到目标时长时，两者都要如实给出。"""
        response = self.client.post(
            "/api/v1/score-synth/spec/validate",
            json={"spec": _late_note_spec(), "target_seconds": 1},
        )
        data = response.json()["data"]
        self.assertTrue(data["ok"])
        self.assertIn("lead", data["fit_error"])
        self.assertNotIn("fit", data)


if __name__ == "__main__":
    unittest.main()
