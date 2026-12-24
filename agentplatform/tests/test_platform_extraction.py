"""反哺清单全套能力集成测试:
- P0-1 统一语音服务层 (/api/voice/voices, /api/voice/asr, /api/voice/tts)
- P0-2 公开免登录应用发布模式 (/api/assistant-access/{token}/chat + 静默 KB + IP 限流)
- P1-1 高德 LBS 公共工具包 (tool:geo_nearby, tool:geo_smart_search, WGS84->GCJ02, 锚点记忆)
- P2   运维诊断 SearXNG WARP proxy error 探活 + KB 检索 RRF 分数口径
"""

from __future__ import annotations

import base64
import json
import uuid

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.api import assistant_access, diagnostics
from agentplatform.api import kb as kb_api
from agentplatform.config import settings
from agentplatform.core.agent.loop import AgentEvent
from agentplatform.core.plugin.model import Plugin, PluginReviewStatus
from agentplatform.core.registry.builtin import geo_nearby, geo_smart_search
from agentplatform.core.registry.builtin._geo_common import (
    clear_session_anchors,
    get_session_anchor,
    wgs84_to_gcj02,
)
from agentplatform.core.registry.service import seed_builtin
from agentplatform.core.voice import service as voice_service


class _FakeResp:
    def __init__(self, status_code: int = 200, json_data=None, content: bytes = b"", text: str = ""):
        self.status_code = status_code
        self._json = json_data
        self.content = content
        self.text = text or (json.dumps(json_data) if json_data is not None else "")

    def json(self):
        return self._json


# ── P2: SearXNG 探活 + KB RRF 分数口径 ─────────────────────────────────────


async def test_diagnostics_searxng_warp_proxy_error_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "web_search_provider", "searxng")
    monkeypatch.setattr(settings, "searxng_base_url", "http://searxng:8080")

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            return _FakeResp(
                200,
                {
                    "results": [],
                    "unresponsive_engines": [["google", "proxy error"], ["bing", "proxy error"]],
                },
            )

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    res = await diagnostics._probe_search()
    assert res.ok is False
    assert "warp proxy down" in res.detail


async def test_kb_search_returns_rrf_score_type(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    kb_resp = await client.post(
        "/api/kb/kbs",
        json={"name": "RRF口径库", "slug": "rrf_score_kb", "description": "测试"},
    )
    assert kb_resp.status_code == 201
    kb_id = kb_resp.json()["id"]

    async def fake_run_kb_search(db, kb_ids, args):
        return json.dumps({"hits": [{"chunk_id": "c1", "score": 0.0167, "content": "命中"}]})

    monkeypatch.setattr(kb_api, "run_kb_search", fake_run_kb_search)
    r = await client.post(f"/api/kb/kbs/{kb_id}/search", json={"query": "测试", "top_k": 3})
    assert r.status_code == 200
    body = r.json()
    assert body["score_type"] == "rrf"
    assert "RRF" in body["score_note"]
    assert len(body["hits"]) == 1


# ── P0-1: 统一语音服务层 ──────────────────────────────────────────────────────


async def test_voice_voices_and_markdown_clean(client: AsyncClient) -> None:
    r = await client.get("/api/voice/voices")
    assert r.status_code == 200
    voices = r.json()
    ids = {v["id"] for v in voices}
    assert "mimo:冰糖" in ids
    assert "zh-HK-HiuMaanNeural" in ids

    r_en = await client.get("/api/voice/voices?lang=en")
    assert r_en.status_code == 200
    assert all(v["lang"] == "en" for v in r_en.json())

    cleaned = voice_service.clean_for_speech("### 标题\n**重点** ```python\nx=1\n``` [链接]")
    assert cleaned == "标题 重点 链接"


async def test_voice_asr_failover_and_tts_mimo(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "voice_mimo_api_keys", "bad-key-1")
    monkeypatch.setattr(settings, "voice_siliconflow_api_key", "sf-key")
    monkeypatch.setattr(settings, "voice_groq_api_key", "")

    calls: list[str] = []

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None, data=None, files=None):
            calls.append(url)
            if "xiaomimimo" in url:
                # 模拟 MiMo ASR 限流失败，触发降级到硅基流动; MiMo TTS 返回音频
                if json and json.get("model") == settings.voice_mimo_asr_model:
                    return _FakeResp(429, {"error": "rate_limit"})
                return _FakeResp(
                    200,
                    {
                        "choices": [
                            {
                                "message": {
                                    "audio": {"data": base64.b64encode(b"ID3fake-mp3").decode("ascii")}
                                }
                            }
                        ]
                    },
                )
            if "siliconflow" in url:
                return _FakeResp(200, {"text": "浦乐汇附近有什么吃的😊"})
            return _FakeResp(500)

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

    r_asr = await client.post(
        "/api/voice/asr",
        files={"file": ("clip.wav", b"RIFFfakewav", "audio/wav")},
        data={"lang": "zh", "context": "浦乐汇"},
    )
    assert r_asr.status_code == 200
    asr_body = r_asr.json()
    assert asr_body["provider"] == "siliconflow"
    assert asr_body["text"] == "浦乐汇附近有什么吃的"
    assert isinstance(asr_body["latency_ms"], int)

    r_tts = await client.post(
        "/api/voice/tts",
        json={"text": "**你好世界**", "voice": "mimo:冰糖"},
    )
    assert r_tts.status_code == 200
    assert r_tts.headers["content-type"].startswith("audio/mpeg")
    assert r_tts.content == b"ID3fake-mp3"


