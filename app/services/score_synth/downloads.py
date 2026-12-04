"""官网下载清单：内置配乐工具需要的模型与运行时资产。

分发的边界是这样划的：

* **随主程序走**——music-skill 的脚本与文档（``opensources/music-skill/skill/``，已纳入版本管理），
  加上主程序自己的 FFmpeg。代码不依赖任何外部下载就能"跑起来"，只是跑不出声音。
* **放官网供下载**——音色库、FluidSynth 与 NumPy 目录包。它们体积大（音色库 82 MB、NumPy 目录包
  57 MB）且与平台、Python 版本绑定，入库会把仓库撑大，还会给每个平台发一份用不上的二进制。

用户把包解压到 ``opensources/music-skill/runtime/`` 之后，内置音乐生成工具才可用。缺哪一项就在
入口处说清楚：**下哪个包、放到哪个目录、期望的文件与 SHA-256 是多少**，而不是让渲染跑到一半才炸。

清单只登记**已验证**的组合（win-x64 + cp311）。其它平台与 Python 版本如实报告"官网暂无已发布包"，
不印一个不存在的下载地址。下载地址的根路径默认是 :data:`DEFAULT_DOWNLOAD_BASE`（官网
https://changovideo.com 的媒体域 ``media.changovideo.com`` 下的 ``/score-synth``；实测官网裸域下的
``/downloads/*`` 会落到站点自己的 404 页，所以不用它），可用环境变量 :data:`DOWNLOAD_BASE_ENV`
覆盖；把该变量设成空串表示"暂不提供下载地址"，提示里就如实写"下载地址未配置"。
"""

from __future__ import annotations

import os
import platform
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# 官网下载根地址。官网是 https://changovideo.com ，资产放在它的媒体域 media.changovideo.com
# （已核实绑定 R2 桶 changovideo-media）下的 /score-synth/；实际发布路径与此不同时，改这里或用
# 环境变量覆盖。不要用裸域下的 /downloads/*：实测那条路径返回站点自己的 404 页。
DOWNLOAD_BASE_ENV = "CHANGOFILM_SCORE_DOWNLOAD_BASE"
DEFAULT_DOWNLOAD_BASE = "https://media.changovideo.com/score-synth"

# 相对项目根目录的部署位置：skill/ 入库，runtime/ 由用户下载后解压。
HOME_RELATIVE = Path("opensources") / "music-skill"
SKILL_DIRNAME = "skill"
RUNTIME_DIRNAME = "runtime"

# 平台键与 Python 标签：资产按这两个维度决定"有没有包"。
PLATFORM_KEYS = ("win-x64", "macos-arm64", "macos-x64", "linux-x64")

# 启用内置音乐生成工具缺一不可的三项资产。
REQUIRED_KEYS = ("soundfont", "fluidsynth", "numpy")

# 资产缺失时用来称呼它的名字（此时还没有可用的 Asset 可以取标题）。
KEY_TITLES = {
    "soundfont": "音色库",
    "fluidsynth": "FluidSynth",
    "numpy": "NumPy 目录包",
}


@dataclass(frozen=True)
class Asset:
    """一项需要用户从官网下载的资产。

    ``expect`` 是解压后必须存在的文件（相对 ``runtime_root``），检测与校验都只看它：
    文件不在就是"没下载"，SHA-256 不符就是"下错了或损坏"。``sha256`` 为空表示这是一份目录包
    （NumPy），只能校验版本与能否导入，不能整目录哈希——不同平台的产物本来就不一样。

    ``archive_sha256`` / ``archive_size_bytes`` 是**压缩包本身**的校验值，印在下载指引里供用户
    下载后先核对再解压；它们与解压后的 ``sha256`` 是两回事。

    ``platforms`` / ``python_tags`` 圈定这份包适用的环境；两者都为空表示与平台无关。
    """

    key: str
    title: str
    archive: str
    extract_to: str
    expect: str
    sha256: str
    size_bytes: int
    license: str
    source: str
    platforms: tuple[str, ...] = ()
    python_tags: tuple[str, ...] = ()
    note: str = ""
    archive_sha256: str = ""
    archive_size_bytes: int = 0

    def applies(self, platform_key: str, python_tag: str) -> bool:
        """这份包是否适用于给定的平台与 Python 版本。"""
        if self.platforms and platform_key not in self.platforms:
            return False
        if self.python_tags and python_tag not in self.python_tags:
            return False
        return True

    def url(self, base: str | None = None) -> str | None:
        """下载地址；官网根地址没配置时返回 ``None``，调用方必须如实显示"未配置"。"""
        root = (base if base is not None else download_base()).rstrip("/")
        if not root:
            return None
        return f"{root}/{self.archive}"

    def expect_path(self, runtime_root: Path) -> Path:
        return Path(runtime_root) / self.expect

    def as_dict(self, runtime_root: Path, base: str | None = None) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "available": True,
            "archive": self.archive,
            "url": self.url(base),
            "archive_sha256": self.archive_sha256,
            "archive_size_bytes": self.archive_size_bytes,
            "extract_to": str(Path(runtime_root) / self.extract_to),
            "expect": str(self.expect_path(runtime_root)),
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "license": self.license,
            "source": self.source,
            "note": self.note,
        }


