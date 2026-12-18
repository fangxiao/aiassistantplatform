"""统一地理 LBS 服务 API (/api/geo/nearby, /api/geo/search)。

薄封装平台内置高德 LBS 能力(WGS84->GCJ02 纠偏、逆地理编码、谐音地名纠偏、
两段式周边 POI 搜索与会话地理锚点记忆)，统一收口鉴权、X-App-Id 埋点与限流。
"""

from __future__ import annotations

import json
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.analytics.context import get_app_id
from agentplatform.core.analytics.service import record_server_event_bg
from agentplatform.core.auth.dependencies import get_current_user
from agentplatform.core.auth.model import User
from agentplatform.core.db.session import get_session
from agentplatform.core.ops.guard import enforce_app_guard

router = APIRouter(prefix="/geo", tags=["geo"])


class GeoNearbyRequest(BaseModel):
    lat: float = Field(..., ge=-90.0, le=90.0)
    lng: float = Field(..., ge=-180.0, le=180.0)
    radius_m: int = Field(default=500, ge=50, le=3000)
    coord_type: Literal["wgs84", "gcj02"] = "wgs84"
    keywords: str = Field(default="", max_length=120)
    types: str = Field(default="", max_length=120)
    limit: int = Field(default=5, ge=1, le=15)
    session_key: str = Field(default="", max_length=128)


class GeoSearchRequest(BaseModel):
    place: str = Field(default="", max_length=120, description="地名/路名/商场名(支持口述谐音纠偏)")
    keyword: str = Field(default="", max_length=120, description="菜品或店铺类型(如 咖啡/火锅)")
    query: str = Field(default="", max_length=200, description="兼容单字段搜索词(place/keyword 均为空时使用)")
    intent: Literal["food", "scenic", "place"] = "place"
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lng: float | None = Field(default=None, ge=-180.0, le=180.0)
    city: str = Field(default="", max_length=64)
    limit: int = Field(default=5, ge=1, le=15)
    session_key: str = Field(default="default", max_length=128)


@router.post("/nearby")
async def geo_nearby_api(
    payload: GeoNearbyRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """经纬度纠偏 + 逆地理编码 + 周边景点/餐饮/商业 POI 查询。"""
    app_id = get_app_id()
    await enforce_app_guard(session, app_id)
    await session.commit()

    from agentplatform.core.registry.builtin import geo_nearby

    t0 = time.monotonic()
    raw = await geo_nearby.run(
        lat=payload.lat,
        lng=payload.lng,
        radius_m=payload.radius_m,
        coord_type=payload.coord_type,
        keywords=payload.keywords,
        types=payload.types,
        limit=payload.limit,
        session_key=payload.session_key,
    )
    latency_ms = int((time.monotonic() - t0) * 1000)
    data = json.loads(raw)
    if not data.get("ok", True) and data.get("error"):
        raise HTTPException(
            status_code=502, detail={"code": "geo_error", "message": str(data["error"])}
        )

    record_server_event_bg(
        event_name="geo_nearby",
        user_id=str(user.id),
        app_id=app_id,
        props={"city": data.get("city") or "", "hits": len(data.get("pois") or []), "latency_ms": latency_ms},
    )
    data["latency_ms"] = latency_ms
    return data


@router.post("/search")
async def geo_search_api(
    payload: GeoSearchRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """中文口语地名纠偏 + 两段式地标周边搜索 + 多轮会话地理锚点记忆。"""
    app_id = get_app_id()
    await enforce_app_guard(session, app_id)
    await session.commit()

    place = payload.place.strip() or (payload.query.strip() if not payload.keyword.strip() else "")
    keyword = payload.keyword.strip()

    from agentplatform.core.registry.builtin import geo_smart_search

    t0 = time.monotonic()
    raw = await geo_smart_search.run(
        place=place,
        keyword=keyword,
        intent=payload.intent,
        lat=payload.lat,
        lng=payload.lng,
        city=payload.city,
        limit=payload.limit,
        session_key=payload.session_key,
    )
    latency_ms = int((time.monotonic() - t0) * 1000)
    data = json.loads(raw)
    if not data.get("ok", True) and data.get("error"):
        raise HTTPException(
            status_code=502, detail={"code": "geo_error", "message": str(data["error"])}
        )

    record_server_event_bg(
        event_name="geo_search",
        user_id=str(user.id),
        app_id=app_id,
        props={"intent": payload.intent, "hits": len(data.get("pois") or []), "latency_ms": latency_ms},
    )
    data["latency_ms"] = latency_ms
    return data
