import json
import math
import os
import re
import socket
import tempfile
import threading
import time
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from functools import partial
from os import path
from uuid import uuid4

from loguru import logger

from app.config import config
from app.models import const
from app.models.schema import (
    PLAN_DURATION_TOLERANCE,
    ScriptPlan,
    VideoConcatMode,
    VideoParams,
)
from app.services import bgm as bgm_service
from app.services import (
    codex_image,
    codex_oauth,
    comfy_local,
    determinism,
    dialogue_timeline,
    elevenlabs_music,
    generation_progress,
    infistar_video,
    jalapeno_video,
    keyframe_chain,
    llm,
    loomloom,
    material,
    metaso_minimax,
    muapi,
    ofox,
    plan_compiler,
    review,
    series_store,
    sonilo,
    source_failover,
    subtitle,
    task_artifacts,
    twelvelabs,
    video,
    volcengine_seedance,
    voice,
)
from app.services import upload_post
from app.services import social_auto_upload
from app.services import publish_history
from app.services import state as sm
from app.services.score_synth import bgm as score_synth_bgm
from app.services.score_synth import spec as score_synth_spec
from app.services.score_synth import status as score_synth_status
from app.utils import file_security, utils
from app.utils.subtitle_writer import staged_subtitle_file


# 发布请求最长可等待数分钟，不能继续占用视频生成任务的并发名额。
# 固定大小的线程池将发布吞吐限制在可控范围内，同时让视频产物生成后
# 立即进入完成状态。
_cross_post_executor = ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="changofilm-cross-post",
)
_cross_post_max_pending_tasks = max(
    1,
    int(config.app.get("upload_post_max_pending_tasks", 10)),
)
_cross_post_slots = threading.BoundedSemaphore(_cross_post_max_pending_tasks)
_cross_post_registry_lock = threading.RLock()
_cross_post_futures: dict[str, Future] = {}
_cross_post_process_owner = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex}"
_ACTIVE_CROSS_POST_STATES = {
    const.CROSS_POST_STATE_PENDING,
    const.CROSS_POST_STATE_PROCESSING,
}
_CROSS_POST_STATE_WRITE_ATTEMPTS = 3
_CROSS_POST_STATE_RETRY_DELAY_SECONDS = 0.1
# 发布队列面板展示的实时日志行数上限；sau 输出可能很长，只保留尾部。
_CROSS_POST_LOG_TAIL_LINES = 30
_CROSS_POST_LOG_WRITE_INTERVAL_SECONDS = 1.0
_TASK_FAILURE_STATE_WRITE_ATTEMPTS = 3
_TASK_FAILURE_STATE_RETRY_DELAY_SECONDS = 0.1
_LOOMLOOM_STATE_WRITE_ATTEMPTS = 3
_LOOMLOOM_STATE_RETRY_DELAY_SECONDS = 0.1
_INTERRUPTED_CROSS_POST_ERROR = (
    "cross-posting was interrupted before the process completed"
)
# Map upload-post platform ids to the social platform names llm.py accepts.
_CROSS_POST_SOCIAL_PLATFORMS = {
    "tiktok": "tiktok",
    "instagram": "instagram_reels",
    "facebook": "facebook_reels",
    # 国内通道（social-auto-upload）：平台 id 与 llm.py 规格表同名。
    "douyin": "douyin",
    "tencent": "tencent",
    "xiaohongshu": "xiaohongshu",
    "bilibili": "bilibili",
    "kuaishou": "kuaishou",
    "weibo": "weibo",
    "baijiahao": "baijiahao",
}
# 视频配乐服务只需实现 ``is_enabled`` 和 ``generate_bgm``。供应商差异集中在
# 文件扩展名、领域异常和 WebUI 警告代码；任务编排、0 音量短路及失败降级
# 全部复用同一路径，避免后续新增供应商时维护多份相似流程。
_VIDEO_MUSIC_PROVIDERS = {
    "sonilo": {
        "service": sonilo,
        "error_type": sonilo.SoniloError,
        "suffix": ".m4a",
        "warning_code": "sonilo_bgm_failed",
        "display_name": "Sonilo",
    },
    "elevenlabs": {
        "service": elevenlabs_music,
        "error_type": elevenlabs_music.ElevenLabsMusicError,
        "suffix": ".mp3",
        "warning_code": "elevenlabs_bgm_failed",
        "display_name": "ElevenLabs",
    },
    "score_synth": {
        "service": score_synth_bgm,
        "error_type": score_synth_bgm.ScoreSynthBgmError,
        "suffix": ".wav",
        "warning_code": "score_synth_bgm_failed",
        "display_name": "Built-in Offline Score",
    },
}


_SUPPORTED_VIDEO_SOURCES = frozenset({
    "pexels", "pixabay", "coverr", "local", "wavespeed",
    "volcengine_seedance", "ofox", "metaso_minimax", "muapi",
    "loomloom", "openai_image", "codex_image", "infistar", "jalapeno",
    "pexels_image", "pixabay_image",
})


def _get_video_music_prompt(params: VideoParams) -> str:
    """
    读取当前视频配乐供应商实际使用的提示词。

    新任务统一使用供应商无关字段；旧 Sonilo CLI 参数和历史任务仍可能只有
    ``sonilo_bgm_prompt``，因此仅在 Sonilo 通用字段为空时读取旧字段。
    """
    prompt = str(params.video_music_prompt or "").strip()
    if params.bgm_type == "sonilo" and not prompt:
        prompt = str(params.sonilo_bgm_prompt or "").strip()
    return prompt


def _score_spec_of(params: VideoParams):
    """任务携带的乐谱规格。

    内置离线配乐要的是一份乐谱规格而不是提示词。创作面板尚未提供该字段时为空，
    调用方必须据此判定该来源本次不可用，绝不拿内置示例规格冒充用户的选择。
    """
    return getattr(params, "score_spec", None)


def _music_source_blocker(source_id: str, params: VideoParams) -> str:
    """返回该配乐来源本次不可用的原因；空串表示可以尝试生成。

    只做不计费的前置判断：本地就绪（Key / 离线资产）、任务是否带乐谱规格，以及
    供应商自带的不计费账号检查。运行期失败仍由生成阶段按同一顺序逐个尝试。
    """
    provider = _VIDEO_MUSIC_PROVIDERS[source_id]
    service = provider["service"]
    display_name = provider["display_name"]
    if source_id == "score_synth":
        status = score_synth_status.probe()
        if not status.get("ready"):
            # 资产没下载到位时，把"缺什么、去哪下、放到哪"原样交给用户，不代下载。
            summary = str(status.get("summary") or "内置离线配乐资产未到位")
            guidance = str(status.get("guidance") or "").strip()
            return f"{summary}\n{guidance}" if guidance else summary
        spec_value = _score_spec_of(params)
        if not spec_value:
            return "内置离线配乐需要一份乐谱规格，当前任务没有提供"
        try:
            score_synth_spec.normalize_spec(score_synth_spec.coerce_spec(spec_value))
        except score_synth_spec.ScoreSpecError as exc:
            # 规格不合法必须在昂贵步骤前说清楚，并指出出错字段路径（ScoreSpecError 自带）。
            return f"内置离线配乐的乐谱规格不合法：{exc}"
        return ""
    if not service.is_enabled():
        return f"{display_name} background music requires an API key"
    validate_access = getattr(service, "validate_generation_access", None)
    if callable(validate_access):
        try:
            validate_access()
        except provider["error_type"] as exc:
            return str(exc)
    return ""


def _record_score_fit(warnings: list, video_index: int, report) -> None:
    """把内置离线配乐的时长对齐结论写进任务警告。

    配乐交给混音后不循环，所以按视频实际时长改写了小节数；截断丢内容、延长是重复
    整曲，都不是用户写的那份规格，必须如实告诉用户。没改写时不打扰。
    """
    if not report.changed:
        return
    warnings.append({
        "code": "score_synth_bgm_fitted",
        "video_index": video_index,
        "action": report.action,
        "original_bars": report.original_bars,
        "fitted_bars": report.fitted_bars,
        "target_seconds": round(report.target_seconds, 2),
        "fitted_seconds": round(report.fitted_seconds, 2),
        "facts": list(report.facts),
    })


def is_task_busy(task: dict | None) -> bool:
    """判断任务是否仍在生成或发布，供所有删除入口复用。"""
    if not task:
        return False

    state = task.get("state")
    try:
        state = int(state)
    except (TypeError, ValueError):
        # The function's own docstring promises to treat unparseable
        # states as busy, so the delete API keeps a task that we
        # cannot reason about. Returning False here would let
        # delete_video() cancel a task that is still running or
        # cross-posting whenever an older Redis snapshot or a
        # legacy call site stored the state as a string.
        return True

    # 视频生成和跨平台发布都可能继续读取任务目录。统一视为忙碌状态，
    # 可以避免 API 与 WebUI 分别维护规则后出现一个允许删除、另一个禁止
    # 删除的不一致行为。
    return (
        state == const.TASK_STATE_PROCESSING
        or task.get("cross_post_state") in _ACTIVE_CROSS_POST_STATES
    )


def _register_cross_post_future(task_id: str, future: Future) -> None:
    """登记当前进程持有的发布 Future，供启动恢复和测试判断真实运行状态。"""
    with _cross_post_registry_lock:
        _cross_post_futures[task_id] = future


def _unregister_cross_post_future(task_id: str, future: Future | None = None) -> None:
    """仅移除匹配的 Future，避免旧回调误删同任务后续注册的新工作。"""
    with _cross_post_registry_lock:
        current = _cross_post_futures.get(task_id)
        if current is None or (future is not None and current is not future):
            return
        _cross_post_futures.pop(task_id, None)


def _is_cross_post_active_in_process(task_id: str) -> bool:
    """判断当前进程是否仍持有未结束的发布任务。"""
    with _cross_post_registry_lock:
        future = _cross_post_futures.get(task_id)
        return future is not None and not future.done()


