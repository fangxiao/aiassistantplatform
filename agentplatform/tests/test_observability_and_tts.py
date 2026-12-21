"""可观测性(X-Request-Id/LLM指标/飞书告警)、统一TTS缓存口音分段、KB幂等更新单元测试。"""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from agentplatform.config import settings
from agentplatform.core.auth.dependencies import get_current_user, require_admin
from agentplatform.core.db.session import get_session
from agentplatform.core.llm import crypto, metrics
from agentplatform.core.llm.client import OpenAIClient
from agentplatform.core.llm.model import LlmEndpoint
from agentplatform.core.voice import service as voice_service
from agentplatform.main import app


def _make_ep(model: str, base_url: str) -> LlmEndpoint:
    return LlmEndpoint(
        name=model,
        base_url=base_url,
        model=model,
        api_key_enc=crypto.encrypt("sk-test"),
        is_default=True,
    )


@pytest.mark.asyncio
class TestRequestIdAndLlmMetrics:
    async def test_request_id_passthrough_and_autogen(self) -> None:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            r1 = await ac.get("/api/health", headers={"X-Request-Id": "req-student-123"})
            assert r1.headers.get("x-request-id") == "req-student-123"

            r2 = await ac.get("/api/health")
            assert r2.headers.get("x-request-id")
            assert len(r2.headers["x-request-id"]) >= 8

    async def test_llm_metrics_recording_and_admin_query(self) -> None:
        metrics.clear_metrics()
        calls = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if "primary" in str(req.url):
                return httpx.Response(502, text="upstream bad gateway")
            return httpx.Response(
                200,
                json={
                    "model": "deepseek-v4.1-flash",
                    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                },
            )

        client = OpenAIClient(
            _make_ep("glm-5.3-flash", "https://primary.mock/v1"),
            fallback_endpoints=[_make_ep("deepseek-v4.1-flash", "https://backup.mock/v1")],
            transport=httpx.MockTransport(handler),
        )
        # 跳过退避睡眠加速单测
        import asyncio

        orig_sleep = asyncio.sleep

        async def _fast_sleep(_s):
            return None

        asyncio.sleep = _fast_sleep  # type: ignore[assignment]
        try:
            res = await client.complete([{"role": "user", "content": "hi"}])
            assert res.model == "deepseek-v4.1-flash"
        finally:
            asyncio.sleep = orig_sleep  # type: ignore[assignment]

        metrics.record_llm_call(
            kind="chat",
            model="glm-5.3-flash",
            latency_ms=420,
            status_code=429,
            ok=False,
            error="rate limit",
        )

        async def _fake_admin():
            return SimpleNamespace(id=uuid.uuid4(), role="admin")

        app.dependency_overrides[require_admin] = _fake_admin
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                r = await ac.get("/api/admin/metrics/llm?window_minutes=60")
            assert r.status_code == 200, r.text
            data = r.json()
            assert data["summary"]["total_calls"] == 2
            assert data["summary"]["error_count"] == 1
            assert data["summary"]["count_429"] == 1
            assert data["summary"]["failover_count"] == 1
            assert data["summary"]["total_tokens"] == 15
            assert "deepseek-v4.1-flash" in data["by_model"]
            assert "glm-5.3-flash" in data["by_model"]
            assert len(data["recent_errors"]) == 1
        finally:
            app.dependency_overrides.pop(require_admin, None)

    async def test_feishu_alert_triggers_with_cooldown(self, monkeypatch) -> None:
        metrics.clear_metrics()
        sent: list[str] = []

        async def _fake_send(title: str, lines: list[str]) -> bool:
            sent.append(title)
            return True

        monkeypatch.setattr(settings, "feishu_alert_webhook", "https://open.feishu.cn/hook/mock")
        monkeypatch.setattr(settings, "llm_alert_error_threshold", 2)
        monkeypatch.setattr(settings, "llm_alert_cooldown_s", 600)
        monkeypatch.setattr(metrics, "_send_feishu_alert", _fake_send)

        metrics.record_llm_call(kind="complete", model="m1", latency_ms=100, status_code=502, ok=False, error="e1")
        metrics.record_llm_call(kind="complete", model="m1", latency_ms=100, status_code=429, ok=False, error="e2")
        metrics.record_llm_call(kind="complete", model="m1", latency_ms=100, status_code=503, ok=False, error="e3")
        import asyncio

        await asyncio.sleep(0)
        assert len(sent) == 1  # 达到阈值触发 1 次,冷却期内不重复刷屏


