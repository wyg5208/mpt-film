"""自动验收：把渲染报告、分析报告和审谱报告折成一组可读的门槛结论。

这里只做**数值与结构**验收。studio.py 的报告自己写着 ``direct_audio_listening_performed:
false`` 和 "Not certified by numeric checks; user audition pending"——本模块不会、也不能
把它变成"听过"。因此 :class:`Acceptance` 永远带 ``audition_required=True``：门槛全过只
说明这份配乐在技术上是干净的、没有被伴奏盖住、响度与峰值在目标上，好不好听仍然要人听。

门槛的来源都是渲染链自己写下的字段，不重新测量音频：
``report.json``（状态、自检、master 与 mastering）、``analysis.json``（各段电平、
单声道兼容性、主旋律被遮蔽的比例、清晰度）与 ``score_review.json``（未回答的问题、
无法渲染的原因）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# 交付文件：全量渲染才有 master.flac 与 preview.mp3（草稿渲染按设计不写它们）。
DELIVERY_FILES = ("master.wav", "master.flac", "preview.mp3")

DEFAULT_LIMITS: dict[str, Any] = {
    # 母带响度与目标响度的允许偏差（LU）。母带链自己会做多轮逼近，这里只兜住"没到位"。
    "loudness_tolerance_lu": 0.3,
    # 真峰值上限（dBTP）。实际以渲染报告里 mastering 写的上限为准，这里是兜底值。
    "true_peak_ceiling_dbtp": -1.0,
    # 主旋律被伴奏遮蔽的时间占比上限（%）。analyze 按"旋律电平低于伴奏"逐帧统计。
    "max_lead_masked_share_pct": 5.0,
    # 单声道兼容性：把左右相加后电平最多允许多少 dB 的损失。低于它说明反相内容太多。
    "min_mono_sum_change_db": -6.0,
    # analyze 自己给出的警告条数上限。
    "max_analysis_warnings": 0,
    # 审谱还有未回答的问题时不算通过。
    "require_no_open_questions": True,
    # 工程校验带警告时不算通过。
    "require_no_validation_warnings": True,
    # 草稿渲染（--draft）不算交付；正式调用必须给全量渲染。
    "require_full_render": True,
}


class AcceptanceLimitsError(ValueError):
    """验收门槛里出现了不认识的键。"""


@dataclass(frozen=True)
class Gate:
    """一条门槛：量到了什么、限值是多少、为什么过或不过。"""

    name: str
    passed: bool
    measured: Any = None
    limit: Any = None
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "measured": self.measured,
            "limit": self.limit,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class Acceptance:
    """一次渲染的全部门槛结论。

    ``passed`` 只代表数值门槛全过；``audition_required`` 恒为 True，提醒调用方这只配乐
    还没有被人听过。
    """

    gates: tuple[Gate, ...] = ()
    audition_required: bool = True
    listening_performed: bool = False
    perceptual_quality: str = ""

    @property
    def passed(self) -> bool:
        return all(gate.passed for gate in self.gates)

    @property
    def failures(self) -> tuple[Gate, ...]:
        return tuple(gate for gate in self.gates if not gate.passed)

    def as_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "audition_required": self.audition_required,
            "listening_performed": self.listening_performed,
            "perceptual_quality": self.perceptual_quality,
            "gates": [gate.as_dict() for gate in self.gates],
            "failures": [gate.name for gate in self.failures],
        }


def merge_limits(limits: dict[str, Any] | None) -> dict[str, Any]:
    """在默认门槛上叠加调用方的调整；不认识的键直接报错。"""
    merged = dict(DEFAULT_LIMITS)
    if not limits:
        return merged
    unknown = sorted(set(limits) - set(DEFAULT_LIMITS))
    if unknown:
        raise AcceptanceLimitsError(
            f"不认识的验收门槛 {', '.join(unknown)}；可用：{', '.join(sorted(DEFAULT_LIMITS))}"
        )
    merged.update(limits)
    return merged


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _sequence(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def evaluate(
    validation: dict[str, Any] | None,
    review: dict[str, Any] | None,
    report: dict[str, Any] | None,
    analysis: dict[str, Any] | None,
    *,
    limits: dict[str, Any] | None = None,
    draft: bool = False,
    delivery: dict[str, bool] | None = None,
) -> Acceptance:
    """按门槛评估一次渲染。

    ``delivery`` 是 ``{"master.wav": True, ...}`` 这样的存在性结论；由调用方检查磁盘后
    传入，本函数自己不碰文件系统。草稿渲染按设计没有 ``master.flac``/``preview.mp3``，
    因此 ``draft=True`` 时不检查交付文件，也不要求全量渲染。
    """
    resolved = merge_limits(limits)
    validation = _mapping(validation)
    review = _mapping(review)
    report = _mapping(report)
    analysis = _mapping(analysis)
    gates: list[Gate] = []

    # ---- 工程与审谱 ----
    warnings = _sequence(validation.get("warnings"))
    gates.append(
        Gate(
            "validation_warnings",
            not warnings or not resolved["require_no_validation_warnings"],
            measured=len(warnings),
            limit=0,
            detail="；".join(str(item) for item in warnings[:5]) or "工程校验无警告",
        )
    )

    cannot_render = review.get("cannot_render")
    gates.append(
        Gate(
            "review_cannot_render",
            not cannot_render,
            measured=cannot_render,
            limit=None,
            detail=str(cannot_render) if cannot_render else "审谱没有报告无法渲染的原因",
        )
    )

    questions = _sequence(review.get("questions"))
    gates.append(
        Gate(
            "review_open_questions",
            not questions or not resolved["require_no_open_questions"],
            measured=len(questions),
            limit=0,
            detail="；".join(
                f"{item.get('id', '?')}: {item.get('text', '')}" for item in questions[:5] if isinstance(item, dict)
            )
            or "审谱没有未回答的问题",
        )
    )

    # ---- 渲染状态与自检 ----
    status = report.get("status")
    status_text = status if isinstance(status, str) else ""
    gates.append(
        Gate(
            "render_status",
            "PASS" in status_text,
            measured=status_text or None,
            limit="状态里含 PASS",
            detail=status_text or "渲染报告没有状态字段",
        )
    )

    checks = _mapping(report.get("checks"))
    failed_checks = sorted(name for name, ok in checks.items() if not ok)
    gates.append(
        Gate(
            "render_checks",
            bool(checks) and not failed_checks,
            measured=failed_checks or f"{len(checks)} 项全过",
            limit="全部为 true",
            detail=f"未通过的自检：{', '.join(failed_checks)}" if failed_checks else "渲染自检全部通过",
        )
    )

    is_draft = bool(report.get("draft", draft))
    need_full = resolved["require_full_render"] and not draft
    if not need_full:
        full_detail = "草稿渲染，跳过全量要求"
    elif is_draft:
        full_detail = "这是草稿渲染，不能当交付物"
    elif "TECHNICAL_PASS" not in status_text:
        full_detail = f"渲染状态是 {status_text or '未知'}，不是全量渲染的技术通过"
    else:
        full_detail = "全量渲染，状态为技术通过"
    gates.append(
        Gate(
            "full_render",
            (not is_draft and "TECHNICAL_PASS" in status_text) if need_full else True,
            measured={"draft": is_draft, "status": status_text or None},
            limit="非草稿且状态为 TECHNICAL_PASS" if need_full else "草稿渲染不要求",
            detail=full_detail,
        )
    )

    if need_full and delivery is not None:
        missing = [name for name in DELIVERY_FILES if not delivery.get(name)]
        gates.append(
            Gate(
                "delivery_files",
                not missing,
                measured=missing or list(DELIVERY_FILES),
                limit=list(DELIVERY_FILES),
                detail=f"缺少交付文件：{', '.join(missing)}" if missing else "母带、FLAC 与试听 MP3 都在",
            )
        )

    # ---- 母带电平 ----
    master = _mapping(report.get("master"))
    mastering = _mapping(report.get("mastering"))
    integrated = _number(master.get("integrated_lufs"))
    target = _number(mastering.get("target_lufs"))
    if integrated is None or target is None:
        gates.append(
            Gate(
                "loudness",
                False,
                measured=integrated,
                limit=target,
                detail="渲染报告缺少 master.integrated_lufs 或 mastering.target_lufs",
            )
        )
    else:
        deviation = round(abs(integrated - target), 3)
        tolerance = float(resolved["loudness_tolerance_lu"])
        gates.append(
            Gate(
                "loudness",
                deviation <= tolerance,
                measured=integrated,
                limit=f"{target} ±{tolerance} LU",
                detail=f"实测 {integrated} LUFS，目标 {target} LUFS，偏差 {deviation} LU",
            )
        )

    true_peak = _number(master.get("true_peak_dbtp"))
    ceiling = _number(mastering.get("true_peak_ceiling_dbtp"))
    if ceiling is None:
        ceiling = float(resolved["true_peak_ceiling_dbtp"])
    if true_peak is None:
        gates.append(Gate("true_peak", False, measured=None, limit=ceiling, detail="渲染报告缺少 master.true_peak_dbtp"))
    else:
        gates.append(
            Gate(
                "true_peak",
                true_peak <= ceiling,
                measured=true_peak,
                limit=ceiling,
                detail=f"真峰值 {true_peak} dBTP，上限 {ceiling} dBTP",
            )
        )

    clipped = master.get("clipped_samples")
    gates.append(
        Gate(
            "no_clipped_samples",
            clipped == 0,
            measured=clipped,
            limit=0,
            detail=f"削波采样 {clipped} 个" if clipped else "没有削波采样",
        )
    )

    # ---- 分析 ----
    lead_presence = _sequence(analysis.get("lead_presence"))
    masked = [
        value
        for value in (_number(item.get("masked_share_pct")) for item in lead_presence if isinstance(item, dict))
        if value is not None
    ]
    if masked:
        worst = max(masked)
        limit = float(resolved["max_lead_masked_share_pct"])
        gates.append(
            Gate(
                "lead_masking",
                worst <= limit,
                measured=worst,
                limit=limit,
                detail=f"主旋律被伴奏遮蔽的时间占比最高 {worst}%（上限 {limit}%）",
            )
        )
    else:
        gates.append(
            Gate(
                "lead_masking",
                True,
                measured=None,
                limit=float(resolved["max_lead_masked_share_pct"]),
                detail="分析报告里没有主旋律声部，跳过遮蔽检查",
            )
        )

    sections = _sequence(analysis.get("sections"))
    mono = [
        value
        for value in (_number(item.get("mono_sum_change_db")) for item in sections if isinstance(item, dict))
        if value is not None
    ]
    if mono:
        worst = min(mono)
        limit = float(resolved["min_mono_sum_change_db"])
        gates.append(
            Gate(
                "mono_compatibility",
                worst >= limit,
                measured=worst,
                limit=limit,
                detail=f"单声道相加后电平最多掉 {worst} dB（下限 {limit} dB）",
            )
        )
    else:
        gates.append(
            Gate(
                "mono_compatibility",
                True,
                measured=None,
                limit=float(resolved["min_mono_sum_change_db"]),
                detail="分析报告里没有分段测量，跳过单声道检查",
            )
        )

    analysis_warnings = _sequence(analysis.get("warnings"))
    limit = int(resolved["max_analysis_warnings"])
    gates.append(
        Gate(
            "analysis_warnings",
            len(analysis_warnings) <= limit,
            measured=len(analysis_warnings),
            limit=limit,
            detail="；".join(str(item) for item in analysis_warnings[:5]) or "分析没有警告",
        )
    )

    return Acceptance(
        gates=tuple(gates),
        audition_required=True,
        listening_performed=bool(report.get("direct_audio_listening_performed", False)),
        perceptual_quality=str(report.get("perceptual_quality") or ""),
    )
