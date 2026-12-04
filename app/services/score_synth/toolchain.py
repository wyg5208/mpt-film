"""固定配置：把配乐渲染链上的每个程序、音色库和脚本钉在一份清单上。

music-skill 的 ``studio.py`` 每次调用都要一份渲染器配置（FluidSynth、FFmpeg、音色库的路径、
SHA-256 与许可），而它默认只去 ``MUSIC_SKILL_CONFIG`` 或 ``~/.music-skill/`` 找。这里把清单写死
并由本模块物化配置，调用方永远不用传 ``--config``，也不会因为某台机器上残留的旧配置渲染出另一套音色。

期望的布局（``skill_root`` 随主程序分发，``runtime_root`` 由用户从官网下载后解压）::

    <skill_root>/skills/music-production/scripts/studio.py   music-skill 0.12.1（MIT）
    <runtime_root>/banks/MuseScore_General_Full.sf3           音色库（MIT，官网下载）
    <runtime_root>/fs/.../bin/fluidsynth.exe                  FluidSynth 2.6.3（LGPL，官网下载）
    <runtime_root>/numpy/                                     NumPy 2.1.2 目录包（官网下载）
    FFmpeg                                                     主程序自带，不需下载

解析顺序：环境变量（``CHANGOFILM_SCORE_SKILL`` + ``CHANGOFILM_SCORE_RUNTIME`` 必须成对）→
``CHANGOFILM_SCORE_HOME`` → 仓库内 ``opensources/music-skill/{skill,runtime}``。

**为什么用主程序解释器 + PYTHONPATH 注入，而不是隔离 venv**：music-skill 把 NumPy 钉在 2.1.2
（音色库就是用这个版本构建的），而主程序的依赖树里 NumPy 版本由 MoviePy 等决定。venv 写死了
绝对路径、不可重定位，没法随包分发；所以改为把 NumPy 2.1.2 做成目录包，渲染子进程仍然用主程序
自己的解释器，只靠 ``PYTHONPATH`` 把钉死的 NumPy 顶到最前面。实测注入时是 2.1.2、不注入是 2.4.4，
主进程完全不受影响。

**为什么缺资产要单独报错**：模型与运行时资产走官网下载，用户很可能第一次用时什么都没放。这里
抛出 :class:`MissingAssetsError`，带上"下哪个包、放到哪、期望的 SHA-256"，由 CLI 以专用退出码
告诉用户，而不是让渲染跑到一半才失败。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.utils import utils

from . import downloads

MUSIC_SKILL_VERSION = "0.12.1"
NUMPY_VERSION = "2.1.2"
STUDIO_RELATIVE = Path("skills") / "music-production" / "scripts" / "studio.py"
SKILL_MD_RELATIVE = Path("skills") / "music-production" / "SKILL.md"
FFMPEG_RUNTIME_RELATIVE = ("ffmpeg/ffmpeg.exe", "ffmpeg/ffmpeg")
CONFIG_FILENAME = "score-synth-config.json"
_PROBE_TIMEOUT_SECONDS = 120

# FFmpeg 不钉哈希：它由主程序提供，构建随依赖升级而变，钉死会让每次升级都得改清单。
# 这里只把**实际**哈希写进配置，渲染报告的 dependencies 会带上它，事后仍能追溯用的是哪个二进制。
_FFMPEG_ORIGIN_TEXT = {
    "runtime": (
        "用户放在 runtime/ffmpeg 的 FFmpeg 构建（许可随构建而定）",
        "opensources/music-skill/runtime/ffmpeg",
    ),
    "env": (
        "GPL-3.0 或构建方声明的许可（由 IMAGEIO_FFMPEG_EXE 指定）",
        "环境变量 IMAGEIO_FFMPEG_EXE",
    ),
    "path": (
        "GPL-3.0 或构建方声明的许可（系统 PATH 上的 FFmpeg）",
        "系统 PATH",
    ),
    "imageio": (
        "GPL-3.0（imageio-ffmpeg 依赖内置的 FFmpeg essentials 构建）",
        "imageio-ffmpeg 依赖内置的二进制",
    ),
}


class ToolchainError(RuntimeError):
    """渲染链不可用：缺文件、SHA-256 与清单不符，或解释器跑不起来。"""


class MissingAssetsError(ToolchainError):
    """模型/运行时资产没下载或下错了：必须先让用户去官网取，本工具不代下载。

    ``missing`` 是 :func:`app.services.score_synth.downloads.describe_missing` 的结果，
    CLI 与 API 可以直接把它序列化成 JSON，也可以用 :meth:`guidance` 打印给人看。
    """

    def __init__(
        self,
        message: str,
        *,
        runtime_root: Path,
        missing: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    ) -> None:
        super().__init__(message)
        self.runtime_root = Path(runtime_root)
        self.missing = tuple(missing)

    def guidance(self) -> str:
        return downloads.guidance_text(list(self.missing), self.runtime_root)

    def as_dict(self) -> dict[str, Any]:
        return {
            "error": type(self).__name__,
            "message": str(self),
            "runtime_root": str(self.runtime_root),
            "download_base": downloads.download_base(),
            "missing": list(self.missing),
            "guidance": self.guidance(),
        }


@dataclass(frozen=True)
class Toolchain:
    """一份解析好的渲染链：所有路径都是绝对路径，可直接交给子进程。"""

    layout: str
    skill_root: Path
    runtime_root: Path
    python: Path
    numpy_dir: Path
    studio: Path
    fluidsynth: Path
    ffmpeg: Path
    soundfont: Path
    ffmpeg_origin: str = "imageio"

    def env(self) -> dict[str, str]:
        """子进程环境：把钉死的 NumPy 目录包顶到 ``PYTHONPATH`` 最前面。

        主进程自己不受影响——只有渲染子进程看到这份环境。
        """
        env = dict(os.environ)
        injected = [str(self.numpy_dir)]
        existing = env.get("PYTHONPATH", "")
        if existing:
            injected.append(existing)
        env["PYTHONPATH"] = os.pathsep.join(injected)
        env["PYTHONIOENCODING"] = "utf-8"
        return env

    def describe(self) -> dict[str, str]:
        return {
            "layout": self.layout,
            "skill_root": str(self.skill_root),
            "runtime_root": str(self.runtime_root),
            "python": str(self.python),
            "numpy_dir": str(self.numpy_dir),
            "studio": str(self.studio),
            "fluidsynth": str(self.fluidsynth),
            "ffmpeg": str(self.ffmpeg),
            "ffmpeg_origin": self.ffmpeg_origin,
            "soundfont": str(self.soundfont),
        }


@dataclass(frozen=True)
class ToolchainCheck:
    """doctor 的一项结论；``fatal=False`` 的项只告警，不决定整体是否可用。"""

    name: str
    ok: bool
    detail: str
    fatal: bool = True


def _candidate_layouts() -> list[tuple[str, Path, Path]]:
    """按优先级列出 (布局名, skill_root, runtime_root)。"""
    repo = Path(utils.root_dir())
    layouts: list[tuple[str, Path, Path]] = []

    skill_env = os.environ.get("CHANGOFILM_SCORE_SKILL", "").strip()
    runtime_env = os.environ.get("CHANGOFILM_SCORE_RUNTIME", "").strip()
    if skill_env or runtime_env:
        # 两个根必须成对给出：只给一个会让人误以为另一半也固定了。
        if not (skill_env and runtime_env):
            raise ToolchainError(
                "CHANGOFILM_SCORE_SKILL 与 CHANGOFILM_SCORE_RUNTIME 必须同时设置"
            )
        layouts.append(
            ("env", Path(skill_env).expanduser().resolve(), Path(runtime_env).expanduser().resolve())
        )

    home = os.environ.get("CHANGOFILM_SCORE_HOME", "").strip()
    if home:
        base = Path(home).expanduser().resolve()
        layouts.append(
            ("env-home", base / downloads.SKILL_DIRNAME, base / downloads.RUNTIME_DIRNAME)
        )

    pinned = repo / downloads.HOME_RELATIVE
    layouts.append(
        ("pinned", pinned / downloads.SKILL_DIRNAME, pinned / downloads.RUNTIME_DIRNAME)
    )
    return layouts


# 哈希按 (路径, 大小, 修改时间) 缓存：一次渲染里配置只物化一次，但多次调用
# render_score 时不必反复读 80 多 MB 的音色库。
_HASH_CACHE: dict[tuple[str, int, int], str] = {}


def sha256_of(path: Path) -> str:
    """计算文件 SHA-256；同一进程内对未变化的文件只算一次。"""
    stat = path.stat()
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    cached = _HASH_CACHE.get(key)
    if cached is not None:
        return cached
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    value = digest.hexdigest()
    _HASH_CACHE[key] = value
    return value


def _numpy_version(numpy_dir: Path) -> str | None:
    """从目录包的 ``numpy/version.py`` 里读版本号；读不到返回 ``None``。"""
    try:
        text = (Path(numpy_dir) / "numpy" / "version.py").read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r'^version\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    return match.group(1) if match else None


def _asset_problem(asset: downloads.Asset, runtime_root: Path) -> str | None:
    """这一项资产的问题描述；``None`` 表示已就位且与清单一致。"""
    path = asset.expect_path(runtime_root)
    if not path.is_file():
        return f"没有找到 {path}"
    if asset.key == "numpy":
        version = _numpy_version(runtime_root / asset.extract_to)
        if version != NUMPY_VERSION:
            return f"{path} 报告的 NumPy 版本是 {version or '未知'}，清单要求 {NUMPY_VERSION}"
        return None
    if asset.sha256:
        actual = sha256_of(path)
        if actual != asset.sha256:
            return f"{path} 的 SHA-256 与清单不符（实际 {actual}，清单 {asset.sha256}）"
    return None


def _missing_assets(runtime_root: Path) -> list[dict[str, Any]]:
    """列出 ``runtime_root`` 下缺失或与清单不符的资产，供下载指引使用。"""
    platform_ = downloads.platform_key()
    tag = downloads.python_tag()
    missing: list[dict[str, Any]] = []
    for key in downloads.REQUIRED_KEYS:
        asset = downloads.select(key, platform_, tag)
        if asset is None:
            missing.append(
                downloads.describe_missing(
                    key, runtime_root, reason="", platform_=platform_, tag=tag
                )
            )
            continue
        problem = _asset_problem(asset, runtime_root)
        if problem:
            missing.append(
                downloads.describe_missing(
                    key, runtime_root, reason=problem, platform_=platform_, tag=tag
                )
            )
    return missing


def _ffmpeg_origin(path: Path) -> str:
    """判断这份 FFmpeg 是主程序从哪条优先级里解析出来的，只用于报告里的许可与来源说明。"""
    configured = os.environ.get("IMAGEIO_FFMPEG_EXE", "").strip()
    if configured:
        try:
            expanded = Path(os.path.expanduser(os.path.expandvars(configured))).resolve()
        except OSError:
            expanded = None
        if expanded == path:
            return "env"
    try:
        import imageio_ffmpeg

        if Path(imageio_ffmpeg.get_ffmpeg_exe()).resolve() == path:
            return "imageio"
    except Exception:  # noqa: BLE001 - 分类失败只影响说明文字，不影响渲染
        pass
    return "path"


def _resolve_ffmpeg(runtime_root: Path) -> tuple[Path, str]:
    """解析 FFmpeg：先看用户有没有放到 ``runtime/ffmpeg``，否则用主程序统一的那套优先级。"""
    for relative in FFMPEG_RUNTIME_RELATIVE:
        candidate = runtime_root / relative
        if candidate.is_file():
            return candidate.resolve(), "runtime"

    resolved = utils.get_ffmpeg_binary()
    if resolved:
        candidate = Path(resolved).expanduser()
        if candidate.is_file():
            path = candidate.resolve()
            return path, _ffmpeg_origin(path)

    raise ToolchainError(
        "找不到可用的 FFmpeg：主程序既没有设置 IMAGEIO_FFMPEG_EXE、PATH 上也没有 ffmpeg、"
        "imageio-ffmpeg 也没有内置二进制。\n"
        f"  可以把 FFmpeg 放到 {runtime_root / 'ffmpeg'}，或设置 IMAGEIO_FFMPEG_EXE"
    )


def _build_toolchain(layout: str, skill_root: Path, runtime_root: Path) -> Toolchain:
    studio = skill_root / STUDIO_RELATIVE
    if not studio.is_file():
        raise ToolchainError(f"缺少 {studio}")

    assets = {key: downloads.select(key) for key in downloads.REQUIRED_KEYS}
    absent = [key for key, asset in assets.items() if asset is None]
    if absent:
        raise ToolchainError(
            f"清单里没有适用于 {downloads.platform_key()} / {downloads.python_tag()} 的资产："
            + "、".join(absent)
        )

    ffmpeg, origin = _resolve_ffmpeg(runtime_root)
    return Toolchain(
        layout=layout,
        skill_root=skill_root,
        runtime_root=runtime_root,
        python=Path(sys.executable),
        numpy_dir=runtime_root / assets["numpy"].extract_to,
        studio=studio,
        fluidsynth=assets["fluidsynth"].expect_path(runtime_root),
        ffmpeg=ffmpeg,
        soundfont=assets["soundfont"].expect_path(runtime_root),
        ffmpeg_origin=origin,
    )


def resolve_toolchain() -> Toolchain:
    """返回第一套可用的渲染链。

    选定规则：按 :func:`_candidate_layouts` 的顺序找**第一套脚本就位**的布局，它就是本次使用的
    位置——用户显式指定的位置不该被后面的默认位置悄悄顶掉。选定之后再检查资产与 FFmpeg。

    :raises MissingAssetsError: 脚本就位但模型/运行时资产缺失或与清单不符——这是"用户还没下载"，
        要给出下载指引而不是当成故障。
    :raises ToolchainError: 一套可用的链都拼不出来（连脚本都不在、或 FFmpeg 找不到）。
    """
    problems: list[str] = []
    for layout, skill_root, runtime_root in _candidate_layouts():
        if not (skill_root / STUDIO_RELATIVE).is_file():
            problems.append(f"{layout}: 缺少 {skill_root / STUDIO_RELATIVE}")
            continue

        missing = _missing_assets(runtime_root)
        if missing:
            raise MissingAssetsError(
                f"内置音乐生成工具缺少 {len(missing)} 项模型/运行时资产（目录 {runtime_root}）",
                runtime_root=runtime_root,
                missing=missing,
            )
        try:
            return _build_toolchain(layout, skill_root, runtime_root)
        except ToolchainError as exc:
            problems.append(f"{layout}: {exc}")
            break

    raise ToolchainError("没有可用的配乐渲染链，已尝试：\n  " + "\n  ".join(problems))


def build_config(toolchain: Toolchain, target_dir: Path) -> Path:
    """按清单物化渲染器配置，并逐项核对 SHA-256。

    哈希不符直接拒绝，而不是"照着实际文件写一份配置"：清单一旦失去约束力，某台机器上换过的
    音色库就会静默地渲染出另一套声音，而报告里的许可与来源字段仍然写着清单上的旧值。要换构建
    或音色库，就同时改 :mod:`app.services.score_synth.downloads` 的清单。

    FFmpeg 是唯一的例外：它由主程序提供，不钉哈希，只记录实际值（见 ``_FFMPEG_ORIGIN_TEXT``）。
    """
    entries: dict[str, dict[str, str]] = {}
    for key, path in (
        ("fluidsynth", toolchain.fluidsynth),
        ("soundfont", toolchain.soundfont),
    ):
        asset = downloads.select(key)
        if asset is None:
            raise ToolchainError(f"清单里没有适用于本平台的 {key}")
        actual = sha256_of(path)
        if actual != asset.sha256:
            raise ToolchainError(
                f"{key} 的 SHA-256 与清单不符：{path}\n"
                f"  实际 {actual}\n"
                f"  清单 {asset.sha256}\n"
                "  换用别的构建或音色库时，请同时更新 downloads.py 的清单"
            )
        entries[key] = {
            "path": str(path),
            "sha256": actual,
            "license": asset.license,
            "source": asset.source,
        }

    license_text, source_text = _FFMPEG_ORIGIN_TEXT.get(
        toolchain.ffmpeg_origin, _FFMPEG_ORIGIN_TEXT["path"]
    )
    entries["ffmpeg"] = {
        "path": str(toolchain.ffmpeg),
        "sha256": sha256_of(toolchain.ffmpeg),
        "license": license_text,
        "source": source_text,
    }

    target = Path(target_dir)
    target.mkdir(parents=True, exist_ok=True)
    config = target / CONFIG_FILENAME
    config.write_text(
        json.dumps(entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return config


def _probe(
    argv: list[str], cwd: Path | None = None, env: dict[str, str] | None = None
) -> tuple[int, str, str]:
    """跑一次探测命令，返回 (退出码, stdout, stderr)。"""
    environment = dict(env) if env is not None else dict(os.environ)
    environment.setdefault("PYTHONIOENCODING", "utf-8")
    try:
        completed = subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_PROBE_TIMEOUT_SECONDS,
            check=False,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", f"{type(exc).__name__}: {exc}"
    return completed.returncode, completed.stdout or "", completed.stderr or ""


def _skill_version(toolchain: Toolchain) -> str | None:
    """从 SKILL.md 的 front matter 里读 metadata.version。"""
    skill_md = toolchain.skill_root / SKILL_MD_RELATIVE
    try:
        head = skill_md.read_text(encoding="utf-8")[:4000]
    except OSError:
        return None
    match = re.search(r'^\s*version:\s*"?([0-9][^"\s]*)"?\s*$', head, re.MULTILINE)
    return match.group(1) if match else None


def doctor(
    toolchain: Toolchain | None = None, workdir: Path | None = None
) -> tuple[bool, list[ToolchainCheck]]:
    """核对渲染链：清单哈希、注入的 NumPy、music-skill 版本与 studio.py 自检。

    返回 (是否可用, 逐项结论)。只有 ``fatal`` 的项决定整体结论；music-skill 版本漂移只告警，
    因为它影响的是"渲染结果是否与验证时一致"，而不是"能不能渲染"。

    :raises MissingAssetsError: 模型/运行时资产没下载——调用方要把它当成"提示用户去下载"，
        而不是"渲染链坏了"。
    """
    checks: list[ToolchainCheck] = []
    try:
        resolved = toolchain or resolve_toolchain()
    except MissingAssetsError:
        raise
    except ToolchainError as exc:
        return False, [ToolchainCheck("resolve", False, str(exc))]

    target = Path(workdir) if workdir else Path(utils.storage_dir("score_synth", create=True))
    try:
        config = build_config(resolved, target)
    except ToolchainError as exc:
        checks.append(ToolchainCheck("pinned_hashes", False, str(exc)))
        return False, checks
    checks.append(
        ToolchainCheck(
            "pinned_hashes",
            True,
            f"FluidSynth 与音色库的 SHA-256 与清单一致，FFmpeg 已记录实际哈希（{resolved.ffmpeg_origin}）；配置 {config}",
        )
    )

    # NumPy 必须真的来自 runtime 目录包：注入失败时解释器会退回主程序环境里的 NumPy，
    # 那样渲染出来的采样就与验证时不是同一套，所以这一项是致命的。
    code, out, err = _probe(
        [
            str(resolved.python),
            "-c",
            "import numpy; print(numpy.__version__); print(numpy.__file__)",
        ],
        env=resolved.env(),
    )
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    numpy_version = lines[0] if len(lines) >= 1 else ""
    numpy_file = lines[1] if len(lines) >= 2 else ""
    injected = bool(numpy_file) and Path(numpy_file).is_relative_to(resolved.numpy_dir)
    if code != 0:
        checks.append(
            ToolchainCheck(
                "numpy",
                False,
                f"注入的 NumPy 目录包无法导入（{resolved.numpy_dir}）：{err.strip() or out.strip()}",
            )
        )
    else:
        checks.append(
            ToolchainCheck(
                "numpy",
                numpy_version == NUMPY_VERSION and injected,
                f"NumPy {numpy_version or '未知'}（清单 {NUMPY_VERSION}），来自 {numpy_file or '未知'}",
            )
        )

    version = _skill_version(resolved)
    checks.append(
        ToolchainCheck(
            "music_skill_version",
            version == MUSIC_SKILL_VERSION,
            f"music-skill {version or '未知'}（清单 {MUSIC_SKILL_VERSION}）",
            fatal=False,
        )
    )

    code, out, err = _probe(
        [str(resolved.python), str(resolved.studio), "doctor", "--config", str(config)],
        env=resolved.env(),
    )
    detail = (out.strip() or err.strip()).replace("\n", " | ")
    checks.append(
        ToolchainCheck(
            "studio_doctor",
            code == 0 and "PASS" in out,
            detail or f"退出码 {code}",
        )
    )

    return all(check.ok for check in checks if check.fatal), checks
