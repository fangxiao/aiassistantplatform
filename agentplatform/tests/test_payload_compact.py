"""工具载荷卸载测试(设计 024/ADR 0012)。

L1 单条压缩 / L1.5 轮次老化 / L2 历史投影瘦身 / result_digest 声明链路;
loop 层用脚本化 FakeClient(同 test_agent_loop),不发起真实 LLM 请求。
"""

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.config import settings
from agentplatform.core.agent.loop import run_agent
from agentplatform.core.agent.payload_compact import (
    AGED_MARKER,
    BUILTIN_RESULT_DIGESTS,
    age_tool_result,
    apply_tool_result_aging,
    compact_history_text,
    compact_tool_result,
)
from agentplatform.core.artifacts.model import Artifact
from agentplatform.core.llm.client import StreamEvent, ToolCall
from agentplatform.core.message.model import Message, MessageRole
from agentplatform.core.message.service import build_history
from agentplatform.core.registry.model import SkillToolKind as K
from agentplatform.core.registry.model import SkillToolSource as S
from agentplatform.core.registry.service import register
from agentplatform.core.session.model import Session

FIXTURE_TOOL = "agentplatform.tests.fixtures.impl_tool"


class FakeClient:
    """脚本化 LLM 客户端:每次 stream 按序消费 rounds,耗尽后返回空。"""

    def __init__(self, rounds: list[list[StreamEvent]]) -> None:
        self.rounds = rounds
        self.calls: list[list[dict]] = []

    async def stream(self, messages: list[dict], tools: list[dict] | None = None):
        self.calls.append(list(messages))
        idx = len(self.calls) - 1
        for ev in self.rounds[idx] if idx < len(self.rounds) else []:
            yield ev


def _call(call_id: str, name: str, arguments: str) -> StreamEvent:
    return StreamEvent(
        type="tool_call", tool_call=ToolCall(id=call_id, name=name, arguments=arguments)
    )


def _text(text: str) -> StreamEvent:
    return StreamEvent(type="delta", text=text)


def _done(mid: str) -> StreamEvent:
    return StreamEvent(type="done", message_id=mid)


async def _register_echo(session: AsyncSession, result_digest: str | None = None) -> None:
    await register(
        session,
        resource_id="tool:echo",
        kind=K.tool,
        name="echo",
        version="1.0.0",
        source=S.builtin,
        schema_={"parameters": {"type": "object", "properties": {"text": {"type": "string"}}}},
        impl_path=FIXTURE_TOOL,
        description="回显 tool",
        result_digest=result_digest,
    )
    await session.commit()


class TestCompactToolResult:
    def test_at_threshold_unchanged(self) -> None:
        text = "a" * 6000
        assert compact_tool_result(text, max_chars=6000) is text

    def test_above_threshold_envelope(self) -> None:
        text = "a" * 7000
        out = compact_tool_result(text, max_chars=6000)
        assert out.startswith("【工具结果已压缩:完整 7000 字符,保留首尾摘录】")
        assert "a" * 3000 in out  # 头部摘录
        assert "……(中段 3000 字符省略)……" in out
        assert out.endswith("a" * 1000)  # 尾部摘录
        assert len(out) < 4500  # 瘦身生效

    def test_digest_hint_in_header(self) -> None:
        out = compact_tool_result("b" * 200, max_chars=100, digest_hint="回显工具,原文即输入")
        assert ";回显工具,原文即输入】" in out

    def test_disabled_passthrough(self) -> None:
        text = "c" * 99999
        assert compact_tool_result(text, max_chars=0) is text

    def test_multibyte_counted_by_characters(self) -> None:
        out = compact_tool_result("中" * 7000, max_chars=6000)
        assert "完整 7000 字符" in out

    def test_builtin_digests_declared_for_core_tools(self) -> None:
        # 平台内置映射至少覆盖三大高载荷工具(设计 024 §7)
        assert {"tool:kb_search", "tool:web_search", "tool:http_request"} <= set(BUILTIN_RESULT_DIGESTS)


