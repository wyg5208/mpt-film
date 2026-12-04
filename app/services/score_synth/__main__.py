"""命令行入口：``python -m app.services.score_synth <命令>``。

三个命令：

* ``doctor``   核对渲染链是否与清单一致；
* ``render``   按一份规格 JSON 渲染并自动验收；
* ``selftest`` 渲染内置样例 ``examples/tide_runner.json``，用来验证整条链在本机可用。

输出都是 JSON（UTF-8），方便被 WebUI、API 或脚本直接解析。退出码：

* 0 —— 数值验收通过（``doctor`` 为渲染链可用）；
* 1 —— 数值验收不过；
* 2 —— 渲染链本身不可用或规格非法；
* 3 —— **模型/运行时资产没下载**：输出里带"下哪个包、放到哪个目录、期望的 SHA-256"，
  用户把包放到 ``opensources/music-skill/runtime/`` 之后重试即可。

数值验收通过不代表配乐好听：结果里的 ``audition_required`` 恒为 ``true``。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .acceptance import AcceptanceLimitsError
from .pipeline import ScoreSynthError, render_score
from .spec import ScoreSpecError
from .toolchain import MissingAssetsError, ToolchainError, doctor

EXAMPLES_DIR = Path(__file__).resolve().parent / "examples"
SELFTEST_SPEC = EXAMPLES_DIR / "tide_runner.json"


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _limits_from(value: str | None) -> dict[str, Any] | None:
    """``--limits`` 接受一段 JSON 对象，或一个 JSON 文件路径。"""
    if not value:
        return None
    candidate = Path(value)
    text = candidate.read_text(encoding="utf-8-sig") if candidate.is_file() else value
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ScoreSpecError(f"--limits 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ScoreSpecError("--limits 必须是 JSON 对象")
    return data


def _add_render_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--draft", action="store_true", help="草稿渲染（不出 master.flac 与 preview.mp3）")
    parser.add_argument("--jobs", type=int, default=None, help="同时渲染的声部数")
    parser.add_argument("--workdir", default=None, help="job 目录的父目录（默认 <storage>/score_synth/jobs）")
    parser.add_argument("--cache", default=None, help="分轨合成缓存目录（默认 <storage>/score_synth/cache）")
    parser.add_argument("--limits", default=None, help="覆盖验收门槛：JSON 对象或 JSON 文件路径")


def _run_render(args: argparse.Namespace, spec: Any) -> int:
    result = render_score(
        spec,
        workdir=args.workdir,
        draft=args.draft,
        jobs=args.jobs,
        cache_dir=args.cache,
        limits=_limits_from(args.limits),
    )
    _emit(result.as_dict())
    return 0 if result.ok else 1


def _command_doctor(args: argparse.Namespace) -> int:
    try:
        ok, checks = doctor(workdir=Path(args.workdir) if args.workdir else None)
    except MissingAssetsError as exc:
        # 资产没下载不是"渲染链坏了"：把下载指引原样交给用户，退出码 3。
        payload = exc.as_dict()
        payload["ok"] = False
        payload["checks"] = [
            {
                "name": "assets",
                "ok": False,
                "fatal": True,
                "detail": "；".join(entry["reason"] for entry in exc.missing),
            }
        ]
        _emit(payload)
        return 3
    _emit(
        {
            "ok": ok,
            "checks": [
                {"name": check.name, "ok": check.ok, "fatal": check.fatal, "detail": check.detail}
                for check in checks
            ],
        }
    )
    return 0 if ok else 1


def _command_render(args: argparse.Namespace) -> int:
    return _run_render(args, Path(args.spec))


def _command_selftest(args: argparse.Namespace) -> int:
    if not SELFTEST_SPEC.is_file():
        raise ScoreSynthError(f"内置样例缺失：{SELFTEST_SPEC}")
    return _run_render(args, SELFTEST_SPEC)


def _relax_stream(stream: Any) -> None:
    """沿用终端自己的编码，只把"编码不了就抛异常"换成"编码不了就转义"。

    不要强行改成 UTF-8：Windows 中文终端通常是 cp936，强行写 UTF-8 会让中文在控制台里
    变成乱码（loguru 写的是同一个流对象，也会跟着乱）。JSON 仍然是合法文本，脚本照样能解析。
    """
    try:
        stream.reconfigure(errors="backslashreplace")
    except (AttributeError, ValueError):
        pass


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        _relax_stream(stream)

    parser = argparse.ArgumentParser(prog="python -m app.services.score_synth", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    doctor_parser = sub.add_parser("doctor", help="核对渲染链是否与清单一致")
    doctor_parser.add_argument("--workdir", default=None, help="物化渲染器配置的目录")
    doctor_parser.set_defaults(handler=_command_doctor)

    render_parser = sub.add_parser("render", help="按规格 JSON 渲染并自动验收")
    render_parser.add_argument("--spec", required=True, help="乐谱规格 JSON 文件")
    _add_render_options(render_parser)
    render_parser.set_defaults(handler=_command_render)

    selftest_parser = sub.add_parser("selftest", help="渲染内置样例，验证整条链可用")
    _add_render_options(selftest_parser)
    selftest_parser.set_defaults(handler=_command_selftest)

    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except MissingAssetsError as exc:
        # 必须排在 ToolchainError 前面：它是它的子类，而这里要给用户下载指引而不是故障堆。
        print(json.dumps(exc.as_dict(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 3
    except (ScoreSpecError, ScoreSynthError, ToolchainError, AcceptanceLimitsError) as exc:
        print(json.dumps({"error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
