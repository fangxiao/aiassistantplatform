"""OpenAI 兼容薄适配层 (/v1/models, /v1/chat/completions) 集成测试。"""

from __future__ import annotations

import json

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.api import openai_compat
from agentplatform.core.agent.loop import AgentEvent
from agentplatform.core.registry.service import seed_builtin

MANIFEST = {
    "name": "wx-writer",
    "display_name": "公众号排版专家",
    "version": "1.0.0",
    "description": "擅长将网页和文档改写成公众号图文",
    "model": "auto",
    "depends_on": [],
    "skills": [],
    "tools": [],
}


@pytest.fixture
async def deployed_client(client: AsyncClient, session: AsyncSession) -> AsyncClient:
    await seed_builtin(session)
    resp = await client.post("/api/plugins/deploy", json=MANIFEST)
    assert resp.status_code == 201
    return client


async def test_models_requires_auth(client: AsyncClient) -> None:
    from agentplatform.core.auth.dependencies import get_current_user
    from agentplatform.main import app

    saved = app.dependency_overrides.pop(get_current_user, None)
    try:
        r = await client.get("/v1/models")
        assert r.status_code == 401
    finally:
        if saved is not None:
            app.dependency_overrides[get_current_user] = saved


async def test_models_list_dual_paths_and_pat(deployed_client: AsyncClient) -> None:
    # 1. JWT 调 /v1/models 与 /api/v1/models 均可返回 default + 已部署助手
    for path in ("/v1/models", "/api/v1/models"):
        r = await deployed_client.get(path)
        assert r.status_code == 200
        body = r.json()
        assert body["object"] == "list"
        by_id = {m["id"]: m for m in body["data"]}
        assert "default" in by_id
        assert "wx-writer" in by_id
        assert by_id["wx-writer"]["display_name"] == "公众号排版专家"
        assert "公众号" in by_id["wx-writer"]["description"]
        assert by_id["wx-writer"]["assistant_id"]

    # 2. PAT (ap_...) 真实鉴权链路调用 /v1/models(移除测试 override 验证真 PAT 查库)
    from agentplatform.core.auth.dependencies import get_current_user
    from agentplatform.main import app

    pat_resp = await deployed_client.post("/api/auth/pat", json={"name": "baize-worker"})
    assert pat_resp.status_code == 201
    pat_token = pat_resp.json()["token"]
    assert pat_token.startswith("ap_")

    saved = app.dependency_overrides.pop(get_current_user, None)
    try:
        r_pat = await deployed_client.get(
            "/v1/models", headers={"Authorization": f"Bearer {pat_token}"}
        )
        assert r_pat.status_code == 200
        ids = {m["id"] for m in r_pat.json()["data"]}
        assert "wx-writer" in ids
    finally:
        if saved is not None:
            app.dependency_overrides[get_current_user] = saved


async def test_chat_completions_non_stream_and_history(
    deployed_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict = {}

    async def fake_stream(session, session_id, user_message, images=None, prior_history=None, **kw):
        captured["user_message"] = user_message
        captured["prior_history"] = prior_history
        yield AgentEvent(type="delta", text="我先调用工具查一下…")
        yield AgentEvent(type="round_end", had_tool_calls=True)
        yield AgentEvent(type="delta", text="最终排版结果")
        yield AgentEvent(type="round_end", had_tool_calls=False)
        yield AgentEvent(
            type="done",
            usage={"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
        )

    monkeypatch.setattr(openai_compat, "agent_stream_for_session", fake_stream)

    r = await deployed_client.post(
        "/v1/chat/completions",
        json={
            "model": "agent:wx-writer",
            "messages": [
                {"role": "system", "content": "网页上下文：标题=AI周报"},
                {"role": "user", "content": "第一句"},
                {"role": "assistant", "content": "收到"},
                {"role": "user", "content": "帮我改写成公众号"},
            ],
            "stream": False,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["object"] == "chat.completion"
    assert body["model"] == "wx-writer"
    assert body["choices"][0]["message"]["content"] == "最终排版结果"
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"] == {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}
    assert "网页上下文：标题=AI周报" in captured["user_message"]
    assert "帮我改写成公众号" in captured["user_message"]
    assert captured["prior_history"] == [
        {"role": "user", "content": "第一句"},
        {"role": "assistant", "content": "收到"},
    ]


async def test_chat_completions_stream(
    deployed_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_stream(session, session_id, user_message, images=None, prior_history=None, **kw):
        yield AgentEvent(type="delta", text="你好，")
        yield AgentEvent(type="delta", text="世界！")
        yield AgentEvent(type="done", usage={"prompt_tokens": 5, "completion_tokens": 4})

    monkeypatch.setattr(openai_compat, "agent_stream_for_session", fake_stream)

    r = await deployed_client.post(
        "/api/v1/chat/completions",
        json={
            "model": "wx-writer",
            "messages": [{"role": "user", "content": "打个招呼"}],
            "stream": True,
        },
    )
    assert r.status_code == 200
    assert "text/event-stream" in r.headers["content-type"]
    lines = [ln for ln in r.text.splitlines() if ln.startswith("data: ")]
    assert lines[-1] == "data: [DONE]"
    chunks = [json.loads(ln[6:]) for ln in lines[:-1]]
    content = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
    assert content == "你好，世界！"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"


async def test_chat_completions_unknown_model_404(deployed_client: AsyncClient) -> None:
    r = await deployed_client.post(
        "/v1/chat/completions",
        json={
            "model": "non-existent-agent",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert r.status_code == 404
