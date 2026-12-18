"""按 app_id 维度的 RPM 限流与每日 Token 预算软硬熔断护栏。"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.ops.service import get_app_config

# 进程内轻量滑动窗口(单实例部署零额外延迟): app_id -> timestamps(最近 60s)
_RPM_WINDOWS: dict[str, deque[float]] = defaultdict(deque)
# 今日 Token 计数: (utc_date, app_id) -> tokens
_DAILY_TOKENS: dict[tuple[str, str], int] = defaultdict(int)
# 80% 软预警去重: (utc_date, app_id)
_WARNED_TODAY: set[tuple[str, str]] = set()


def reset_guard_state() -> None:
    """清空内存限流/预算状态(仅测试用)。"""
    _RPM_WINDOWS.clear()
    _DAILY_TOKENS.clear()
    _WARNED_TODAY.clear()


def _today_key() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


async def enforce_app_guard(db: AsyncSession, app_id: str) -> None:
    """请求前置闸门:检查该 app_id 的 RPM 限流与每日 Token 预算上限。

    未配置或上限为 0 时直接放行;超限时抛 HTTP 429,不连累其他应用。
    """
    clean_app = (app_id or "platform_web").strip()[:64] or "platform_web"
    try:
        cfg = await get_app_config(db, clean_app)
    except Exception:  # noqa: BLE001  测试 FakeDB/表未就绪时放行
        return

    rpm_limit = int(cfg.get("rpm_limit") or 0)
    daily_budget = int(cfg.get("daily_token_budget") or 0)

    if rpm_limit > 0:
        now = time.monotonic()
        win = _RPM_WINDOWS[clean_app]
        while win and now - win[0] > 60.0:
            win.popleft()
        if len(win) >= rpm_limit:
            raise HTTPException(
                status_code=429,
                detail={
                    "code": "app_rate_limited",
                    "message": f"应用 {clean_app} 触发每分钟请求上限({rpm_limit} RPM),请稍后重试",
                },
            )
        win.append(now)

    if daily_budget > 0:
        today = _today_key()
        used = _DAILY_TOKENS.get((today, clean_app), 0)
        if used >= daily_budget:
            raise HTTPException(
                status_code=429,
                detail={
                    "code": "app_budget_exceeded",
                    "message": f"应用 {clean_app} 已达到今日 Token 预算上限({daily_budget}),已触发熔断保护",
                },
            )


def record_app_tokens(app_id: str, tokens: int, *, daily_budget: int = 0) -> int:
    """累计应用今日 Token 消耗;达到 80% 预算时异步推一次飞书软预警。"""
    if tokens <= 0:
        return 0
    clean_app = (app_id or "platform_web").strip()[:64] or "platform_web"
    today = _today_key()
    key = (today, clean_app)
    _DAILY_TOKENS[key] = _DAILY_TOKENS.get(key, 0) + int(tokens)
    used = _DAILY_TOKENS[key]

    if daily_budget > 0 and used >= int(daily_budget * 0.8) and key not in _WARNED_TODAY:
        _WARNED_TODAY.add(key)
        try:
            from agentplatform.core.llm.metrics import _send_feishu_alert

            pct = round(used / daily_budget * 100, 1)
            loop = asyncio.get_running_loop()
            loop.create_task(
                _send_feishu_alert(
                    f"应用 {clean_app} 今日 Token 预算已使用 {pct}%",
                    [
                        f"- 应用：{clean_app}",
                        f"- 今日已用：{used:,} / {daily_budget:,} tokens",
                        "- 说明：达到 100% 将自动触发该应用 429 熔断，不影响其他应用。",
                    ],
                )
            )
        except Exception:  # noqa: BLE001
            pass
    return used


def get_quota_snapshot() -> dict[str, Any]:
    """返回今日各 app_id 的实时 RPM 窗口与 Token 消耗快照(供管理台查看)。"""
    today = _today_key()
    now = time.monotonic()
    apps = set(_RPM_WINDOWS.keys()) | {a for (d, a) in _DAILY_TOKENS.keys() if d == today}
    items = []
    for a in sorted(apps):
        win = _RPM_WINDOWS.get(a)
        rpm_now = sum(1 for t in (win or ()) if now - t <= 60.0)
        items.append(
            {
                "app_id": a,
                "current_rpm": rpm_now,
                "today_tokens": _DAILY_TOKENS.get((today, a), 0),
                "warned_80pct": (today, a) in _WARNED_TODAY,
            }
        )
    return {"date": today, "apps": items}
