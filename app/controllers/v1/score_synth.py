"""内置离线配乐的状态探测接口。

只读、不下载、不代下载：把 :func:`app.services.score_synth.status.probe` 的结构化结论交给
设置页、任务预检与任何需要判断"配乐能不能用"的调用方（含 AI agent）。

``verify=true`` 会触发一次深度检测（清单哈希、NumPy 注入、``studio.py`` 自检），需要读 80 多 MB
的音色库并起子进程，因此只在用户主动点"检测"时使用；页面初次打开一律走轻量探测。
"""

from fastapi import Depends, Query, Request

from app.controllers import base
from app.controllers.v1.base import new_router
from app.utils import utils

router = new_router(dependencies=[Depends(base.verify_token)])


@router.get("/score-synth/status", summary="Built-in offline score synthesis readiness")
def score_synth_status(
    request: Request,
    verify: bool = Query(
        False, description="Run the deep check (manifest hashes, NumPy injection, studio doctor)"
    ),
):
    """内置离线配乐是否可用；缺资产时给出下载地址、目标目录与期望的 SHA-256。"""
    from app.services.score_synth import status as score_status

    return utils.get_response(200, score_status.probe(verify=verify))