class TestAgeToolResult:
    def test_short_unchanged(self) -> None:
        text = "x" * 1000
        assert age_tool_result(text) is text

    def test_long_archived(self) -> None:
        text = "y" * 2000
        out = age_tool_result(text)
        assert out.startswith(AGED_MARKER)
        assert "y" * 800 in out
        assert out.endswith("y" * 200)


class TestApplyAging:
    def _fixture_messages(self, rounds: int) -> tuple[list[dict], list[list[int]]]:
        """构造 rounds 轮 × (assistant tool_calls + tool 回填) 的消息序列。"""
        messages: list[dict] = []
        book: list[list[int]] = []
        for i in range(rounds):
            messages.append({"role": "assistant", "content": None, "tool_calls": [f"c{i}"]})
            messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": "z" * 2000})
            book.append([len(messages) - 1])
        return messages, book

    def test_below_start_round_noop(self) -> None:
        messages, book = self._fixture_messages(3)
        before = [m["content"] for m in messages]
        apply_tool_result_aging(messages, book, set(), current_round=3, start_round=5)
        assert [m["content"] for m in messages] == before

    def test_disabled_noop(self) -> None:
        messages, book = self._fixture_messages(5)
        apply_tool_result_aging(messages, book, set(), current_round=9, start_round=0)
        assert all(AGED_MARKER not in (m["content"] or "") for m in messages)

    def test_ages_old_keeps_recent(self) -> None:
        # 5 轮完成,第 6 轮开始:保留最近 2 轮(4、5),归档 1~3
        # 消息序列为 [assistant, tool] × N,tool 在奇数下标 1,3,5,7,9
        messages, book = self._fixture_messages(5)
        aged: set[int] = set()
        apply_tool_result_aging(messages, book, aged, current_round=6, start_round=5)
        for idx in (1, 3, 5):
            assert messages[idx]["content"].startswith(AGED_MARKER)
        for idx in (7, 9):
            assert messages[idx]["content"] == "z" * 2000
        assert aged == {1, 3, 5}

    def test_idempotent(self) -> None:
        messages, book = self._fixture_messages(5)
        aged: set[int] = set()
        apply_tool_result_aging(messages, book, aged, current_round=6, start_round=5)
        snapshot = [m["content"] for m in messages]
        apply_tool_result_aging(messages, book, aged, current_round=7, start_round=5)
        assert [m["content"] for m in messages] == snapshot  # 不二次包裹

    def test_role_mismatch_defense(self) -> None:
        messages, book = self._fixture_messages(3)
        messages[1]["role"] = "user"  # 簿记失配:位置已不是 tool 消息
        apply_tool_result_aging(messages, book, set(), current_round=6, start_round=5)
        assert messages[1]["content"] == "z" * 2000


