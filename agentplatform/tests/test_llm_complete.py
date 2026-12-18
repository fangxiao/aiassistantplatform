"""轻量大模型直通接口 POST /api/llm/complete 与 OpenAIClient.complete 单元测试。"""

from __future__ import annotations

import base64
import json
import uuid
from types import SimpleNamespace

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from agentplatform.config import settings
from agentplatform.core.auth.dependencies import get_current_user
from agentplatform.core.db.session import get_session
from agentplatform.core.llm import crypto
from agentplatform.core.llm.client import CompleteResult, OpenAIClient
from agentplatform.core.llm.model import LlmEndpoint
from agentplatform.main import app

TINY_PNG = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
TINY_WAV_B64 = "UklGRiQAAABXQVZFZm10IBAAAAABAAEARKwAAIhYAQACABAAZGF0YQAAAAA="
TINY_WAV = f"data:audio/wav;base64,{TINY_WAV_B64}"


def _make_ep(model: str = "test-model", base_url: str = "https://mock.llm/v1") -> LlmEndpoint:
    return LlmEndpoint(
        name="mock",
        base_url=base_url,
        model=model,
        api_key_enc=crypto.encrypt("sk-test"),
        is_default=True,
    )


@pytest.mark.asyncio
class TestOpenAIClientComplete:
    async def test_complete_forwards_params_and_strips_think(self) -> None:
        captured: dict = {}

        def handler(req: httpx.Request) -> httpx.Response:
            captured["body"] = json.loads(req.content)
            return httpx.Response(
                200,
                json={
                    "model": "gpt-4o-mini",
                    "choices": [
                        {
                            "message": {"content": '<think>推理过程</think>{"score": 95}'},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
                },
            )

        client = OpenAIClient(_make_ep("gpt-4o-mini"), transport=httpx.MockTransport(handler))
        res = await client.complete(
            [{"role": "user", "content": "hi"}],
            temperature=0.2,
            max_tokens=512,
            response_format={"type": "json_object"},
        )
        assert captured["body"]["stream"] is False
        assert captured["body"]["temperature"] == 0.2
        assert captured["body"]["max_tokens"] == 512
        assert captured["body"]["response_format"] == {"type": "json_object"}
        assert res.content == '{"score": 95}'
        assert res.model == "gpt-4o-mini"
        assert res.usage == {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}

    async def test_complete_400_response_format_fallback(self) -> None:
        calls: list[dict] = []

        def handler(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content)
            calls.append(body)
            if "response_format" in body:
                return httpx.Response(400, text='{"error": "response_format is not supported"}')
            return httpx.Response(
                200,
                json={
                    "model": "legacy-model",
                    "choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
                },
            )

        client = OpenAIClient(_make_ep("legacy-model"), transport=httpx.MockTransport(handler))
        res = await client.complete(
            [{"role": "user", "content": "hi"}],
            response_format={"type": "json_object"},
        )
        assert len(calls) == 2
        assert "response_format" in calls[0]
        assert "response_format" not in calls[1]
        assert res.content == '{"ok": true}'


@pytest.mark.asyncio
class TestLlmCompleteApi:
    async def test_complete_json_and_fence_parsing(self, monkeypatch) -> None:
        seen: dict = {}

        class _FakeClient:
            async def complete(self, messages, **kwargs):
                seen["messages"] = messages
                seen["kwargs"] = kwargs
                return CompleteResult(
                    content='```json\n{"questions": [1, 2, 3]}\n```',
                    model="fast-model",
                    usage={"prompt_tokens": 10, "completion_tokens": 15, "total_tokens": 25},
                )

        async def _fake_make_client(_session, model, user_id=None):
            seen["routed_model"] = model
            seen["user_id"] = user_id
            return _FakeClient()

        class _FakeDB:
            async def commit(self) -> None:
                pass

        async def _fake_user():
            return SimpleNamespace(id=uuid.uuid4())

        async def _fake_db():
            yield _FakeDB()

        monkeypatch.setattr(settings, "llm_fast_model", "fast-model")
        monkeypatch.setattr("agentplatform.core.chat.service.make_llm_client", _fake_make_client)

        app.dependency_overrides[get_current_user] = _fake_user
        app.dependency_overrides[get_session] = _fake_db
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                r = await ac.post(
                    "/api/llm/complete",
                    json={
                        "system": "你是出题老师",
                        "prompt": "出3道题",
                        "response_format": "json_object",
                        "temperature": 0.3,
                        "max_tokens": 1024,
                        "model_tier": "fast",
                    },
                )
            assert r.status_code == 200, r.text
            body = r.json()
            assert seen["routed_model"] == "fast-model"
            assert seen["kwargs"]["response_format"] == {"type": "json_object"}
            assert seen["kwargs"]["temperature"] == 0.3
            assert seen["kwargs"]["max_tokens"] == 1024
            assert body["parsed_json"] == {"questions": [1, 2, 3]}
            assert body["model"] == "fast-model"
            assert body["usage"]["total_tokens"] == 25
            assert isinstance(body["latency_ms"], int) and body["latency_ms"] >= 0
        finally:
            app.dependency_overrides.pop(get_current_user, None)
            app.dependency_overrides.pop(get_session, None)

    async def test_complete_multimodal_audio_and_image_routing(self, monkeypatch) -> None:
        seen: dict = {}

        class _FakeClient:
            async def complete(self, messages, **kwargs):
                seen["messages"] = messages
                return CompleteResult(
                    content="发音准确，语调自然",
                    model="omni-mm",
                    usage={"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
                )

        async def _fake_make_client(_session, model, user_id=None):
            seen["routed_model"] = model
            return _FakeClient()

        class _FakeDB:
            async def commit(self) -> None:
                pass

        async def _fake_user():
            return SimpleNamespace(id=uuid.uuid4())

        async def _fake_db():
            yield _FakeDB()

        monkeypatch.setattr(settings, "multimodal_model", "omni-mm")
        monkeypatch.setattr("agentplatform.core.chat.service.make_llm_client", _fake_make_client)

        app.dependency_overrides[get_current_user] = _fake_user
        app.dependency_overrides[get_session] = _fake_db
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                r = await ac.post(
                    "/api/llm/complete",
                    json={
                        "prompt": "评测这段跟读发音",
                        "images": [TINY_PNG],
                        "audios": [TINY_WAV],
                        "model_tier": "fast",
                    },
                )
            assert r.status_code == 200, r.text
            assert seen["routed_model"] == "omni-mm"
            user_parts = seen["messages"][-1]["content"]
            assert [p["type"] for p in user_parts] == ["text", "image_url", "input_audio"]
            assert user_parts[2]["input_audio"] == {"data": TINY_WAV_B64, "format": "wav"}
            assert r.json()["parsed_json"] is None
        finally:
            app.dependency_overrides.pop(get_current_user, None)
            app.dependency_overrides.pop(get_session, None)

    async def test_complete_validation_errors(self) -> None:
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
                r_empty = await ac.post("/api/llm/complete", json={"prompt": "   "})
                assert r_empty.status_code == 422

                r_bad_aud = await ac.post(
                    "/api/llm/complete",
                    json={"prompt": "x", "audios": ["data:text/plain;base64,aGk="]},
                )
                assert r_bad_aud.status_code == 422

                big = base64.b64encode(b"0" * (10 * 1024 * 1024 + 1)).decode()
                r_big_aud = await ac.post(
                    "/api/llm/complete",
                    json={"prompt": "x", "audios": [f"data:audio/wav;base64,{big}"]},
                )
                assert r_big_aud.status_code == 422
        finally:
            app.dependency_overrides.pop(get_current_user, None)
            app.dependency_overrides.pop(get_session, None)

    async def test_make_llm_client_preserves_target_model_and_fallback(self, monkeypatch) -> None:
        from agentplatform.core.chat import service as chat_service

        default_ep = _make_ep("auto", "https://api.eaglesine.com/v1")

        async def _fake_resolve(_session, _model, user_id=None):
            return default_ep

        monkeypatch.setattr(chat_service, "resolve_endpoint", _fake_resolve)
        monkeypatch.setattr(settings, "fallback_openai_base_url", "https://api.ailearning.top/v1")
        monkeypatch.setattr(settings, "fallback_openai_api_key", "sk-fallback")
        monkeypatch.setattr(settings, "fallback_default_model", "DeepSeek-V4.1-Flash")

        client = await chat_service.make_llm_client(SimpleNamespace(), "gemma-4-31b")
        assert client.base_url == "https://api.eaglesine.com/v1"
        assert client.model == "gemma-4-31b"
        assert len(client.fallback_endpoints) == 1
        assert client.fallback_endpoints[0].base_url == "https://api.ailearning.top/v1"
        assert client.fallback_endpoints[0].model == "DeepSeek-V4.1-Flash"