SOUNDFONT_ASSET = Asset(
    key="soundfont",
    title="MuseScore_General_HQ 音色库",
    archive="chango-score-soundfont-musescore-general-full.zip",
    extract_to="banks",
    expect="banks/MuseScore_General_Full.sf3",
    sha256="f9a37b36655f23e167c66ec91bef6097c8e99be29286219a54062919eb41aeae",
    size_bytes=85_967_114,
    license="MIT (MuseScore_General_HQ; parts public domain or CC0)",
    source=(
        "Debian musescore-general-soundfont 0.2.1-1, mirrors.aliyun.com/debian; "
        "upstream MuseScore_General_HQ"
    ),
    platforms=(),
    note=(
        "音色库文件与平台无关，各平台共用同一份；SHA-256 在 win-x64 上核对过。"
        "压缩包根目录就是 MuseScore_General_Full.sf3，解压到 banks/ 即可。"
    ),
    archive_sha256="88b045dc0339effaae19082295acdc4123932ab59597124545777d70ad9bcc75",
    archive_size_bytes=78_982_987,
)

FLUIDSYNTH_ASSET = Asset(
    key="fluidsynth",
    title="FluidSynth 2.6.3（win10-x64 官方构建）",
    archive="chango-score-fluidsynth-2.6.3-win-x64.zip",
    extract_to="fs",
    expect="fs/fluidsynth-v2.6.3-win10-x64-cpp11/bin/fluidsynth.exe",
    sha256="a5b9510d73140a31d7d8126858e34151630341f7d38f79b984395c106fba8430",
    size_bytes=230_912,
    license="LGPL-2.1-or-later (FluidSynth 2.6.3 official win10-x64 build)",
    source=(
        "https://github.com/FluidSynth/fluidsynth/releases/download/v2.6.3/"
        "fluidsynth-v2.6.3-win10-x64-cpp11.zip"
    ),
    platforms=("win-x64",),
    note=(
        "压缩包根目录就是 fluidsynth-v2.6.3-win10-x64-cpp11/，解压到 fs/ 时保留这一层目录。"
    ),
    archive_sha256="d7b6f61ecae6e08f602aeaca4822211f0fc30b67f07f54a84b2d59b4cb1fc5b3",
    archive_size_bytes=2_731_320,
)

NUMPY_ASSET = Asset(
    key="numpy",
    title="NumPy 2.1.2 目录包（cp311 / win-x64）",
    archive="chango-score-numpy-2.1.2-cp311-win-x64.zip",
    extract_to="numpy",
    expect="numpy/numpy/version.py",
    sha256="",
    size_bytes=0,
    license="BSD-3-Clause (NumPy 2.1.2; bundled OpenBLAS under BSD-3-Clause)",
    source="https://pypi.org/project/numpy/2.1.2/ （cp311-win_amd64 wheel 解包后的目录）",
    platforms=("win-x64",),
    python_tags=("cp311",),
    note=(
        "目录包通过 PYTHONPATH 注入渲染子进程，不装进主程序环境；"
        "它必须与主程序解释器的 Python 版本一致，否则导入会直接失败。"
        "压缩包根目录是 numpy/、numpy.libs/、numpy-2.1.2.dist-info/ 三个条目，解压到 numpy/ 即可。"
    ),
    archive_sha256="af7afbc43070a094675a1e5c9be3b9af4c191a982c1a0e2ce9671d957879cfe4",
    archive_size_bytes=17_424_442,
)

ASSETS: tuple[Asset, ...] = (SOUNDFONT_ASSET, FLUIDSYNTH_ASSET, NUMPY_ASSET)


def platform_key() -> str:
    """当前进程的平台键，例如 ``win-x64``；识别不出的架构原样拼出来，由清单去判断有没有包。"""
    machine = (platform.machine() or "").lower()
    if sys.platform.startswith("win"):
        system = "win"
    elif sys.platform == "darwin":
        system = "macos"
    else:
        system = "linux"
    if machine in ("arm64", "aarch64"):
        arch = "arm64"
    elif machine in ("x86_64", "amd64", "x64"):
        arch = "x64"
    else:
        arch = machine or "unknown"
    return f"{system}-{arch}"


