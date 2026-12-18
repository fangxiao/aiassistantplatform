"""热配置中心、模型档位动态覆盖与统一用户反馈(Bad Case 池)服务。"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.ops.model import AppConfig, FeedbackEntry

# 轻量进程内热配置缓存: app_id -> (expire_ts, snapshot_dict)
_CONFIG_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHE_TTL_S = 30.0


def invalidate_config_cache(app_id: str | None = None) -> None:
    if app_id:
        _CONFIG_CACHE.pop(app_id, None)
    else:
        _CONFIG_CACHE.clear()


def _serialize_config(row: AppConfig) -> dict[str, Any]:
    return {
        "app_id": row.app_id,
        "rpm_limit": int(row.rpm_limit or 0),
        "daily_token_budget": int(row.daily_token_budget or 0),
        "config": dict(row.config or {}),
        "updated_by": row.updated_by,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


async def get_app_config(db: AsyncSession, app_id: str, *, use_cache: bool = True) -> dict[str, Any]:
    """获取指定 app_id 的热配置(无记录返回默认空配置,零报错)。"""
    clean_id = (app_id or "default").strip()[:64] or "default"
    now = time.time()
    if use_cache and clean_id in _CONFIG_CACHE:
        exp, cached = _CONFIG_CACHE[clean_id]
        if now < exp:
            return cached

    row = await db.get(AppConfig, clean_id)
    if row is None:
        data = {
            "app_id": clean_id,
            "rpm_limit": 0,
            "daily_token_budget": 0,
            "config": {},
            "updated_by": None,
            "updated_at": None,
        }
    else:
        data = _serialize_config(row)
    _CONFIG_CACHE[clean_id] = (now + _CACHE_TTL_S, data)
    return data


async def list_app_configs(db: AsyncSession) -> list[dict[str, Any]]:
    rows = list((await db.scalars(select(AppConfig).order_by(AppConfig.app_id))).all())
    return [_serialize_config(r) for r in rows]


async def upsert_app_config(
    db: AsyncSession,
    *,
    app_id: str,
    rpm_limit: int | None = None,
    daily_token_budget: int | None = None,
    config: dict[str, Any] | None = None,
    updated_by: str | None = None,
) -> dict[str, Any]:
    clean_id = app_id.strip()[:64]
    row = await db.get(AppConfig, clean_id)
    if row is None:
        row = AppConfig(
            app_id=clean_id,
            rpm_limit=max(0, int(rpm_limit or 0)),
            daily_token_budget=max(0, int(daily_token_budget or 0)),
            config=dict(config or {}),
            updated_by=updated_by,
            updated_at=datetime.now(UTC),
        )
        db.add(row)
    else:
        if rpm_limit is not None:
            row.rpm_limit = max(0, int(rpm_limit))
        if daily_token_budget is not None:
            row.daily_token_budget = max(0, int(daily_token_budget))
        if config is not None:
            row.config = dict(config)
        row.updated_by = updated_by
        row.updated_at = datetime.now(UTC)
    await db.flush()
    invalidate_config_cache(clean_id)
    return _serialize_config(row)


async def resolve_hot_model_override(
    db: AsyncSession,
    *,
    app_id: str,
    tier: str,
    has_media: bool = False,
) -> str | None:
    """从热配置解析模型档位覆盖(优先级: app 专属覆盖 > global 覆盖 > None 回退 .env)。"""
    key = "multimodal" if has_media else tier
    for candidate in (app_id, "global"):
        if not candidate:
            continue
        try:
            cfg = await get_app_config(db, candidate)
        except Exception:  # noqa: BLE001  热配置表未就绪或测试 FakeDB 时静默回退 .env
            continue
        overrides = (cfg.get("config") or {}).get("model_overrides")
        if isinstance(overrides, dict):
            val = str(overrides.get(key) or "").strip()
            if val:
                return val
    return None


# ── 统一用户反馈与 Bad Case 池 ─────────────────────────────────────────────


async def create_feedback(
    db: AsyncSession,
    *,
    app_id: str,
    rating: int,
    distinct_id: str | None = None,
    user_id: str | None = None,
    request_id: str | None = None,
    session_id: str | None = None,
    plugin_id: str | None = None,
    category: str | None = None,
    comment: str | None = None,
    input_excerpt: str | None = None,
    output_excerpt: str | None = None,
    meta: dict[str, Any] | None = None,
) -> FeedbackEntry:
    entry = FeedbackEntry(
        app_id=(app_id or "platform_web").strip()[:64],
        distinct_id=(distinct_id or "").strip()[:128] or None,
        user_id=(user_id or "").strip()[:128] or None,
        request_id=(request_id or "").strip()[:64] or None,
        session_id=(session_id or "").strip()[:128] or None,
        plugin_id=(plugin_id or "").strip()[:128] or None,
        rating=1 if rating >= 1 else -1,
        category=(category or "").strip()[:64] or None,
        comment=(comment or "").strip()[:2000] or None,
        input_excerpt=(input_excerpt or "").strip()[:2000] or None,
        output_excerpt=(output_excerpt or "").strip()[:4000] or None,
        meta=meta if isinstance(meta, dict) else None,
        created_at=datetime.now(UTC),
    )
    db.add(entry)
    await db.flush()
    return entry


async def list_feedback(
    db: AsyncSession,
    *,
    days: int = 30,
    app_id: str | None = None,
    rating: int | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    since = datetime.now(UTC) - timedelta(days=max(1, days))
    stmt = select(FeedbackEntry).where(FeedbackEntry.created_at >= since)
    if app_id:
        stmt = stmt.where(FeedbackEntry.app_id == app_id.strip())
    if rating in (1, -1):
        stmt = stmt.where(FeedbackEntry.rating == rating)
    stmt = stmt.order_by(FeedbackEntry.created_at.desc()).limit(min(max(1, limit), 500))
    rows = list((await db.scalars(stmt)).all())

    up_cnt = sum(1 for r in rows if r.rating > 0)
    down_cnt = sum(1 for r in rows if r.rating < 0)
    return {
        "days": days,
        "summary": {
            "total": len(rows),
            "thumbs_up": up_cnt,
            "thumbs_down": down_cnt,
            "satisfaction_rate": round(up_cnt / len(rows), 4) if rows else 0.0,
        },
        "items": [
            {
                "id": str(r.id),
                "app_id": r.app_id,
                "user_id": r.user_id,
                "distinct_id": r.distinct_id,
                "request_id": r.request_id,
                "session_id": r.session_id,
                "plugin_id": r.plugin_id,
                "rating": r.rating,
                "category": r.category,
                "comment": r.comment,
                "input_excerpt": r.input_excerpt,
                "output_excerpt": r.output_excerpt,
                "meta": r.meta,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ],
    }
