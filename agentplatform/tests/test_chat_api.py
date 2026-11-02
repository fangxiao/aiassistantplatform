"""对话 API 测试(设计 005 §4):会话创建、SSE 流、历史落库。

make_llm_client 注入脚本化 FakeClient,不发起真实 LLM 请求。
"""

import json

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.chat.service import resource_ids_from_plugin
from agentplatform.core.llm.client import StreamEvent, ToolCall
from agentplatform.core.plugin.loader import deploy_plugin
from agentplatform.core.plugin.manifest import PluginManifest
from agentplatform.core.plugin.model import Plugin
from agentplatform.core.registry.model import SkillToolKind as K
from agentplatform.core.registry.model import SkillToolSource as S
from agentplatform.core.registry.service import register

FIXTURE_TOOL = "agentplatform.tests.fixtures.impl_tool"


class FakeClient:
    def __init__(self, rounds: list[list[StreamEvent]]) -> None:
        self.rounds = rounds
        self.calls = 0

    async def stream(self, messages: list[dict], tools: list[dict] | None = None):
        idx = self.calls
        self.calls += 1
        for ev in self.rounds[idx] if idx < len(self.rounds) else []:
            yield ev


def parse_sse(text: str) -> list[tuple[str, dict]]:
    frames: list[tuple[str, dict]] = []
    for frame in text.split("\n\n"):
        frame = frame.strip()
        if not frame:
            continue
        event, data = None, None
        for line in frame.split("\n"):
            if line.startswith("event: "):
                event = line[len("event: "):]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: "):])
        if event is not None and data is not None:
            frames.append((event, data))
    return frames


