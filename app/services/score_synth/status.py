"""内置配乐工具的资产到位检测：给界面、任务预检和大模型同一份事实。

为什么需要它：脚本与文档随主程序分发，但音色库、FluidSynth 与 NumPy 目录包要用户自己从官网
下载解压。资产没到位时，渲染会在中途失败，而"看起来装了"和"真的能用"之间还差一次哈希核对。
这里把这两层分清楚：

* :func:`probe` —— **轻量探测**（默认）：只看文件在不在、大小对不对、NumPy 版本对不对，
  不读 80 多 MB 的音色库、不起子进程。设置页、服务商总览和任务预检都可以随时调用。
* ``probe(verify=True)`` —— **深度检测**：转调 :func:`app.services.score_synth.toolchain.doctor`，
  核对清单哈希、NumPy 注入与 ``studio.py`` 自检。只有用户主动点"检测"时才跑。

诚实边界：

* 本模块**不下载、不代下载**任何资产，只报告"缺什么、去哪下、放到哪、期望的 SHA-256"。
* 轻量就绪不等于清单一致，所以 :data:`hash_verified` 如实区分两者，不把"文件在"说成"已核对"。
* 数值验收只覆盖数值指标，:data:`AUDITION_REQUIRED` 恒为 ``True``：配乐永远需要人听一遍。

大模型怎么知道：:func:`model_brief` 把同一份状态压成几行英文事实，供脚本/方案生成的 prompt
注入，避免模型承诺一个当前环境根本用不了的配乐能力。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import downloads, toolchain

# 状态取值：轻量就绪 / 缺资产 / 本环境无包 / 脚本缺失 / 深度检测未通过。
STATE_READY = "ready"
STATE_MISSING_ASSETS = "missing_assets"
STATE_UNAVAILABLE_PLATFORM = "unavailable_platform"
STATE_UNAVAILABLE = "unavailable"
STATE_BROKEN = "broken"

# 数值门槛全过也不等于好听：这一项恒为真，界面与调用方都不得把它当成"可以免试听"。
AUDITION_REQUIRED = True

_ONLINE_MUSIC_HINT = (
    "online music providers (Sonilo, ElevenLabs) need their own API keys; "
    "the application resolves background music itself"
)


def _light_problem(asset: downloads.Asset, runtime_root: Path) -> str | None:
    """这一项资产的轻量问题描述；``None`` 表示文件就位、大小与版本都对得上。

    与 :func:`app.services.score_synth.toolchain._asset_problem` 的区别只有一处：这里**不算
    SHA-256**。音色库有 80 多 MB，设置页每打开一次就哈希一遍没有意义；哈希留给深度检测。
    """
    path = asset.expect_path(runtime_root)
    if not path.is_file():
        return f"没有找到 {path}"
    if asset.key == "numpy":
        version = toolchain._numpy_version(runtime_root / asset.extract_to)
        if version != toolchain.NUMPY_VERSION:
            return (
                f"{path} 报告的 NumPy 版本是 {version or '未知'}，"
                f"清单要求 {toolchain.NUMPY_VERSION}"
            )
        return None
    if asset.size_bytes:
        try:
            actual = path.stat().st_size
        except OSError as exc:
            return f"无法读取 {path} 的大小：{exc}"
        if actual != asset.size_bytes:
            return f"{path} 的大小是 {actual} 字节，清单要求 {asset.size_bytes} 字节"
    return None


def _pick_layout() -> tuple[str, Path, Path] | None:
    """第一套脚本就位的布局；一套都没有时返回 ``None``。

    选定规则与 :func:`app.services.score_synth.toolchain.resolve_toolchain` 一致：用户显式指定的
    位置不该被后面的默认位置悄悄顶掉。
    """
    try:
        candidates = toolchain._candidate_layouts()
    except toolchain.ToolchainError:
        # 环境变量只给了一半根目录：这是配置错误，不是"资产没下载"，交给调用方按 broken 报告。
        raise
    for layout, skill_root, runtime_root in candidates:
        if (skill_root / toolchain.STUDIO_RELATIVE).is_file():
            return layout, skill_root, runtime_root
    return None


def _asset_entry(
    key: str,
    runtime_root: Path,
    *,
    platform_: str,
    tag: str,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """返回 (资产状态条目, 缺失描述)；缺失描述为 ``None`` 表示这一项已就位。"""
    asset = downloads.select(key, platform_, tag)
    if asset is None:
        entry = downloads.describe_missing(
            key, runtime_root, reason="", platform_=platform_, tag=tag
        )
        entry["present"] = False
        return entry, entry

    problem = _light_problem(asset, runtime_root)
    entry = asset.as_dict(runtime_root)
    entry["present"] = problem is None
    entry["reason"] = problem or ""
    if problem is None:
        return entry, None
    return entry, downloads.describe_missing(
        key, runtime_root, reason=problem, platform_=platform_, tag=tag
    )


def _summary(state: str, runtime_root: Path | None, missing: list[dict[str, Any]]) -> str:
    if state == STATE_READY:
        return "内置离线配乐已就绪：脚本与三项运行时资产都在位。"
    if state == STATE_MISSING_ASSETS:
        return (
            f"内置离线配乐还不能用：缺少 {len(missing)} 项运行时资产，"
            f"需从官网下载后解压到 {runtime_root}。"
        )
    if state == STATE_UNAVAILABLE_PLATFORM:
        return (
            "当前环境无法启用内置离线配乐："
            f"官网暂无 {downloads.platform_key()} / {downloads.python_tag()} 的资产包。"
        )
    if state == STATE_UNAVAILABLE:
        return "内置离线配乐不可用：找不到随主程序分发的 music-skill 脚本。"
    return "内置离线配乐的深度检测未通过，详见逐项结论。"


def model_brief(status: dict[str, Any] | None = None) -> str:
    """把当前状态压成几行英文事实，供大模型 prompt 注入。

    只陈述运行时事实，不教模型怎么写配乐：配乐由应用自己解析，模型不需要、也不应该输出配乐字段。
    """
    status = status if status is not None else probe()
    state = status.get("state")
    lines = ["Background music capability (runtime facts - never assume otherwise):"]
    if state == STATE_READY:
        verified = "hash-verified" if status.get("hash_verified") else "assets present, not hash-verified"
        lines.append(
            "- built-in offline score synthesis: AVAILABLE "
            f"({verified}); every rendered score still needs a human listening pass"
        )
    else:
        lines.append(
            "- built-in offline score synthesis: NOT AVAILABLE "
            f"(state={state}); {status.get('summary') or ''}".rstrip()
        )
        lines.append(
            "- do not plan for, promise or describe built-in offline score synthesis "
            "as usable in this environment"
        )
    lines.append(f"- {_ONLINE_MUSIC_HINT}")
    lines.append("- output only the requested JSON keys; never add a background-music field")
    return "\n".join(lines)


def probe(*, verify: bool = False) -> dict[str, Any]:
    """探测内置配乐工具是否可用。

    :param verify: 为真时追加一次深度检测（清单哈希、NumPy 注入、``studio.py`` 自检）。
    :returns: JSON 友好的结构化状态；本函数不抛异常，探测本身失败也如实写进 ``state``。
    """
    platform_ = downloads.platform_key()
    tag = downloads.python_tag()
    base: dict[str, Any] = {
        "tool": "score_synth",
        "state": STATE_BROKEN,
        "ready": False,
        "verified": None,
        "hash_verified": False,
        "layout": None,
        "skill_root": None,
        "runtime_root": None,
        "skill_present": False,
        "platform_key": platform_,
        "python_tag": tag,
        "download_base": downloads.download_base(),
        "assets": [],
        "missing": [],
        "guidance": "",
        "checks": [],
        "audition_required": AUDITION_REQUIRED,
        "summary": "",
        "error": "",
    }

    try:
        picked = _pick_layout()
    except toolchain.ToolchainError as exc:
        base["state"] = STATE_BROKEN
        base["error"] = str(exc)
        base["summary"] = f"内置离线配乐不可用：{exc}"
        base["model_brief"] = model_brief(base)
        return base

    if picked is None:
        base["state"] = STATE_UNAVAILABLE
        base["summary"] = _summary(STATE_UNAVAILABLE, None, [])
        base["model_brief"] = model_brief(base)
        return base

    layout, skill_root, runtime_root = picked
    base.update(
        {
            "layout": layout,
            "skill_root": str(skill_root),
            "runtime_root": str(runtime_root),
            "skill_present": True,
        }
    )

    assets: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    unavailable = False
    for key in downloads.REQUIRED_KEYS:
        entry, absent = _asset_entry(
            key, runtime_root, platform_=platform_, tag=tag
        )
        assets.append(entry)
        if absent is not None:
            missing.append(absent)
            if not absent.get("available", True):
                unavailable = True

    base["assets"] = assets
    base["missing"] = missing
    if missing:
        base["guidance"] = downloads.guidance_text(missing, runtime_root)
        base["state"] = (
            STATE_UNAVAILABLE_PLATFORM if unavailable else STATE_MISSING_ASSETS
        )
        base["summary"] = _summary(base["state"], runtime_root, missing)
    else:
        base["ready"] = True
        base["state"] = STATE_READY
        base["summary"] = _summary(STATE_READY, runtime_root, [])

    if verify:
        _apply_verification(base)

    base["model_brief"] = model_brief(base)
    return base


def _apply_verification(status: dict[str, Any]) -> None:
    """把深度检测结论并回状态字典；缺资产时保留原状态与下载指引。"""
    try:
        ok, checks = toolchain.doctor()
    except toolchain.MissingAssetsError as exc:
        # 轻量看是就位的、深度却发现哈希或版本对不上：仍然按缺资产处理，并改用深度检测
        # 拿到的清单覆盖轻量结论，指引与缺失项以深度检测为准。
        missing = list(exc.missing)
        status["verified"] = False
        status["ready"] = False
        status["missing"] = missing
        status["guidance"] = exc.guidance()
        status["state"] = STATE_MISSING_ASSETS
        status["summary"] = _summary(STATE_MISSING_ASSETS, exc.runtime_root, missing)
        return
    except toolchain.ToolchainError as exc:
        status["verified"] = False
        status["state"] = STATE_BROKEN
        status["error"] = str(exc)
        status["summary"] = f"内置离线配乐的深度检测未通过：{exc}"
        return

    status["verified"] = bool(ok)
    status["hash_verified"] = bool(ok)
    status["checks"] = [
        {
            "name": check.name,
            "ok": bool(check.ok),
            "detail": check.detail,
            "fatal": bool(check.fatal),
        }
        for check in checks
    ]
    if not ok:
        status["state"] = STATE_BROKEN
        status["ready"] = False
        failed = "；".join(
            check.detail for check in checks if not check.ok and check.fatal
        )
        status["error"] = failed
        status["summary"] = _summary(STATE_BROKEN, None, [])
    elif status["state"] == STATE_READY:
        status["summary"] = "内置离线配乐已就绪并通过深度检测（清单哈希、NumPy 注入、studio 自检）。"


def is_ready() -> bool:
    """轻量就绪判断：给任务预检与服务商总览用，绝不发起子进程或哈希大文件。"""
    return bool(probe().get("ready"))
