"""高德 LBS 公共工具共享能力(反哺清单 P1-1):
- WGS-84 -> GCJ-02 国内坐标纠偏;
- 会话级地理锚点记忆(内存 LRU, 支持多轮追问「附近有什么吃的」);
- 高德 inputtips / place/text 谐音地名模糊纠偏。
"""

from __future__ import annotations

import math
from typing import Any

import httpx

from agentplatform.config import settings

_PI = math.pi
_A = 6378245.0
_EE = 0.00669342162296594323

# 会话级地理锚点缓存(最多保留 500 个会话防内存膨胀)
_SESSION_ANCHORS: dict[str, dict[str, str]] = {}
_MAX_ANCHOR_SESSIONS = 500

SCENIC_TYPES = "110000|140100|140200|140400|140500|140600"
FOOD_TYPES = "050000"


def wgs84_to_gcj02(lng: float, lat: float) -> tuple[float, float]:
    """将浏览器 GPS (WGS-84) 转换为高德坐标系 (GCJ-02);境外坐标原样返回。"""
    if not (72.004 <= lng <= 137.8347 and 0.8293 <= lat <= 55.8271):
        return lng, lat
    x, y = lng - 105.0, lat - 35.0
    dlat = (
        -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
        + (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
        + (20.0 * math.sin(y * _PI) + 40.0 * math.sin(y / 3.0 * _PI)) * 2.0 / 3.0
        + (160.0 * math.sin(y / 12.0 * _PI) + 320.0 * math.sin(y * _PI / 30.0)) * 2.0 / 3.0
    )
    dlng = (
        300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
        + (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
        + (20.0 * math.sin(x * _PI) + 40.0 * math.sin(x / 3.0 * _PI)) * 2.0 / 3.0
        + (150.0 * math.sin(x / 12.0 * _PI) + 300.0 * math.sin(x / 30.0 * _PI)) * 2.0 / 3.0
    )
    radlat = lat / 180.0 * _PI
    magic = 1.0 - _EE * math.sin(radlat) ** 2
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1.0 - _EE)) / (magic * sqrtmagic) * _PI)
    dlng = (dlng * 180.0) / (_A / sqrtmagic * math.cos(radlat) * _PI)
    return lng + dlng, lat + dlat


def save_session_anchor(session_key: str, *, loc: str, name: str = "", city: str = "") -> None:
    if not session_key or not loc:
        return
    if len(_SESSION_ANCHORS) >= _MAX_ANCHOR_SESSIONS and session_key not in _SESSION_ANCHORS:
        _SESSION_ANCHORS.pop(next(iter(_SESSION_ANCHORS)))
    _SESSION_ANCHORS[session_key] = {"loc": loc, "name": name, "city": city}


def get_session_anchor(session_key: str) -> dict[str, str]:
    return dict(_SESSION_ANCHORS.get(session_key) or {})


def clear_session_anchors() -> None:
    _SESSION_ANCHORS.clear()


async def resolve_place_anchor(
    client: httpx.AsyncClient,
    keyword: str,
    *,
    city: str = "",
    location: str = "",
) -> tuple[str, str]:
    """用高德 inputtips 优先做口述谐音地名纠偏,回退 place/text;返回 (gcj02_loc, resolved_name)。"""
    key = settings.amap_key.strip()
    if not key or not keyword.strip():
        return "", ""

    tip_params: dict[str, Any] = {"key": key, "keywords": keyword.strip()}
    if city:
        tip_params["city"] = city
    if location:
        tip_params["location"] = location
    tip_resp = await client.get("https://restapi.amap.com/v3/assistant/inputtips", params=tip_params)
    if tip_resp.status_code == 200:
        for tip in tip_resp.json().get("tips") or []:
            loc_str = tip.get("location")
            if isinstance(loc_str, str) and "," in loc_str:
                return loc_str, str(tip.get("name") or keyword)

    text_params: dict[str, Any] = {"key": key, "keywords": keyword.strip(), "offset": 1, "page": 1}
    if city:
        text_params["city"] = city
    text_resp = await client.get("https://restapi.amap.com/v3/place/text", params=text_params)
    if text_resp.status_code == 200:
        pois = text_resp.json().get("pois") or []
        if pois and isinstance(pois[0].get("location"), str) and "," in pois[0]["location"]:
            return pois[0]["location"], str(pois[0].get("name") or keyword)
    return "", ""


def format_poi(p: dict[str, Any]) -> dict[str, Any]:
    biz = p.get("biz_ext") if isinstance(p.get("biz_ext"), dict) else {}
    return {
        "name": str(p.get("name") or ""),
        "type": str(p.get("type") or ""),
        "address": str(p.get("address") or ""),
        "distance_m": int(float(p["distance"])) if str(p.get("distance") or "").replace(".", "", 1).isdigit() else None,
        "location": str(p.get("location") or ""),
        "rating": str(biz.get("rating") or ""),
        "cost": str(biz.get("cost") or ""),
    }