def python_tag() -> str:
    """当前解释器的 CPython 标签，例如 ``cp311``。"""
    return f"cp{sys.version_info.major}{sys.version_info.minor}"


def download_base() -> str:
    """官网下载根地址。

    环境变量 :data:`DOWNLOAD_BASE_ENV` 优先；**显式设成空串**表示"暂不提供下载地址"，提示里会如实
    写"下载地址未配置"；没设这个变量时用 :data:`DEFAULT_DOWNLOAD_BASE`。
    """
    if DOWNLOAD_BASE_ENV in os.environ:
        return os.environ[DOWNLOAD_BASE_ENV].strip().rstrip("/")
    return DEFAULT_DOWNLOAD_BASE


def select(key: str, platform_: str | None = None, tag: str | None = None) -> Asset | None:
    """返回适用于本环境的 ``key`` 资产；官网没有对应包时返回 ``None``。"""
    platform_ = platform_ or platform_key()
    tag = tag or python_tag()
    for asset in ASSETS:
        if asset.key == key and asset.applies(platform_, tag):
            return asset
    return None


def verified_combinations(key: str) -> list[str]:
    """清单上 ``key`` 已验证的环境组合，给"暂无包"的消息用。"""
    return [
        " / ".join(filter(None, ("+".join(asset.platforms) or "任意平台", "+".join(asset.python_tags))))
        for asset in ASSETS
        if asset.key == key
    ]


def describe_missing(
    key: str,
    runtime_root: Path,
    *,
    reason: str,
    platform_: str | None = None,
    tag: str | None = None,
    base: str | None = None,
) -> dict[str, Any]:
    """把"缺这一项"写成结构化的一条，供 CLI 与 API 直接输出。

    官网没有本环境的包时 ``available`` 为假、``url`` 为空，并写明已验证的组合——宁可让用户
    知道"这个平台还没发包"，也不要给一个下载不下来的地址。
    """
    platform_ = platform_ or platform_key()
    tag = tag or python_tag()
    asset = select(key, platform_, tag)
    if asset is None:
        return {
            "key": key,
            "title": KEY_TITLES.get(key, key),
            "available": False,
            "archive": None,
            "url": None,
            "archive_sha256": "",
            "archive_size_bytes": 0,
            "extract_to": None,
            "expect": None,
            "sha256": "",
            "size_bytes": 0,
            "license": "",
            "source": "",
            "note": "",
            "reason": (
                f"官网暂无 {platform_} / {tag} 的 {KEY_TITLES.get(key, key)} 包"
                f"（已验证：{'；'.join(verified_combinations(key)) or '无'}）。{reason}"
            ),
        }
    entry = asset.as_dict(runtime_root, base)
    entry["reason"] = reason
    return entry


def guidance_text(entries: list[dict[str, Any]] | tuple[dict[str, Any], ...], runtime_root: Path) -> str:
    """把结构化清单写成给人看的一段中文指引。"""
    base = download_base()
    lines = [
        "内置音乐生成工具还不能用：缺少以下模型/运行时资产。",
        f"请从官网下载后解压到目录：{runtime_root}",
        "",
    ]
    for index, entry in enumerate(entries, start=1):
        lines.append(f"{index}) {entry['title']}（{entry['key']}）")
        if not entry.get("available"):
            lines.append(f"   {entry['reason']}")
            continue
        url = entry.get("url")
        lines.append(
            f"   下载：{url}"
            if url
            else f"   下载：下载地址未配置（请设置 {DOWNLOAD_BASE_ENV} 为官网下载根地址）"
        )
        lines.append(f"   解压到：{entry['extract_to']}")
        archive_size = entry.get("archive_size_bytes") or 0
        if entry.get("archive_sha256"):
            lines.append(
                f"   压缩包：{archive_size:,} 字节，SHA-256 {entry['archive_sha256']}"
            )
        size = entry.get("size_bytes") or 0
        size_text = f"（{size:,} 字节）" if size else ""
        lines.append(f"   期望文件：{entry['expect']}{size_text}")
        if entry.get("sha256"):
            lines.append(f"   SHA-256：{entry['sha256']}")
        lines.append(f"   许可：{entry['license']}")
        if entry.get("note"):
            lines.append(f"   说明：{entry['note']}")
        if entry.get("reason"):
            lines.append(f"   原因：{entry['reason']}")
    lines.append("")
    lines.append(
        "代码、脚本与文档随主程序分发，不需要下载；只有上面这些模型与运行时资产需要用户自己放到该目录。"
    )
    if not base:
        lines.append(f"（当前 {DOWNLOAD_BASE_ENV} 被设成空串，因此没有打印具体下载地址。）")
    return "\n".join(lines)
