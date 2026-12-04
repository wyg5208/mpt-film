"""内置离线配乐的状态探测与乐谱规格接口。

只读、不下载、不代下载：把 :func:`app.services.score_synth.status.probe` 的结构化结论交给
设置页、任务预检与任何需要判断"配乐能不能用"的调用方（含 AI agent）。

``verify=true`` 会触发一次深度检测（清单哈希、NumPy 注入、``studio.py`` 自检），需要读 80 多 MB
的音色库并起子进程，因此只在用户主动点"检测"时使用；页面初次打开一律走轻量探测。

规格接口同样不渲染：生成只是让大模型写一份**可继续编辑**的原始规格，校验只回答
“合不合法、有多长”，都不代用户试听。
"""

from typing import Any, Optional

from fastapi import Depends, Query, Request
from pydantic import BaseModel, Field

from app.controllers import base
from app.controllers.v1.base import new_router
from app.models.exception import HttpException
from app.utils import utils

router = new_router(dependencies=[Depends(base.verify_token)])


class ScoreSpecRequest(BaseModel):
    """让大模型写一份乐谱规格的输入。"""

    brief: str = Field(..., min_length=1, max_length=2000, description="What the cue should do")
    target_seconds: Optional[float] = Field(default=None, gt=0, le=3600)
    style: str = Field(default="", max_length=500)


class ScoreSpecValidateRequest(BaseModel):
    """校验一份规格（dict、JSON 文本或文件路径）并估算时长。"""

    spec: Any
    target_seconds: Optional[float] = Field(default=None, gt=0, le=3600)


@router.get("/score-synth/status", summary="Built-in offline score synthesis readiness")
def score_synth_status(
    request: Request,
    verify: bool = Query(
        False, description="Run the deep check (manifest hashes, NumPy injection, studio doctor)"
    ),
):
    """内置离线配乐是否可用；缺资产时给出下载地址、目标目录与期望的 SHA-256。"""
    from app.services.score_synth import status as score_status

    return utils.get_response(200, score_status.probe(verify=verify))


@router.post("/score-synth/spec", summary="Generate an editable score spec with the LLM")
def generate_score_spec(request: Request, body: ScoreSpecRequest):
    """大模型写一份乐谱规格；返回原始规格（用户可继续编辑）与时长估算，不渲染。"""
    from app.services import llm
    from app.services.score_synth import fit as score_fit
    from app.services.score_synth.spec import ScoreSpecError

    try:
        spec = llm.generate_score_spec(
            brief=body.brief, target_seconds=body.target_seconds, style=body.style
        )
    except ScoreSpecError as exc:
        raise HttpException(
            task_id=base.get_task_id(request), status_code=503, message=str(exc)
        ) from exc
    except ValueError as exc:
        raise HttpException(
            task_id=base.get_task_id(request), status_code=400, message=str(exc)
        ) from exc

    music_seconds, tail_seconds = score_fit.spec_seconds(spec)
    return utils.get_response(
        200,
        {
            "spec": spec,
            "music_seconds": round(music_seconds, 3),
            "tail_seconds": round(tail_seconds, 3),
            # 数值验收全过也不等于好听：恒需人试听。
            "audition_required": True,
        },
    )


@router.post("/score-synth/spec/validate", summary="Validate a score spec and estimate its length")
def validate_score_spec(request: Request, body: ScoreSpecValidateRequest):
    """校验规格并估算时长；不合法时返回出错字段路径，不渲染、不代下载。"""
    from app.services.score_synth import fit as score_fit
    from app.services.score_synth.spec import ScoreSpecError, coerce_spec, normalize_spec

    try:
        raw = coerce_spec(body.spec)
        normalized = normalize_spec(raw)
        music_seconds, tail_seconds = score_fit.spec_seconds(raw)
    except (ScoreSpecError, score_fit.ScoreFitError) as exc:
        return utils.get_response(200, {"ok": False, "error": str(exc)})

    payload: dict[str, Any] = {
        "ok": True,
        "bars": normalized["bars"],
        "tracks": len(normalized["tracks"]),
        "notes": sum(len(track["notes"]) for track in normalized["tracks"]),
        "music_seconds": round(music_seconds, 3),
        "tail_seconds": round(tail_seconds, 3),
        "audition_required": True,
    }
    if body.target_seconds:
        try:
            _, report = score_fit.fit_spec_to_duration(raw, body.target_seconds)
            payload["fit"] = report.as_dict()
        except score_fit.ScoreFitError as exc:
            payload["fit_error"] = str(exc)
    return utils.get_response(200, payload)