def _is_windows_process_alive(process_id: int) -> bool:
    """通过只读 Win32 API 判断进程状态，避免用 os.kill 误终止进程。"""
    import ctypes

    process_query_limited_information = 0x1000
    still_active = 259
    error_access_denied = 5
    error_invalid_parameter = 87
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # ctypes 默认把未声明的返回值当作 32 位 int。Windows 64 位进程句柄可能
    # 因此被截断，必须显式声明 Win32 函数签名后再调用。
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    handle = kernel32.OpenProcess(
        process_query_limited_information,
        False,
        process_id,
    )
    if not handle:
        error_code = ctypes.get_last_error()
        if error_code == error_invalid_parameter:
            return False
        if error_code == error_access_denied:
            # 进程存在但当前用户无查询权限时，必须保守地视为存活，避免错误
            # 回收其它账户正在执行的发布任务。
            return True
        logger.warning(
            "failed to open cross-post owner process on Windows, "
            f"process_id: {process_id}, error_code: {error_code}"
        )
        return True

    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            error_code = ctypes.get_last_error()
            logger.warning(
                "failed to read cross-post owner process state on Windows, "
                f"process_id: {process_id}, error_code: {error_code}"
            )
            return True
        return exit_code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def _is_cross_post_owner_alive(owner: str | None) -> bool:
    """判断持久化发布任务的本机进程是否仍存在。"""
    if not owner:
        return False

    try:
        hostname, process_id_text, _ = owner.split(":", 2)
        process_id = int(process_id_text)
    except (TypeError, ValueError):
        logger.warning(f"invalid cross-post owner metadata: {owner}")
        return False

    # 无法可靠探测其它主机上的进程。共享 Redis 的多主机部署中必须保守地
    # 视为仍在运行，避免当前节点误删另一节点正在读取的视频文件。
    if hostname != socket.gethostname():
        return True

    # 当前进程内是否仍有真实发布工作，已经由 Future 注册表准确判断。运行到
    # 这里说明注册表中没有对应 Future，即使 owner 与当前进程完全一致，也应
    # 视为已中断；这可以覆盖终态写入持续失败、Future 已结束的场景。
    if process_id == os.getpid():
        return False

    # Windows 的 os.kill(pid, 0) 与 POSIX 语义不同，可能直接终止目标进程。
    # 使用只申请查询权限的 Win32 API，不向目标进程发送任何信号。
    if os.name == "nt":
        return _is_windows_process_alive(process_id)

    try:
        os.kill(process_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        logger.warning(
            f"failed to inspect cross-post owner process, owner: {owner}, error: {exc}"
        )
        return True
    return True


def _mark_task_failed(
    task_id: str,
    stage: str,
    error: str,
    details: dict | None = None,
) -> dict:
    """记录结构化失败信息，并保留任务失败前已经到达的进度。"""
    existing_task = None
    try:
        existing_task = sm.state.get_task(task_id)
    except Exception as exc:
        logger.warning(f"failed to read task state before failure update: {exc}")

    # 具体服务函数通常比编排层拥有更准确的错误原因。后续的空结果检查
    # 不能再用通用文案覆盖它，否则 API 调用方仍然只能看到模糊信息。
    if (
        existing_task
        and existing_task.get("state") == const.TASK_STATE_FAILED
        and existing_task.get("error")
    ):
        return existing_task

    message = str(error or "unknown task error").strip()
    progress = int((existing_task or {}).get("progress", 0) or 0)
    logger.error(f"task failed, task_id: {task_id}, stage: {stage}, error: {message}")
    failure = {
        "task_id": task_id,
        "state": const.TASK_STATE_FAILED,
        "progress": progress,
        "failed_stage": stage,
        "error": message,
    }
    # 某些外部任务已经创建了可用于恢复或排障的远端 ID。失败状态需要保留
    # 这些非敏感字段，但不能允许调用方覆盖统一的状态、进度和错误结构。
    # Keep completed batch outputs in both the persisted state and the direct
    # return value used by the CLI. These fields are reset before a new attempt.
    failure_details = {
        key: existing_task[key]
        for key in ("error_key", "error_params", "videos", "combined_videos", "warnings", "failed_video_index",
                    "generation_activity", "generation_started_at", "generation_submitted_at")
        if existing_task and key in existing_task
    }
    failure_details.update({
        key: value for key, value in dict(details or {}).items() if key not in failure
    })
    failure.update(failure_details)
    fields = {key: value for key, value in failure.items() if key != "task_id"}
    for attempt in range(_TASK_FAILURE_STATE_WRITE_ATTEMPTS):
        try:
            if attempt == 0:
                sm.state.update_task(task_id, **fields)
            else:
                # A lost acknowledgement may mean the first write succeeded.
                # Patch only an existing record so retries cannot revive a task
                # that the user has since deleted.
                sm.state.patch_task(task_id, **fields)
            break
        except Exception as exc:
            if attempt + 1 == _TASK_FAILURE_STATE_WRITE_ATTEMPTS:
                logger.exception(
                    f"failed to persist task failure, task_id: {task_id}, error: {exc}"
                )
            else:
                time.sleep(_TASK_FAILURE_STATE_RETRY_DELAY_SECONDS)
    # A state outage must not discard the only completed-file snapshot held by
    # the caller. Return it even when all bounded persistence attempts fail.
    return failure


def _stage_progress_reporter(task_id: str, stage_start: float, stage_end: float):
    """
    返回一个回调，把阶段内 0~1 的完成比例换算成任务进度并写入状态。

    流水线原先只在阶段边界更新进度，下载素材和处理片段这类耗时阶段期间
    进度条完全不动，用户无法区分仍在运行与已经卡死。进度只是展示信息：
    比例无法解析时忽略，状态后端写入失败时只记录日志，不能因此中断下载或
    合成。
    """

    def report(fraction) -> None:
        try:
            fraction = max(0.0, min(1.0, float(fraction)))
        except (TypeError, ValueError):
            return
        try:
            sm.state.update_task(
                task_id,
                state=const.TASK_STATE_PROCESSING,
                progress=stage_start + (stage_end - stage_start) * fraction,
            )
        except Exception as exc:
            logger.warning(
                f"failed to update task progress: task_id={task_id}, "
                f"error={type(exc).__name__}, detail={exc}"
            )

    return report


def _generate_text_with_failover(description: str, call, *args, **kwargs):
    """主 LLM 调用失败时按服务商配置的备用链重试。

    覆盖脚本、关键词与分镜方案等文本生成入口；切换只影响本次调用
    （llm.provider_override），不改写 WebUI 当前选中的主 Provider。
    全链失败时抛出最后一次异常，保留原有失败语义。
    """
    chain = source_failover.resolve_llm_chain(
        config.snapshot_config_with_pending(config.app)
    ).chain
    if len(chain) <= 1:
        return call(*args, **kwargs)
    last_exc: Exception | None = None
    for index, provider_id in enumerate(chain):
        try:
            with llm.provider_override(provider_id):
                return call(*args, **kwargs)
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as exc:
            last_exc = exc
            next_provider = chain[index + 1] if index + 1 < len(chain) else None
            if next_provider:
                logger.warning(
                    f"{description}: llm provider {provider_id} failed ({exc}); "
                    f"retrying with backup provider {next_provider}"
                )
            else:
                logger.error(
                    f"{description}: all llm providers in fallback chain failed; "
                    f"last provider {provider_id} error: {exc}"
                )
    assert last_exc is not None
    raise last_exc


def generate_script(task_id, params):
    logger.info("\n\n## generating video script")
    video_script = params.video_script.strip()
    if not video_script:
        video_script = _generate_text_with_failover(
            "generate script",
            llm.generate_script,
            video_subject=params.video_subject,
            language=params.video_language,
            paragraph_number=params.paragraph_number,
            video_script_prompt=params.video_script_prompt,
            custom_system_prompt=params.custom_system_prompt,
        )
    else:
        logger.debug(f"video script: \n{video_script}")

    if not video_script:
        _mark_task_failed(task_id, "script", "failed to generate video script")
        return None

    return video_script


def generate_plan(task_id, params, video_script):
    """脚本方案阶段（stop_at="plan"）：基于文案生成分镜方案。

    失败返回 None，由主流程降级为 legacy 扁平脚本（快速模式零影响）。
    方案是 opt-in 产物：只有显式 stop_at="plan" 才会走到这里。
    """
    logger.info("\n\n## generating script plan")
    aspect = params.video_aspect.value if params.video_aspect else "9:16"
    if aspect not in ("9:16", "16:9"):
        aspect = "9:16"
    return _generate_text_with_failover(
        "generate script plan",
        llm.generate_script_plan,
        video_subject=params.video_subject,
        language=params.video_language,
        video_script=utils.remove_pause_tags(video_script),
        target_duration=params.plan_target_duration or 60.0,
        scene_count=params.plan_scene_count,
        aspect=aspect,
        voice_name=params.voice_name or "",
        video_script_prompt=params.video_script_prompt,
    )


def generate_terms(task_id, params, video_script):
    logger.info("\n\n## generating video terms")
    video_terms = params.video_terms
    if not video_terms:
        # 开启素材按文案顺序匹配后，关键词本身也必须按脚本叙事顺序生成；
        # 否则后续即使顺序下载和顺序拼接，也只能复用一组全局主题词，
        # 无法改善“后面内容的画面提前出现”的问题。
        video_terms = _generate_text_with_failover(
            "generate terms",
            llm.generate_terms,
            video_subject=params.video_subject,
            video_script=utils.remove_pause_tags(video_script),
            amount=8 if params.match_materials_to_script else 5,
            match_script_order=params.match_materials_to_script,
        )
    else:
        if isinstance(video_terms, str):
            video_terms = [term.strip() for term in re.split(r"[,，]", video_terms)]
        elif isinstance(video_terms, list):
            video_terms = [term.strip() for term in video_terms]
        else:
            raise ValueError("video_terms must be a string or a list of strings.")

        # Delimiter-only input must not reach paid reranking or material search.
        video_terms = [term for term in video_terms if term]

        logger.debug(f"video terms: {utils.to_json(video_terms)}")

    if not video_terms:
        _mark_task_failed(
            task_id,
            "terms",
            "failed to generate video search terms",
        )
        return None

    # 可选的 TwelveLabs Marengo 语义重排：未启用时返回原顺序，无任何副作用。
    # 顺序匹配模式下关键词顺序本身就是脚本叙事顺序，必须保持原样，故跳过。
    if not params.match_materials_to_script:
        video_terms = twelvelabs.rerank_terms_by_subject(
            video_subject=params.video_subject,
            search_terms=video_terms,
        )

    return video_terms


def _resolve_video_seed(task_id, params) -> int:
    """
    解析本次运行真正使用的种子。

    旧任务持久化的 params 可能没有 video_seed 字段，/subtitle 和 /audio 这类
    请求体也不携带它，因此统一用 getattr 取默认 None，让升级后的历史任务
    仍能重跑而不报 AttributeError。
    """
    return determinism.resolve_effective_seed(
        getattr(params, "video_seed", None), task_id
    )


def save_script_data(task_id, video_script, video_terms, params):
    script_data = {
        "script": video_script,
        "search_terms": video_terms,
        "params": params,
        # 回显本次真正使用的种子。用户未指定时这里仍然有值（由 task_id 派生），
        # 把该值填回请求体 video_seed 即可重放同一条编排；params.video_seed 保持
        # 原样，因为它记录的是“用户是否真的指定过”，两者语义不能合并。
        "video_seed": _resolve_video_seed(task_id, params),
    }
    task_artifacts.write_script_data(task_id, script_data)


def resolve_custom_audio_file(
    task_id: str,
    custom_audio_file: str | None,
    *,
    allow_server_file_input: bool = False,
) -> str:
    requested_file = (custom_audio_file or "").strip()
    if not requested_file:
        return ""

    task_dir = utils.task_dir(task_id)
    try:
        return file_security.resolve_path_within_directory(
            task_dir,
            requested_file,
        )
    except ValueError as exc:
        task_dir_error = exc

    # A missing path that otherwise stays inside the task directory is safe to
    # report precisely. Paths outside that boundary use the same generic error
    # regardless of whether they exist, so callers cannot probe the host filesystem.
    if str(task_dir_error) == "file does not exist":
        raise task_dir_error

    # HTTP requests and other untrusted callers must never turn a submitted path
    # into a server-side file read. WebUI uploads already live in the task directory;
    # only the local CLI explicitly opts into resolving files elsewhere on the host.
    if not allow_server_file_input:
        raise ValueError(
            "custom audio file must be stored within the current task directory"
        ) from task_dir_error

    server_audio_file = path.realpath(
        requested_file
        if path.isabs(requested_file)
        else path.join(utils.root_dir(), requested_file)
    )
    if not path.isabs(requested_file):
        project_root = path.realpath(utils.root_dir())
        try:
            if path.commonpath([project_root, server_audio_file]) != project_root:
                raise ValueError(
                    "relative custom audio paths must stay within the project directory"
                )
        except ValueError as exc:
            raise ValueError(
                "custom audio file must be task-local or an existing server-side file"
            ) from exc

    if not path.isfile(server_audio_file):
        raise ValueError(
            "custom audio file does not exist or is not a file"
        ) from task_dir_error

    return server_audio_file


def _resolve_reusable_voice_preview(
    task_id: str,
    params,
    video_script: str,
    voice_preview: dict | None,
) -> tuple[str, float, object] | None:
    """
    校验并解析 WebUI 提交的完整试听缓存。

    该载荷不是公开 API 参数，只能来自当前进程的 WebUI。即便如此，后台任务
    仍重新核对文案和全部配音参数，并限制音频位于当前任务目录；任何不一致都
    回退普通 TTS，不让过期试听污染正式成片。
    """
    if not voice_preview:
        return None

    expected_values = {
        "script": str(video_script or "").strip(),
        "voice_name": params.voice_name,
        "voice_rate": float(params.voice_rate),
        "voice_volume": float(params.voice_volume),
    }
    if not math.isclose(float(params.voice_volume), 1.0) or any(
        voice_preview.get(key) != value for key, value in expected_values.items()
    ):
        logger.info(
            f"skip stale voice preview cache, task_id: {task_id}, "
            "reason: voice parameters changed"
        )
        return None

    preview_file = path.realpath(str(voice_preview.get("audio_file") or ""))
    task_root = path.realpath(utils.task_dir(task_id))
    try:
        preview_is_task_local = path.commonpath([task_root, preview_file]) == task_root
    except ValueError:
        preview_is_task_local = False

    duration = voice_preview.get("duration")
    sub_maker = voice_preview.get("sub_maker")
    if (
        not preview_is_task_local
        or not path.isfile(preview_file)
        or not isinstance(duration, (int, float))
        or not math.isfinite(duration)
        or duration <= 0
        or sub_maker is None
    ):
        logger.warning(
            f"skip invalid voice preview cache, task_id: {task_id}, "
            f"audio_file: {preview_file or '<empty>'}"
        )
        return None

    logger.info(
        f"using full voice preview audio, task_id: {task_id}, duration: {duration:.2f}s"
    )
    return preview_file, math.ceil(duration), sub_maker


# 音频时长健全性守卫阈值：长中文脚本（超过该字符数）正常配音至少几十秒；
# 若实测音频低于该秒数，几乎必然是声音与脚本语言不匹配。
_AUDIO_SANITY_GUARD_MIN_CJK_CHARS = 50
_AUDIO_SANITY_GUARD_MIN_SECONDS = 5.0
# CJK 统一表意文字基本区，用于估算脚本的中文体量。
_CJK_CHAR_PATTERN = re.compile(r"[\u4e00-\u9fff]")


def generate_audio(
    task_id,
    params,
    video_script,
    voice_preview=None,
    *,
    allow_server_file_input: bool = False,
    voxcpm_reference_audio: bytes | None = None,
    voxcpm_prompt_audio: bytes | None = None,
    voxcpm_prompt_text: str = "",
):
    """
    Generate audio for the video script.
    If a custom audio file is provided, it will be used directly.
    There will be no subtitle maker object returned in this case.
    Otherwise, TTS will be used to generate the audio.
    Returns:
        - audio_file: path to the generated or provided audio file
        - audio_duration: duration of the audio in seconds
        - sub_maker: subtitle maker object if TTS is used, None otherwise
    """
    logger.info("\n\n## generating audio")
    # /audio 和 /subtitle 请求模型不包含 custom_audio_file，
    # 这里统一做兼容读取，避免直调接口时抛属性错误。
    requested_custom_audio_file = getattr(params, "custom_audio_file", None)
    try:
        custom_audio_file = resolve_custom_audio_file(
            task_id,
            requested_custom_audio_file,
            allow_server_file_input=allow_server_file_input,
        )
    except ValueError as exc:
        _mark_task_failed(
            task_id,
            "audio",
            f"invalid custom audio file: {exc}",
        )
        return None, None, None

    if not custom_audio_file:
        reusable_preview = _resolve_reusable_voice_preview(
            task_id,
            params,
            video_script,
            voice_preview,
        )
        if reusable_preview:
            return reusable_preview

        logger.info("no custom audio file provided, using TTS to generate audio.")
        audio_file = path.join(utils.task_dir(task_id), "audio.mp3")
        tts_kwargs = {
            "text": video_script,
            "voice_name": voice.parse_voice_name(params.voice_name),
            "voice_rate": params.voice_rate,
            "voice_file": audio_file,
        }
        if voxcpm_reference_audio is not None:
            tts_kwargs["voxcpm_reference_audio"] = voxcpm_reference_audio
        if voxcpm_prompt_audio is not None:
            tts_kwargs["voxcpm_prompt_audio"] = voxcpm_prompt_audio
            tts_kwargs["voxcpm_prompt_text"] = voxcpm_prompt_text
        sub_maker = voice.tts(**tts_kwargs)
        if sub_maker is None:
            _mark_task_failed(
                task_id,
                "audio",
                # 带上声音名并点出最常见诱因：NoAudioReceived 几乎都是
                # 声音与脚本语言不匹配（如用非中文声音读中文脚本），
                # 提示用户换配对的声音比笼统的“检查连接”更可操作。
                "failed to synthesize audio with voice "
                f"'{tts_kwargs['voice_name']}'; verify the voice matches "
                "the script language and TTS connectivity",
            )
            return None, None, None
        # Measure the real written audio_file, not sub_maker.cues[-1].end:
        # the latter is the last WORD BOUNDARY, and TTS leaves a fixed tail
        # past it (Edge TTS: ~0.88s at any length - 19% of a 7-word clip but
        # 1.4% of a 153-word one, so short scripts suffer most). The
        # under-count sizes paid generate_bgm() calls, is reported as
        # audio_duration to the API/WebUI, and under-sources
        # download_videos() material, scaled by video_count.
        file_duration = voice.get_audio_duration(audio_file)
        measured_duration = (
            file_duration if file_duration > 0 else voice.get_audio_duration(sub_maker)
        )
        audio_duration = math.ceil(measured_duration)
        if audio_duration == 0:
            _mark_task_failed(task_id, "audio", "generated audio duration is zero")
            return None, None, None
        # 音频时长健全性守卫：长中文脚本若只合成出几秒音频，几乎必然是声音
        # 与脚本语言不匹配——例如南非荷兰语声音读中文脚本时只会念出夹杂的
        # 英文单词，任务会“成功”产出一段近空视频。在音频阶段直接判失败并
        # 点名声音，比静默产出短视频更好诊断。比较用取整前的实测秒数，避免
        # ceil 把 4.1s 抬到 5 而漏判；自定义音频是用户自备的素材，不在此列。
        cjk_char_count = len(_CJK_CHAR_PATTERN.findall(video_script or ""))
        if (
            cjk_char_count > _AUDIO_SANITY_GUARD_MIN_CJK_CHARS
            and measured_duration < _AUDIO_SANITY_GUARD_MIN_SECONDS
        ):
            _mark_task_failed(
                task_id,
                "audio",
                "synthesized audio is too short "
                f"({measured_duration:.1f}s) for a script with {cjk_char_count} "
                f"CJK characters; the voice '{tts_kwargs['voice_name']}' likely "
                "does not match the script language — pick a voice that matches "
                "the script language",
            )
            return None, None, None
        return audio_file, audio_duration, sub_maker
    else:
        logger.info(f"using custom audio file: {custom_audio_file}")
        audio_duration = voice.get_audio_duration(custom_audio_file)
        if audio_duration == 0:
            _mark_task_failed(
                task_id,
                "audio",
                "custom audio duration is zero",
            )
            return None, None, None
        return custom_audio_file, audio_duration, None


def generate_subtitle(task_id, params, video_script, sub_maker, audio_file):
    """
    Generate subtitle for the video script.
    If subtitle generation is disabled or no subtitle maker is provided, it will return an empty string.
    Otherwise, it will generate the subtitle using the specified provider.
    Returns:
        - subtitle_path: path to the generated subtitle file
    """
    logger.info("\n\n## generating subtitle")
    if not params.subtitle_enabled:
        return ""

    final_subtitle_path = path.join(utils.task_dir(task_id), "subtitle.srt")
    subtitle_provider = config.app.get("subtitle_provider", "edge").strip().lower()
    logger.info(f"\n\n## generating subtitle, provider: {subtitle_provider}")

    if not subtitle_provider:
        logger.info("subtitle provider is empty, skip subtitle generation")
        return ""

    if sub_maker is None and subtitle_provider != "whisper":
        # 自定义音频不会经过 TTS，因此没有 Edge/Azure 等 TTS 返回的
        # sub_maker 时间轴。只有 Whisper 可以直接从音频文件转写字幕；
        # 其他字幕提供方继续保持原有行为，避免生成错误的空时间轴。
        logger.warning(
            "subtitle maker is missing, skip subtitle generation for provider: "
            f"{subtitle_provider}"
        )
        return ""

    is_word_level = getattr(params, "subtitle_display_mode", "sentence") == "word_by_word"

    # A failed retry must never reuse captions from an earlier narration.
    with staged_subtitle_file(final_subtitle_path) as subtitle_path:
        if subtitle_provider == "edge":
            voice.create_subtitle(
                text=video_script,
                sub_maker=sub_maker,
                subtitle_file=subtitle_path,
                word_level=is_word_level,
            )
            if not os.path.exists(subtitle_path):
                # Edge 字幕偶尔会因为时间轴与文案无法匹配而没有产出文件。这里不能
                # 自动切换到 Whisper，否则首次失败会在用户不知情的情况下下载数 GB
                # 的模型。只有显式配置 Whisper 时才允许加载模型，Edge 失败则保留
                # 无字幕视频并记录原因，避免意外的网络和磁盘开销。
                logger.warning(
                    "edge subtitle generation did not produce a subtitle file; "
                    "skip subtitles without falling back to whisper"
                )
                return ""

        if subtitle_provider == "whisper":
            subtitle.create(
                audio_file=audio_file,
                subtitle_file=subtitle_path,
                word_level=is_word_level,
            )
            if not subtitle.file_to_subtitles(subtitle_path):
                logger.warning("whisper produced no usable subtitle cues")
                return ""
            if not is_word_level:
                logger.info("\n\n## correcting subtitle")
                subtitle.correct(subtitle_file=subtitle_path, video_script=video_script)

        subtitle_lines = subtitle.file_to_subtitles(subtitle_path)
        if not subtitle_lines:
            logger.warning(f"subtitle file is invalid: {subtitle_path}")
            return ""

        os.replace(subtitle_path, final_subtitle_path)
        return final_subtitle_path


def get_video_materials(
    task_id,
    params,
    video_terms,
    audio_duration,
    loomloom_video_request: loomloom.LoomLoomConfirmedVideoRequest | None = None,
    jalapeno_video_endpoint: volcengine_seedance.SeedanceEndpoint | None = None,
    codex_image_context: codex_image.CodexImageContext | None = None,
):
    if params.video_source == "local":
        logger.info("\n\n## preprocess local materials")
        materials = video.preprocess_video(
            materials=params.video_materials,
            clip_duration=params.video_clip_duration,
            image_motion=params.image_motion,
        )
        if not materials:
            _mark_task_failed(
                task_id,
                "materials",
                "no valid local video materials were found",
            )
            return None
        return [material_info.url for material_info in materials]
    elif params.video_source == "loomloom":
        if not isinstance(
            loomloom_video_request, loomloom.LoomLoomConfirmedVideoRequest
        ):
            _mark_task_failed(
                task_id,
                "materials",
                "LoomLoom video generation requires a confirmed quote",
            )
            return None

        request = loomloom_video_request
        logger.info(
            "\n\n## generating "
            f"{len(request.batch.input_rows)} video materials with LoomLoom"
        )
        run_id = ""
        try:
            request.validate()
            backend = loomloom.LoomLoomVideoBackend(request.settings)
            generation_progress.submitting("loomloom")
            execution = backend.execute(
                request.batch,
                client_request_id=request.client_request_id,
                listing_version_id=request.listing_version_id,
                confirm=True,
            )
            run_id = execution.run_id
            # execute 返回即表示付费任务已经由远端接受。必须先把 run ID 写入
            # 进程日志，即使 Redis 等状态后端随后不可用，运维人员仍能凭日志
            # 在胜算云侧定位任务，不能让唯一标识只存在于局部变量中。
            logger.info(
                "LoomLoom paid video run created: "
                f"task_id={task_id}, run_id={run_id}, "
                f"listing_version_id={request.listing_version_id}"
            )
            # 付费任务一旦创建就立即记录远端 ID。即使后续轮询超时，日志和任务
            # 状态仍能帮助用户或平台支持人员定位并找回已经生成的产物。状态后端
            # 故障只能降低可观测性，不能中断已经开始计费的远端任务和产物下载。
            _record_loomloom_run_reference(
                task_id=task_id,
                run_id=run_id,
                listing_version_id=request.listing_version_id,
            )
            backend.wait_for_run(run_id)
            return list(
                backend.download_video_results(
                    run_id,
                    utils.task_dir(task_id),
                )
            )
        except (loomloom.LoomLoomError, ValueError) as exc:
            _mark_task_failed(
                task_id,
                "materials",
                str(exc),
                details={
                    "loomloom_run_id": run_id,
                    "loomloom_listing_version_id": request.listing_version_id,
                },
            )
            return None
    else:
        logger.info(f"\n\n## downloading videos from {params.video_source}")
        generation_options = (
            {"jalapeno_video_endpoint": jalapeno_video_endpoint}
            if params.video_source == "jalapeno" and jalapeno_video_endpoint is not None
            else {}
        )
        if params.video_source == "codex_image":
            generation_options["codex_image_context"] = codex_image_context
        # 顺序匹配模式只在用户显式开启时生效。这里强制素材下载按关键词顺序
        # 轮询，避免某个早期关键词下载太多素材，把后续脚本主题挤出最终时间线。
        try:
            downloaded_videos = material.download_videos(
                task_id=task_id,
                search_terms=video_terms,
                source=params.video_source,
                video_aspect=params.video_aspect,
                video_concat_mode=(
                    VideoConcatMode.sequential
                    if params.match_materials_to_script
                    else params.video_concat_mode
                ),
                audio_duration=audio_duration * params.video_count,
                max_clip_duration=params.video_clip_duration,
                match_script_order=params.match_materials_to_script,
                image_motion=params.image_motion,
                # 种子由 task_id 与用户显式值共同决定，素材下载与后续编排共用
                # 同一个值，否则“同一轮运行”内部会使用两套不同的随机序列。
                seed=_resolve_video_seed(task_id, params),
                # 素材阶段占用 40%~50%：每下完一个文件推进一次，慢速网络下
                # 进度条不再长时间停在 40%。
                progress_callback=_stage_progress_reporter(task_id, 40, 50),
                **generation_options,
            )
        except volcengine_seedance.VolcEngineSeedanceError as exc:
            # 未确认状态和已生成但下载失败都对应一个可在方舟控制台恢复的远端
            # 任务。统一从异常携带的 task_id 写入失败状态，避免不同异常分支
            # 各自维护恢复信息并在后续扩展时再次遗漏。
            remote_task_id = str(getattr(exc, "task_id", "") or "").strip()
            details = (
                {("jalapeno_task_id" if params.video_source == "jalapeno"
                  else "volcengine_seedance_task_id"): remote_task_id}
                if remote_task_id
                else None
            )
            _mark_task_failed(
                task_id,
                "materials",
                str(exc),
                details=details,
            )
            return None
        except (
            material.WaveSpeedUnconfirmedTaskError,
            material.WaveSpeedDownloadError,
        ) as exc:
            # Once a paid prediction exists, a polling or download failure must
            # leave its ID in task state. Earlier successful clips cannot turn
            # this incomplete run into an apparently completed video task.
            prediction_id = str(getattr(exc, "prediction_id", "") or "").strip()
            details = {"wavespeed_prediction_id": prediction_id} if prediction_id else None
            _mark_task_failed(task_id, "materials", str(exc), details=details)
            return None
        except material.OpenAIImagePaidResultError as exc:
            # A paid request with an uncertain response, failed result download,
            # or failed local render must stop before another image order.
            details = (
                {"error_key": exc.key, "error_params": exc.params}
                if isinstance(exc, material.CodexImageMaterialError)
                else None
            )
            _mark_task_failed(task_id, "materials", str(exc), details=details)
            return None
        except ofox.OFoxError as exc:
            # 与方舟同一恢复语义：未确认状态和已生成但下载失败都对应一个可在
            # OFox 控制台恢复的远端任务，统一从异常携带的 task_id 写入失败状态。
            remote_task_id = str(getattr(exc, "task_id", "") or "").strip()
            details = (
                {"ofox_task_id": remote_task_id} if remote_task_id else None
            )
            _mark_task_failed(
                task_id,
                "materials",
                str(exc),
                details=details,
            )
            return None
        except metaso_minimax.MetasoMiniMaxError as exc:
            # 秘塔任务与方舟任务使用不同的恢复入口和字段名，不能合并成一个
            # 模糊的 remote_task_id。保留明确 Provider 前缀便于 API、WebUI
            # 和运维日志直接定位对应平台。
            remote_task_id = str(getattr(exc, "task_id", "") or "").strip()
            details = (
                {"metaso_minimax_task_id": remote_task_id} if remote_task_id else None
            )
            _mark_task_failed(
                task_id,
                "materials",
                str(exc),
                details=details,
            )
            return None
        except infistar_video.InfistarVideoError as exc:
            remote_task_id = str(exc.task_id or "").strip()
            _mark_task_failed(
                task_id, "materials", str(exc),
                details={"infistar_task_id": remote_task_id} if remote_task_id else None,
            )
            return None
        except muapi.MuAPIError as exc:
            # MuAPI tasks are billable after acceptance.  Preserve the remote
            # request ID on any ambiguous or post-completion failure so the
            # user can recover it from the provider dashboard.
            remote_task_id = str(getattr(exc, "task_id", "") or "").strip()
            details = {"muapi_task_id": remote_task_id} if remote_task_id else None
            _mark_task_failed(
                task_id,
                "materials",
                str(exc),
                details=details,
            )
            return None
        if not downloaded_videos:
            _mark_task_failed(
                task_id,
                "materials",
                f"failed to download video materials from {params.video_source}",
            )
            return None
        return downloaded_videos


def _record_loomloom_run_reference(
    *, task_id: str, run_id: str, listing_version_id: str
) -> bool | None:
    """
    尽最大努力保存已创建的付费 LoomLoom Run，不让状态故障中断远端任务。

    返回 True 表示保存成功，False 表示任务记录已经不存在，None 表示状态后端
    在有限重试后仍不可用。调用方无论得到哪种结果都应继续轮询和下载，因为
    execute 已经产生外部付费副作用，停止本地流程只会让产物更难找回。
    """
    fields = {
        "loomloom_run_id": run_id,
        "loomloom_listing_version_id": listing_version_id,
    }
    for attempt in range(1, _LOOMLOOM_STATE_WRITE_ATTEMPTS + 1):
        try:
            updated = sm.state.patch_task(task_id, **fields)
        except Exception as exc:
            if attempt >= _LOOMLOOM_STATE_WRITE_ATTEMPTS:
                logger.exception(
                    "failed to persist LoomLoom paid run after retries: "
                    f"task_id={task_id}, run_id={run_id}, attempts={attempt}, "
                    f"error={exc}"
                )
                return None
            logger.warning(
                "retry LoomLoom paid run state update: "
                f"task_id={task_id}, run_id={run_id}, attempt={attempt}, "
                f"error={exc}"
            )
            time.sleep(_LOOMLOOM_STATE_RETRY_DELAY_SECONDS)
            continue

        if updated is False:
            logger.warning(
                "could not persist LoomLoom paid run because task is missing: "
                f"task_id={task_id}, run_id={run_id}"
            )
        return updated

    return None


def _get_material_source_groups(task_id: str, video_paths: list[str]) -> dict[str, str]:
    """Recover keyword groups from the downloaded material manifest."""
    try:
        with open(path.join(utils.task_dir(task_id), "script.json"), encoding="utf-8") as file:
            payload = json.load(file)
        groups = {
            record["local_file"]: record["search_term"]
            for record in payload.get("material_sources", [])
            if isinstance(record, dict)
            and isinstance(record.get("local_file"), str)
            and isinstance(record.get("search_term"), str)
            and record["search_term"]
        }
        return {
            file: groups[path.basename(file)]
            for file in video_paths
            if path.basename(file) in groups
        }
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        logger.warning(f"Cannot read material keyword groups: task_id={task_id}, error={exc}")
        return {}


def _plan_review_boundaries(plan_context: dict | None) -> list | None:
    """方案切点清单（B5 边界审查）：每个场景窗的结束时刻即切点，
    携带场景 order、共享边界帧标记与转场遮蔽信息。无方案返回 None。"""
    if not plan_context:
        return None
    plan = plan_context["plan"]
    windows = plan_context["windows"]
    scenes = {scene.id: scene for scene in plan.scenes}
    boundaries = []
    for index, window in enumerate(windows[:-1]):
        scene = scenes.get(window["scene_id"])
        next_scene = scenes.get(windows[index + 1]["scene_id"])
        boundaries.append({
            "scene_id": window["scene_id"],
            "order": scene.order if scene else index + 1,
            "cut": window["end"],
            "shared": bool(next_scene and next_scene.keyframe.shared_with_prev),
            "transition": scene.transition_to_next if scene else "none",
        })
    return boundaries or None


def generate_final_videos(
    task_id, params, downloaded_videos, audio_file, subtitle_path, audio_duration,
    *, partial_results: dict | None = None, review_mode: str | None = None,
    plan_context: dict | None = None,
):
    """Record completed outputs even if a later clip raises before returning."""
    final_video_paths = []
    combined_video_paths = []
    warnings = []
    # 方案驱动（B4）：单条成片按场景时间线渲染，批量语义不适用；
    # 无方案时 video_count 与下方所有编排分支保持原样。
    video_count = 1 if plan_context is not None else params.video_count
    timeline = None
    if plan_context is not None:
        timeline = plan_compiler.compile_timeline(
            plan_context["plan"],
            plan_context["bindings"],
            plan_context["windows"],
            clip_speed=params.video_clip_speed or 1.0,
        )
        measured_total = round(
            sum(window["duration"] for window in plan_context["windows"]), 3
        )
        target_duration = plan_context["plan"].target_duration
        if target_duration > 0:
            deviation = abs(measured_total - target_duration) / target_duration
            if deviation > PLAN_DURATION_TOLERANCE:
                warnings.append({
                    "code": "plan_duration_out_of_tolerance",
                    "message": (
                        f"measured total {measured_total:.1f}s deviates from target "
                        f"{target_duration:.1f}s by {deviation:.0%} (tolerance ±10%)"
                    ),
                    "measured_total": measured_total,
                    "target_duration": target_duration,
                })
    if partial_results is not None:
        # The caller owns this snapshot so it can report completed files even
        # when the state backend fails during a progress/checkpoint write.
        partial_results.update(
            videos=final_video_paths, combined_videos=combined_video_paths,
            warnings=warnings,
        )
    allocate_batch_materials = video_count > 1 and params.video_source in {
        "pexels", "pixabay", "coverr", "local"
    }
    source_usage = {}
    material_selections = []
    source_groups = (
        _get_material_source_groups(task_id, downloaded_videos)
        if (allocate_batch_materials and params.match_materials_to_script
            and params.video_source != "local")
        else {}
    )
    video_music_provider = _VIDEO_MUSIC_PROVIDERS.get(params.bgm_type)
    video_music_requested = (
        video_music_provider is not None
        and bgm_service.should_use_bgm(params.bgm_type, params.bgm_volume)
    )
    # 配乐备用链：任务指定来源优先，其后依次是素材来源页配置的主源与两个备用槽。
    # 这里只给出尝试顺序；是否可用由生成阶段逐个尝试时判定，运行期失败就切下一家。
    music_candidates = (
        source_failover.music_source_candidates(
            config.snapshot_config_with_pending(config.app),
            preferred=params.bgm_type,
        )
        if video_music_requested
        else ()
    )
    # Matching preserves keyword order; batch allocation varies each keyword's candidates.
    if params.match_materials_to_script:
        video_concat_mode = VideoConcatMode.sequential
    elif video_count == 1:
        video_concat_mode = params.video_concat_mode
    else:
        video_concat_mode = VideoConcatMode.random
    video_transition_mode = params.video_transition_mode

    # 与素材阶段解析到同一个种子。每条片子按 video_index 派生自己的编排，
    # 因此批量生成仍然互不相同，但第 k 条只由 (seed, k) 决定。
    effective_seed = _resolve_video_seed(task_id, params)
    logger.info(
        f"video seed: {effective_seed}, "
        f"explicit={getattr(params, 'video_seed', None) is not None}, "
        f"count={video_count}"
    )

    _progress = 50
    for i in range(video_count):
        index = i + 1
        if partial_results is not None:
            partial_results["failed_video_index"] = index
        combined_video_path = path.join(
            utils.task_dir(task_id), f"combined-{index}.mp4"
        )
        logger.info(f"\n\n## combining video: {index} => {combined_video_path}")
        used_video_paths = []
        batch_options = (
            {
                "source_usage": source_usage,
                "source_groups": source_groups,
                "used_video_paths": used_video_paths,
            }
            if allocate_batch_materials else {}
        )
        # 每条视频占 50% 进度中的一份，合成与最终编码各占一半。片段处理是
        # 合成里最耗时的部分，逐段推进这一半的进度。
        combine_share = 50 / video_count / 2
        video.combine_videos(
            combined_video_path=combined_video_path,
            video_paths=downloaded_videos,
            audio_file=audio_file,
            video_aspect=params.video_aspect,
            video_fit_mode=params.video_fit_mode,
            video_concat_mode=video_concat_mode,
            video_transition_mode=video_transition_mode,
            max_clip_duration=params.video_clip_duration,
            threads=params.n_threads,
            clip_speed=params.video_clip_speed,
            seed=effective_seed,
            video_index=index,
            timeline=timeline,
            progress_callback=_stage_progress_reporter(
                task_id, _progress, _progress + combine_share
            ),
            **batch_options,
        )
        if allocate_batch_materials:
            selected_sources = list(dict.fromkeys(used_video_paths))
            reused_sources = [file for file in selected_sources if source_usage.get(file, 0)]
            for file in selected_sources:
                source_usage[file] = source_usage.get(file, 0) + 1
            material_selections.append({
                "video_index": index,
                "local_files": [path.basename(file) for file in used_video_paths],
                "reused_files": [path.basename(file) for file in reused_sources],
            })
            task_artifacts.patch_script_data(task_id, material_selections=material_selections)
            logger.info(
                f"Batch material allocation: video_index={index}, "
                f"sources={len(selected_sources)}, reused_sources={len(reused_sources)}"
            )
            if reused_sources:
                warnings.append({
                    "code": "batch_materials_reused",
                    "video_index": index,
                    "count": len(reused_sources),
                })

        _progress += 50 / video_count / 2
        sm.state.update_task(task_id, progress=_progress)

        final_video_path = path.join(utils.task_dir(task_id), f"final-{index}.mp4")

        # 视频配乐模式先明确禁用默认 BGM 解析，避免旧任务残留的 bgm_file 被
        # 误用。只有音量大于 0 才生成代理并调用付费 API；0 音量统一跳过。
        bgm_file_override = "" if video_music_provider else None
        if video_music_requested:
            for source_id in music_candidates:
                provider = _VIDEO_MUSIC_PROVIDERS[source_id]
                service = provider["service"]
                display_name = provider["display_name"]
                generated_bgm_path = path.join(
                    utils.task_dir(task_id),
                    (f"{source_id}-bgm-{index}{provider['suffix']}"),
                )
                # 离线渲染链要的是乐谱规格；在线服务只看提示词，不接受额外参数。
                extra_kwargs: dict = {}
                if source_id == "score_synth":
                    extra_kwargs = {
                        "spec": _score_spec_of(params),
                        "on_fit": partial(_record_score_fit, warnings, index),
                    }
                try:
                    service.generate_bgm(
                        video_path=combined_video_path,
                        output_path=generated_bgm_path,
                        video_duration=audio_duration,
                        prompt=_get_video_music_prompt(params),
                        **extra_kwargs,
                    )
                except provider["error_type"] as exc:
                    # 视频、旁白和字幕都已生成时，配乐临时失败不应浪费整条任务：
                    # 记录警告并继续尝试备用来源，全部失败则本条视频禁用 BGM。
                    logger.warning(
                        f"{display_name} BGM generation failed: task_id={task_id}, "
                        f"video_index={index}, error={exc}"
                    )
                    warnings.append(
                        {"code": provider["warning_code"], "video_index": index}
                    )
                    continue
                bgm_file_override = generated_bgm_path
                if source_id != params.bgm_type:
                    warnings.append({
                        "code": "music_source_switched",
                        "video_index": index,
                        "primary": params.bgm_type,
                        "source": source_id,
                    })
                break
            else:
                # 整条链都失败：最终结果必须明确告诉用户，不能只留一串单源失败警告。
                warnings.append(
                    {"code": "music_all_sources_failed", "video_index": index}
                )

        logger.info(f"\n\n## generating video: {index} => {final_video_path}")
        bgm_mix_succeeded = video.generate_video(
            video_path=combined_video_path,
            audio_path=audio_file,
            subtitle_path=subtitle_path,
            output_file=final_video_path,
            params=params,
            bgm_file_override=bgm_file_override,
        )
        if (
            video_music_provider is not None
            and bgm_file_override
            and not bgm_mix_succeeded
        ):
            # 配乐已成功生成并通过 FFmpeg 校验，但 MoviePy 最终混音仍可能因运行环境
            # 失败。视频服务会保留无 BGM 成片；配乐生成失败时 override 为空，因此不会
            # 重复追加警告。混音失败与"某个来源生成失败"是两件事，用独立代码避免
            # 文案把责任推给已经成功的来源。
            warnings.append({"code": "music_mix_failed", "video_index": index})

        final_video_paths.append(final_video_path)
        combined_video_paths.append(combined_video_path)

        # 成片审查。放在最终编码之后、状态写入之前，让 findings 与已有的
        # 降级警告走同一条 warnings 通路，不新增任何状态字段。
        # review_video 本身吞异常，这里再包一层是为了让“审查模块自身缺失”
        # 这类导入/属性级故障也不能影响已经成功的任务。
        # 先确认产物存在：编码失败时上游已有专属警告，审查再报一条“文件
        # 不存在”只是噪声，还会抹平调用方对 warnings 的精确断言。
        if path.isfile(final_video_path):
            try:
                for finding in review.review_video(
                    final_video_path,
                    audio_path=audio_file,
                    mode=review_mode,
                    boundaries=_plan_review_boundaries(plan_context),
                ):
                    warnings.append(finding.to_warning(video_index=index))
            except Exception as exc:
                logger.warning(
                    f"video review crashed, task_id={task_id}, "
                    f"video_index={index}, error={exc}"
                )

        _progress += 50 / video_count / 2
        sm.state.update_task(
            task_id, progress=_progress, videos=list(final_video_paths),
            combined_videos=list(combined_video_paths), warnings=list(warnings) or None,
        )

    return final_video_paths, combined_video_paths, warnings


def _patch_cross_post_state(task_id: str, **kwargs) -> bool | None:
    """安全更新发布字段；短暂状态后端故障时有限重试。"""
    for attempt in range(1, _CROSS_POST_STATE_WRITE_ATTEMPTS + 1):
        try:
            return sm.state.patch_task(task_id, **kwargs)
        except Exception as exc:
            # Redis 短暂断连不应让任务永久停留在 pending/processing。发布状态
            # 写入频率很低，这里使用固定次数和短等待即可覆盖瞬时故障，同时
            # 避免后台线程无限阻塞。最后一次失败保留完整堆栈便于定位。
            if attempt >= _CROSS_POST_STATE_WRITE_ATTEMPTS:
                logger.exception(
                    f"failed to update cross-post state after retries, "
                    f"task_id: {task_id}, fields: {', '.join(kwargs)}, "
                    f"attempts: {attempt}, error: {exc}"
                )
                return None

            logger.warning(
                f"retry cross-post state update, task_id: {task_id}, "
                f"fields: {', '.join(kwargs)}, attempt: {attempt}, error: {exc}"
            )
            time.sleep(_CROSS_POST_STATE_RETRY_DELAY_SECONDS)

    return None


def _record_cross_post_failure(
    task_id: str,
    error: Exception,
    results: list[dict] | None = None,
) -> None:
    """尽最大努力保存发布失败；状态后端不可用时由日志保留诊断信息。"""
    updated = _patch_cross_post_state(
        task_id,
        cross_post_state=const.CROSS_POST_STATE_FAILED,
        cross_post_results=results or None,
        cross_post_error=str(error),
        cross_post_owner=None,
    )
    if updated is False:
        logger.warning(f"discard cross-post failure for missing task: {task_id}")
    _record_publish_history(
        task_id, const.CROSS_POST_STATE_FAILED, results, str(error)
    )


# 发布历史的运行元数据：worker 开始时记录，终态路径消费。状态机只保留
# 最近一次结果，而历史需要触发类型、开始时间与视频清单。
_cross_post_run_meta: dict[str, dict] = {}


def _record_publish_history(
    task_id: str,
    state: str,
    results: list[dict] | None,
    error: str | None,
) -> None:
    """写一条发布历史；元数据缺失（如执行前被取消）时用默认值兜底。"""
    meta = _cross_post_run_meta.pop(task_id, {})
    finished_at = time.time()
    started_at = meta.get("started_at")
    publish_history.record_publish(
        {
            "task_id": task_id,
            "video_subject": meta.get("video_subject") or "",
            "videos": meta.get("videos") or [],
            "trigger": meta.get("trigger") or "auto",
            "account": meta.get("account"),
            "state": state,
            "results": results or [],
            "error": error,
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_seconds": (
                round(finished_at - started_at, 1) if started_at else None
            ),
        }
    )