# ── P0-2: 公开免登录应用发布模式 ─────────────────────────────────────────────


async def test_public_app_publish_chat_and_rate_limit(
    client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_builtin(session)
    # 部署并审批插件
    dep = await client.post(
        "/api/plugins/deploy",
        json={
            "name": "public-guide",
            "display_name": "公开导游",
            "version": "1.0.0",
            "description": "免登录公开导游助手",
            "model": "auto",
            "depends_on": [],
            "skills": [],
            "tools": [],
        },
    )
    assert dep.status_code == 201
    plugin_id = uuid.UUID(dep.json()["id"])
    plugin = await session.get(Plugin, plugin_id)
    assert plugin is not None
    plugin.review_status = PluginReviewStatus.approved
    await session.commit()

    # 创建一个知识库并在 publish 时静默绑定
    kb_resp = await client.post(
        "/api/kb/kbs",
        json={"name": "导游特展库", "slug": "guide_exhibit", "description": "特展资料"},
    )
    assert kb_resp.status_code == 201
    kb_id = kb_resp.json()["id"]

    pub = await client.post(
        f"/api/assistant-access/plugins/{plugin_id}/publish",
        json={"default_kb_ids": [kb_id]},
    )
    assert pub.status_code == 200
    pub_body = pub.json()
    token = pub_body["access_token"]
    assert pub_body["default_kb_ids"] == [kb_id]

    async def fake_stream(db, session_id, user_message, images=None, prior_history=None, **kw):
        yield AgentEvent(type="delta", text="欢迎来到公开导游！")
        yield AgentEvent(type="round_end", had_tool_calls=False)
        yield AgentEvent(type="done", usage={"prompt_tokens": 5, "completion_tokens": 6})

    monkeypatch.setattr(assistant_access, "agent_stream_for_session", fake_stream)
    monkeypatch.setattr(settings, "e2e_no_ratelimit", False)
    monkeypatch.setattr(settings, "public_app_rate_limit_per_min", 2)
    assistant_access._PUBLIC_IP_MIN_HITS.clear()
    assistant_access._PUBLIC_IP_DAY_HITS.clear()

    # 匿名访客(无 Authorization)调用非流式公开对话
    r1 = await client.post(
        f"/api/assistant-access/{token}/chat",
        headers={"Authorization": "", "X-Forwarded-For": "203.0.113.9"},
        json={"content": "你好", "stream": False},
    )
    assert r1.status_code == 200
    assert r1.json()["reply"] == "欢迎来到公开导游！"

    # 第二次流式对话成功
    r2 = await client.post(
        f"/api/assistant-access/{token}/chat",
        headers={"Authorization": "", "X-Forwarded-For": "203.0.113.9"},
        json={"content": "再讲讲", "stream": True},
    )
    assert r2.status_code == 200
    assert "欢迎来到公开导游！" in r2.text

    # 第三次触发同 IP 每分钟限流 429
    r3 = await client.post(
        f"/api/assistant-access/{token}/chat",
        headers={"Authorization": "", "X-Forwarded-For": "203.0.113.9"},
        json={"content": "超限测试", "stream": False},
    )
    assert r3.status_code == 429


# ── P1-1: 高德 LBS 公共工具包 ─────────────────────────────────────────────────


async def test_geo_tools_wgs84_inputtips_and_session_anchor(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. WGS84 -> GCJ02 纠偏(境内有偏置,境外原样返回)
    g_lng, g_lat = wgs84_to_gcj02(121.4737, 31.2304)
    assert abs(g_lng - 121.4737) > 0.001
    assert wgs84_to_gcj02(-74.006, 40.7128) == (-74.006, 40.7128)

    clear_session_anchors()
    monkeypatch.setattr(settings, "amap_key", "fake-amap-key")

    class FakeAmapClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            if "geocode/regeo" in url:
                return _FakeResp(
                    200,
                    {
                        "status": "1",
                        "regeocode": {
                            "formatted_address": "上海市浦东新区浦乐汇",
                            "addressComponent": {"city": "上海市"},
                        },
                    },
                )
            if "assistant/inputtips" in url:
                return _FakeResp(
                    200,
                    {"tips": [{"name": "浦乐汇", "location": "121.498000,31.181000"}]},
                )
            if "place/around" in url:
                return _FakeResp(
                    200,
                    {
                        "status": "1",
                        "pois": [
                            {
                                "name": "老字号面馆",
                                "type": "餐饮服务;中餐厅",
                                "address": "昌里路100号",
                                "distance": "120",
                                "location": "121.498500,31.181200",
                                "biz_ext": {"rating": "4.8", "cost": "35"},
                            }
                        ],
                    },
                )
            return _FakeResp(404)

    monkeypatch.setattr(httpx, "AsyncClient", FakeAmapClient)

    # 2. geo_nearby 写入锚点
    nearby = json.loads(await geo_nearby.run(lat=31.18, lng=121.49, session_key="s-geo-1"))
    assert nearby["ok"] is True
    assert nearby["city"] == "上海市"
    assert nearby["pois"][0]["name"] == "老字号面馆"

    # 3. geo_smart_search 谐音「普勒惠」→「浦乐汇」纠偏并更新锚点
    smart = json.loads(
        await geo_smart_search.run(place="普勒惠", keyword="面馆", intent="food", session_key="s-geo-2")
    )
    assert smart["ok"] is True
    assert smart["resolved_anchor"] == "浦乐汇"
    assert smart["pois"][0]["name"] == "老字号面馆"
    assert get_session_anchor("s-geo-2")["name"] == "浦乐汇"


async def test_geo_ip_endpoint_amap_and_graceful_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """GET /api/geo/ip 免登录复用高德 v3/ip：公网 IPv4 返回省市，内网/境外平滑降级 ok=False。"""
    from types import SimpleNamespace

    from agentplatform.api.geo import geo_ip_api

    monkeypatch.setattr(settings, "amap_key", "fake-amap-key")

    class _FakeSession:
        async def commit(self) -> None:
            return None

    async def _noop_guard(_session, _app_id):
        return None

    monkeypatch.setattr("agentplatform.api.geo.enforce_app_guard", _noop_guard)
    monkeypatch.setattr("agentplatform.api.geo.record_server_event_bg", lambda **kw: None)

    class _FakeAmapIpClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            assert "v3/ip" in url
            if (params or {}).get("ip") == "114.247.50.2":
                return _FakeResp(
                    200,
                    {"status": "1", "province": "北京市", "city": "北京市", "adcode": "110000"},
                )
            return _FakeResp(
                200,
                {"status": "1", "province": [], "city": [], "adcode": []},
            )

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAmapIpClient)

    req_bj = SimpleNamespace(
        headers={"cf-connecting-ip": "114.247.50.2"},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    res_bj = await geo_ip_api(req_bj, ip=None, session=_FakeSession(), user=None)
    assert res_bj["ok"] is True
    assert res_bj["province"] == "北京市"
    assert res_bj["city"] == "北京市"
    assert res_bj["region"] == "北京市"
    assert res_bj["adcode"] == "110000"

    # 私网 IP 直接平滑降级不打上游
    req_priv = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))
    res_priv = await geo_ip_api(req_priv, ip=None, session=_FakeSession(), user=None)
    assert res_priv["ok"] is False
    assert res_priv["reason"] == "non_public_ipv4"

    # 境外 IP 高德返回空数组 [] 时不崩溃
    res_foreign = await geo_ip_api(req_priv, ip="8.8.8.8", session=_FakeSession(), user=None)
    assert res_foreign["ok"] is False
    assert res_foreign["province"] == ""
    assert res_foreign["city"] == ""
