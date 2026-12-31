"""跨应用统一积分账本 API（M56）：
- GET  /api/points/balance   查询当前用户余额与该应用今日限额
- POST /api/points/earn      发放积分（幂等防重 + 每日上限 + 行锁）
- POST /api/points/redeem    核销兑换（幂等防重 + 每日上限 + 原子扣减）
- GET  /api/points/ledger    查询当前用户积分流水
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.analytics.context import get_app_id
from agentplatform.core.analytics.service import record_server_event_bg
from agentplatform.core.auth.dependencies import get_current_user
from agentplatform.core.auth.model import User
from agentplatform.core.db.session import get_session
from agentplatform.core.ops.guard import enforce_app_guard
from agentplatform.core.points import service as points_service

router = APIRouter(prefix="/points", tags=["points"])


class PointsEarnRequest(BaseModel):
    event_type: str = Field(..., min_length=1, max_length=64, description="业务事件类型，如 arcade_clear")
    amount: int = Field(..., ge=1, le=10000, description="发放积分数")
    idempotency_key: str = Field(..., min_length=1, max_length=128, description="幂等键，防重复领奖")
    meta: dict[str, Any] | None = None


class PointsRedeemRequest(BaseModel):
    reward_type: str = Field(..., min_length=1, max_length=64, description="奖励类型，如 extra_ai_quota")
    cost: int = Field(..., ge=1, le=100000, description="单份消耗积分数")
    quantity: int = Field(default=1, ge=1, le=100, description="兑换份数")
    idempotency_key: str = Field(..., min_length=1, max_length=128, description="幂等键，防重复扣分")
    meta: dict[str, Any] | None = None


@router.get("/balance")
async def get_balance(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    app_id = get_app_id()
    res = await points_service.get_balance_summary(
        session, user_id=user.id, app_id=app_id
    )
    await session.commit()
    return res


@router.post("/daily-checkin")
async def daily_checkin(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """每日登录领取积分（默认 100 分，全生态每日限领 1 次，幂等防重）。"""
    app_id = get_app_id()
    await enforce_app_guard(session, app_id)
    try:
        res = await points_service.claim_daily_checkin(
            session, user_id=user.id, app_id=app_id
        )
        await session.commit()
    except points_service.PointsError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc

    if not res.get("already_claimed"):
        record_server_event_bg(
            event_name="points_daily_checkin",
            user_id=str(user.id),
            app_id=app_id,
            props={"amount": res["amount"]},
        )
    return res


@router.post("/earn")
async def earn(
    payload: PointsEarnRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    app_id = get_app_id()
    await enforce_app_guard(session, app_id)
    auth_hdr = (request.headers.get("authorization") or "").strip()
    is_server_call = auth_hdr.lower().startswith("bearer ap_pat_") or auth_hdr.lower().startswith("bearer pat_")
    try:
        res = await points_service.earn_points(
            session,
            user_id=user.id,
            app_id=app_id,
            event_type=payload.event_type,
            amount=payload.amount,
            idempotency_key=payload.idempotency_key,
            meta=payload.meta,
            is_server_call=is_server_call or getattr(user, "role", None) == "admin",
        )
        await session.commit()
    except points_service.PointsError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc

    if not res.get("idempotent"):
        record_server_event_bg(
            event_name="points_earn",
            user_id=str(user.id),
            app_id=app_id,
            props={"event_type": payload.event_type, "amount": payload.amount},
        )
    return res


@router.post("/redeem")
async def redeem(
    payload: PointsRedeemRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    app_id = get_app_id()
    await enforce_app_guard(session, app_id)
    try:
        res = await points_service.redeem_points(
            session,
            user_id=user.id,
            app_id=app_id,
            reward_type=payload.reward_type,
            cost=payload.cost,
            quantity=payload.quantity,
            idempotency_key=payload.idempotency_key,
            meta=payload.meta,
        )
        await session.commit()
    except points_service.PointsError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc

    if not res.get("idempotent"):
        record_server_event_bg(
            event_name="points_redeem",
            user_id=str(user.id),
            app_id=app_id,
            props={
                "reward_type": payload.reward_type,
                "cost_total": res["cost_total"],
                "quantity": payload.quantity,
            },
        )
    return res


@router.get("/tasks")
async def tasks(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """返回当前应用配置的每日积分任务及今日完成进度（零新表，读 app_configs 热配置）。"""
    return await points_service.list_daily_tasks(
        session, user_id=user.id, app_id=get_app_id()
    )


@router.get("/ledger")
async def ledger(
    limit: int = Query(default=20, ge=1, le=100),
    app_only: bool = Query(default=False, description="True 时仅看当前 X-App-Id 的流水"),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> list[dict[str, Any]]:
    app_id = get_app_id() if app_only else None
    return await points_service.list_ledger(
        session, user_id=user.id, app_id=app_id, limit=limit
    )
