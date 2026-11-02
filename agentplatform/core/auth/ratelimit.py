"""登录/注册限频(M24/需求 013 A5):进程内滑窗,单实例足够(trial)。"""

import time
from collections import defaultdict, deque

_hits: dict[str, deque] = defaultdict(deque)
_fail: dict[str, list] = []  # placeholder 下方用 dict


def _slide(key: str, limit: int, window_s: float) -> bool:
    """记录一次并判断是否放行;进程重启即清零(可接受)。"""
    now = time.monotonic()
    q = _hits[key]
    while q and now - q[0] > window_s:
        q.popleft()
    if len(q) >= limit:
        return False
    q.append(now)
    return True


def allow_ip_auth(ip: str) -> bool:
    """登录/注册共用:IP 5 次/分钟。"""
    return _slide(f"ip:{ip}", 5, 60.0)


def allow_ip_register(ip: str) -> bool:
    """注册:IP 3 个/小时。"""
    return _slide(f"reg:{ip}", 3, 3600.0)


_account_lock: dict[str, tuple[int, float, float]] = {}  # (count, count_window_end, locked_until)


def account_locked(email: str) -> bool:
    info = _account_lock.get(email)
    return bool(info and time.monotonic() < info[2])


def record_login_fail(email: str) -> None:
    """连续失败 5 次(5 分钟计数窗)锁 15 分钟;成功登录由 clear 重置。

    P1 误写为任一次失败即 until=now+900(一错密码就锁 15 分钟);P2 修正为
    计数窗与锁定截止分离。
    """
    info = _account_lock.get(email)
    now = time.monotonic()
    in_window = info is not None and now < info[1]
    count = (info[0] + 1) if in_window else 1
    locked_until = now + 900 if count >= 5 else (info[2] if in_window and now < info[2] else 0.0)
    _account_lock[email] = (count, now + 300, locked_until)


def clear_login_fail(email: str) -> None:
    _account_lock.pop(email, None)


def allow_resend(user_id: str) -> bool:
    """验证邮件重发(M24 P2 B3.2):1 次/分钟 且 3 次/天。"""
    return _slide(f"resend-m:{user_id}", 1, 60.0) and _slide(f"resend-d:{user_id}", 3, 86400.0)


def allow_cli_code(user_id: str) -> bool:
    """CLI 授权码签发(019):10 次/分钟/用户。"""
    return _slide(f"cli-code:{user_id}", 10, 60.0)


def allow_cli_token(ip: str) -> bool:
    """CLI 授权码换令牌(019):10 次/分钟/IP。"""
    return _slide(f"cli-token:{ip}", 10, 60.0)


def allow_decide_tool(user_id: str) -> bool:
    """tool:decide(设计 041):60 次/分钟/用户,防 skill 循环失控。"""
    return _slide(f"decide:{user_id}", 60, 60.0)
