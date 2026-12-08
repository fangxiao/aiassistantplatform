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


async def test_v1_knowledge_bases_list_and_clip_document(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 创建两个知识库,验证 /v1/knowledge-bases 返回格式
    kb_resp = await client.post(
        "/api/kb/kbs",
        json={"name": "公众号写作素材库", "slug": "wx_materials", "description": "收录 AI 实战案例与爆款选题"},
    )
    assert kb_resp.status_code == 201
    kb_id = kb_resp.json()["id"]

    r_list = await client.get("/v1/knowledge-bases")
    assert r_list.status_code == 200
    items = r_list.json()["data"]
    hit = next((x for x in items if x["id"] == kb_id), None)
    assert hit is not None
    assert hit["name"] == "公众号写作素材库"
    assert hit["description"] == "收录 AI 实战案例与爆款选题"
    assert isinstance(hit["doc_count"], int)

    # 拦截异步入队,验证剪藏入库主路径
    enqueued: list = []
    monkeypatch.setattr(openai_compat.kb_pipeline, "enqueue_document", lambda did: enqueued.append(did))

    r_clip = await client.post(
        f"/v1/knowledge-bases/{kb_id}/documents",
        json={
            "title": "网页剪藏示例",
            "content": "这是一段从网页划词剪藏的要点内容。",
            "source_url": "https://example.com/article/123",
            "source": "baize",
            "tags": ["网页剪藏", "AI"],
        },
    )
    assert r_clip.status_code == 201
    clip_body = r_clip.json()
    assert clip_body["kb_id"] == kb_id
    assert clip_body["status"] == "processing"
    assert clip_body["id"]
    assert len(enqueued) == 1

    # 404: 不存在的知识库
    r_404 = await client.post(
        "/v1/knowledge-bases/not-a-uuid/documents",
        json={"title": "t", "content": "c"},
    )
    assert r_404.status_code == 404

    # 422: 空白内容
    r_422 = await client.post(
        f"/v1/knowledge-bases/{kb_id}/documents",
        json={"title": "空白", "content": "   "},
    )
    assert r_422.status_code == 422

    # 413: 超长内容
    r_413 = await client.post(
        f"/v1/knowledge-bases/{kb_id}/documents",
        json={"title": "超长", "content": "a" * (openai_compat._MAX_CLIP_CHARS + 1)},
    )
    assert r_413.status_code == 413


async def test_v1_knowledge_base_clip_forbidden_403(
    client: AsyncClient, session: AsyncSession
) -> None:
    from agentplatform.core.auth.dependencies import get_current_user
    from agentplatform.core.auth.model import UserRole
    from agentplatform.core.auth.service import create_user
    from agentplatform.main import app

    # admin 创建私有库
    kb_resp = await client.post(
        "/api/kb/kbs",
        json={"name": "私有库", "slug": "private_kb", "description": "仅本人可写", "visibility": "private"},
    )
    assert kb_resp.status_code == 201
    kb_id = kb_resp.json()["id"]

    # 切换为另一个普通用户 → 不可见且不可写(403)
    other = await create_user(session, "other-clip@test.dev", "password123", UserRole.user)
    await session.commit()
    saved = app.dependency_overrides[get_current_user]
    app.dependency_overrides[get_current_user] = lambda: other
    try:
        r_list = await client.get("/v1/knowledge-bases")
        assert r_list.status_code == 200
        assert all(x["id"] != kb_id for x in r_list.json()["data"])

        r_403 = await client.post(
            f"/v1/knowledge-bases/{kb_id}/documents",
            json={"title": "越权测试", "content": "不应写入"},
        )
        assert r_403.status_code == 403
    finally:
        app.dependency_overrides[get_current_user] = saved


async def test_v1_decide_choice_and_yes_no(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentplatform.core.agent import decision as decision_mod

    class FakeKevJev:
        async def ask(self, state, questions):
            q = questions["decision"]
            if q["type"] == "choice":
                return {
                    "decision": {
                        "choice": "wx_materials",
                        "confidence": 0.92,
                        "probabilities": {"wx_materials": 0.92, "compliance": 0.08},
                    }
                }
            return {"decision": {"noul": 0.88}}

    monkeypatch.setattr(decision_mod, "KevJevClient", FakeKevJev)

    # 1. 选择题 (choice)
    r1 = await client.post(
        "/v1/decide",
        json={
            "state": "这是一篇关于公众号爆款标题写作技巧的文章",
            "question": "选择最匹配的知识库",
            "criteria": {
                "wx_materials": "公众号写作素材库",
                "compliance": "线下业务合规风控库",
            },
        },
    )
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["ok"] is True
    assert b1["type"] == "choice"
    assert b1["answer"] == "wx_materials"
    assert b1["confidence"] == 0.92

    # 2. 是否题 (yes_no)
    r2 = await client.post(
        "/api/v1/decide",
        json={
            "state": "这篇文章深度拆解了最新的大模型推理优化方案",
            "question": "是否值得推送到每日技术精选晨报？",
        },
    )
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["ok"] is True
    assert b2["type"] == "yes_no"
    assert b2["answer"] is True
    assert b2["probability"] == 0.88

    # 3. 空 criteria 校验 422
    r3 = await client.post(
        "/v1/decide",
        json={"state": "abc", "question": "q", "criteria": {}},
    )
    assert r3.status_code == 422
