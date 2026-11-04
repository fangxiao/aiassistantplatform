"""Harness v2 验收测试(设计 042 §5 / ADR 0015)。

A1 同轮并发与保序 / A2 HITL 审批 Context 还原与续跑就绪 /
A3 长任务实时进度流 / A4 单工具超时隔离。
"""

import json
import time

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.agent.loop import is_concurrent_safe_resource, run_agent, stream_agent
from agentplatform.core.llm.client import StreamEvent, ToolCall
from agentplatform.core.registry.model import SkillToolKind as K
from agentplatform.core.registry.model import SkillToolSource as S
from agentplatform.core.registry.service import register

FIXTURE = "agentplatform.tests.fixtures.h2_impl"


class FakeClient:
    def __init__(self, rounds: list[list[StreamEvent]]) -> None:
        self.rounds = rounds
        self.calls: list[tuple[list[dict], list[dict] | None]] = []

    async def stream(self, messages: list[dict], tools: list[dict] | None = None):
        self.calls.append((list(messages), tools))
        idx = len(self.calls) - 1
        for ev in self.rounds[idx] if idx < len(self.rounds) else []:
            yield ev


def _call(cid: str, name: str, arguments: str) -> StreamEvent:
    return StreamEvent(type="tool_call", tool_call=ToolCall(id=cid, name=name, arguments=arguments))


def _text(text: str) -> StreamEvent:
    return StreamEvent(type="delta", text=text)


async def _register(session: AsyncSession, rid: str, *, concurrent_safe: bool = False, impl_path: str = FIXTURE) -> None:
    from agentplatform.core.agent.executor import register_dev_impl
    from agentplatform.tests.fixtures import h2_impl

    dev_map = {
        "tool:slow_a": h2_impl.slow_a,
        "tool:slow_b": h2_impl.slow_b,
        "tool:slow_timeout": h2_impl.slow_timeout,
        "tool:progress": h2_impl.progress_tool,
    }
    if rid in dev_map:
        register_dev_impl(rid, dev_map[rid])
    await register(
        session,
        resource_id=rid,
        kind=K.tool,
        name=rid.split(":", 1)[1],
        version="1.0.0",
        source=S.builtin,
        schema_={
            "parameters": {"type": "object", "properties": {"n": {"type": "string"}}},
            **({"concurrent_safe": True} if concurrent_safe else {}),
        },
        impl_path=impl_path,
        description=rid,
    )
    await session.commit()


@pytest.fixture(autouse=True)
def _clean_dev_registry():
    yield
    from agentplatform.core.agent.executor import clear_dev_registry

    clear_dev_registry()


class TestA1Concurrency:
    async def test_parallel_batch_order_preserved(self, session: AsyncSession) -> None:
        """A1:两并发安全工具 0.15s×2,总耗时 <0.27s(串行 ≥0.30s);回填保序。"""
        await _register(session, "tool:slow_a", concurrent_safe=True)
        await _register(session, "tool:slow_b", concurrent_safe=True)
        fake = FakeClient([
            [
                _call("c1", "tool:slow_a", '{"n": "x"}'),
                _call("c2", "tool:slow_b", '{"n": "y"}'),
                StreamEvent(type="done", message_id="m1"),
            ],
            [_text("完成"), StreamEvent(type="done", message_id="m2")],
        ])
        t0 = time.monotonic()
        result = await run_agent(session, fake, resource_ids=["tool:slow_a", "tool:slow_b"], user_message="并发")
        dt = time.monotonic() - t0
        assert dt < 0.27, f"总耗时 {dt:.2f}s 未达并行预期(串行基线 0.30s)"
        # 保序:tool 消息按 c1/c2 原始顺序
        tool_msgs = [m for m in fake.calls[1][0] if m.get("role") == "tool"]
        assert [m["tool_call_id"] for m in tool_msgs] == ["c1", "c2"]
        assert "A_DONE" in tool_msgs[0]["content"] and "B_DONE" in tool_msgs[1]["content"]
        assert [t.id for t in result.tool_traces] == ["tool:slow_a", "tool:slow_b"]

    async def test_unsafe_tools_still_serialized(self, session: AsyncSession) -> None:
        """未声明 concurrent_safe 的工具不并行(行为不变,仅验准入函数)。"""
        from agentplatform.core.registry.service import resolve

        await _register(session, "tool:slow_a", concurrent_safe=False)
        res = await resolve(session, "tool:slow_a")
        assert is_concurrent_safe_resource(res, "tool:slow_a", {}) is False