def _ensure_cross_post_terminal_state(task_id: str) -> None:
    """Future 结束后把仍处于活动态的任务收敛为失败。"""
    try:
        task = sm.state.get_task(task_id)
    except Exception as exc:
        # 此处已经是 Future 的最终回调，没有后续同步调用方可以处理异常。
        # 状态后端恢复后，下一次进程启动仍会通过恢复逻辑处理遗留状态。
        logger.exception(
            f"failed to verify final cross-post state, task_id: {task_id}, error: {exc}"
        )
        return

    if not task or task.get("cross_post_state") not in _ACTIVE_CROSS_POST_STATES:
        return

    logger.warning(
        f"cross-post worker ended without terminal state, task_id: {task_id}, "
        f"state: {task.get('cross_post_state')}"
    )
    _record_cross_post_failure(
        task_id,
        RuntimeError("cross-post worker ended without persisting a terminal state"),
        task.get("cross_post_results"),
    )


def recover_interrupted_cross_posts(page_size: int = 100) -> int | None:
    """
    将进程重启后无法恢复的发布任务标记为失败。

    跨平台发布使用当前进程内的线程池，不是持久化任务队列。进程启动时，
    Redis 中残留的 pending/processing 不会自动继续执行；如果继续把它们视为
    运行中，用户将永久无法删除任务。这里仅收集一次任务 ID，再读取当前状态；
    不能跨多次 Redis SCAN 按页码推进，否则扫描顺序变化会漏掉遗留任务。
    只处理当前进程没有对应 Future 的活动记录，并保留已经生成的视频结果。
    """
    recovered = 0
    try:
        task_ids = sm.state.list_task_ids(scan_count=page_size)
        for task_id in task_ids:
            # 扫描之后任务可能已被删除或转为终态；以最新状态决定是否恢复，
            # 不能使用扫描时的旧快照覆盖已经完成的发布结果。
            task = sm.state.get_task(task_id)
            if (
                not task
                or task.get("cross_post_state") not in _ACTIVE_CROSS_POST_STATES
                or _is_cross_post_active_in_process(task_id)
                or _is_cross_post_owner_alive(task.get("cross_post_owner"))
            ):
                continue

            updated = _patch_cross_post_state(
                task_id,
                cross_post_state=const.CROSS_POST_STATE_FAILED,
                cross_post_error=_INTERRUPTED_CROSS_POST_ERROR,
                cross_post_owner=None,
            )
            if updated is True:
                recovered += 1
    except Exception as exc:
        logger.exception(f"failed to recover interrupted cross-post tasks: {exc}")
        return None

    if recovered:
        logger.warning(f"recovered interrupted cross-post tasks: {recovered}")
    return recovered