@pytest.mark.asyncio
class TestUnifiedTtsCacheAndLongText:
    def test_speed_to_rate_and_chunk_splitting(self) -> None:
        assert voice_service.speed_to_rate(1.0) == "+0%"
        assert voice_service.speed_to_rate(0.85) == "-15%"
        assert voice_service.speed_to_rate(1.25) == "+25%"

        long_text = ("这是一个用于测试长文章分段朗读的中文句子。" * 80).strip()
        chunks = voice_service._split_tts_chunks(long_text, max_len=300)
        assert len(chunks) >= 4
        assert all(len(c) <= 300 for c in chunks)

    async def test_audio_tts_alias_lang_cache_and_return_url(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        synth_calls: list[tuple[str, str, str]] = []

        async def _fake_single(text: str, voice: str, rate: str) -> tuple[bytes, str]:
            synth_calls.append((text, voice, rate))
            return b"ID3-FAKE-MP3-BYTES", "audio/mpeg"

        monkeypatch.setattr(voice_service, "_synthesize_single_chunk", _fake_single)
        monkeypatch.setattr(
            voice_service,
            "_tts_cache_path",
            lambda cleaned, voice, rate: tmp_path / f"{abs(hash((cleaned, voice, rate)))}.mp3",
        )

        async def _fake_user():
            return SimpleNamespace(id=uuid.uuid4())

        app.dependency_overrides[get_current_user] = _fake_user
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                r1 = await ac.post(
                    "/api/audio/tts",
                    json={"text": "schedule", "lang": "en-GB", "speed": 0.9},
                )
                assert r1.status_code == 200
                assert r1.headers.get("x-tts-cache") == "MISS"
                assert r1.content == b"ID3-FAKE-MP3-BYTES"
                assert synth_calls == [("schedule", "en-GB-SoniaNeural", "-10%")]

                # 第二次完全命中缓存,不重复调上游
                r2 = await ac.post(
                    "/api/voice/tts",
                    json={"text": "schedule", "lang": "en-GB", "speed": 0.9},
                )
                assert r2.status_code == 200
                assert r2.headers.get("x-tts-cache") == "HIT"
                assert len(synth_calls) == 1

                # return_url=True 返回签名 URL
                r3 = await ac.post(
                    "/api/audio/tts",
                    json={"text": "schedule", "lang": "en-GB", "speed": 0.9, "return_url": True},
                )
                assert r3.status_code == 200
                body = r3.json()
                assert body["cached"] is True
                assert "/api/files/raw" in body["url"]
        finally:
            app.dependency_overrides.pop(get_current_user, None)

    async def test_edge_tts_timeout_fast_failover_to_mimo(self, monkeypatch) -> None:
        import asyncio
        import sys
        import time

        class _SlowComm:
            def __init__(self, **_kwargs):
                pass

            async def stream(self):
                await asyncio.sleep(3.0)
                yield {"type": "audio", "data": b"TOO-LATE"}

        monkeypatch.setitem(sys.modules, "edge_tts", SimpleNamespace(Communicate=_SlowComm))
        monkeypatch.setattr(voice_service, "_tts_timeout", lambda: 0.05)

        mimo_calls: list[tuple[str, str, float]] = []

        async def _fake_mimo(cleaned: str, mimo_voice: str, timeout_s: float) -> bytes | None:
            mimo_calls.append((cleaned, mimo_voice, timeout_s))
            return b"MIMO-FALLBACK-MP3"

        monkeypatch.setattr(voice_service, "_call_mimo_tts", _fake_mimo)

        t0 = time.monotonic()
        audio, media_type = await voice_service._synthesize_single_chunk(
            "Hello world", "en-GB-SoniaNeural", "+0%"
        )
        elapsed = time.monotonic() - t0
        assert audio == b"MIMO-FALLBACK-MP3"
        assert media_type == "audio/mpeg"
        assert mimo_calls == [("Hello world", "Chloe", 0.05)]
        assert elapsed < 0.5

    async def test_mimo_tts_failover_to_edge_tts(self, monkeypatch) -> None:
        async def _fake_mimo(_cleaned: str, _voice: str, _timeout: float) -> bytes | None:
            return None

        edge_calls: list[tuple[str, str, str]] = []

        async def _fake_edge(cleaned: str, edge_voice: str, rate: str, _timeout: float) -> bytes | None:
            edge_calls.append((cleaned, edge_voice, rate))
            return b"EDGE-FALLBACK-MP3"

        monkeypatch.setattr(voice_service, "_call_mimo_tts", _fake_mimo)
        monkeypatch.setattr(voice_service, "_call_edge_tts", _fake_edge)

        audio, media_type = await voice_service._synthesize_single_chunk(
            "你好世界", "mimo:冰糖", "+7%"
        )
        assert audio == b"EDGE-FALLBACK-MP3"
        assert media_type == "audio/mpeg"
        assert edge_calls == [("你好世界", settings.voice_default_tts_voice, "+7%")]

    async def test_tts_concurrent_singleflight_dedup(self, monkeypatch, tmp_path: Path) -> None:
        import asyncio

        calls = 0

        async def _slow_single(_text: str, _voice: str, _rate: str) -> tuple[bytes, str]:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return b"SINGLEFLIGHT-MP3", "audio/mpeg"

        monkeypatch.setattr(voice_service, "_synthesize_single_chunk", _slow_single)
        monkeypatch.setattr(
            voice_service,
            "_tts_cache_path",
            lambda cleaned, voice, rate: tmp_path / f"sf_{abs(hash((cleaned, voice, rate)))}.mp3",
        )

        res1, res2, res3 = await asyncio.gather(
            voice_service.synthesize_speech_cached("concurrent test", lang="en-GB"),
            voice_service.synthesize_speech_cached("concurrent test", lang="en-GB"),
            voice_service.synthesize_speech_cached("concurrent test", lang="en-GB"),
        )
        assert calls == 1
        assert res1[0] == res2[0] == res3[0] == b"SINGLEFLIGHT-MP3"
        assert [res1[2], res2[2], res3[2]].count(False) == 1
        assert [res1[2], res2[2], res3[2]].count(True) == 2


@pytest.mark.asyncio
class TestKbClipReplaceExisting:
    async def test_replace_existing_soft_deletes_same_title(self, monkeypatch) -> None:
        kb_id = uuid.uuid4()
        old_doc = SimpleNamespace(id=uuid.uuid4(), filename="AgentPlatform 架构详解.md")
        other_doc = SimpleNamespace(id=uuid.uuid4(), filename="另一篇文章.md")
        deleted: list[uuid.UUID] = []
        created: list[str] = []

        from agentplatform.core.kb import pipeline as kb_pipeline
        from agentplatform.core.kb import service as kb_service

        async def _fake_get_kb(_s, _id):
            return SimpleNamespace(id=kb_id, name="全站文档")

        async def _fake_can_write(_s, _kb, _u):
            return True

        async def _fake_list_docs(_s, _kb_id):
            return [old_doc, other_doc]

        async def _fake_soft_del(_s, _kb, doc, _u):
            deleted.append(doc.id)

        async def _fake_add_doc(_s, _kb, _u, *, title, content, mime, source):
            created.append(title)
            return SimpleNamespace(id=uuid.uuid4(), title=title)

        monkeypatch.setattr(kb_service, "get_kb", _fake_get_kb)
        monkeypatch.setattr(kb_service, "can_write", _fake_can_write)
        monkeypatch.setattr(kb_service, "list_documents", _fake_list_docs)
        monkeypatch.setattr(kb_service, "soft_delete_document", _fake_soft_del)
        monkeypatch.setattr(kb_service, "add_document_from_text", _fake_add_doc)
        monkeypatch.setattr(kb_pipeline, "enqueue_document", lambda _doc_id: None)

        class _FakeDB:
            async def commit(self) -> None:
                pass

        async def _fake_user():
            return SimpleNamespace(id=uuid.uuid4())

        async def _fake_db():
            yield _FakeDB()

        app.dependency_overrides[get_current_user] = _fake_user
        app.dependency_overrides[get_session] = _fake_db
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                r = await ac.post(
                    f"/v1/knowledge-bases/{kb_id}/documents",
                    json={
                        "title": "AgentPlatform 架构详解",
                        "content": "# 新版正文",
                        "replace_existing": True,
                    },
                )
            assert r.status_code == 201, r.text
            assert r.json()["replaced_count"] == 1
            assert deleted == [old_doc.id]
            assert created == ["AgentPlatform 架构详解"]
        finally:
            app.dependency_overrides.pop(get_current_user, None)
            app.dependency_overrides.pop(get_session, None)
