"""跨应用统一积分账本服务层（M56）。

核心不变量：
1. 账户余额永不为负（行级锁 FOR UPDATE + DB CheckConstraint 双重保障）；
2. (user_id, app_id, idempotency_key) 全局唯一，重复请求幂等返回原结果；
3. 每日赚取上限（分）与每日兑换上限（份）按 (user_id, app_id, UTC日) 强校验，
   可通过 app_configs.config 的 points_daily_earn_limit / points_daily_redeem_limit 热覆盖。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, time
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.config import settings
from agentplatform.core.ops.service import get_app_config
from agentplatform.core.points.model import PointsLedgerEntry, UserPointsAccount


class PointsError(Exception):
    status_code: int = 400
    code: str = "points_error"


class PointsInsufficientError(PointsError):
    status_code = 400
    code = "points_insufficient"


class PointsLimitExceededError(PointsError):
    status_code = 429
    code = "points_daily_limit_exceeded"


def _utc_day_start() -> datetime:
    now = datetime.now(UTC)
    return datetime.combine(now.date(), time.min, tzinfo=UTC)


def _clean_app_id(app_id: str | None) -> str:
    return (app_id or "platform_web").strip()[:64] or "platform_web"


def _clean_idem_key(key: str) -> str:
    k = (key or "").strip()
    if not k:
        raise PointsError("idempotency_key 不能为空")
    if len(k) > 128:
        raise PointsError("idempotency_key 过长（最长 128 字符）")
    return k


async def _resolve_limits(session: AsyncSession, app_id: str) -> dict[str, Any]:
    earn_limit = max(0, int(settings.points_daily_earn_limit))
    redeem_limit = max(0, int(settings.points_daily_redeem_limit))
    earn_require_server = False
    try:
        cfg_row = await get_app_config(session, app_id)
        cfg = cfg_row.get("config") or {}
        if "points_daily_earn_limit" in cfg and cfg["points_daily_earn_limit"] is not None:
            earn_limit = max(0, int(cfg["points_daily_earn_limit"]))
        if "points_daily_redeem_limit" in cfg and cfg["points_daily_redeem_limit"] is not None:
            redeem_limit = max(0, int(cfg["points_daily_redeem_limit"]))
        if cfg.get("points_earn_require_server"):
            earn_require_server = True
    except Exception:  # noqa: BLE001  测试/表未就绪时用默认值
        pass
    return {
        "earn_limit": earn_limit,
        "redeem_limit": redeem_limit,
        "earn_require_server": earn_require_server,
    }


async def _get_or_create_account(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> UserPointsAccount:
    stmt = select(UserPointsAccount).where(UserPointsAccount.user_id == user_id)
    if for_update:
        stmt = stmt.with_for_update()
    acc = (await session.execute(stmt)).scalar_one_or_none()
    if acc is not None:
        return acc
    acc = UserPointsAccount(
        user_id=user_id,
        balance=0,
        lifetime_earned=0,
        updated_at=datetime.now(UTC),
    )
    session.add(acc)
    await session.flush()
    if for_update:
        stmt2 = (
            select(UserPointsAccount)
            .where(UserPointsAccount.user_id == user_id)
            .with_for_update()
        )
        acc = (await session.execute(stmt2)).scalar_one()
    return acc


async def _get_today_stats(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    app_id: str,
) -> tuple[int, int]:
    day_start = _utc_day_start()
    earned_stmt = (
        select(func.coalesce(func.sum(PointsLedgerEntry.amount), 0))
        .where(
            PointsLedgerEntry.user_id == user_id,
            PointsLedgerEntry.app_id == app_id,
            PointsLedgerEntry.direction == "earn",
            PointsLedgerEntry.created_at >= day_start,
        )
    )
    redeemed_stmt = (
        select(func.coalesce(func.sum(PointsLedgerEntry.quantity), 0))
        .where(
            PointsLedgerEntry.user_id == user_id,
            PointsLedgerEntry.app_id == app_id,
            PointsLedgerEntry.direction == "redeem",
            PointsLedgerEntry.created_at >= day_start,
        )
    )
    today_earned = int((await session.execute(earned_stmt)).scalar_one() or 0)
    today_redeemed = int((await session.execute(redeemed_stmt)).scalar_one() or 0)
    return today_earned, today_redeemed


def _today_str() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


async def _ensure_welcome_bonus_locked(
    session: AsyncSession,
    *,
    acc: UserPointsAccount,
) -> bool:
    """新用户（及存量未领过的用户）终身一次自动发放新手礼包积分（不占每日活动上限）。"""
    bonus = max(0, int(settings.points_welcome_bonus))
    if bonus <= 0:
        return False
    idem = f"welcome:{acc.user_id}"
    existing = await _find_existing_entry(
        session, user_id=acc.user_id, app_id="global", idempotency_key=idem
    )
    if existing is not None:
        return False
    acc.balance = int(acc.balance) + bonus
    acc.lifetime_earned = int(acc.lifetime_earned) + bonus
    acc.updated_at = datetime.now(UTC)
    session.add(
        PointsLedgerEntry(
            user_id=acc.user_id,
            app_id="global",
            direction="earn",
            amount=bonus,
            quantity=1,
            balance_after=int(acc.balance),
            event_type="welcome_bonus",
            idempotency_key=idem,
            meta={"source": "auto_welcome"},
        )
    )
    await session.flush()
    return True


async def claim_daily_checkin(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    app_id: str,
) -> dict[str, Any]:
    """每日登录签到领取积分（全生态共享，同一 UTC 日只能领一次）。"""
    bonus = max(0, int(settings.points_daily_checkin_bonus))
    clean_app = _clean_app_id(app_id)
    today = _today_str()
    idem = f"daily_checkin:{today}"

    acc = await _get_or_create_account(session, user_id, for_update=True)
    await _ensure_welcome_bonus_locked(session, acc=acc)

    existing = await _find_existing_entry(
        session, user_id=user_id, app_id="global", idempotency_key=idem
    )
    today_earned, today_redeemed = await _get_today_stats(
        session, user_id=user_id, app_id=clean_app
    )
    limits = await _resolve_limits(session, clean_app)
    if existing is not None:
        return {
            "ok": True,
            "idempotent": True,
            "already_claimed": True,
            "entry_id": str(existing.id),
            "amount": int(existing.amount),
            "balance": int(acc.balance),
            "today_earned": today_earned,
            "today_earn_limit": limits["earn_limit"],
            "today_redeemed": today_redeemed,
            "today_redeem_limit": limits["redeem_limit"],
        }

    if bonus <= 0:
        raise PointsError("每日签到奖励当前未开启")

    acc.balance = int(acc.balance) + bonus
    acc.lifetime_earned = int(acc.lifetime_earned) + bonus
    acc.updated_at = datetime.now(UTC)
    entry = PointsLedgerEntry(
        user_id=user_id,
        app_id="global",
        direction="earn",
        amount=bonus,
        quantity=1,
        balance_after=int(acc.balance),
        event_type="daily_checkin",
        idempotency_key=idem,
        meta={"date": today, "trigger_app": clean_app},
    )
    session.add(entry)
    await session.flush()

    return {
        "ok": True,
        "idempotent": False,
        "already_claimed": False,
        "entry_id": str(entry.id),
        "amount": bonus,
        "balance": int(acc.balance),
        "today_earned": today_earned,
        "today_earn_limit": limits["earn_limit"],
        "today_redeemed": today_redeemed,
        "today_redeem_limit": limits["redeem_limit"],
    }


async def get_balance_summary(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    app_id: str,
) -> dict[str, Any]:
    clean_app = _clean_app_id(app_id)
    acc = await _get_or_create_account(session, user_id, for_update=True)
    await _ensure_welcome_bonus_locked(session, acc=acc)
    today_earned, today_redeemed = await _get_today_stats(
        session, user_id=user_id, app_id=clean_app
    )
    checkin_entry = await _find_existing_entry(
        session,
        user_id=user_id,
        app_id="global",
        idempotency_key=f"daily_checkin:{_today_str()}",
    )
    limits = await _resolve_limits(session, clean_app)
    return {
        "app_id": clean_app,
        "balance": int(acc.balance),
        "lifetime_earned": int(acc.lifetime_earned),
        "today_earned": today_earned,
        "today_earn_limit": limits["earn_limit"],
        "today_redeemed": today_redeemed,
        "today_redeem_limit": limits["redeem_limit"],
        "daily_checkin_bonus": max(0, int(settings.points_daily_checkin_bonus)),
        "daily_checkin_claimed": checkin_entry is not None,
    }


async def _find_existing_entry(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    app_id: str,
    idempotency_key: str,
) -> PointsLedgerEntry | None:
    stmt = select(PointsLedgerEntry).where(
        PointsLedgerEntry.user_id == user_id,
        PointsLedgerEntry.app_id == app_id,
        PointsLedgerEntry.idempotency_key == idempotency_key,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def earn_points(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    app_id: str,
    event_type: str,
    amount: int,
    idempotency_key: str,
    meta: dict[str, Any] | None = None,
    is_server_call: bool = True,
) -> dict[str, Any]:
    clean_app = _clean_app_id(app_id)
    clean_idem = _clean_idem_key(idempotency_key)
    clean_event = (event_type or "").strip()[:64]
    if not clean_event:
        raise PointsError("event_type 不能为空")
    if amount <= 0 or amount > 10000:
        raise PointsError("amount 必须在 1~10000 之间")

    limits = await _resolve_limits(session, clean_app)
    if limits["earn_require_server"] and not is_server_call:
        raise PointsError("该应用已限制积分发放仅允许后端 PAT 调用")

    acc = await _get_or_create_account(session, user_id, for_update=True)
    existing = await _find_existing_entry(
        session, user_id=user_id, app_id=clean_app, idempotency_key=clean_idem
    )
    if existing is not None:
        today_earned, today_redeemed = await _get_today_stats(
            session, user_id=user_id, app_id=clean_app
        )
        return {
            "ok": True,
            "idempotent": True,
            "entry_id": str(existing.id),
            "balance": int(acc.balance),
            "amount": int(existing.amount),
            "today_earned": today_earned,
            "today_earn_limit": limits["earn_limit"],
            "today_redeemed": today_redeemed,
            "today_redeem_limit": limits["redeem_limit"],
        }

    today_earned, today_redeemed = await _get_today_stats(
        session, user_id=user_id, app_id=clean_app
    )
    earn_limit = limits["earn_limit"]
    if earn_limit > 0 and today_earned + amount > earn_limit:
        raise PointsLimitExceededError(
            f"今日积分获取已达上限（已获 {today_earned}/{earn_limit}，本次请求 {amount}）"
        )

    acc.balance = int(acc.balance) + int(amount)
    acc.lifetime_earned = int(acc.lifetime_earned) + int(amount)
    acc.updated_at = datetime.now(UTC)

    entry = PointsLedgerEntry(
        user_id=user_id,
        app_id=clean_app,
        direction="earn",
        amount=int(amount),
        quantity=1,
        balance_after=int(acc.balance),
        event_type=clean_event,
        idempotency_key=clean_idem,
        meta=meta,
    )
    session.add(entry)
    await session.flush()

    return {
        "ok": True,
        "idempotent": False,
        "entry_id": str(entry.id),
        "balance": int(acc.balance),
        "amount": int(entry.amount),
        "today_earned": today_earned + int(amount),
        "today_earn_limit": earn_limit,
        "today_redeemed": today_redeemed,
        "today_redeem_limit": limits["redeem_limit"],
    }


async def redeem_points(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    app_id: str,
    reward_type: str,
    cost: int,
    quantity: int = 1,
    idempotency_key: str,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    clean_app = _clean_app_id(app_id)
    clean_idem = _clean_idem_key(idempotency_key)
    clean_reward = (reward_type or "").strip()[:64]
    if not clean_reward:
        raise PointsError("reward_type 不能为空")
    if cost <= 0 or cost > 100000:
        raise PointsError("cost 必须为正整数（1~100000）")
    if quantity <= 0 or quantity > 100:
        raise PointsError("quantity 必须在 1~100 之间")
    total_cost = int(cost) * int(quantity)

    limits = await _resolve_limits(session, clean_app)
    acc = await _get_or_create_account(session, user_id, for_update=True)
    existing = await _find_existing_entry(
        session, user_id=user_id, app_id=clean_app, idempotency_key=clean_idem
    )
    if existing is not None:
        today_earned, today_redeemed = await _get_today_stats(
            session, user_id=user_id, app_id=clean_app
        )
        return {
            "ok": True,
            "idempotent": True,
            "entry_id": str(existing.id),
            "reward_type": existing.event_type,
            "quantity": int(existing.quantity),
            "cost_total": int(existing.amount),
            "balance": int(acc.balance),
            "today_earned": today_earned,
            "today_earn_limit": limits["earn_limit"],
            "today_redeemed": today_redeemed,
            "today_redeem_limit": limits["redeem_limit"],
        }

    today_earned, today_redeemed = await _get_today_stats(
        session, user_id=user_id, app_id=clean_app
    )
    redeem_limit = limits["redeem_limit"]
    if redeem_limit > 0 and today_redeemed + quantity > redeem_limit:
        raise PointsLimitExceededError(
            f"今日兑换次数已达上限（已兑 {today_redeemed}/{redeem_limit}，本次请求 {quantity}）"
        )
    if int(acc.balance) < total_cost:
        raise PointsInsufficientError(
            f"积分余额不足（当前 {int(acc.balance)}，需要 {total_cost}）"
        )

    acc.balance = int(acc.balance) - total_cost
    acc.updated_at = datetime.now(UTC)

    entry = PointsLedgerEntry(
        user_id=user_id,
        app_id=clean_app,
        direction="redeem",
        amount=total_cost,
        quantity=int(quantity),
        balance_after=int(acc.balance),
        event_type=clean_reward,
        idempotency_key=clean_idem,
        meta=meta,
    )
    session.add(entry)
    await session.flush()

    return {
        "ok": True,
        "idempotent": False,
        "entry_id": str(entry.id),
        "reward_type": clean_reward,
        "quantity": int(quantity),
        "cost_total": total_cost,
        "balance": int(acc.balance),
        "today_earned": today_earned,
        "today_earn_limit": limits["earn_limit"],
        "today_redeemed": today_redeemed + int(quantity),
        "today_redeem_limit": redeem_limit,
    }


async def list_daily_tasks(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    app_id: str,
) -> dict[str, Any]:
    """返回当前应用配置的每日积分任务清单及该用户今日完成进度（零新表）。

    配置来源：app_configs.config["points_tasks"]（管理员可热改）。
    未配置时默认返回全局「每日登录签到」任务。
    """
    clean_app = _clean_app_id(app_id)
    day_start = _utc_day_start()
    limits = await _resolve_limits(session, clean_app)
    today_earned, _ = await _get_today_stats(session, user_id=user_id, app_id=clean_app)

    # 读取热配置中的任务清单
    configured_tasks: list[dict[str, Any]] = []
    try:
        cfg_row = await get_app_config(session, clean_app)
        raw_tasks = (cfg_row.get("config") or {}).get("points_tasks")
        if isinstance(raw_tasks, list):
            configured_tasks = [t for t in raw_tasks if isinstance(t, dict) and t.get("event_type")]
    except Exception:  # noqa: BLE001
        pass

    # 汇总今日各 event_type 完成次数（当前应用 + 全局 daily_checkin）
    cnt_stmt = (
        select(PointsLedgerEntry.event_type, func.count(PointsLedgerEntry.id))
        .where(
            PointsLedgerEntry.user_id == user_id,
            PointsLedgerEntry.direction == "earn",
            PointsLedgerEntry.created_at >= day_start,
            PointsLedgerEntry.app_id.in_([clean_app, "global"]),
        )
        .group_by(PointsLedgerEntry.event_type)
    )
    counts: dict[str, int] = {
        str(ev): int(c) for ev, c in (await session.execute(cnt_stmt)).all()
    }

    checkin_bonus = max(0, int(settings.points_daily_checkin_bonus))
    has_checkin = any(t.get("event_type") == "daily_checkin" for t in configured_tasks)
    tasks_out: list[dict[str, Any]] = []

    if not has_checkin and checkin_bonus > 0:
        done = counts.get("daily_checkin", 0)
        tasks_out.append(
            {
                "event_type": "daily_checkin",
                "title": "每日登录签到",
                "description": "全生态每日限领 1 次",
                "reward": checkin_bonus,
                "daily_limit": 1,
                "done_count": done,
                "completed": done >= 1,
                "action_type": "checkin",
                "target_path": None,
            }
        )

    for t in configured_tasks:
        ev = str(t["event_type"]).strip()[:64]
        daily_lim = max(0, int(t.get("daily_limit") or 1))
        done = counts.get(ev, 0)
        tasks_out.append(
            {
                "event_type": ev,
                "title": str(t.get("title") or ev)[:64],
                "description": str(t.get("description") or "")[:160],
                "reward": max(0, int(t.get("reward") or 0)),
                "daily_limit": daily_lim,
                "done_count": done,
                "completed": (daily_lim > 0 and done >= daily_lim),
                "action_type": "checkin" if ev == "daily_checkin" else "navigate",
                "target_path": t.get("target_path"),
            }
        )

    return {
        "app_id": clean_app,
        "today_earned": today_earned,
        "today_earn_limit": limits["earn_limit"],
        "tasks": tasks_out,
    }


async def list_ledger(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    app_id: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    capped = max(1, min(100, int(limit)))
    stmt = select(PointsLedgerEntry).where(PointsLedgerEntry.user_id == user_id)
    if app_id:
        stmt = stmt.where(PointsLedgerEntry.app_id == _clean_app_id(app_id))
    stmt = stmt.order_by(PointsLedgerEntry.created_at.desc()).limit(capped)
    rows = list((await session.execute(stmt)).scalars().all())
    return [
        {
            "id": str(r.id),
            "app_id": r.app_id,
            "direction": r.direction,
            "amount": int(r.amount),
            "quantity": int(r.quantity),
            "balance_after": int(r.balance_after),
            "event_type": r.event_type,
            "idempotency_key": r.idempotency_key,
            "meta": r.meta,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