def _run_cross_post(
    task_id: str,
    video_paths: tuple[str, ...],
    video_subject: str,
    video_script: str,
    video_language: str,
    platforms: tuple[str, ...],
    youtube_privacy_status: str,
    youtube_made_for_kids: bool = False,
    upload_account: dict | None = None,
    social_account: dict | None = None,
    trigger: str = "auto",
) -> None:
    """后台执行跨平台发布，并只补充发布相关的任务字段。"""
    _cross_post_run_meta[task_id] = {
        "trigger": trigger,
        "started_at": time.time(),
        "videos": list(video_paths),
        "video_subject": video_subject,
        "account": (social_account or {}).get("social_publish_account"),
    }
    results = []
    try:
        state_updated = _patch_cross_post_state(
            task_id,
            cross_post_state=const.CROSS_POST_STATE_PROCESSING,
            cross_post_error=None,
            cross_post_owner=_cross_post_process_owner,
        )
        if state_updated is not True:
            # False 表示任务已删除，None 表示状态后端暂时不可用。两种情况都
            # 不应继续调用第三方接口，否则用户无法查询或控制这次发布。
            if state_updated is False:
                logger.warning(f"skip cross-post for missing task: {task_id}")
                _cross_post_run_meta.pop(task_id, None)
            else:
                _record_cross_post_failure(
                    task_id,
                    RuntimeError("failed to persist cross-post processing state"),
                )
            return

        logger.info(
            f"cross-post started, task_id: {task_id}, platforms: {', '.join(platforms)}"
        )
        # 按通道路由：国内平台走 sau 子进程，其余维持现有 Upload-Post 链路。
        # 两组共用同一 results 与终态汇总，队列/owner/恢复机制不感知通道。
        cn_platforms = tuple(
            p for p in platforms if social_auto_upload.is_sau_platform(p)
        )
        overseas_platforms = tuple(
            p for p in platforms if not social_auto_upload.is_sau_platform(p)
        )

        # 发布进度按“上传单元”（平台×视频）粗粒度推进；sau 子进程不暴露
        # 细粒度百分比，实时日志尾写入任务状态供发布队列面板展示。
        total_units = max(
            1,
            len(cn_platforms) * len(video_paths)
            + (len(video_paths) if overseas_platforms else 0),
        )
        completed_units = 0
        log_tail: list[str] = []
        last_log_write = 0.0

        def report_progress(stage=None, platform=None, log_line=None, force=False):
            nonlocal last_log_write
            if log_line:
                log_tail.append(log_line)
                del log_tail[:-_CROSS_POST_LOG_TAIL_LINES]
            now = time.monotonic()
            # 日志逐行到达，限频写状态；阶段/单元切换必须立即写入。
            if log_line and not force and now - last_log_write < _CROSS_POST_LOG_WRITE_INTERVAL_SECONDS:
                return
            last_log_write = now
            fields = {
                "cross_post_progress": 5 + int(90 * completed_units / total_units),
                "cross_post_log": list(log_tail),
            }
            if stage is not None:
                fields["cross_post_stage"] = stage
            if platform is not None:
                fields["cross_post_platform"] = platform
            _patch_cross_post_state(task_id, **fields)

        report_progress(stage="queued", force=True)

        # 国内通道：逐平台生成文案（各平台字数上限不同），逐视频串行发布，
        # 同账号并发浏览器会抬高风控概率，故不并行。
        for platform in cn_platforms:
            report_progress(stage="metadata", platform=platform, force=True)
            metadata = llm.generate_social_metadata(
                video_subject=video_subject,
                video_script=video_script,
                language=video_language or "",
                platform=_CROSS_POST_SOCIAL_PLATFORMS.get(platform, platform),
            )
            report_progress(stage="uploading", platform=platform, force=True)
            for video_index, video_path in enumerate(video_paths, start=1):
                result = social_auto_upload.cross_post_video(
                    video_path=video_path,
                    title=metadata.get("title") or video_subject,
                    desc=metadata.get("caption", ""),
                    tags=metadata.get("hashtags", []),
                    platforms=[platform],
                    account_snapshot=social_account,
                    on_output=lambda line, p=platform: report_progress(
                        log_line=f"[{p}] {line}"
                    ),
                )
                if not isinstance(result, dict):
                    result = {
                        "success": False,
                        "error": "social-auto-upload returned an invalid response",
                    }
                results.append(
                    {"video_index": video_index, "platform": platform, **result}
                )
                completed_units += 1
                report_progress(force=True)

        youtube_extra = None
        post_title = video_subject or "Check out this video! #shorts #viral"
        if overseas_platforms:
            has_youtube = any(
                platform.startswith("youtube") for platform in overseas_platforms
            )
            social_platform = "youtube_shorts"
            if not has_youtube:
                first = (overseas_platforms[0] or "").strip().lower()
                # llm.py resolves unknown ids to its default platform.
                social_platform = _CROSS_POST_SOCIAL_PLATFORMS.get(first, first)
            metadata = llm.generate_social_metadata(
                video_subject=video_subject,
                video_script=video_script,
                language=video_language or "",
                platform=social_platform,
            )
            if has_youtube:
                youtube_extra = {
                    "youtube_title": metadata.get("title", video_subject),
                    "youtube_description": metadata.get("caption", ""),
                    "tags": metadata.get("hashtags", []),
                    "privacyStatus": youtube_privacy_status,
                    "selfDeclaredMadeForKids": youtube_made_for_kids,
                    "containsSyntheticMedia": True,
                }
            post_title = (
                metadata.get("caption")
                or metadata.get("title")
                or video_subject
                or "Check out this video! #shorts #viral"
            )

        # 纯国内任务不得触碰 Upload-Post 链路（包括空调用）。
        if overseas_platforms:
            report_progress(
                stage="uploading", platform=overseas_platforms[0], force=True
            )
        for video_path in video_paths if overseas_platforms else ():
            pending_result_index = None

            def record_background_request(request_id: str) -> None:
                nonlocal pending_result_index
                # Persist the remote handle before polling. If this process
                # exits mid-upload, recovery can expose the ID to the user.
                pending_result_index = len(results)
                results.append(
                    {
                        "video_index": pending_result_index + 1,
                        "request_id": request_id,
                        "status": "processing",
                    }
                )
                if _patch_cross_post_state(
                    task_id, cross_post_results=list(results)
                ) is not True:
                    logger.warning(
                        "could not persist background upload request ID: "
                        f"task_id={task_id}, request_id={request_id}"
                    )

            upload_kwargs = {}
            if upload_account is not None:
                upload_kwargs["account"] = upload_account
            result = upload_post.cross_post_video(
                video_path=video_path,
                title=post_title,
                platforms=list(overseas_platforms),
                youtube_extra=youtube_extra,
                on_background_start=record_background_request,
                **upload_kwargs,
            )
            if not isinstance(result, dict):
                result = {
                    "success": False,
                    "error": "Upload-Post returned an invalid response",
                }
            if pending_result_index is None:
                results.append(result)
            else:
                results[pending_result_index] = result
            completed_units += 1
            report_progress(force=True)

        failures = [result for result in results if not result.get("success")]
        if failures:
            error_messages = [
                str(
                    result.get("error")
                    or result.get("message")
                    or "unknown upload error"
                )
                for result in failures
            ]
            cross_post_state = const.CROSS_POST_STATE_FAILED
            cross_post_error = "; ".join(error_messages)
            logger.warning(
                f"cross-post completed with failures, task_id: {task_id}, "
                f"failed: {len(failures)}, total: {len(results)}"
            )
        else:
            cross_post_state = const.CROSS_POST_STATE_COMPLETE
            cross_post_error = None
            logger.success(
                f"cross-post completed, task_id: {task_id}, videos: {len(results)}"
            )

        state_updated = _patch_cross_post_state(
            task_id,
            cross_post_state=cross_post_state,
            cross_post_results=results,
            cross_post_error=cross_post_error,
            cross_post_owner=None,
            cross_post_progress=100,
            cross_post_stage="done",
        )
        if state_updated is False:
            logger.warning(f"discard cross-post result for missing task: {task_id}")
        elif state_updated is None:
            # 上传已经结束但结果没有持久化时，不能继续保留 processing。
            # 失败状态写入会再次经过有限重试，至少让调用方得到明确终态。
            _record_cross_post_failure(
                task_id,
                RuntimeError("failed to persist final cross-post result"),
                results,
            )
        if state_updated is not None:
            # 任务已删除（False）也要留历史：发布确实发生过。
            _record_publish_history(
                task_id, cross_post_state, results, cross_post_error
            )
    except Exception as exc:
        # 发布失败只影响发布状态，不能反向覆盖已经完成的视频任务。
        # 异常原文写入任务状态，API 调用方无需访问服务端日志也能定位问题。
        logger.exception(f"cross-post failed, task_id: {task_id}, error: {exc}")
        _record_cross_post_failure(task_id, exc, results)


