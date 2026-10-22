"""软停止(M47-7/设计 032,Octop steer 吸收)。

用户点「停止」不再掐断传输让服务端吃 CancelledError——改为显式置位,
loop 在**工具轮边界**检查并干净收口:完成在途工具、正文按已产出 finalize,
附带可见提示。断连(非主动停止)仍走既有 CancelledError→partial 路径。
"""

import asyncio

# session_id(str) → Event;置位即请求软停
_STOP_FLAGS: dict[str, asyncio.Event] = {}
# 单飞锁:同会话并发消息排队(M47-7 排队续跑的雏形)
_SESSION_LOCKS: dict[str, asyncio.Lock] = {}


def request_stop(session_id: str) -> bool:
    ev = _STOP_FLAGS.get(session_id)
    if ev is None:
        return False
    ev.set()
    return True


def stop_requested(session_id: str | None) -> bool:
    if not session_id:
        return False
    ev = _STOP_FLAGS.get(session_id)
    return ev is not None and ev.is_set()


def clear_stop(session_id: str) -> None:
    _STOP_FLAGS.pop(session_id, None)


def session_lock(session_id: str) -> asyncio.Lock:
    """会话级单飞锁:同会话的第二条消息等待前一条完成(排队而非并发写)。"""
    lock = _SESSION_LOCKS.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _SESSION_LOCKS[session_id] = lock
    return lock
