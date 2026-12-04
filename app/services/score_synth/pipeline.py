"""一键渲染：规格 → 工程文件 → 校验 → 审谱 → 渲染 → 分析 → 自动验收。

调用方只需要给一份乐谱规格（:mod:`app.services.score_synth.spec` 描述的 JSON 数据），
渲染器配置、音色库、FluidSynth 与解释器全部由 :mod:`app.services.score_synth.toolchain` 钉死，
不需要传 ``--config``。每次调用新建一个 job 目录，**从不覆盖**已有产物。

渲染一律通过子进程跑：解释器就是主程序自己的，music-skill 钉的 NumPy 2.1.2 靠 ``PYTHONPATH``
注入（见 :meth:`app.services.score_synth.toolchain.Toolchain.env`）。主进程既不会被污染，也不会
因为主进程装了别的 NumPy 而渲染出另一套采样。

一次调用的步骤与产物::

    <job>/spec.json                 规范化后的规格（留档，便于复现）
    <job>/score-synth-config.json   按清单物化的渲染器配置
    <job>/song.json                 music-skill 工程文件
    <job>/review/score_review.json  审谱结论
    <job>/final/                    母带、分轨、MIDI、report.json、analysis.json

数值验收全过只说明技术指标到位；结果对象永远带 ``audition_required=True``。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from loguru import logger

from app.utils import utils

from .acceptance import DELIVERY_FILES, Acceptance, evaluate
from .spec import normalize_spec
from .toolchain import Toolchain, build_config, resolve_toolchain

_BUILD_SCRIPT = Path(__file__).resolve().parent / "vendor" / "build_project.py"

DEFAULT_TIMEOUTS: dict[str, int] = {
    "build": 300,
    "validate": 120,
    "review": 900,
    "render": 3600,
    "analyze": 900,
}


class ScoreSynthError(RuntimeError):
    """配乐渲染链在执行过程中失败（缺组件、子进程失败、报告缺失等）。"""


@dataclass(frozen=True)
class ScoreResult:
    """一次 :func:`render_score` 的全部结论与产物路径。"""

    ok: bool
    status: str
    job_dir: Path
    song_path: Path
    review_dir: Path
    render_dir: Path
    master_wav: Path
    master_flac: Path
    preview_mp3: Path
    validation: dict[str, Any]
    review: dict[str, Any]
    report: dict[str, Any]
    analysis: dict[str, Any]
    acceptance: Acceptance
    toolchain: dict[str, str]
    steps: tuple[dict[str, Any], ...] = ()
    audition_required: bool = True

    def as_dict(self) -> dict[str, Any]:
        """给 CLI 和 API 用的 JSON 友好视图；完整报告仍在磁盘上。"""
        return {
            "ok": self.ok,
            "status": self.status,
            "audition_required": self.audition_required,
            "job_dir": str(self.job_dir),
            "song": str(self.song_path),
            "review_dir": str(self.review_dir),
            "render_dir": str(self.render_dir),
            "master_wav": str(self.master_wav),
            "master_flac": str(self.master_flac),
            "preview_mp3": str(self.preview_mp3),
            "toolchain": self.toolchain,
            "steps": list(self.steps),
            "validation": self.validation,
            "acceptance": self.acceptance.as_dict(),
            "report": {
                "status": self.report.get("status"),
                "draft": self.report.get("draft"),
                "runtime_seconds": self.report.get("runtime_seconds"),
                "checks": self.report.get("checks"),
                "master": self.report.get("master"),
                "mastering": self.report.get("mastering"),
                "mp3": self.report.get("mp3"),
                "direct_audio_listening_performed": self.report.get(
                    "direct_audio_listening_performed"
                ),
                "perceptual_quality": self.report.get("perceptual_quality"),
            },
            "analysis": {
                "sections": self.analysis.get("sections"),
                "lead_presence": self.analysis.get("lead_presence"),
                "reverb": self.analysis.get("reverb"),
                "warnings": self.analysis.get("warnings"),
                "master": self.analysis.get("master"),
                "note": self.analysis.get("note"),
            },
            "review": {
                "questions": self.review.get("questions"),
                "answered": self.review.get("answered"),
                "cannot_render": self.review.get("cannot_render"),
            },
        }


def _tail(text: str, lines: int = 25) -> str:
    """只保留输出的末尾几行：子进程可能把整份报告打到 stderr。"""
    stripped = (text or "").strip()
    if not stripped:
        return "（没有输出）"
    parts = stripped.splitlines()
    return "\n".join(parts[-lines:])


def _merge_timeouts(timeouts: dict[str, int] | None) -> dict[str, int]:
    merged = dict(DEFAULT_TIMEOUTS)
    if not timeouts:
        return merged
    unknown = sorted(set(timeouts) - set(DEFAULT_TIMEOUTS))
    if unknown:
        raise ScoreSynthError(
            f"不认识的超时项 {', '.join(unknown)}；可用：{', '.join(sorted(DEFAULT_TIMEOUTS))}"
        )
    for key, value in timeouts.items():
        merged[key] = int(value)
    return merged


def _new_job_dir(workdir: str | Path | None) -> Path:
    """新建一个从未用过的 job 目录；渲染链的每一步都要求输出目录是新的。"""
    base = (
        Path(workdir)
        if workdir
        else Path(utils.storage_dir("score_synth/jobs", create=True))
    )
    base.mkdir(parents=True, exist_ok=True)
    job = base / f"job-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:8]}"
    job.mkdir()
    return job


def _run(
    argv: list[str], *, step: str, timeout: int, env: dict[str, str] | None = None
) -> tuple[int, str, str, float]:
    """跑一步子进程，返回 (退出码, stdout, stderr, 耗时秒)。

    ``env`` 由渲染链给出：它带着注入的 NumPy 目录包，子进程因此看到的是钉死的 2.1.2。
    """
    environment = dict(env) if env is not None else dict(os.environ)
    environment["PYTHONIOENCODING"] = "utf-8"
    extra: dict[str, Any] = {}
    if os.name == "nt":
        # Windows 上不要为每次渲染弹一个控制台窗口（WebUI/API 场景）。
        extra["creationflags"] = subprocess.CREATE_NO_WINDOW
    started = time.monotonic()
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            env=environment,
            **extra,
        )
    except subprocess.TimeoutExpired as exc:
        raise ScoreSynthError(f"{step} 超时（{timeout} 秒）") from exc
    except OSError as exc:
        raise ScoreSynthError(f"{step} 无法启动：{exc}") from exc
    seconds = round(time.monotonic() - started, 2)
    return completed.returncode, completed.stdout or "", completed.stderr or "", seconds


def _read_json(path: Path, what: str) -> dict[str, Any]:
    if not path.is_file():
        raise ScoreSynthError(f"{what} 没有写出来：{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ScoreSynthError(f"{what} 读不出来（{path}）：{exc}") from exc
    if not isinstance(data, dict):
        raise ScoreSynthError(f"{what} 的顶层不是 JSON 对象：{path}")
    return data


def _json_from_output(text: str, what: str) -> dict[str, Any]:
    """从子进程输出里取出 JSON 对象（validate 把摘要打在一行 JSON 里）。"""
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        raise ScoreSynthError(f"{what} 没有输出 JSON 摘要：{_tail(text)}")
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        raise ScoreSynthError(f"{what} 的摘要不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ScoreSynthError(f"{what} 的摘要不是 JSON 对象")
    return data


def render_score(
    spec: Any,
    *,
    workdir: str | Path | None = None,
    draft: bool = False,
    jobs: int | None = None,
    cache_dir: str | Path | None = None,
    limits: dict[str, Any] | None = None,
    timeouts: dict[str, int] | None = None,
    toolchain: Toolchain | None = None,
) -> ScoreResult:
    """按规格渲染一段配乐，并自动验收。

    :param spec: 乐谱规格（dict 或 JSON 文件路径），见 :mod:`app.services.score_synth.spec`。
    :param workdir: job 目录的父目录；默认 ``<storage>/score_synth/jobs``。
    :param draft: 草稿渲染（不出 ``master.flac`` 与 ``preview.mp3``），用于反复改谱。
    :param jobs: 同时渲染的声部数；默认交给渲染链自己按处理器与内存决定。
    :param cache_dir: 分轨合成缓存；默认 ``<storage>/score_synth/cache``，可跨 job 复用。
    :param limits: 覆盖 :data:`app.services.score_synth.acceptance.DEFAULT_LIMITS` 里的门槛。
    :param timeouts: 覆盖 :data:`DEFAULT_TIMEOUTS` 里各步骤的超时秒数。
    :param toolchain: 显式指定渲染链；默认按 :func:`resolve_toolchain` 解析。

    :raises ScoreSynthError: 渲染链不可用或某一步失败。
    :raises app.services.score_synth.toolchain.MissingAssetsError: 模型/运行时资产没下载。
    """
    normalized = normalize_spec(spec)
    resolved = toolchain or resolve_toolchain()
    resolved_timeouts = _merge_timeouts(timeouts)
    job_dir = _new_job_dir(workdir)
    logger.info(f"score_synth: job={job_dir} layout={resolved.layout} draft={draft}")

    config = build_config(resolved, job_dir)
    spec_path = job_dir / "spec.json"
    spec_path.write_text(
        json.dumps(normalized, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    song_path = job_dir / "song.json"
    review_dir = job_dir / "review"
    render_dir = job_dir / "final"
    scripts = resolved.studio.parent
    python = str(resolved.python)
    studio = str(resolved.studio)
    env = resolved.env()
    steps: list[dict[str, Any]] = []

    def record(step: str, seconds: float, code: int) -> None:
        steps.append({"step": step, "seconds": seconds, "returncode": code})

    # 1) 规格 -> 工程文件。失败时不会留下 song.json，下游步骤因此不会读到旧工程。
    code, out, err, seconds = _run(
        [
            python,
            str(_BUILD_SCRIPT),
            "--spec",
            str(spec_path),
            "--out",
            str(song_path),
            "--scripts",
            str(scripts),
            "--config",
            str(config),
        ],
        step="build",
        timeout=resolved_timeouts["build"],
        env=env,
    )
    record("build", seconds, code)
    if code != 0 or not song_path.is_file():
        raise ScoreSynthError(
            f"写工程文件失败（退出码 {code}）：\n{_tail(err or out)}"
        )

    # 2) 工程校验。schema 不过就不必往下走。
    code, out, err, seconds = _run(
        [python, studio, "validate", str(song_path)],
        step="validate",
        timeout=resolved_timeouts["validate"],
        env=env,
    )
    record("validate", seconds, code)
    if code != 0:
        raise ScoreSynthError(f"工程校验失败（退出码 {code}）：\n{_tail(err or out)}")
    validation = _json_from_output(out, "validate")

    # 3) 审谱。review 有未回答的问题时可能以非零退出，但仍然写出了 score_review.json：
    #    这种情况交给验收门槛去报，而不是当成渲染链故障。
    code, out, err, seconds = _run(
        [
            python,
            studio,
            "review",
            str(song_path),
            "--output",
            str(review_dir),
            "--config",
            str(config),
        ],
        step="review",
        timeout=resolved_timeouts["review"],
        env=env,
    )
    record("review", seconds, code)
    review = _read_json(review_dir / "score_review.json", "审谱报告")

    # 4) 渲染。共享缓存按依赖哈希键控，同一份分轨在多次 job 之间复用。
    cache = (
        Path(cache_dir)
        if cache_dir
        else Path(utils.storage_dir("score_synth/cache", create=True))
    )
    cache.mkdir(parents=True, exist_ok=True)
    render_argv = [
        python,
        studio,
        "render",
        str(song_path),
        "--output",
        str(render_dir),
        "--config",
        str(config),
        "--cache",
        str(cache),
    ]
    if jobs is not None:
        render_argv += ["--jobs", str(int(jobs))]
    if draft:
        render_argv.append("--draft")
    code, out, err, seconds = _run(
        render_argv, step="render", timeout=resolved_timeouts["render"], env=env
    )
    record("render", seconds, code)
    report = _read_json(render_dir / "report.json", "渲染报告")
    if code != 0:
        logger.warning(
            f"score_synth: render 以退出码 {code} 结束，但写出了 report.json；"
            f"交给验收门槛判定。输出尾部：{_tail(err or out, 5)}"
        )

    # 5) 分析成品。
    analysis_path = render_dir / "analysis.json"
    code, out, err, seconds = _run(
        [
            python,
            studio,
            "analyze",
            str(render_dir),
            "--output",
            str(analysis_path),
        ],
        step="analyze",
        timeout=resolved_timeouts["analyze"],
        env=env,
    )
    record("analyze", seconds, code)
    analysis = _read_json(analysis_path, "分析报告")

    delivery = {name: (render_dir / name).is_file() for name in DELIVERY_FILES}
    verdict = evaluate(
        validation,
        review,
        report,
        analysis,
        limits=limits,
        draft=draft,
        delivery=delivery,
    )
    status = str(report.get("status") or "")
    if verdict.passed:
        logger.info(f"score_synth: 数值验收通过（{status}）；仍需人工试听 {render_dir}")
    else:
        logger.warning(
            "score_synth: 数值验收未通过："
            + "；".join(gate.name for gate in verdict.failures)
        )

    return ScoreResult(
        ok=verdict.passed,
        status=status,
        job_dir=job_dir,
        song_path=song_path,
        review_dir=review_dir,
        render_dir=render_dir,
        master_wav=render_dir / "master.wav",
        master_flac=render_dir / "master.flac",
        preview_mp3=render_dir / "preview.mp3",
        validation=validation,
        review=review,
        report=report,
        analysis=analysis,
        acceptance=verdict,
        toolchain=resolved.describe(),
        steps=tuple(steps),
        audition_required=True,
    )