def _run_cross_post_with_slot(*args, **kwargs) -> None:
    """执行发布任务，并确保成功、失败或异常时都会归还队列容量。"""
    try:
        _run_cross_post(*args, **kwargs)
    except Exception as exc:
        # _run_cross_post 已处理预期异常；这里是最后一道保护，避免未来新增
        # 逻辑抛出的异常只保存在无人读取的 Future 中。
        task_id = str(args[0]) if args else "unknown"
        logger.exception(f"cross-post worker crashed, task_id: {task_id}, error: {exc}")
        if args:
            _record_cross_post_failure(task_id, exc)
    finally:
        _cross_post_slots.release()


def _finalize_cross_post_future(task_id: str, future: Future) -> None:
    """清理 Future 注册，并确保取消、异常和状态写入失败都能收敛。"""
    _unregister_cross_post_future(task_id, future)

    try:
        error = future.exception()
    except CancelledError:
        logger.warning(f"cross-post future was cancelled, task_id: {task_id}")
        # Future 在开始执行前被取消时，worker 的 finally 不会运行，因此需要
        # 在回调中归还队列容量，并把持久化状态改为失败。
        _cross_post_slots.release()
        _record_cross_post_failure(
            task_id,
            RuntimeError("cross-post job was cancelled before execution"),
        )
        return
    except Exception as exc:
        logger.exception(
            f"failed to inspect cross-post future, task_id: {task_id}, error: {exc}"
        )
        _ensure_cross_post_terminal_state(task_id)
        return

    if error is not None:
        logger.error(
            f"cross-post future failed, task_id: {task_id}, "
            f"error: {type(error).__name__}: {error}"
        )

    _ensure_cross_post_terminal_state(task_id)


