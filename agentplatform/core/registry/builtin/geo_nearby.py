"""tool:geo_nearby —— 高德 LBS 周边 POI 与逆地理编码(平台内置,反哺清单 P1-1)。"""

from __future__ import annotations

import json
from typing import Any

import httpx

from agentplatform.config import settings
from agentplatform.core.registry.builtin._geo_common import (
    SCENIC_TYPES,
    format_poi,
    save_session_anchor,
    wgs84_to_gcj02,
)
from agentplatform.core.registry.builtin.meta import ResourceMeta

RESOURCE: ResourceMeta = {
    "id": "tool:geo_nearby",
    "kind": "tool",
    "name": "geo_nearby",
    "version": "1.0.0",
    "description": (
        "根据经纬度自动做 WGS84->GCJ02 纠偏，返回高德逆地理编码地址及周边景点/餐饮/商业 POI 列表。"
    ),
    "schema": {
        "parameters": {
            "type": "object",
            "properties": {
                "lat": {"type": "number", "description": "纬度"},
                "lng": {"type": "number", "description": "经度"},
                "radius_m": {"type": "integer", "description": "搜索半径(米),默认 500,范围 50~3000"},
                "coord_type": {
                    "type": "string",
                    "enum": ["wgs84", "gcj02"],
                    "description": "坐标系:手机 GPS 传 wgs84(默认),高德坐标传 gcj02",
                },
                "keywords": {"type": "string", "description": "可选关键词过滤(如 咖啡/停车场/洗手间)"},
                "types": {"type": "string", "description": "可选高德 POI 分类码(空则默认风景名胜/文化场馆)"},
                "limit": {"type": "integer", "description": "返回条数,默认 5,最大 15"},
                "session_key": {"type": "string", "description": "可选会话键,用于记住当前地理锚点"},
            },
            "required": ["lat", "lng"],
        },
        "returns": {"type": "string", "description": "JSON: address, city, gcj02, pois[]"},
    },
}


async def run(
    lat: float,
    lng: float,
    radius_m: int = 500,
    coord_type: str = "wgs84",
    keywords: str = "",
    types: str = "",
    limit: int = 5,
    session_key: str = "",
) -> str:
    """查询经纬度所在地址与周边 POI。"""
    key = settings.amap_key.strip()
    if not key:
        return json.dumps({"ok": False, "error": "AMAP_KEY 未配置"}, ensure_ascii=False)

    radius = max(50, min(int(radius_m or 500), 3000))
    offset = max(1, min(int(limit or 5), 15))
    if (coord_type or "wgs84").lower() == "wgs84":
        gcj_lng, gcj_lat = wgs84_to_gcj02(float(lng), float(lat))
    else:
        gcj_lng, gcj_lat = float(lng), float(lat)
    loc_str = f"{gcj_lng:.6f},{gcj_lat:.6f}"

    address = ""
    city = ""
    pois: list[dict[str, Any]] = []
    try:
        async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
            regeo_resp = await client.get(
                "https://restapi.amap.com/v3/geocode/regeo",
                params={"key": key, "location": loc_str, "extensions": "base"},
            )
            if regeo_resp.status_code == 200:
                regeo = regeo_resp.json().get("regeocode") or {}
                address = str(regeo.get("formatted_address") or "")
                ac = regeo.get("addressComponent") or {}
                raw_city = ac.get("city") or ac.get("province") or ""
                city = raw_city if isinstance(raw_city, str) else ""

            ar_params: dict[str, Any] = {
                "key": key,
                "location": loc_str,
                "radius": radius,
                "offset": offset,
                "page": 1,
                "extensions": "all",
                "sortrule": "distance",
            }
            if keywords.strip():
                ar_params["keywords"] = keywords.strip()[:30]
            else:
                ar_params["types"] = (types or SCENIC_TYPES).strip()
            ar_resp = await client.get("https://restapi.amap.com/v3/place/around", params=ar_params)
            if ar_resp.status_code == 200 and ar_resp.json().get("status") == "1":
                pois = [format_poi(p) for p in (ar_resp.json().get("pois") or [])[:offset]]
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"ok": False, "error": f"高德查询失败: {exc}"}, ensure_ascii=False)

    if session_key:
        save_session_anchor(session_key, loc=loc_str, name=address, city=city)

    return json.dumps(
        {
            "ok": True,
            "address": address,
            "city": city,
            "gcj02": {"lat": round(gcj_lat, 6), "lng": round(gcj_lng, 6)},
            "pois": pois,
        },
        ensure_ascii=False,
    )
