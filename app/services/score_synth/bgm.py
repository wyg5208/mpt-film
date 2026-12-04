"""把离线配乐渲染链接成任务链的"视频配乐来源"。

任务链对配乐来源只要求两个能力：``is_enabled`` 与 ``generate_bgm``。在线服务凭提示词
生成配乐；离线渲染链要的是一份乐谱规格，因此本模块把规格缺失、资产缺失和渲染失败
收敛成同一个领域异常，让任务链按备用链继续尝试下一家，而不是让整条任务失败。

规格由调用方传入。创作面板尚未提供规格时，本来源如实判定为不可用并降级，绝不拿
内置示例规格冒充用户的选择。数值验收全过也不等于好听：结果恒带
``audition_required``，调用方必须提醒用户试听。
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from loguru import logger

from . import status as score_status
from .pipeline import ScoreSynthError, render_score
from .spec import ScoreSpecError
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
) -> str:
    """按乐谱规格渲染一段配乐，并把母带写到 ``output_path``。

    :param spec: 乐谱规格（dict 或 JSON 文件路径）。缺规格时抛
        :class:`ScoreSynthBgmError`，任务链据此切到备用来源。
    :returns: 实际写出的音频路径。
    """
    logger.info(
        f"score_synth bgm requested: video={video_path} "
        f"duration={video_duration} prompt_length={len(prompt or '')}"
    )
    if spec is None or (isinstance(spec, str) and not spec.strip()):
        raise ScoreSynthBgmError("内置离线配乐需要一份乐谱规格，当前任务没有提供")

    try:
        result = render_score(spec)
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