def _schedule_cross_post(
    task_id: str,
    video_paths: list[str],
    params: VideoParams,
    video_script: str,
    platforms: list[str],
    youtube_privacy_status: str,
    youtube_made_for_kids: bool = False,
    trigger: str = "auto",
) -> str | None:
    """提交后台发布任务；成功返回 None，调度失败返回可查询的错误原因。"""
    if not _cross_post_slots.acquire(blocking=False):
        error = "cross-post queue is full; publishing was skipped"
        logger.warning(
            f"skip cross-post because queue is full, task_id: {task_id}, "
            f"capacity: {_cross_post_max_pending_tasks}"
        )
        _patch_cross_post_state(
            task_id,
            cross_post_state=const.CROSS_POST_STATE_FAILED,
            cross_post_error=error,
            cross_post_owner=None,
        )
        _cross_post_run_meta[task_id] = {
            "trigger": trigger,
            "started_at": time.time(),
            "videos": list(video_paths),
            "video_subject": params.video_subject or "",
            "account": social_auto_upload.social_auto_upload_service.snapshot_account().get(
                "social_publish_account"
            ),
        }
        _record_publish_history(task_id, const.CROSS_POST_STATE_FAILED, None, error)
        return error

    try:
        future = _cross_post_executor.submit(
            _run_cross_post_with_slot,
            task_id,
            tuple(video_paths),
            params.video_subject or "",
            video_script,
            params.video_language or "",
            tuple(platforms),
            youtube_privacy_status,
            youtube_made_for_kids,
            upload_post.upload_post_service.snapshot_account(),
            social_auto_upload.social_auto_upload_service.snapshot_account(),
            trigger=trigger,
        )
        _register_cross_post_future(task_id, future)
        future.add_done_callback(partial(_finalize_cross_post_future, task_id))
        # 发布队列面板需要展示每个排队任务的目标平台；排队时冻结。
        _patch_cross_post_state(task_id, cross_post_platforms=list(platforms))
    except RuntimeError as exc:
        _unregister_cross_post_future(task_id)
        _cross_post_slots.release()
        logger.exception(
            f"failed to schedule cross-post, task_id: {task_id}, error: {exc}"
        )
        _patch_cross_post_state(
            task_id,
            cross_post_state=const.CROSS_POST_STATE_FAILED,
            cross_post_error=f"failed to schedule cross-post: {exc}",
            cross_post_owner=None,
        )
        _cross_post_run_meta[task_id] = {
            "trigger": trigger,
            "started_at": time.time(),
            "videos": list(video_paths),
            "video_subject": params.video_subject or "",
            "account": None,
        }
        _record_publish_history(
            task_id,
            const.CROSS_POST_STATE_FAILED,
            None,
            f"failed to schedule cross-post: {exc}",
        )
        return f"failed to schedule cross-post: {exc}"

    return None


def _restore_completed_task_from_disk(task_id: str) -> dict | None:
    """重启后内存状态为空时，从任务目录重建最小已完成状态。

    任务列表从磁盘扫描，而发布状态机在内存里；重启后手动发布历史
    任务必须先重建状态记录，否则 patch_task 会因任务不存在而拒绝写入。
    只接受 final-<序号>.mp4 成片；combined/临时文件不代表任务完成。
    """
    task_path = utils.task_dir(task_id)
    if not path.isdir(task_path):
        return None
    candidates = []
    try:
        names = os.listdir(task_path)
    except OSError:
        return None
    for name in names:
        if not (name.startswith("final-") and name.endswith(".mp4")):
            continue
        index_part = name[len("final-") : -len(".mp4")]
        full_path = path.join(task_path, name)
        if index_part.isdigit() and path.isfile(full_path):
            candidates.append((int(index_part), full_path))
    if not candidates:
        return None
    video_paths = [video_path for _, video_path in sorted(candidates)]

    subject = ""
    language = ""
    script_text = ""
    try:
        with open(path.join(task_path, "script.json"), encoding="utf-8") as file:
            payload = json.load(file)
        raw_params = payload.get("params")
        if isinstance(raw_params, dict):
            subject = raw_params.get("video_subject") or ""
            language = raw_params.get("video_language") or ""
        script_text = payload.get("script") or ""
    except Exception as exc:
        logger.warning(
            f"failed to load script.json while restoring task {task_id}: {exc}"
        )

    restored = {
        "task_id": task_id,
        "state": const.TASK_STATE_COMPLETE,
        "progress": 100,
        "videos": video_paths,
        "video_subject": subject,
        "video_language": language,
        "script": script_text,
    }
    # 用户显式点击发布才重建；目录已删除的任务不会走到这里。
    sm.state.update_task(
        task_id,
        state=const.TASK_STATE_COMPLETE,
        progress=100,
        videos=video_paths,
        video_subject=subject,
        video_language=language,
        script=script_text,
    )
    logger.info(f"restored completed task state from disk for manual publish: {task_id}")
    return restored


def publish_task_now(task_id: str) -> str | None:
    """手动触发已完成任务的跨平台发布；成功返回 None，否则返回错误原因。

    与自动发布共用同一队列与状态机，区别仅在于不受 auto_upload 开关
    门控：任一通道配置可用即可手动触发。发布失败不影响已成片视频。
    """
    task = sm.state.get_task(task_id)
    if not task:
        # 重启后内存状态丢失，但成片仍在磁盘上：从任务目录兜底重建。
        task = _restore_completed_task_from_disk(task_id)
    if not task:
        return "task state not found; cannot publish"
    if task.get("state") != const.TASK_STATE_COMPLETE:
        return "task is not complete; only finished videos can be published"
    if task.get("cross_post_state") in (
        const.CROSS_POST_STATE_PENDING,
        const.CROSS_POST_STATE_PROCESSING,
    ):
        return "a publish job is already queued or running for this task"

    video_paths = [p for p in (task.get("videos") or []) if path.isfile(p)]
    if not video_paths:
        return "no finished video files found for this task"

    # 手动触发只要求通道可用（enabled + CLI/API Key），不要求 auto_upload。
    platforms = []
    if social_auto_upload.social_auto_upload_service.is_configured():
        platforms += [
            platform
            for platform in social_auto_upload.social_auto_upload_service.platforms
            if social_auto_upload.is_sau_platform(platform)
        ]
    if upload_post.upload_post_service.is_configured():
        platforms += list(upload_post.upload_post_service.platforms)
    if not platforms:
        return (
            "no publishing channel is configured; "
            "enable domestic or overseas publishing in Settings first"
        )

    # 从 script.json 恢复生成时的参数与文案；元数据生成需要主题/语言/脚本。
    params = None
    video_script = task.get("script") or ""
    try:
        with open(
            path.join(utils.task_dir(task_id), "script.json"), encoding="utf-8"
        ) as file:
            payload = json.load(file)
        raw_params = payload.get("params")
        if isinstance(raw_params, dict):
            params = VideoParams.model_validate(raw_params)
        video_script = payload.get("script") or video_script
    except Exception as exc:
        logger.warning(
            f"failed to load script.json for manual publish, task_id: {task_id}, "
            f"error: {exc}"
        )
    if params is None:
        # 旧任务或清单损坏时用状态里的最小信息兜底，不阻断手动发布。
        params = VideoParams(
            video_subject=task.get("video_subject") or "",
            video_language=task.get("video_language") or "",
        )

    # 排队窗口内任务卡应立即可见 pending；调度失败时 _schedule_cross_post
    # 会自行改写为 failed，与自动发布链路的行为保持一致。
    _patch_cross_post_state(
        task_id,
        cross_post_state=const.CROSS_POST_STATE_PENDING,
        cross_post_results=None,
        cross_post_error=None,
        cross_post_owner=_cross_post_process_owner,
        cross_post_progress=0,
        cross_post_stage="queued",
        cross_post_platform=None,
        cross_post_log=[],
    )
    return _schedule_cross_post(
        task_id=task_id,
        video_paths=video_paths,
        params=params,
        video_script=video_script,
        platforms=platforms,
        youtube_privacy_status=upload_post.upload_post_service.youtube_privacy_status,
        youtube_made_for_kids=upload_post.upload_post_service.youtube_made_for_kids,
        trigger="manual",
    )


