"""tool:geo_smart_search —— 高德智能地名纠偏与多轮锚点搜索(平台内置,反哺清单 P1-1)。"""

from __future__ import annotations

import json
from typing import Any

import httpx

from agentplatform.config import settings
from agentplatform.core.registry.builtin._geo_common import (
    FOOD_TYPES,
    format_poi,
    get_session_anchor,
    resolve_place_anchor,
    save_session_anchor,
    wgs84_to_gcj02,
)
from agentplatform.core.registry.builtin.meta import ResourceMeta

RESOURCE: ResourceMeta = {
    "id": "tool:geo_smart_search",
    "kind": "tool",
    "name": "geo_smart_search",
    "version": "1.0.0",
    "description": (
        "中文口语地点智能检索：自动用高德 inputtips 对谐音地名纠偏(返回 resolved_anchor 防止模型沿用错别字)，"
        "支持两段式地标+周边美食/店铺搜索与多轮会话地理锚点记忆。"
    ),
    "schema": {
        "parameters": {
            "type": "object",
            "properties": {
                "place": {"type": "string", "description": "地名/路名/商场名(可含口述谐音,空则复用当前GPS或上轮锚点)"},
                "keyword": {"type": "string", "description": "具体想找的菜品或店铺类型(如 热干面/咖啡/火锅)"},
                "intent": {"type": "string", "enum": ["food", "scenic", "place"], "description": "搜索意图"},
                "lat": {"type": "number", "description": "可选当前 GPS 纬度(WGS84)"},
                "lng": {"type": "number", "description": "可选当前 GPS 经度(WGS84)"},
                "city": {"type": "string", "description": "可选城市限定(如 上海/北京)"},
                "limit": {"type": "integer", "description": "返回条数,默认 5,最大 15"},
                "session_key": {"type": "string", "description": "可选会话键,用于读写多轮地理锚点"},
            },
            "required": [],
        },
        "returns": {"type": "string", "description": "JSON: resolved_anchor, anchor_location, pois[]"},
    },
}


async def run(
    place: str = "",
    keyword: str = "",
    intent: str = "place",
    lat: float | None = None,
    lng: float | None = None,
    city: str = "",
    limit: int = 5,
    session_key: str = "default",
) -> str:
    """高德智能搜索: inputtips 谐音纠偏 + 两段式周边搜索 + 会话锚点记忆。"""
    key = settings.amap_key.strip()
    if not key:
        return json.dumps({"ok": False, "error": "AMAP_KEY 未配置"}, ensure_ascii=False)

    cleaned_place = (place or "").strip()
    cleaned_kw = (keyword or "").strip()
    if not cleaned_place and not cleaned_kw and lat is None:
        anchor = get_session_anchor(session_key)
        if not anchor.get("loc"):
            return json.dumps({"ok": False, "error": "请至少提供 place、keyword 或经纬度"}, ensure_ascii=False)

    offset = max(1, min(int(limit or 5), 15))
    saved_anchor = get_session_anchor(session_key)
    user_loc = ""
    if lat is not None and lng is not None:
        glng, glat = wgs84_to_gcj02(float(lng), float(lat))
        user_loc = f"{glng:.6f},{glat:.6f}"
        save_session_anchor(
            session_key,
            loc=user_loc,
            name=saved_anchor.get("name", ""),
            city=city or saved_anchor.get("city", ""),
        )

    effective_city = (city or saved_anchor.get("city", "")).strip()
    effective_loc = user_loc or saved_anchor.get("loc", "")
    resolved_anchor = saved_anchor.get("name", "")
    anchor_loc = effective_loc
    asks_food = (intent or "").lower() == "food"
    pois: list[dict[str, Any]] = []

    try:
        async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
            # 1. 有明确地名: 先用 inputtips 纠偏并定位锚点
            if cleaned_place:
                aloc, aname = await resolve_place_anchor(
                    client, cleaned_place, city=effective_city, location=effective_loc
                )
                if aloc:
                    anchor_loc = aloc
                    resolved_anchor = aname
                    save_session_anchor(session_key, loc=aloc, name=aname, city=effective_city)

            # 2. 两段式: 基于锚点查周边餐饮或具体菜品/店铺
            if anchor_loc and (asks_food or cleaned_kw):
                ar_params: dict[str, Any] = {
                    "key": key,
                    "location": anchor_loc,
                    "radius": 1500 if cleaned_kw else 600,
                    "sortrule": "distance" if cleaned_kw else "weight",
                    "extensions": "all",
                    "offset": offset,
                    "page": 1,
                }
                if cleaned_kw:
                    ar_params["keywords"] = cleaned_kw[:30]
                else:
                    ar_params["types"] = FOOD_TYPES
                ar_resp = await client.get("https://restapi.amap.com/v3/place/around", params=ar_params)
                if ar_resp.status_code == 200 and ar_resp.json().get("status") == "1":
                    pois = [format_poi(p) for p in (ar_resp.json().get("pois") or [])[:offset]]

            # 3. 回退关键字文本搜索
            if not pois and (cleaned_place or cleaned_kw):
                q = f"{resolved_anchor or cleaned_place} {cleaned_kw}".strip()
                t_params: dict[str, Any] = {
                    "key": key,
                    "keywords": q[:40],
                    "offset": offset,
                    "page": 1,
                    "extensions": "all",
                }
                if effective_city:
                    t_params["city"] = effective_city
                t_resp = await client.get("https://restapi.amap.com/v3/place/text", params=t_params)
                if t_resp.status_code == 200 and t_resp.json().get("status") == "1":
                    pois = [format_poi(p) for p in (t_resp.json().get("pois") or [])[:offset]]
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"ok": False, "error": f"高德智能搜索失败: {exc}"}, ensure_ascii=False)

    return json.dumps(
        {
            "ok": True,
            "resolved_anchor": resolved_anchor,
            "anchor_location": anchor_loc,
            "pois": pois,
        },
        ensure_ascii=False,
    )
