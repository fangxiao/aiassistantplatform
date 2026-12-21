"""运营与稳定性中台 API:
- POST /api/ops/feedback             统一用户点赞/点踩反馈(公开/可选登录)
- GET  /api/ops/config/{app_id}      获取应用热配置(供上层应用动态拉取)
- GET  /api/admin/ops/configs        列出全部应用热配置与限流预算(仅 admin)
- PUT  /api/admin/ops/configs/{id}   热更新应用配置/模型档位/RPM/日预算(仅 admin)
- GET  /api/admin/ops/feedback       查询 Bad Case 池与满意度汇总(仅 admin)
- GET  /api/admin/ops/quota          查看今日各应用实时 RPM 与 Token 消耗(仅 admin)
- POST /api/admin/ops/inspect        手动触发全链路体检 + 存储清理 + 可选推飞书(仅 admin)
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.analytics.context import get_app_id
from agentplatform.core.auth.dependencies import get_optional_current_user, require_admin
from agentplatform.core.auth.model import User
from agentplatform.core.db.session import get_session
from agentplatform.core.llm.metrics import get_request_id
from agentplatform.core.ops import guard as ops_guard
from agentplatform.core.ops import inspect as ops_inspect
from agentplatform.core.ops import service as ops_service

router = APIRouter(prefix="/ops", tags=["ops"])
admin_router = APIRouter(prefix="/admin/ops", tags=["admin"])


class FeedbackIn(BaseModel):
    app_id: str | None = Field(default=None, max_length=64)
    distinct_id: str | None = Field(default=None, max_length=128)
    request_id: str | None = Field(default=None, max_length=64)
    session_id: str | None = Field(default=None, max_length=128)
    plugin_id: str | None = Field(default=None, max_length=128)
    rating: int = Field(..., description="1=点赞, -1=点踩")
    category: str | None = Field(default=None, max_length=64)
    comment: str | None = Field(default=None, max_length=2000)
    input_excerpt: str | None = Field(default=None, max_length=2000)
    output_excerpt: str | None = Field(default=None, max_length=4000)
    meta: dict[str, Any] | None = None


class AppConfigUpdateIn(BaseModel):
    rpm_limit: int | None = Field(default=None, ge=0, le=100000)
    daily_token_budget: int | None = Field(default=None, ge=0)
    config: dict[str, Any] | None = None


@router.post("/feedback", status_code=201)
async def submit_feedback(
    payload: FeedbackIn,
    session: AsyncSession = Depends(get_session),
    user: User | None = Depends(get_optional_current_user),
) -> dict:
    """统一用户反馈与 Bad Case 上报(关联 request_id / app_id)。"""
    row = await ops_service.create_feedback(
        session,
        app_id=payload.app_id or get_app_id(),
        rating=payload.rating,
        distinct_id=payload.distinct_id,
        user_id=str(user.id) if user else None,
        request_id=payload.request_id or get_request_id() or None,
        session_id=payload.session_id,
        plugin_id=payload.plugin_id,
        category=payload.category,
        comment=payload.comment,
        input_excerpt=payload.input_excerpt,
        output_excerpt=payload.output_excerpt,
        meta=payload.meta,
    )
    await session.commit()
    return {"ok": True, "id": str(row.id)}


@router.get("/config/{app_id}")
async def read_app_config(
    app_id: str,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """读取指定应用的热配置(不含敏感凭据,供上层应用动态拉取)。"""
    cfg = await ops_service.get_app_config(session, app_id)
    return {
        "app_id": cfg["app_id"],
        "config": cfg["config"],
        "updated_at": cfg["updated_at"],
    }


@admin_router.get("/configs")
async def admin_list_configs(
    session: AsyncSession = Depends(get_session),
    _admin: User = Depends(require_admin),
) -> list[dict]:
    return await ops_service.list_app_configs(session)


@admin_router.put("/configs/{app_id}")
async def admin_upsert_config(
    app_id: str,
    payload: AppConfigUpdateIn,
    session: AsyncSession = Depends(get_session),
    admin: User = Depends(require_admin),
) -> dict:
    """热更新应用模型档位覆盖、Prompt/开关配置与 RPM/每日 Token 预算(秒级生效)。"""
    res = await ops_service.upsert_app_config(
        session,
        app_id=app_id,
        rpm_limit=payload.rpm_limit,
        daily_token_budget=payload.daily_token_budget,
        config=payload.config,
        updated_by=str(admin.email or admin.id),
    )
    await session.commit()
    return res


@admin_router.get("/feedback")
async def admin_list_feedback(
    days: int = Query(default=30, ge=1, le=90),
    app_id: str | None = Query(default=None),
    rating: int | None = Query(default=None, description="1=点赞, -1=点踩(Bad Case)"),
    limit: int = Query(default=100, ge=1, le=500),
    session: AsyncSession = Depends(get_session),
    _admin: User = Depends(require_admin),
) -> dict:
    return await ops_service.list_feedback(
        session, days=days, app_id=app_id, rating=rating, limit=limit
    )


@admin_router.get("/quota")
async def admin_quota_snapshot(
    _admin: User = Depends(require_admin),
) -> dict:
    """查看今日各应用的实时 RPM 与 Token 预算消耗。"""
    return ops_guard.get_quota_snapshot()


@admin_router.post("/inspect")
async def admin_trigger_inspect(
    push_feishu: bool = Query(default=False, description="是否立即推送飞书早报"),
    run_cleanup: bool = Query(default=True, description="是否顺带清理过期媒体缓存"),
    session: AsyncSession = Depends(get_session),
    _admin: User = Depends(require_admin),
) -> dict:
    """手动触发一次全链路健康体检 + 昨日经营汇总 + 存储清理。"""
    return await ops_inspect.run_daily_inspection(
        session, push_feishu=push_feishu, run_cleanup=run_cleanup
    )


@admin_router.get("/inspect/latest")
async def admin_latest_inspect(
    _admin: User = Depends(require_admin),
) -> dict:
    """读取最近一次自动/手动巡检报告。"""
    report = ops_inspect.load_latest_inspection()
    return report or {"overall_status": "none", "message": "暂无历史巡检记录"}


@admin_router.get("/inspect/history")
async def admin_inspect_history(
    limit: int = Query(default=14, ge=1, le=90),
    _admin: User = Depends(require_admin),
) -> list[dict]:
    """查看最近 N 天的每日巡检摘要列表。"""
    return ops_inspect.list_inspection_history(limit=limit)