def _run_pipeline(
    task_id,
    params: VideoParams,
    stop_at: str = "video",
    voice_preview: dict | None = None,
    loomloom_video_request: loomloom.LoomLoomConfirmedVideoRequest | None = None,
    allow_server_file_input: bool = False,
    voxcpm_reference_audio: bytes | None = None,
    voxcpm_prompt_audio: bytes | None = None,
    voxcpm_prompt_text: str = "",
    jalapeno_video_endpoint: volcengine_seedance.SeedanceEndpoint | None = None,
    codex_image_context: codex_image.CodexImageContext | None = None,
):
    logger.info(f"start task: {task_id}, stop_at: {stop_at}")
    sm.state.update_task(
        task_id, state=const.TASK_STATE_PROCESSING, progress=5,
        failed_stage=None, error=None, error_key=None, error_params=None,
        videos=[], combined_videos=[], warnings=None, failed_video_index=None,
        generation_started_at=time.time(),
    )

    generation_progress.stage("preparing")

    if stop_at == "video" and params.subtitle_enabled:
        try:
            video.validate_subtitle_colors(params)
        except ValueError as exc:
            return _mark_task_failed(task_id, "preflight", str(exc))

    if stop_at in {"materials", "video"} and params.video_source not in _SUPPORTED_VIDEO_SOURCES:
        return _mark_task_failed(
            task_id, "preflight", f"unsupported video source: {params.video_source!r}"
        )

    if stop_at in {"materials", "video"}:
        # 备用源转移：主源未配置时按能力备用链自动切换，避免生成直接失败。
        # 解析必须先于逐源预检：后续 jalapeno/codex 等块看到的已是切换后来源。
        try:
            codex_ready = bool(codex_oauth.account_status())
        except (ValueError, OSError):
            codex_ready = False
        video_resolution = source_failover.resolve_video_source(
            config.snapshot_config_with_pending(config.app),
            preferred=params.video_source,
            codex_connected=codex_ready,
        )
        if not video_resolution.source:
            return _mark_task_failed(
                task_id,
                "preflight",
                "no usable video source; configured source chain unavailable: "
                + ", ".join(name for name, ok in video_resolution.attempts if not ok),
            )
        if video_resolution.switched:
            params.video_source = video_resolution.source

    if (
        stop_at == "video"
        and not getattr(params, "custom_audio_file", None)
        and params.voice_name
        and not voice.is_no_voice(params.voice_name)
    ):
        # 配音备用链：主配音未配置凭证时按备用槽切换；在线音色列表的服务
        # 无法安全自动挑音色，不参与自动切换（见 source_failover）。
        tts_resolution = source_failover.resolve_tts_server(
            config.snapshot_config_with_pending(config.ui),
            language=params.video_language,
        )
        if not tts_resolution.server:
            return _mark_task_failed(
                task_id,
                "preflight",
                "no usable tts server; configured voiceover chain unavailable: "
                + ", ".join(name for name, ok in tts_resolution.attempts if not ok),
            )
        if tts_resolution.switched:
            params.voice_name = tts_resolution.voice_name

    if (
        stop_at in {"materials", "video"}
        and params.video_source == "volcengine_seedance"
        and not volcengine_seedance.is_enabled()
    ):
        return _mark_task_failed(
            task_id,
            "preflight",
            "Volcano Engine Seedance requires an Ark API key",
        )

    if stop_at in {"materials", "video"} and params.video_source == "codex_image":
        try:
            if codex_image_context is None:
                codex_image_context = codex_image.capture_context()
            codex_image.assert_current(codex_image_context)
        except codex_oauth.CodexError as exc:
            return _mark_task_failed(
                task_id,
                "preflight",
                str(exc),
                details={"error_key": exc.key, "error_params": exc.params},
            )

    if stop_at in {"materials", "video"} and params.video_source == "jalapeno":
        try:
            # WebUI 已确认的配置跟随任务；其它入口在预检时冻结一次，避免
            # 后续素材提交重新读取被别的请求改写的 Key、模型或规格。
            if jalapeno_video_endpoint is None:
                jalapeno_video_endpoint = jalapeno_video.endpoint()
        except jalapeno_video.JalapenoVideoError as exc:
            return _mark_task_failed(task_id, "preflight", str(exc))

    if stop_at in {"materials", "video"} and params.video_source == "infistar":
        try:
            if not infistar_video.is_enabled():
                raise infistar_video.InfistarVideoError("Infistar video generation requires an API key")
            infistar_video.model_id()
            if params.video_aspect not in {"16:9", "9:16"}:
                raise infistar_video.InfistarVideoError("Infistar video currently supports 16:9 and 9:16")
        except infistar_video.InfistarVideoError as exc:
            return _mark_task_failed(task_id, "preflight", str(exc))

    if (
        stop_at in {"materials", "video"}
        and params.video_source == "ofox"
        and not ofox.is_enabled()
    ):
        return _mark_task_failed(
            task_id,
            "preflight",
            "OFox video generation requires an OFox API key",
        )

    if (
        stop_at in {"materials", "video"}
        and params.video_source == "metaso_minimax"
        and not metaso_minimax.is_enabled()
    ):
        return _mark_task_failed(
            task_id,
            "preflight",
            "Metaso MiniMax requires an API key",
        )

    if (
        stop_at in {"materials", "video"}
        and params.video_source == "muapi"
        and not muapi.is_enabled()
    ):
        return _mark_task_failed(
            task_id,
            "preflight",
            "MuAPI video generation requires a MuAPI API key",
        )

    if (
        stop_at in {"materials", "video"}
        and params.video_source == "openai_image"
        and not material.is_openai_image_enabled(
            config.snapshot_config_with_pending(config.app)
        )
    ):
        return _mark_task_failed(
            task_id,
            "preflight",
            "OpenAI image source requires openai_image_base_url and "
            "openai_image_model in config.toml (openai_image_api_keys is "
            "optional for local gateways that need no auth)",
        )

    # 只有完整成片流程需要视频配乐供应商。尽早阻止缺少 Key 的完整任务，避免
    # 先消耗 LLM、TTS 和素材服务额度；中间产物接口仍可独立使用。
    video_music_provider = _VIDEO_MUSIC_PROVIDERS.get(params.bgm_type)
    video_music_enabled = (
        stop_at == "video"
        and video_music_provider is not None
        and bgm_service.should_use_bgm(params.bgm_type, params.bgm_volume)
    )
    if video_music_enabled:
        service = video_music_provider["service"]
        display_name = video_music_provider["display_name"]

        # WebUI 会限制输入长度，但 API、CLI 和历史任务可以绕过前端控件。
        # 在生成脚本、配音和素材之前按供应商上限再次校验，避免完整视频合成后
        # 才由第三方请求拒绝。服务层仍保留同一校验，作为直接调用时的最后防线。
        music_prompt = _get_video_music_prompt(params)
        max_prompt_length = int(getattr(service, "MAX_PROMPT_LENGTH", 0) or 0)
        if max_prompt_length and len(music_prompt) > max_prompt_length:
            return _mark_task_failed(
                task_id,
                "preflight",
                (f"{display_name} music prompt exceeds {max_prompt_length} characters"),
            )

        # 配乐按 [任务指定来源, 配置主源, 备用1, 备用2] 逐个确认本次能不能真的生成：
        # 缺 Key、账号套餐不支持、离线资产没下载到位、任务没带乐谱规格都算不可用，
        # 换下一家继续。链上有可用来源时，生成阶段再按同一顺序逐个尝试；整条链都
        # 不可用则必须在昂贵步骤前失败，既不白烧 LLM/TTS/素材额度，也让用户看到到底
        # 缺什么（离线资产没到位时附带官网下载指引）。
        blockers = []
        for source_id in source_failover.music_source_candidates(
            config.snapshot_config_with_pending(config.app), preferred=params.bgm_type
        ):
            blocker = _music_source_blocker(source_id, params)
            if not blocker:
                break
            provider_name = _VIDEO_MUSIC_PROVIDERS[source_id]["display_name"]
            logger.warning(
                f"{provider_name} background music unavailable: "
                f"task_id={task_id}, reason={blocker}"
            )
            blockers.append(f"{provider_name}: {blocker}")
        else:
            return _mark_task_failed(
                task_id,
                "preflight",
                "no usable background music source in the fallback chain: "
                + "; ".join(blockers),
            )

    # 只有 script/terms 中间产物不需要 FFmpeg（它们不生成音频或视频）。API、
    # CLI 和 WebUI 都通过这个共享入口执行任务，因此在此统一探测，而不是
    # 分别在各个入口重复检查，能保证三条路径的行为一致。放在配乐 Key 校验
    # 之后，是为了不改变那些校验原有的"最先失败"顺序和错误信息。
    if stop_at not in ("script", "terms", "plan") and not utils.check_ffmpeg_ready():
        return _mark_task_failed(
            task_id,
            "preflight",
            "ffmpeg is not available; install ffmpeg or set app.ffmpeg_path "
            "in config.toml to a working ffmpeg executable",
        )

    # 1. Generate script
    generation_progress.stage("script")
    # 方案驱动执行（B4/B5）：携带方案时旁白由方案编译，不再走 LLM 文案；
    # 付费场景必须 confirmed（确认门禁）；库存源逐场景下载，本地引擎
    # 场景走关键帧链（B5）。无方案时下方快速路径逐字节不变。
    exec_plan = getattr(params, "script_plan", None)
    dialogue_series = None
    if exec_plan is not None:
        paid_scenes = [
            scene.id for scene in exec_plan.scenes
            if scene.engine == "cloud_ai" or scene.cost.tier == "paid"
        ]
        if paid_scenes and exec_plan.status != "confirmed":
            return _mark_task_failed(
                task_id,
                "preflight",
                "paid scenes require a confirmed plan: " + ", ".join(paid_scenes),
            )
        cloud_scenes = [
            scene.id for scene in exec_plan.scenes if scene.engine == "cloud_ai"
        ]
        if cloud_scenes:
            # 云端图生视频链是保留升级项（§5.3）：provider 层已支持
            # image_url 首尾帧条件化，任务编排接入在后续批次。
            return _mark_task_failed(
                task_id,
                "preflight",
                "cloud_ai scenes are not wired into plan-driven execution yet "
                "(use local_fl2v/local_i2v or stock): " + ", ".join(cloud_scenes),
            )
        local_scenes = [
            scene for scene in exec_plan.scenes
            if scene.engine in keyframe_chain.LOCAL_ENGINES
        ]
        stock_scenes = [
            scene for scene in exec_plan.scenes if scene.engine == "stock"
        ]
        if params.video_source == "local":
            if stock_scenes or not local_scenes:
                return _mark_task_failed(
                    task_id,
                    "preflight",
                    "video_source=local requires all scenes on local engines; "
                    "mixed plans need a stock source (pexels/pixabay/coverr)",
                )
        elif params.video_source not in {"pexels", "pixabay", "coverr"}:
            return _mark_task_failed(
                task_id,
                "preflight",
                "plan-driven execution supports stock sources "
                "(pexels/pixabay/coverr), local engine scenes, or a mix of both",
            )
        if local_scenes and not comfy_local.is_online():
            return _mark_task_failed(
                task_id,
                "preflight",
                "ComfyUI is not running; local engine scenes need it online "
                "(绘世启动器 one-click start), or switch the scenes to stock",
            )
        if dialogue_timeline.has_dialogue(exec_plan):
            # B6 多音色对白：角色音色路由必须在持久化系列里可解析，
            # 且不支持整段自定义音频替代（逐句合成是该模式的本体）。
            if getattr(params, "custom_audio_file", None):
                return _mark_task_failed(
                    task_id,
                    "preflight",
                    "dialogue mode synthesizes per-character audio; "
                    "custom_audio_file is not supported with non-narrator speakers",
                )
            try:
                dialogue_series = (
                    series_store.load_series(exec_plan.series_id)
                    if exec_plan.series_id
                    else None
                )
            except series_store.SeriesStoreError as exc:
                return _mark_task_failed(task_id, "preflight", str(exc))
            routing_error = dialogue_timeline.validate_dialogue_routing(
                exec_plan, dialogue_series
            )
            if routing_error:
                return _mark_task_failed(task_id, "preflight", routing_error)
        video_script = plan_compiler.plan_to_script(exec_plan)
        is_provider_error = False
    else:
        video_script = generate_script(task_id, params)
        # The LLM adapter uses a leading "Error: " as its failure sentinel. A
        # user-provided script may legitimately quote that text anywhere, including
        # at the beginning, so only interpret it for an LLM-generated script.
        is_provider_error = (
            not (params.video_script or "").strip()
            and isinstance(video_script, str)
            and video_script.startswith("Error: ")
        )
    if not video_script or is_provider_error:
        error = (
            video_script.removeprefix("Error: ").strip()
            if is_provider_error
            else "failed to generate video script"
        )
        return _mark_task_failed(task_id, "script", error)

    sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=10)

    if stop_at == "script":
        sm.state.update_task(
            task_id, state=const.TASK_STATE_COMPLETE, progress=100, script=video_script
        )
        return {"script": video_script}

    if stop_at == "plan":
        # 脚本方案阶段：在 script 之后、terms 之前插入。方案生成失败时
        # 降级保留 legacy 扁平脚本，经现有 warnings 通路提示，不阻断任务。
        generation_progress.stage("plan")
        plan = generate_plan(task_id, params, video_script)
        save_script_data(task_id, video_script, "", params)
        plan_warnings = []
        if plan is None:
            plan_warnings.append(
                {
                    "code": "script_plan_fallback",
                    "message": (
                        "script plan generation failed; legacy flat script kept "
                        "(fast mode unaffected)"
                    ),
                }
            )
        else:
            task_artifacts.write_script_plan(task_id, plan)
            # script.json 增加方案引用，便于任务清单追溯到具体修订。
            task_artifacts.patch_script_data(
                task_id,
                plan_revision=plan.get("revision"),
                series_id=plan.get("series_id"),
            )
            plan_warnings.extend(ScriptPlan.model_validate(plan).duration_warnings())
        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            script=video_script,
            plan=plan,
            warnings=plan_warnings or None,
        )
        return {"script": video_script, "plan": plan}

    generation_progress.stage("terms")
    # 2. Generate terms
    video_terms = ""
    if exec_plan is not None:
        # 逐场景 keywords 绑定替代全局 terms 轮询；扁平列表仅供产物兼容。
        video_terms = [
            term
            for terms in plan_compiler.scene_search_terms(exec_plan).values()
            for term in terms
        ]
    elif stop_at in {"terms", "materials", "video"} and params.video_source != "local":
        video_terms = generate_terms(task_id, params, video_script)
        if not video_terms:
            return _mark_task_failed(
                task_id,
                "terms",
                "failed to generate video search terms",
            )

    save_script_data(task_id, video_script, video_terms, params)

    if stop_at == "terms":
        sm.state.update_task(
            task_id, state=const.TASK_STATE_COMPLETE, progress=100, terms=video_terms
        )
        return {"script": video_script, "terms": video_terms}

    sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=20)

    generation_progress.stage("audio")
    # 3. Generate audio
    scene_windows = []
    scene_bindings = {}
    if exec_plan is not None and dialogue_timeline.has_dialogue(exec_plan):
        # B6 多音色对白：独立装配器（逐句 TTS 拼接），不走整篇旁白
        # 一次 TTS 主路径；窗口边界取累计样本偏移，无需字符插值。
        try:
            audio_file, audio_duration, sub_maker, scene_windows = (
                dialogue_timeline.assemble_dialogue_audio(
                    exec_plan,
                    dialogue_series,
                    path.join(utils.task_dir(task_id), "audio.mp3"),
                )
            )
        except dialogue_timeline.DialogueError as exc:
            return _mark_task_failed(task_id, "audio", str(exc))
    else:
        generate_audio_kwargs = {
            "voice_preview": voice_preview,
            "allow_server_file_input": allow_server_file_input,
        }
        if voxcpm_reference_audio is not None:
            generate_audio_kwargs["voxcpm_reference_audio"] = voxcpm_reference_audio
        if voxcpm_prompt_audio is not None:
            generate_audio_kwargs["voxcpm_prompt_audio"] = voxcpm_prompt_audio
            generate_audio_kwargs["voxcpm_prompt_text"] = voxcpm_prompt_text
        audio_file, audio_duration, sub_maker = generate_audio(
            task_id,
            params,
            video_script,
            **generate_audio_kwargs,
        )
        if not audio_file:
            return _mark_task_failed(
                task_id,
                "audio",
                "failed to prepare narration audio",
            )
        # 方案驱动（旁白主路径）：整篇一次 TTS 后，cues 按场景旁白
        # 字符边界切窗（§5.4）。
        if exec_plan is not None:
            scene_windows = plan_compiler.build_scene_windows(
                exec_plan, sub_maker, audio_duration
            )

    # measured_duration / subtitle_cues 回填并持久化（两条音频路径同契约）。
    if exec_plan is not None:
        exec_plan = plan_compiler.backfill_plan(exec_plan, scene_windows)
        task_artifacts.write_script_plan(
            task_id, exec_plan.model_dump(by_alias=True)
        )
        task_artifacts.patch_script_data(
            task_id,
            plan_revision=exec_plan.revision,
            series_id=exec_plan.series_id,
        )

    sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=30)

    if stop_at == "audio":
        # Full video jobs apply gain in the final mixer. Audio-only exports have
        # no mixer, so apply it here to an owned output (never a custom input).
        audio_volume = 1.0 if params.voice_volume is None else float(params.voice_volume)
        if audio_volume != 1.0:
            descriptor, output_file = tempfile.mkstemp(
                prefix="audio-export-", suffix=".mp3", dir=utils.task_dir(task_id)
            )
            os.close(descriptor)
            export_ready = False
            try:
                export_ready = voice.apply_audio_volume(audio_file, output_file, audio_volume)
                if not export_ready:
                    return _mark_task_failed(task_id, "audio", "failed to apply audio export volume")
            finally:
                if not export_ready:
                    try:
                        os.remove(output_file)
                    except OSError as exc:
                        logger.warning(f"failed to remove incomplete audio export: {exc}")
            audio_file = output_file
        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            audio_file=audio_file,
        )
        return {"audio_file": audio_file, "audio_duration": audio_duration}

    generation_progress.stage("subtitle")
    # 4. Generate subtitle
    subtitle_path = generate_subtitle(
        task_id, params, video_script, sub_maker, audio_file
    )

    if stop_at == "subtitle":
        if not subtitle_path:
            return _mark_task_failed(
                task_id,
                "subtitle",
                "failed to generate subtitles; verify the subtitle provider and timeline",
            )
        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            subtitle_path=subtitle_path,
        )
        return {"subtitle_path": subtitle_path}

    sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=40)

    generation_progress.stage("materials")
    # 5. Get video materials
    if exec_plan is not None:
        # 逐场景素材绑定：本地引擎场景走关键帧链（B5），库存场景
        # 只下自己时间窗需要的量；两类绑定汇入同一条显式时间线。
        scene_bindings = {}
        local_scenes = [
            scene for scene in exec_plan.scenes
            if scene.engine in keyframe_chain.LOCAL_ENGINES
        ]
        stock_scenes = [
            scene for scene in exec_plan.scenes if scene.engine == "stock"
        ]
        if local_scenes:
            try:
                local_bindings, scene_keyframes = keyframe_chain.generate_local_scene_videos(
                    task_id,
                    exec_plan,
                    scene_windows,
                    aspect=params.video_aspect,
                    progress_callback=_stage_progress_reporter(
                        task_id, 40, 45 if stock_scenes else 50
                    ),
                )
            except keyframe_chain.KeyframeChainError as exc:
                return _mark_task_failed(task_id, "materials", str(exc))
            scene_bindings.update(local_bindings)
            # 关键帧实际路径回填并持久化：共享边界帧约束（first ==
            # prev.last）回填后仍成立，增量重渲染与边界审查据此追溯。
            for scene in exec_plan.scenes:
                paths = scene_keyframes.get(scene.id)
                if paths:
                    scene.keyframe.first = paths["first"]
                    scene.keyframe.last = paths["last"]
            task_artifacts.write_script_plan(
                task_id, exec_plan.model_dump(by_alias=True)
            )
        if stock_scenes:
            stock_ids = {scene.id for scene in stock_scenes}
            stock_bindings = material.download_scene_materials(
                task_id,
                {
                    scene_id: terms
                    for scene_id, terms in plan_compiler.scene_search_terms(exec_plan).items()
                    if scene_id in stock_ids
                },
                {
                    window["scene_id"]: window["duration"]
                    for window in scene_windows
                    if window["scene_id"] in stock_ids
                },
                source=params.video_source,
                video_aspect=params.video_aspect,
                max_clip_duration=params.video_clip_duration,
                seed=_resolve_video_seed(task_id, params),
                progress_callback=_stage_progress_reporter(
                    task_id, 45 if local_scenes else 40, 50
                ),
            )
            scene_bindings.update(stock_bindings)
        missing_scenes = [
            scene.id for scene in exec_plan.scenes
            if not scene_bindings.get(scene.id)
        ]
        if missing_scenes:
            return _mark_task_failed(
                task_id,
                "materials",
                "no materials found for scenes: " + ", ".join(missing_scenes),
            )
        downloaded_videos = [
            file_path
            for files in scene_bindings.values()
            for file_path in files
        ]
    else:
        downloaded_videos = get_video_materials(
            task_id,
            params,
            video_terms,
            audio_duration,
            loomloom_video_request=loomloom_video_request,
            **({"codex_image_context": codex_image_context}
               if codex_image_context is not None else {}),
            **({"jalapeno_video_endpoint": jalapeno_video_endpoint}
               if jalapeno_video_endpoint is not None else {}),
        )
    if not downloaded_videos:
        return _mark_task_failed(
            task_id,
            "materials",
            "failed to prepare video materials",
        )

    if stop_at == "materials":
        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            materials=downloaded_videos,
        )
        return {"materials": downloaded_videos}

    sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=50)

    # 仅完整视频生成流程才需要处理视频拼接模式；
    # 这样可以避免 /subtitle 和 /audio 这类请求访问不存在的字段。
    if type(params.video_concat_mode) is str:
        params.video_concat_mode = VideoConcatMode(params.video_concat_mode)

    generation_progress.stage("rendering")
    # 6. Generate final videos
    partial_results = {}
    plan_context = (
        {"plan": exec_plan, "windows": scene_windows, "bindings": scene_bindings}
        if exec_plan is not None
        else None
    )
    try:
        final_video_paths, combined_video_paths, generation_warnings = generate_final_videos(
            task_id,
            params,
            downloaded_videos,
            audio_file,
            subtitle_path,
            audio_duration,
            partial_results=partial_results,
            plan_context=plan_context,
        )
    except Exception as exc:
        logger.exception(f"video batch failed, task_id: {task_id}, error: {exc}")
        # Warnings for the failing clip do not describe any usable output.
        completed_count = len(partial_results.get("videos", []))
        partial_results["warnings"] = [
            warning for warning in partial_results.get("warnings", [])
            if warning.get("video_index", 0) <= completed_count
        ] or None
        return _mark_task_failed(
            task_id, "video", f"{type(exc).__name__}: {exc}", details=partial_results,
        )

    if not final_video_paths:
        return _mark_task_failed(
            task_id,
            "video",
            "failed to generate final video",
        )

    logger.success(
        f"task {task_id} finished, generated {len(final_video_paths)} videos."
    )

    # 7. 先完成视频生成任务，再按需提交跨平台发布。第三方上传可能耗时
    # 数分钟，不应阻塞视频结果返回，也不能反向影响已经生成的成片。
    # 两个通道各自独立开关：国内 sau 通道为主，Upload-Post 为可选国外通道。
    upload_post_enabled = (
        upload_post.upload_post_service.is_configured()
        and upload_post.upload_post_service.auto_upload
    )
    social_enabled = (
        social_auto_upload.social_auto_upload_service.is_configured()
        and social_auto_upload.social_auto_upload_service.auto_upload
    )
    cross_post_enabled = upload_post_enabled or social_enabled
    platforms = []
    if social_enabled:
        # 只接受 sau 支持的平台 id，防止误配把国外平台路由进子进程通道。
        platforms += [
            platform
            for platform in social_auto_upload.social_auto_upload_service.platforms
            if social_auto_upload.is_sau_platform(platform)
        ]
    if upload_post_enabled:
        platforms += list(upload_post.upload_post_service.platforms)
    should_cross_post = cross_post_enabled and bool(platforms)
    if cross_post_enabled and not platforms:
        logger.warning(
            f"skip cross-post because no platforms are configured, task_id: {task_id}"
        )
    cross_post_state = const.CROSS_POST_STATE_PENDING if should_cross_post else None

    kwargs = {
        "videos": final_video_paths,
        "combined_videos": combined_video_paths,
        "script": video_script,
        "terms": video_terms,
        "audio_file": audio_file,
        "audio_duration": audio_duration,
        "subtitle_path": subtitle_path,
        "materials": downloaded_videos,
        "cross_post_state": cross_post_state,
        "cross_post_results": None,
        "cross_post_error": None,
        "cross_post_owner": _cross_post_process_owner if should_cross_post else None,
        "warnings": generation_warnings or None,
    }
    sm.state.update_task(
        task_id, state=const.TASK_STATE_COMPLETE, progress=100, **kwargs
    )

    if should_cross_post:
        scheduling_error = _schedule_cross_post(
            task_id=task_id,
            video_paths=final_video_paths,
            params=params,
            video_script=video_script,
            platforms=platforms,
            youtube_privacy_status=(
                upload_post.upload_post_service.youtube_privacy_status
            ),
            # 固定排队时的受众选择，之后修改 WebUI 不应改变已排队视频的声明。
            youtube_made_for_kids=(
                upload_post.upload_post_service.youtube_made_for_kids
            ),
        )
        # 队列满或线程池关闭属于同步可知的调度失败。任务状态已经由调度函数
        # 更新，这里同步修正返回快照，避免调用方收到与后续查询不一致的 pending。
        if scheduling_error:
            kwargs["cross_post_state"] = const.CROSS_POST_STATE_FAILED
            kwargs["cross_post_error"] = scheduling_error
            kwargs["cross_post_owner"] = None

    return kwargs


