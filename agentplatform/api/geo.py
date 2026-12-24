"""统一地理 LBS 服务 API (/api/geo/nearby, /api/geo/search, /api/geo/ip)。

薄封装平台内置高德 LBS 能力(WGS84->GCJ02 纠偏、逆地理编码、谐音地名纠偏、
两段式周边 POI 搜索、会话地理锚点记忆与轻量 IP 省市定位)，统一收口鉴权、X-App-Id 埋点与限流。
"""

from __future__ import annotations

import ipaddress
import json
import time
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.config import settings
from agentplatform.core.analytics.context import get_app_id
from agentplatform.core.analytics.service import record_server_event_bg
from agentplatform.core.auth.dependencies import get_current_user, get_optional_current_user
from agentplatform.core.auth.model import User
from agentplatform.core.db.session import get_session
from agentplatform.core.ops.guard import enforce_app_guard

router = APIRouter(prefix="/geo", tags=["geo"])


def _extract_client_ip(request: Request, explicit_ip: str | None = None) -> str:
    """按 Cloudflare/反代优先级提取客户端 IP（显式参数 > CF-Connecting-IP > XFF > X-Real-IP > peer）。"""
    if explicit_ip and explicit_ip.strip():
        return explicit_ip.strip()
    for header in ("cf-connecting-ip", "x-forwarded-for", "x-real-ip"):
        raw = (request.headers.get(header) or "").strip()
        if not raw:
            continue
        candidate = raw.split(",")[0].strip()
        if candidate:
            return candidate
    return (request.client.host if request.client else "") or ""


def _is_public_ipv4(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
        return isinstance(addr, ipaddress.IPv4Address) and addr.is_global
    except ValueError:
        return False


def _amap_str(val: Any) -> str:
    """高德 v3/ip 在未命中时会返回空数组 []，统一归一化为字符串。"""
    return val.strip() if isinstance(val, str) else ""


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


@router.get("/ip")
async def geo_ip_api(
    request: Request,
    ip: str | None = Query(default=None, max_length=64, description="可选显式 IPv4；缺省自动取客户端真实 IP"),
    session: AsyncSession = Depends(get_session),
    user: User | None = Depends(get_optional_current_user),
) -> dict[str, Any]:
    """轻量免登录 IP 省市定位（复用高德 v3/ip，供注册页/初始化静默预填省市，零弹窗）。"""
    app_id = get_app_id()
    await enforce_app_guard(session, app_id)
    await session.commit()

    client_ip = _extract_client_ip(request, ip)
    key = settings.amap_key.strip()
    if not key:
        return {
            "ok": False,
            "ip": client_ip,
            "province": "",
            "city": "",
            "adcode": "",
            "region": "",
            "reason": "amap_key_missing",
        }
    if not _is_public_ipv4(client_ip):
        return {
            "ok": False,
            "ip": client_ip,
            "province": "",
            "city": "",
            "adcode": "",
            "region": "",
            "reason": "non_public_ipv4",
        }

    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.get(
                "https://restapi.amap.com/v3/ip",
                params={"key": key, "ip": client_ip},
            )
        latency_ms = int((time.monotonic() - t0) * 1000)
        body = resp.json() if resp.status_code == 200 else {}
    except Exception:  # noqa: BLE001
        latency_ms = int((time.monotonic() - t0) * 1000)
        return {
            "ok": False,
            "ip": client_ip,
            "province": "",
            "city": "",
            "adcode": "",
            "region": "",
            "latency_ms": latency_ms,
            "reason": "upstream_error",
        }

    province = _amap_str(body.get("province"))
    city = _amap_str(body.get("city"))
    adcode = _amap_str(body.get("adcode"))
    ok = str(body.get("status") or "") == "1" and bool(province or city)
    if province and city and province != city:
        region = f"{province}{city}"
    else:
        region = province or city

    record_server_event_bg(
        event_name="geo_ip",
        user_id=str(user.id) if user else None,
        app_id=app_id,
        props={"ok": ok, "province": province, "city": city, "latency_ms": latency_ms},
    )
    return {
        "ok": ok,
        "ip": client_ip,
        "province": province,
        "city": city,
        "adcode": adcode,
        "region": region,
        "latency_ms": latency_ms,
    }