class TestA2HitlContextRestore:
    async def test_guard_confirm_restores_context_and_history_tail(self, session: AsyncSession, tmp_path, monkeypatch) -> None:
        """A2:approval 挂起 → 确认执行拿到正确 session/user;历史末条为 user 含结果。"""
        import uuid as _uuid

        await _register(session, "tool:ctx_probe", impl_path=FIXTURE)
        # ctx_probe 走模块 run(text, ctx) 路径:注册一个独立模块级实现工具
        from agentplatform.core.agent.executor import register_dev_impl

        from agentplatform.tests.fixtures import h2_impl

        async def _ctx_probe(args: dict) -> str:
            return "SHOULD_NOT_USE_DEV_PATH"

        register_dev_impl("tool:ctx_probe", _ctx_probe)
        # 让 impl 走模块:从 dev registry 摘除,强制 impl_path 模块路径
        from agentplatform.core.agent.executor import _DEV_REGISTRY

        _DEV_REGISTRY.pop("tool:ctx_probe", None)

        # approval 规则挂到临时 guard 配置(原始 dict 形态,见 _load_rules)
        from agentplatform.core.agent import tool_guard

        monkeypatch.setattr(
            tool_guard,
            "_load_rules",
            lambda: [
                {
                    "id": "require-approval-ctx-probe",
                    "tools": ["tool:ctx_probe"],
                    "patterns": ["."],
                    "severity": "approval",
                    "description": "验收:需要人工确认",
                }
            ],
        )

        fake = FakeClient([
            [_call("c1", "tool:ctx_probe", '{"text": "hi"}'), StreamEvent(type="done", message_id="m1")],
            [_text("已基于结果继续"), StreamEvent(type="done", message_id="m2")],
        ])
        sid = _uuid.uuid4()
        from agentplatform.core.session.model import Session

        session.add(Session(id=sid, user_id="u-h2", title="A2"))
        await session.commit()

        events = []
        pending_id = None
        async for ev in stream_agent(
            session, fake, resource_ids=["tool:ctx_probe"], user_message="探针",
            owner_id="u-h2", chat_session_id=str(sid),
        ):
            events.append(ev)
            if ev.type == "block_meta" and (ev.block or {}).get("type") == "input.confirm":
                pending_id = (ev.block["data"].get("action") or "").split(":", 1)[1]
        assert pending_id, "未产生审批确认框"

        # 确认执行:handle_interaction guard:<id>(kwargs 形态)
        from agentplatform.core.interact.service import handle_interaction
        from agentplatform.core.message.service import build_history

        blocks = await handle_interaction(
            session, session_id=sid, block_id="b1", action=f"guard:{pending_id}", value={"confirmed": True}
        )
        assert blocks, "确认后无回执卡片"
        from agentplatform.tests.fixtures import h2_impl

        assert h2_impl.CAPTURED.get("session_id") == str(sid), f"Context.session_id 丢失: {h2_impl.CAPTURED}"
        assert h2_impl.CAPTURED.get("user_id") == "u-h2", f"Context.user_id 丢失: {h2_impl.CAPTURED}"
        # 历史末条为 user,且含工具 JSON 结果
        history = await build_history(session, sid)
        assert history and history[-1]["role"] == "user", f"历史末条非 user: {history[-1] if history else None}"
        assert "captured" in history[-1]["content"]


class TestA3Progress:
    async def test_progress_events_stream_but_not_aggregated(self, session: AsyncSession) -> None:
        """A3:两次 report_progress → 流式两条 ⏳ 进度帧;run_agent 聚合仅 1 条终态。"""
        await _register(session, "tool:progress")
        fake = FakeClient([
            [_call("c1", "tool:progress", "{}"), StreamEvent(type="done", message_id="m1")],
            [_text("done"), StreamEvent(type="done", message_id="m2")],
        ])
        progress_events = []
        final_traces = []
        async for ev in stream_agent(session, fake, resource_ids=["tool:progress"], user_message="进度"):
            if ev.type == "tool_call" and ev.tool_trace is not None:
                if ev.is_progress:
                    progress_events.append(ev.tool_trace.result)
                elif ev.tool_trace.result:
                    final_traces.append(ev.tool_trace.result)
        assert len(progress_events) == 2
        assert all(r.startswith("⏳") for r in progress_events)
        assert final_traces == ["PROGRESS_DONE"]  # 终态唯一,进度不混入

        # run_agent 聚合同样只留终态
        fake2 = FakeClient([
            [_call("c1", "tool:progress", "{}"), StreamEvent(type="done", message_id="m1")],
            [_text("done"), StreamEvent(type="done", message_id="m2")],
        ])
        result = await run_agent(session, fake2, resource_ids=["tool:progress"], user_message="进度")
        assert [t.result for t in result.tool_traces] == ["PROGRESS_DONE"]


class TestA4Timeout:
    async def test_slow_tool_timed_out_not_hanging(self, session: AsyncSession, monkeypatch) -> None:
        """A4:timeout=0.05s,5s 慢工具 0.1s 内返回超时文本。"""
        from agentplatform.config import settings

        monkeypatch.setattr(settings, "agent_tool_timeout_s", 0.05)
        await _register(session, "tool:slow_timeout")
        fake = FakeClient([
            [_call("c1", "tool:slow_timeout", "{}"), StreamEvent(type="done", message_id="m1")],
            [_text("收到超时说明"), StreamEvent(type="done", message_id="m2")],
        ])
        t0 = time.monotonic()
        result = await run_agent(session, fake, resource_ids=["tool:slow_timeout"], user_message="慢")
        dt = time.monotonic() - t0
        assert dt < 1.0, f"超时护栏未生效({dt:.2f}s)"
        assert "执行超时" in result.tool_traces[0].result