def start(
    task_id,
    params: VideoParams,
    stop_at: str = "video",
    voice_preview: dict | None = None,
    loomloom_video_request: loomloom.LoomLoomConfirmedVideoRequest | None = None,
    allow_server_file_input: bool = False,
    voxcpm_reference_audio: bytes | None = None,
    voxcpm_prompt_audio: bytes | None = None,
    voxcpm_prompt_text: str = "",
    jalapeno_video_endpoint: volcengine_seedance.SeedanceEndpoint | None = None,
    codex_image_context: codex_image.CodexImageContext | None = None,
):
    """
    执行任务流水线，并确保未预期异常也会转换成可查询的失败状态。

    ``allow_server_file_input`` 只供本机 CLI 使用。HTTP API 和 WebUI 必须保持
    默认值，让自定义音频始终受当前任务目录约束。
    """
    with generation_progress.task_scope(task_id):
        try:
            return _run_pipeline(
                task_id,
                params,
                stop_at=stop_at,
                voice_preview=voice_preview,
                loomloom_video_request=loomloom_video_request,
                allow_server_file_input=allow_server_file_input,
                voxcpm_reference_audio=voxcpm_reference_audio,
                voxcpm_prompt_audio=voxcpm_prompt_audio,
                voxcpm_prompt_text=voxcpm_prompt_text,
                **({"codex_image_context": codex_image_context}
                   if codex_image_context is not None else {}),
                **({"jalapeno_video_endpoint": jalapeno_video_endpoint}
                   if jalapeno_video_endpoint is not None else {}),
            )
        except Exception as exc:
            logger.exception(
                f"unexpected task pipeline failure, task_id: {task_id}, error: {exc}"
            )
            return _mark_task_failed(
                task_id,
                "pipeline",
                f"{type(exc).__name__}: {exc}",
            )


if __name__ == "__main__":
    task_id = "task_id"
    params = VideoParams(
        video_subject="金钱的作用",
        voice_name="zh-CN-XiaoyiNeural-Female",
        voice_rate=1.0,
    )
    start(task_id, params, stop_at="video")
