"""离线配乐渲染：把 music-skill + FluidSynth 渲染链封成一个可调用的内部工具。

对外只有三件事：

* :func:`render_score` —— 给一份乐谱规格（纯 JSON 数据），渲染出母带并自动验收；
* :func:`doctor` —— 核对渲染链（清单哈希、注入的 NumPy、music-skill 版本、studio.py 自检）；
* :func:`resolve_toolchain` / :func:`build_config` —— 解析并物化那一份固定配置。

固定配置的含义：FluidSynth 与音色库的路径、SHA-256 都钉在
:mod:`app.services.score_synth.downloads` 的清单上，调用方不需要、也不能传渲染器配置。
哈希不符直接拒绝渲染，而不是照着磁盘上的文件写一份配置。

分发边界：脚本与文档随主程序走（``opensources/music-skill/skill/``，已入库）；音色库、FluidSynth
与 NumPy 目录包放官网供用户下载，解压到 ``opensources/music-skill/runtime/``。缺资产时
:func:`resolve_toolchain` 抛 :class:`MissingAssetsError`，带上下载指引（见
:mod:`app.services.score_synth.downloads`）。

自动验收只覆盖数值与结构指标。返回的 :class:`ScoreResult` 永远带
``audition_required=True``：数值全过不等于好听，配乐仍然需要人听一遍。
"""

from __future__ import annotations

from .acceptance import (
    DEFAULT_LIMITS,
    DELIVERY_FILES,
    Acceptance,
    AcceptanceLimitsError,
    Gate,
    evaluate,
    merge_limits,
)
from .downloads import (
    ASSETS,
    REQUIRED_KEYS,
    Asset,
    download_base,
    platform_key,
    python_tag,
)
from .pipeline import DEFAULT_TIMEOUTS, ScoreResult, ScoreSynthError, render_score
from .spec import ROLES, ScoreSpecError, load_spec, normalize_spec
from .toolchain import (
    MUSIC_SKILL_VERSION,
    NUMPY_VERSION,
    MissingAssetsError,
    Toolchain,
    ToolchainCheck,
    ToolchainError,
    build_config,
    doctor,
    resolve_toolchain,
    sha256_of,
)

__all__ = [
    "ASSETS",
    "DEFAULT_LIMITS",
    "DEFAULT_TIMEOUTS",
    "DELIVERY_FILES",
    "MUSIC_SKILL_VERSION",
    "NUMPY_VERSION",
    "REQUIRED_KEYS",
    "ROLES",
    "Acceptance",
    "AcceptanceLimitsError",
    "Asset",
    "Gate",
    "MissingAssetsError",
    "ScoreResult",
    "ScoreSpecError",
    "ScoreSynthError",
    "Toolchain",
    "ToolchainCheck",
    "ToolchainError",
    "build_config",
    "doctor",
    "download_base",
    "evaluate",
    "load_spec",
    "merge_limits",
    "normalize_spec",
    "platform_key",
    "python_tag",
    "render_score",
    "resolve_toolchain",
    "sha256_of",
]
