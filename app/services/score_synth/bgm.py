"""把离线配乐渲染链接成任务链的"视频配乐来源"。

任务链对配乐来源只要求两个能力：``is_enabled`` 与 ``generate_bgm``。在线服务凭提示词
生成配乐；离线渲染链要的是一份乐谱规格，因此本模块把规格缺失、资产缺失和渲染失败
收敛成同一个领域异常，让任务链按备用链继续尝试下一家，而不是让整条任务失败。

规格由调用方传入。创作面板尚未提供规格时，本来源如实判定为不可用并降级，绝不拿
内置示例规格冒充用户的选择。任务链把配乐文件直接交给混音且**不做循环**，所以本模块
按视频实际时长改写规格的小节数（截断或重复延长），并把结论通过 ``on_fit`` 交回
调用方，由调用方如实告诉用户。数值验收全过也不等于好听：结果恒带
``audition_required``，调用方必须提醒用户试听。
"""

from __future__ import annotations

import math
import shutil
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from . import status as score_status
from .fit import FitReport, ScoreFitError, fit_spec_to_duration
from .pipeline import ScoreSynthError, render_score
from .spec import ScoreSpecError, coerce_spec, normalize_spec
from .toolchain import MissingAssetsError, ToolchainError


class ScoreSynthBgmError(RuntimeError):
    """内置离线配乐无法为本次视频生成背景音乐。"""


# 任务链按供应商上限校验提示词长度；离线渲染不看提示词，因此不设上限。
MAX_PROMPT_LENGTH = 0


def is_enabled() -> bool:
    """运行时资产是否到位（轻量判断，不哈希大文件）。"""
    return bool(score_status.is_ready())


def generate_bgm(
    *,
    video_path: str,
    output_path: str,
    video_duration: float,
    prompt: str = "",
    spec: Any = None,
    on_fit: Callable[[FitReport], None] | None = None,
) -> str:
    """按乐谱规格渲染一段配乐，并把母带写到 ``output_path``。

    :param spec: 乐谱规格（dict、JSON 文本或 JSON 文件路径）。缺规格时抛
        :class:`ScoreSynthBgmError`，任务链据此切到备用来源。
    :param video_duration: 视频实际时长（秒）。配乐交给混音后不循环，必须自己覆盖
        这个时长，因此这里按它改写规格的小节数。
    :param on_fit: 时长对齐结论的回调；改写过小节数时调用方必须如实告诉用户。
    :returns: 实际写出的音频路径。
    """
    logger.info(
        f"score_synth bgm requested: video={video_path} "
        f"duration={video_duration} prompt_length={len(prompt or '')}"
    )
    if spec is None or (isinstance(spec, str) and not spec.strip()):
        raise ScoreSynthBgmError("内置离线配乐需要一份乐谱规格，当前任务没有提供")
    if (
        isinstance(video_duration, bool)
        or not isinstance(video_duration, (int, float))
        or not math.isfinite(video_duration)
        or video_duration <= 0
    ):
        # 没有可信的时长就无法对齐；宁可降级到备用来源，也不拿一份长度不对的配乐充数。
        raise ScoreSynthBgmError(
            f"内置离线配乐需要视频的实际时长（正数秒），实际是 {video_duration!r}"
        )

    try:
        fitted, report = fit_spec_to_duration(coerce_spec(spec), float(video_duration))
        # 只校验、不替换：规范化会给音符补上 kind 字段，而 kind 不在规格的白名单里，
        # 规范化结果不能再喂回渲染链。改写后先在这里确认仍是一份合法规格。
        normalize_spec(fitted)
    except ScoreSpecError as exc:
        raise ScoreSynthBgmError(f"内置离线配乐的乐谱规格不合法：{exc}") from exc
    except ScoreFitError as exc:
        raise ScoreSynthBgmError(f"内置离线配乐无法对齐视频时长：{exc}") from exc

    logger.info(f"score_synth bgm fit: {report.as_dict()}")
    if on_fit is not None:
        on_fit(report)

    try:
        result = render_score(fitted)
    except MissingAssetsError as exc:
        raise ScoreSynthBgmError(f"内置离线配乐资产未到位：{exc}") from exc
    except (ScoreSpecError, ScoreSynthError, ToolchainError) as exc:
        raise ScoreSynthBgmError(f"内置离线配乐渲染失败：{exc}") from exc

    if not result.ok:
        failed = "；".join(gate.name for gate in result.acceptance.failures)
        raise ScoreSynthBgmError(f"内置离线配乐未通过数值验收：{failed}")

    master = Path(result.master_wav)
    if not master.is_file():
        raise ScoreSynthBgmError(f"内置离线配乐没有产出母带：{master}")

    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(master, target)
    logger.info(
        f"score_synth bgm ready: job={result.job_dir} output={target} "
        f"audition_required={result.audition_required}"
    )
    return str(target)