async def _register_echo(session: AsyncSession) -> None:
    await register(
        session,
        resource_id="tool:echo",
        kind=K.tool,
        name="echo",
        version="1.0.0",
        source=S.builtin,
        schema_={"parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
        impl_path=FIXTURE_TOOL,
        description="回显 tool",
    )
    await session.commit()


async def _deploy_plugin(session: AsyncSession) -> None:
    manifest = PluginManifest(
        name="echo-assistant",
        version="0.1.0",
        description="echo 助手",
        model="deepseek-v4-flash",
        depends_on=["tool:echo@^1.0"],
        skills=[],
        tools=[],
    )
    await deploy_plugin(session, manifest)
    await session.commit()


class TestSessions:
    async def test_create_and_list(self, client: AsyncClient) -> None:
        resp = await client.post("/api/chat/sessions", json={"plugin_id": None})
        assert resp.status_code == 201
        sid = resp.json()["id"]
        resp2 = await client.get("/api/chat/sessions")
        assert [s["id"] for s in resp2.json()] == [sid]


class TestSendMessageSSE:
    async def test_plain_text_stream(self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
        sid = (await client.post("/api/chat/sessions", json={"plugin_id": None})).json()["id"]
        fake = FakeClient([
            [StreamEvent(type="delta", text="你好"), StreamEvent(type="delta", text="世界"), StreamEvent(type="done", message_id="m1")],
        ])

        async def _fake_make(session_: AsyncSession, model: str | None, user_id: str | None = None):
            return fake

        monkeypatch.setattr("agentplatform.core.chat.service.make_llm_client", _fake_make)
        resp = await client.post(f"/api/chat/sessions/{sid}/messages", json={"content": "嗨"})
        assert resp.status_code == 200
        frames = parse_sse(resp.text)
        events = [e for e, _ in frames]
        # ba0c288 首字盲区反馈:流首多一帧 status(已连接,正在思考…)
        assert events == ["status", "delta", "delta", "done"]
        assert frames[1][1]["text"] == "你好"
        assert frames[-1][1]["message_id"]

        # 历史落库:user + assistant
        hist = await client.get(f"/api/chat/sessions/{sid}/messages")
        roles = [m["role"] for m in hist.json()]
        assert roles == ["user", "assistant"]
        assert hist.json()[1]["text"] == "你好世界"

    async def test_tool_call_and_backfill(self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
        await _register_echo(session)
        await _deploy_plugin(session)
        plugin = (await client.get("/api/plugins")).json()[0]
        sid = (await client.post("/api/chat/sessions", json={"plugin_id": plugin["id"]})).json()["id"]

        fake = FakeClient([
            [StreamEvent(type="tool_call", tool_call=ToolCall(id="c1", name="tool:echo", arguments='{"text": "hi"}')), StreamEvent(type="done", message_id="m1")],
            [StreamEvent(type="delta", text="完成"), StreamEvent(type="done", message_id="m2")],
        ])

        async def _fake_make(session_: AsyncSession, model: str | None, user_id: str | None = None):
            return fake

        monkeypatch.setattr("agentplatform.core.chat.service.make_llm_client", _fake_make)
        resp = await client.post(f"/api/chat/sessions/{sid}/messages", json={"content": "回显 hi"})
        frames = parse_sse(resp.text)
        events = [e for e, _ in frames]
        assert "tool_call" in events
        # loop 对本地工具先发执行开始事件(result="")再发完成事件,断言以最后一个为准
        tc = [data for e, data in frames if e == "tool_call"][-1]
        assert tc["name"] == "tool:echo"
        assert tc["result"] == "HI"
        assert "delta" in events and "done" in events

    async def test_missing_session_404(self, client: AsyncClient) -> None:
        resp = await client.post("/api/chat/sessions/00000000-0000-0000-0000-000000000000/messages", json={"content": "x"})
        assert resp.status_code == 404


class TestResourceIds:
    async def test_from_plugin(self, session: AsyncSession) -> None:
        await _register_echo(session)
        await _deploy_plugin(session)
        plugin = (await session.scalars(select(Plugin))).first()
        assert plugin is not None
        assert resource_ids_from_plugin(plugin) == ["tool:echo"]


class TestToolRoundTransitionFilter:
    """20261014 工单 20261014-1632-999015:工具轮过渡语/伪思考不落库、降级 reasoning。"""

    async def test_transition_text_not_persisted(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch, session: AsyncSession
    ) -> None:
        await _register_echo(session)
        await _deploy_plugin(session)
        plugin = (await client.get("/api/plugins")).json()[0]
        sid = (await client.post("/api/chat/sessions", json={"plugin_id": plugin["id"]})).json()["id"]

        fake = FakeClient([
            [
                StreamEvent(type="delta", text="用户询问的是回显,根据我的角色定位,让我调用相关技能..."),
                StreamEvent(type="tool_call", tool_call=ToolCall(id="c1", name="tool:echo", arguments='{"text": "hi"}')),
                StreamEvent(type="done", message_id="m1"),
            ],
            [StreamEvent(type="delta", text="最终答案"), StreamEvent(type="done", message_id="m2")],
        ])

        async def _fake_make(session_: AsyncSession, model: str | None, user_id: str | None = None):
            return fake

        monkeypatch.setattr("agentplatform.core.chat.service.make_llm_client", _fake_make)
        resp = await client.post(f"/api/chat/sessions/{sid}/messages", json={"content": "回显 hi"})
        frames = parse_sse(resp.text)
        events = [e for e, _ in frames]

        # 过渡语以 reasoning 下发(思考区可见),不再以 delta 混入正文语义
        reasoning_text = "".join(d.get("text", "") for e, d in frames if e == "reasoning")
        assert "让我调用相关技能" in reasoning_text

        # 落库正文只含终答,过渡语不残留
        hist = await client.get(f"/api/chat/sessions/{sid}/messages")
        asst = [m for m in hist.json() if m["role"] == "assistant"][-1]
        assert "最终答案" in asst["text"]
        assert "让我调用相关技能" not in asst["text"]

    async def test_plain_round_keeps_text(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch, session: AsyncSession
    ) -> None:
        """无工具轮的正文不受影响(不误伤)。"""
        sid = (await client.post("/api/chat/sessions", json={"plugin_id": None})).json()["id"]
        fake = FakeClient([
            [StreamEvent(type="delta", text="让我直接回答:你好"), StreamEvent(type="done", message_id="m1")],
        ])

        async def _fake_make(session_: AsyncSession, model: str | None, user_id: str | None = None):
            return fake

        monkeypatch.setattr("agentplatform.core.chat.service.make_llm_client", _fake_make)
        resp = await client.post(f"/api/chat/sessions/{sid}/messages", json={"content": "嗨"})
        frames = parse_sse(resp.text)
        assert not any(e == "reasoning" for e, _ in frames)
        hist = await client.get(f"/api/chat/sessions/{sid}/messages")
        asst = [m for m in hist.json() if m["role"] == "assistant"][-1]
        assert "你好" in asst["text"]


class TestImageUrlValidation:
    """20261014 修复:public_api_base 配置后上传返回绝对签名 URL,发送不再误拒 422。"""

    async def test_absolute_signed_url_accepted(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch, session: AsyncSession
    ) -> None:
        sid = (await client.post("/api/chat/sessions", json={"plugin_id": None})).json()["id"]
        fake = FakeClient([[StreamEvent(type="delta", text="看到图了"), StreamEvent(type="done", message_id="m1")]])

        async def _fake_make(session_: AsyncSession, model: str | None, user_id: str | None = None):
            return fake

        monkeypatch.setattr("agentplatform.core.chat.service.make_llm_client", _fake_make)
        resp = await client.post(
            f"/api/chat/sessions/{sid}/messages",
            json={
                "content": "这是什么",
                "images": ["https://ai-api.ailearning.top/api/files/raw?path=%2Froot%2F.agentplatform%2Fuploads%2Fa.png&exp=9999999999&sig=abc"],
            },
        )
        assert resp.status_code == 200, resp.text

    async def test_relative_url_and_dataurl_still_accepted(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch, session: AsyncSession
    ) -> None:
        sid = (await client.post("/api/chat/sessions", json={"plugin_id": None})).json()["id"]
        fake = FakeClient([[StreamEvent(type="delta", text="ok"), StreamEvent(type="done", message_id="m1")]])

        async def _fake_make(session_: AsyncSession, model: str | None, user_id: str | None = None):
            return fake

        monkeypatch.setattr("agentplatform.core.chat.service.make_llm_client", _fake_make)
        resp = await client.post(
            f"/api/chat/sessions/{sid}/messages",
            json={"content": "看", "images": ["/api/files/raw?path=/tmp/a.png&sig=x", "data:image/png;base64,iVBORw0KGgo="]},
        )
        assert resp.status_code == 200, resp.text

    async def test_non_file_url_rejected(
        self, client: AsyncClient, session: AsyncSession
    ) -> None:
        sid = (await client.post("/api/chat/sessions", json={"plugin_id": None})).json()["id"]
        resp = await client.post(
            f"/api/chat/sessions/{sid}/messages",
            json={"content": "看", "images": ["https://evil.example.com/steal.png"]},
        )
        assert resp.status_code == 422


class TestSseHeartbeat:
    """hub 20261022-1705:长静默期 SSE 心跳(推理模型 578s 深思考掐连根治)。"""

    async def test_ping_emitted_on_silence(self) -> None:
        import asyncio

        from agentplatform.api.chat import _with_sse_heartbeat_agen

        async def slow_stream():
            yield "event: delta\ndata: {}\n\n"
            await asyncio.sleep(0.35)  # 超过测试用 0.1s 心跳间隔 → 应出 ping
            yield "event: done\ndata: {}\n\n"

        out = []
        async for chunk in _with_sse_heartbeat_agen(slow_stream(), interval_s=0.1):
            out.append(chunk)
        assert any(c.startswith(": ping") for c in out)
        assert len([c for c in out if "delta" in c]) == 1  # 真实事件不被吞

    async def test_timeout_does_not_cancel_underlying_stream(self) -> None:
        """hub 20261023-1746:首字 TTFT 超过心跳间隔时,底层生成流不得被误杀。"""
        import asyncio

        from agentplatform.api.chat import _with_sse_heartbeat_agen

        cancelled: list[bool] = []

        async def slow_first_chunk():
            try:
                await asyncio.sleep(0.3)  # 远超 0.1s 心跳间隔(TTFT 慢场景)
                yield "event: delta\ndata: {}\n\n"
                yield "event: done\ndata: {}\n\n"
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        out = []
        async for chunk in _with_sse_heartbeat_agen(slow_first_chunk(), interval_s=0.1):
            out.append(chunk)
        assert any(c.startswith(": ping") for c in out)  # 心跳照常发出
        assert "event: delta\ndata: {}\n\n" in out  # 慢首字最终送达,未被误杀
        assert not cancelled  # 底层生成流未被 CancelledError 杀死


class TestSessionQueueLock:
    """M51-1/Octop steer:同会话并发消息排队(锁串行化),不并发写。"""

    async def test_lock_serializes(self) -> None:
        import asyncio

        from agentplatform.core.agent.steer import session_lock

        lock = session_lock("sess-queue-test")
        order: list[str] = []

        async def worker(name: str, delay: float):
            async with session_lock("sess-queue-test"):
                order.append(f"{name}:start")
                await asyncio.sleep(delay)
                order.append(f"{name}:end")

        await asyncio.gather(worker("a", 0.15), worker("b", 0.05))
        # 串行:b 必须等 a 完整结束才开始
        assert order == ["a:start", "a:end", "b:start", "b:end"]
