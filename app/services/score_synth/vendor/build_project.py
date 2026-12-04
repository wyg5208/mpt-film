"""把规范化 spec 翻译成 music-skill 的工程文件（在隔离解释器里运行）。

这个脚本由 :mod:`app.services.score_synth.pipeline` 用**渲染链自己的解释器**拉起，
只依赖 music-skill 与标准库：它不 import ``app``，主程序的依赖树（MoviePy 等）也不会
进入这里。music-skill 把 NumPy 钉在 2.1.2，音色库就是用这个版本构建的，隔离执行才能
保证每次渲染出同一套采样。

用法::

    python build_project.py --spec spec.json --out song.json \
        --scripts <skill_root>/skills/music-production/scripts \
        --config <渲染器配置>

成功时在 stdout 打一行 JSON 摘要；失败时在 stderr 打 ``ERROR: <类型>: <消息>`` 并以 1
退出。工程文件写不出来时不会留下半份 ``song.json``：先写临时文件再原子替换。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path


def _fail(message: str) -> None:
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(1)


def _build(spec: dict, scripts: Path, config: Path, out: Path) -> dict:
    # 只把 music-skill 的脚本目录放进导入路径；本脚本所在目录留在后面，避免同名的本地
    # 文件遮住标准库（music-skill 的 compose.py 出于同样的理由清掉了自己的目录）。
    sys.path.insert(0, str(scripts))
    from musiclib import expression
    from musiclib.builder import Song

    fields = {}
    for key in ("brief", "plan", "style", "association", "loop", "authorship", "revision_history", "performance"):
        value = spec.get(key)
        if value is not None:
            fields[key] = value

    meters = spec.get("meters")
    song = Song(
        spec["title"],
        bars=spec["bars"],
        tempo=spec["tempo"],
        meter=tuple(spec["meter"]),
        tail_seconds=spec["tail_seconds"],
        config=config,
        meters=[(bar, tuple(meter)) for bar, meter in meters] if meters else None,
        **fields,
    )

    for section in spec["sections"]:
        song.section(section["id"], section["bars"], intent=section.get("intent"))

    for entry in spec["harmony"]:
        song.harmony(entry["bar"], entry["beat"], entry["symbol"])

    for track in spec["tracks"]:
        part = song.part(
            track["id"],
            track["role"],
            instrument=track.get("instrument"),
            engine=track.get("engine"),
            keys=track.get("keys"),
            mix=track.get("mix"),
            performance=track.get("performance"),
            **track.get("fields", {}),
        )
        for note in track["notes"]:
            kind = note["kind"]
            common = {"velocity": note["velocity"]}
            for key in ("gate", "timing_ms"):
                if key in note:
                    common[key] = note[key]
            extra = dict(note.get("fields") or {})
            if kind == "pitch":
                if "id" in note:
                    common["id"] = note["id"]
                part.note(note["bar"], note["beat"], note["pitch"], note["beats"], **common, **extra)
            elif kind == "pitches":
                part.chord(note["bar"], note["beat"], note["pitches"], note["beats"], **common, **extra)
            elif kind == "string":
                part.fret(
                    note["bar"],
                    note["beat"],
                    note["string"],
                    note["fret"],
                    note["beats"],
                    mute=note.get("mute"),
                    **common,
                    **extra,
                )
            else:
                part.shape(
                    note["bar"],
                    note["beat"],
                    [tuple(pair) for pair in note["frets"]],
                    note["beats"],
                    mute=note.get("mute"),
                    **common,
                    **extra,
                )

    if spec.get("mix"):
        song.project["mix"].update(spec["mix"])

    for decision in spec["decisions"]:
        if decision.get("id"):
            song.answer(decision["id"], decision["text"])
        else:
            if not isinstance(song.project.get("decisions"), list):
                song.project["decisions"] = []
            song.project["decisions"].append(decision["text"])

    shape = spec.get("expression") or {}
    if shape.get("enabled"):
        expression.apply(
            song.project,
            overrides=shape.get("overrides") or None,
            seed=shape.get("seed", 1),
            drift=shape.get("drift", "notes"),
        )

    # builder 的 save 自己会先 validate 再落盘，并且只在一个还不存在的路径上写（job 目录
    # 是新建的，song.json 一定不在）。所以这里不需要临时文件：validate 不过就不会有文件
    # 留下来，下游步骤也就不会读到一份半成品工程。
    out.parent.mkdir(parents=True, exist_ok=True)
    summary = song.save(out)
    return {
        "song": str(out),
        "tracks": summary.get("tracks"),
        "notes": summary.get("notes"),
        "bars": summary.get("bars"),
        "seconds": summary.get("seconds"),
        "sections": summary.get("sections"),
        "warnings": summary.get("warnings") or [],
        "merged_hits": song.merged_hits,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="spec -> music-skill 工程文件")
    parser.add_argument("--spec", required=True, help="规范化的 spec JSON")
    parser.add_argument("--out", required=True, help="写出的工程文件（song.json）")
    parser.add_argument("--scripts", required=True, help="music-skill 的 scripts 目录")
    parser.add_argument("--config", required=True, help="渲染器配置（studio.py 用的那份）")
    args = parser.parse_args(argv)

    try:
        spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
        summary = _build(spec, Path(args.scripts), Path(args.config), Path(args.out))
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - 这里要把任何失败都变成一行可读的错误
        traceback.print_exc(file=sys.stderr)
        _fail(f"{type(exc).__name__}: {exc}")
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    raise SystemExit(main())