class TestLoopIntegration:
    async def test_l1_compacts_model_copy_not_trace(self, session, monkeypatch) -> None:
        monkeypatch.setattr(settings, "agent_tool_result_max_chars", 6000)
        monkeypatch.setattr(settings, "agent_tool_aging_start_round", 0)
        await _register_echo(session)
        big = "a" * 7000
        fake = FakeClient(
            [
                [_call("c1", "tool:echo", json.dumps({"text": big})), _done("m1")],
                [_text("完成"), _done("m2")],
            ]
        )
        result = await run_agent(session, fake, resource_ids=["tool:echo"], user_message="go")

        # 数据面:trace 仍是完整结果(设计 024 原则)
        assert result.tool_traces[0].result == big.upper()
        # 控制面:回填给模型的副本已压缩
        tool_msg = fake.calls[1][-1]
        assert tool_msg["role"] == "tool"
        assert tool_msg["content"].startswith("【工具结果已压缩:完整 7000 字符,保留首尾摘录】")

    async def test_declared_result_digest_in_envelope(self, session, monkeypatch) -> None:
        monkeypatch.setattr(settings, "agent_tool_result_max_chars", 100)
        monkeypatch.setattr(settings, "agent_tool_aging_start_round", 0)
        await _register_echo(session, result_digest="回显工具,原文即输入大写")
        fake = FakeClient(
            [
                [_call("c1", "tool:echo", json.dumps({"text": "b" * 200})), _done("m1")],
                [_text("完成"), _done("m2")],
            ]
        )
        await run_agent(session, fake, resource_ids=["tool:echo"], user_message="go")
        assert ";回显工具,原文即输入大写】" in fake.calls[1][-1]["content"]

    async def test_aging_in_loop(self, session, monkeypatch) -> None:
        monkeypatch.setattr(settings, "agent_tool_result_max_chars", 6000)
        monkeypatch.setattr(settings, "agent_tool_aging_start_round", 5)
        await _register_echo(session)
        text = "x" * 2000  # 低于 L1 阈值,只考察老化
        rounds = [
            [_call(f"c{i}", "tool:echo", json.dumps({"text": text})), _done(f"m{i}")]
            for i in range(4)
        ] + [[_text("终答"), _done("m5")]]
        fake = FakeClient(rounds)
        await run_agent(session, fake, resource_ids=["tool:echo"], user_message="go")

        msgs5 = fake.calls[4]  # 第 5 轮 LLM 请求(老化已执行)
        tool_msgs = [m for m in msgs5 if m.get("role") == "tool"]
        assert len(tool_msgs) == 4
        # 第 1、2 轮归档,第 3、4 轮(最近 2 轮)保持完整
        assert tool_msgs[0]["content"].startswith(AGED_MARKER)
        assert tool_msgs[1]["content"].startswith(AGED_MARKER)
        assert tool_msgs[2]["content"] == "X" * 2000
        assert tool_msgs[3]["content"] == "X" * 2000


class TestHistoryProjection:
    async def _make_session_with_long_assistant(
        self, session: AsyncSession, text_len: int = 20000
    ) -> tuple[Session, Message]:
        sess = Session(user_id="u1", title="t")
        session.add(sess)
        await session.flush()
        msg = Message(
            session_id=sess.id,
            role=MessageRole.assistant,
            blocks=[{"type": "markdown", "data": {"text": "y" * text_len}}],
            created_at=datetime.now(UTC),
        )
        session.add(msg)
        await session.commit()
        return sess, msg

    async def test_long_assistant_projected_compact(self, session, monkeypatch) -> None:
        monkeypatch.setattr(settings, "history_message_max_chars", 8000)
        sess, msg = await self._make_session_with_long_assistant(session)
        hist = await build_history(session, sess.id)
        content = [h for h in hist if h["role"] == "assistant"][0]["content"]
        assert "已截断" in content
        assert len(content) < 3000
        # DB 原文不动(数据面不变)
        await session.refresh(msg)
        assert len(msg.blocks[0]["data"]["text"]) == 20000

    async def test_artifact_ref_appended(self, session, monkeypatch) -> None:
        monkeypatch.setattr(settings, "history_message_max_chars", 8000)
        sess, msg = await self._make_session_with_long_assistant(session)
        session.add(
            Artifact(
                user_id=uuid.uuid4(),
                session_id=sess.id,
                kind="html",
                title="周报.html",
                path="uploads/weekly.html",
                created_at=msg.created_at + timedelta(seconds=10),
            )
        )
        await session.commit()
        hist = await build_history(session, sess.id)
        content = [h for h in hist if h["role"] == "assistant"][0]["content"]
        assert "〔完整内容已作为交付物保存:周报.html〕" in content

    async def test_disabled_passthrough(self, session, monkeypatch) -> None:
        monkeypatch.setattr(settings, "history_message_max_chars", 0)
        sess, _ = await self._make_session_with_long_assistant(session)
        hist = await build_history(session, sess.id)
        content = [h for h in hist if h["role"] == "assistant"][0]["content"]
        assert len(content) == 20000
