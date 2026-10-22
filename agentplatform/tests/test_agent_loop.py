"""agent 调度循环测试:显式调用编排、执行回填、skill 嵌套调用、错误处理。

llm_client 用脚本化 FakeClient 完全 mock,不发起真实 LLM 请求。
"""

import json

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.agent.bridge import bridge
from agentplatform.core.agent.errors import AgentLoopError
from agentplatform.core.agent.loop import MAX_ITERATIONS, run_agent, stream_agent
from agentplatform.core.llm.client import StreamEvent, ToolCall
from agentplatform.core.registry.model import SkillToolKind as K
from agentplatform.core.registry.model import SkillToolSource as S
from agentplatform.core.registry.service import register

FIXTURE_TOOL = "agentplatform.tests.fixtures.impl_tool"
BUILTIN_SUMMARIZE = "agentplatform.core.registry.builtin.summarize"


class FakeClient:
    """脚本化 LLM 客户端:每次 stream 按序消费 rounds,耗尽后返回空。"""

    def __init__(self, rounds: list[list[StreamEvent]]) -> None:
        self.rounds = rounds
        self.calls: list[tuple[list[dict], list[dict] | None]] = []

    async def stream(self, messages: list[dict], tools: list[dict] | None = None):
        self.calls.append((list(messages), tools))
        idx = len(self.calls) - 1
        for ev in self.rounds[idx] if idx < len(self.rounds) else []:
            yield ev


def _call(name: str, arguments: str) -> StreamEvent:
    return StreamEvent(type="tool_call", tool_call=ToolCall(id="call_1", name=name, arguments=arguments))


def _text(text: str) -> StreamEvent:
    return StreamEvent(type="delta", text=text)


async def _register_echo(session: AsyncSession) -> None:
    await register(
        session,
        resource_id="tool:echo",
        kind=K.tool,
        name="echo",
        version="1.0.0",
        source=S.builtin,
        schema_={
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            }
        },
        impl_path=FIXTURE_TOOL,
        description="回显 tool",
    )
    await session.commit()


class TestToolLoop:
    async def test_tool_call_then_answer(self, session: AsyncSession) -> None:
        await _register_echo(session)
        fake = FakeClient([
            [_call("tool:echo", '{"text": "hi"}'), StreamEvent(type="done", message_id="m1")],
            [_text("完成"), StreamEvent(type="done", message_id="m2")],
        ])
        result = await run_agent(session, fake, resource_ids=["tool:echo"], user_message="说 hi")

        assert result.text == "完成"
        assert len(result.tool_traces) == 1
        trace = result.tool_traces[0]
        assert trace.id == "tool:echo"
        assert trace.args == {"text": "hi"}
        assert trace.result == "HI"  # fixture 实现大写

        # 编排:tools 参数带 echo 的 function 定义
        # 注意:function 名经合法字符清洗,":" -> "__"(OpenAI 函数名不允许冒号)
        _, tools = fake.calls[0]
        assert tools is not None
        assert any(t["function"]["name"] == "tool__echo" for t in tools)
        # 回填:第二次调用消息含 assistant tool_calls + tool 结果

        messages = fake.calls[1][0]
        assert messages[-1] == {"role": "tool", "tool_call_id": "call_1", "content": "HI"}

    async def test_unknown_tool_call_reported(self, session: AsyncSession) -> None:
        await _register_echo(session)
        fake = FakeClient([
            [_call("tool:nope", "{}"), StreamEvent(type="done", message_id="m1")],
            [_text("ok"), StreamEvent(type="done", message_id="m2")],
        ])
        result = await run_agent(session, fake, resource_ids=["tool:echo"], user_message="x")
        assert "未找到" in result.tool_traces[0].result

    async def test_no_tool_calls_returns_text(self, session: AsyncSession) -> None:
        fake = FakeClient([[_text("直接回答"), StreamEvent(type="done", message_id="m1")]])
        result = await run_agent(session, fake, resource_ids=[], user_message="hi")
        assert result.text == "直接回答"
        assert result.tool_traces == []


class TestSkillNestedLoop:
    async def test_skill_nested_llm_call(self, session: AsyncSession) -> None:
        await register(
            session,
            resource_id="skill:summarize",
            kind=K.skill,
            name="summarize",
            version="1.0.0",
            source=S.builtin,
            schema_={"parameters": {"type": "object"}},
            impl_path=BUILTIN_SUMMARIZE,
            description="摘要",
        )
        await session.commit()
        fake = FakeClient([
            [_call("skill:summarize", '{"text": "很长内容", "style": "concise", "max_words": 50}'), StreamEvent(type="done", message_id="m1")],
            [_text("摘要结果"), StreamEvent(type="done", message_id="m2")],  # 嵌套 skill 调用
            [_text("最终回答"), StreamEvent(type="done", message_id="m3")],
        ])
        result = await run_agent(
            session, fake, resource_ids=["skill:summarize"], user_message="帮我摘要"
        )
        assert result.tool_traces[0].result == "摘要结果"
        assert result.text == "最终回答"
        assert len(fake.calls) == 3  # 主调用 + 嵌套 skill 调用 + 回填后再推理


class TestErrors:
    async def test_llm_error_raises(self, session: AsyncSession) -> None:
        fake = FakeClient([[StreamEvent(type="error", error="HTTP 500: boom")]])
        with pytest.raises(AgentLoopError, match="HTTP 500"):
            await run_agent(session, fake, resource_ids=[], user_message="hi")


async def _register_endpoint(session: AsyncSession) -> None:
    """登记一个端侧工具(impl_path 以 endpoint: 前缀标记,不本地执行)。"""
    await register(
        session,
        resource_id="tool:browser.read_page",
        kind=K.tool,
        name="read_page",
        version="1.0.0",
        source=S.builtin,
        schema_={
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
            }
        },
        impl_path="endpoint:browser.action.readPage",
        description="读取浏览器当前/指定页面",
    )
    await session.commit()


class TestEndpointTunnel:
    """端侧工具经浏览器隧道路由:已连接走桥接回填,未连接降级 await_external。"""

    async def test_routed_through_bridge_when_connected(self, session: AsyncSession) -> None:
        await _register_endpoint(session)

        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)
            # 模拟浏览器执行完毕,同步回传结果
            bridge.deliver_result(msg["callId"], {"ok": True, "rows": [["Plus", "$10"]]})

        sess = bridge.register("user-1", fake_send)
        try:
            fake = FakeClient([
                [_call("tool:browser.read_page", '{"url": "https://x"}'), StreamEvent(type="done", message_id="m1")],
                [_text("已读取"), StreamEvent(type="done", message_id="m2")],
            ])
            result = await run_agent(
                session, fake,
                resource_ids=["tool:browser.read_page"],
                user_message="读一下",
                owner_id="user-1",
            )
        finally:
            bridge.unregister("user-1", sess)

        # 桥接路径:结果回填,loop 继续到最终文本
        assert result.text == "已读取"
        assert len(result.tool_traces) == 1
        trace = result.tool_traces[0]
        assert trace.id == "tool:browser.read_page"
        assert trace.result == '{"ok": true, "rows": [["Plus", "$10"]]}'
        # TOOL_CALL 已下发到浏览器
        assert sent and sent[0]["type"] == "TOOL_CALL"
        assert sent[0]["toolCall"]["name"] == "browser.action.readPage"

    async def test_falls_back_to_await_external_when_not_connected(self, session: AsyncSession) -> None:
        await _register_endpoint(session)
        fake = FakeClient([
            [_call("tool:browser.read_page", "{}"), StreamEvent(type="done", message_id="m1")],
        ])
        events = [
            ev
            async for ev in stream_agent(
                session, fake,
                resource_ids=["tool:browser.read_page"],
                user_message="读一下",
                owner_id="user-1",
            )
        ]
        types = [ev.type for ev in events]
        assert "await_external" in types
        # 无浏览器连接:暂停,不产出 done,不回填
        assert "done" not in types

    async def test_falls_back_without_owner(self, session: AsyncSession) -> None:
        """owner_id 为 None(旧调用/非流式聚合路径)也走 await_external 降级。"""
        await _register_endpoint(session)
        fake = FakeClient([
            [_call("tool:browser.read_page", "{}"), StreamEvent(type="done", message_id="m1")],
        ])
        events = [
            ev
            async for ev in stream_agent(
                session, fake, resource_ids=["tool:browser.read_page"], user_message="读一下"
            )
        ]
        assert "await_external" in [ev.type for ev in events]
        assert "done" not in [ev.type for ev in events]


class TestTruncationNotice:
    """20261014:末轮 finish_reason=length(max_tokens 截断)须注入可见提示。

    背景:网关此前把截断伪装成 end_turn,平台误以为模型正常答完;
    网关修复后如实回传,平台侧负责把截断显性化给用户。
    """

    async def test_length_finish_reason_appends_notice(self, session: AsyncSession) -> None:
        fake = FakeClient([
            [
                _text("下面是流程耗时与关键指标的详细分"),
                StreamEvent(type="done", message_id="m1", finish_reason="length"),
            ],
        ])
        result = await run_agent(session, fake, resource_ids=[], user_message="做分析")
        assert result.text.startswith("下面是流程耗时")
        assert "截断" in result.text

    async def test_max_tokens_finish_reason_also_triggers(self, session: AsyncSession) -> None:
        """Anthropic 风格的 max_tokens 映射值同样判定为截断。"""
        fake = FakeClient([
            [_text("写到一半"), StreamEvent(type="done", message_id="m1", finish_reason="max_tokens")],
        ])
        result = await run_agent(session, fake, resource_ids=[], user_message="问")
        assert "截断" in result.text

    async def test_normal_stop_no_notice(self, session: AsyncSession) -> None:
        fake = FakeClient([
            [_text("完整回答"), StreamEvent(type="done", message_id="m1", finish_reason="stop")],
        ])
        result = await run_agent(session, fake, resource_ids=[], user_message="问")
        assert result.text == "完整回答"

    async def test_stream_events_expose_truncated_flag(self, session: AsyncSession) -> None:
        fake = FakeClient([
            [_text("截断内容"), StreamEvent(type="done", message_id="m1", finish_reason="length")],
        ])
        events = [ev async for ev in stream_agent(session, fake, resource_ids=[], user_message="问")]
        done = next(ev for ev in events if ev.type == "done")
        assert done.truncated is True
        assert any(ev.type == "delta" and "截断" in (ev.text or "") for ev in events)


class TestRoundEndText:
    """20261014 工单:round_end 携带本轮文本,供 SSE 消费方做工具轮过渡语治理。

    语义与 M34 一致:round_end 仅工具轮发出(末轮经 break 退出,无 round_end)。
    """

    async def test_tool_round_carries_text(self, session: AsyncSession) -> None:
        await _register_echo(session)
        fake = FakeClient([
            [
                _text("让我调用工具处理"),
                _call("tool:echo", '{"text": "hi"}'),
                StreamEvent(type="done", message_id="m1"),
            ],
            [_text("完成"), StreamEvent(type="done", message_id="m2")],
        ])
        events = [
            ev
            async for ev in stream_agent(
                session, fake, resource_ids=["tool:echo"], user_message="hi"
            )
        ]
        round_ends = [ev for ev in events if ev.type == "round_end"]
        assert len(round_ends) == 1
        assert round_ends[0].had_tool_calls is True
        assert round_ends[0].text == "让我调用工具处理"


class TestToolContextImages:
    """20261014:工具 ctx 透传本轮图片 URL(错题带图录入等场景)。"""

    async def test_tool_ctx_carries_images(self, session: AsyncSession) -> None:
        await register(
            session,
            resource_id="tool:ctx_capture",
            kind=K.tool,
            name="ctx_capture",
            version="1.0.0",
            source=S.builtin,
            schema_={"parameters": {"type": "object", "properties": {}}},
            impl_path="agentplatform.tests.fixtures.ctx_capture",
            description="回显 ctx",
        )
        await session.commit()
        fake = FakeClient([
            [
                _call("tool:ctx_capture", "{}"),
                StreamEvent(type="done", message_id="m1", finish_reason="tool_calls"),
            ],
            [_text("已附题图"), StreamEvent(type="done", message_id="m2")],
        ])
        result = await run_agent(
            session,
            fake,
            resource_ids=["tool:ctx_capture"],
            user_message="录入这道题",
            images=["https://ai-api.example.com/api/files/raw?path=/x.png&sig=y"],
        )
        ctx_echo = json.loads(result.tool_traces[0].result)
        assert ctx_echo["images"] == ["https://ai-api.example.com/api/files/raw?path=/x.png&sig=y"]


class TestOutputBlockDataNormalization:
    """20261015:弱模型把 output_block 的 data 序列化成 JSON 字符串 → 组件空白。
    服务端下发 block_meta 前必须归一化为对象。"""

    async def test_string_data_normalized_to_object(self, session: AsyncSession) -> None:
        fake = FakeClient([
            [
                StreamEvent(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c1",
                        name="output_block",
                        arguments='{"type": "mermaid", "data": "{\\"code\\": \\"gantt\\\\n title 耗时\\"}"}',
                    ),
                ),
                StreamEvent(type="done", message_id="m1", finish_reason="tool_calls"),
            ],
            [_text("见图"), StreamEvent(type="done", message_id="m2")],
        ])
        blocks = [
            ev.block
            async for ev in stream_agent(session, fake, resource_ids=[], user_message="画图")
            if ev.type == "block_meta"
        ]
        assert len(blocks) == 1
        assert blocks[0]["type"] == "mermaid"
        assert isinstance(blocks[0]["data"], dict), f"data 应归一化为对象,实际 {type(blocks[0]['data'])}"
        assert blocks[0]["data"]["code"].startswith("gantt")

    async def test_object_data_untouched(self, session: AsyncSession) -> None:
        fake = FakeClient([
            [
                StreamEvent(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c1",
                        name="output_block",
                        arguments='{"type": "table", "data": {"columns": ["a"], "rows": [["1"]]}}',
                    ),
                ),
                StreamEvent(type="done", message_id="m1", finish_reason="tool_calls"),
            ],
            [_text("见 表"), StreamEvent(type="done", message_id="m2")],
        ])
        blocks = [
            ev.block
            async for ev in stream_agent(session, fake, resource_ids=[], user_message="表")
            if ev.type == "block_meta"
        ]
        assert blocks[0]["data"] == {"columns": ["a"], "rows": [["1"]]}


class TestToolLimitExhaustion:
    """20261015 工单 1901-3c0577:连续工具轮耗尽 MAX_ITERATIONS 且无终答轮,
    须注入可见兜底提示(此前过渡语被剥离后正文为空 → SSE 空答复/NoneType 崩溃)。"""

    async def test_exhaustion_injects_notice(self, session: AsyncSession) -> None:
        await _register_echo(session)
        # 两轮全部只调工具、无终答(max_iterations=2 耗尽)
        rounds = [
            [_call("tool:echo", '{"text": "a"}'), StreamEvent(type="done", message_id=f"m{i}", finish_reason="tool_calls")]
            for i in range(2)
        ]
        fake = FakeClient(rounds)
        result = await run_agent(session, fake, resource_ids=["tool:echo"], user_message="查资料", max_iterations=2)
        assert "缩小问题范围" in result.text  # 兜底提示进入交付文本

    async def test_final_answer_round_no_notice(self, session: AsyncSession) -> None:
        await _register_echo(session)
        fake = FakeClient([
            [_call("tool:echo", '{"text": "a"}'), StreamEvent(type="done", message_id="m1", finish_reason="tool_calls")],
            [_text("这是最终结论"), StreamEvent(type="done", message_id="m2")],
        ])
        result = await run_agent(session, fake, resource_ids=["tool:echo"], user_message="查资料")
        assert result.text == "这是最终结论"  # 正常路径不受影响


class TestFinalRoundNudge:
    """20261020 工单 20261020-1418-b7da6b(offline-fintech-expert):轮次耗尽前
    注入强截断提示,要求模型放弃继续调用工具、立即基于已有结果产出终答,
    避免已算出的真实数据落入无正文兜底。"""

    async def test_last_round_injects_final_notice(self, session: AsyncSession) -> None:
        await _register_echo(session)
        fake = FakeClient([
            [_call("tool:echo", '{"text": "a"}'), StreamEvent(type="done", message_id="m1", finish_reason="tool_calls")],
            [_text("最终结论"), StreamEvent(type="done", message_id="m2")],
        ])
        await run_agent(session, fake, resource_ids=["tool:echo"], user_message="查资料", max_iterations=2)
        last_msgs = fake.calls[-1][0]
        assert any("最后一轮" in (m.get("content") or "") for m in last_msgs)

    async def test_non_final_round_no_notice(self, session: AsyncSession) -> None:
        await _register_echo(session)
        fake = FakeClient([
            [_call("tool:echo", '{"text": "a"}'), StreamEvent(type="done", message_id="m1", finish_reason="tool_calls")],
            [_text("最终结论"), StreamEvent(type="done", message_id="m2")],
        ])
        await run_agent(session, fake, resource_ids=["tool:echo"], user_message="查资料", max_iterations=2)
        first_msgs = fake.calls[0][0]
        assert all("最后一轮" not in (m.get("content") or "") for m in first_msgs)

    async def test_default_max_iterations_raised(self) -> None:
        # 6 → 10:复杂工具链 + 多 output_block 场景的轮次余量
        assert MAX_ITERATIONS == 10


class TestEmptyRoundGuard:
    """20261017 旅程 12 实证:模型偶发完全空响应,此前照常落库空消息。
    空轮原样重问一轮;连续两次才报错(走既有错误通道)。"""

    async def test_empty_round_retried_then_answer(self, session: AsyncSession) -> None:
        fake = FakeClient([
            [],  # 完全空响应
            [_text("这是正式回答"), StreamEvent(type="done", message_id="m2")],
        ])
        result = await run_agent(session, fake, resource_ids=[], user_message="问")
        assert result.text == "这是正式回答"

    async def test_two_empty_rounds_raise(self, session: AsyncSession) -> None:
        fake = FakeClient([[], []])
        with pytest.raises(AgentLoopError, match="连续返回空响应"):
            await run_agent(session, fake, resource_ids=[], user_message="问", max_iterations=2)


class TestAutoContinue:
    """截断自动续写(设计 025/hub 20261021-1043):finish_reason=length 且有额度时
    半截答案回填 + 续写指令再跑一轮,对前端是连续 delta 流。"""

    async def test_truncated_round_continues_when_enabled(self, session: AsyncSession) -> None:
        fake = FakeClient(
            [
                [_text("第一段"), StreamEvent(type="done", message_id="m1", finish_reason="length")],
                [_text("第二段"), StreamEvent(type="done", message_id="m2")],
            ]
        )
        result = await run_agent(
            session, fake, resource_ids=[], user_message="长文", auto_continue_rounds=1
        )
        # 级联拼接:两段正文都进入终答
        assert "第一段" in result.text
        assert "第二段" in result.text
        # 第二次调用:半截答案已回填为 assistant,末尾是续写指令
        msgs = fake.calls[1][0]
        assert msgs[-1]["role"] == "user"
        assert "从中断处继续" in msgs[-1]["content"]
        assert msgs[-2]["role"] == "assistant"

    async def test_disabled_stops_at_truncation(self, session: AsyncSession) -> None:
        fake = FakeClient(
            [[_text("第一段"), StreamEvent(type="done", message_id="m1", finish_reason="length")]],
        )
        result = await run_agent(session, fake, resource_ids=[], user_message="长文")
        assert len(fake.calls) == 1  # 默认关闭:截断即停,不追加续写轮
        assert "第一段" in result.text

    async def test_rounds_exhaustion_no_infinite_loop(self, session: AsyncSession) -> None:
        fake = FakeClient(
            [
                [_text(f"段{i}"), StreamEvent(type="done", message_id=f"m{i}", finish_reason="length")]
                for i in range(4)
            ]
        )
        result = await run_agent(
            session, fake, resource_ids=[], user_message="长文", auto_continue_rounds=2
        )
        assert len(fake.calls) == 3  # 1 + 2 次续写,额度耗尽即停
        assert result.text.count("段") == 3


class TestPluginHooks:
    """M48/设计 034:插件钩子仅本插件会话生效,before_llm/after_tool 链式加工。"""

    @staticmethod
    def _call(name: str, arguments: str) -> StreamEvent:
        return StreamEvent(type="tool_call", tool_call=ToolCall(id="c1", name=name, arguments=arguments))

    @staticmethod
    def _done(mid: str) -> StreamEvent:
        return StreamEvent(type="done", message_id=mid)

    async def test_before_llm_and_after_tool(self, session: AsyncSession) -> None:
        await _register_echo(session)
        hook = "agentplatform/tests/fixtures/hook_demo.py"
        fake = FakeClient(
            [
                [self._call('tool:echo', '{"text": "hi"}'), self._done("m1")],
                [_text("完成"), self._done("m2")],
            ]
        )
        result = await run_agent(
            session, fake, resource_ids=["tool:echo"], user_message="go",
            plugin_hooks=[hook],
        )
        # before_llm:第二次 LLM 调用消息末尾有钩子标记
        msgs = fake.calls[1][0]
        assert msgs[-1]["content"] == "(钩子标记)"
        # after_tool:工具结果被加工
        tool_msg = [m for m in msgs if m.get("role") == "tool"][0]
        assert tool_msg["content"].startswith("[hooked:tool:echo]")

    async def test_no_hooks_unchanged(self, session: AsyncSession) -> None:
        await _register_echo(session)
        fake = FakeClient(
            [
                [self._call('tool:echo', '{"text": "hi"}'), self._done("m1")],
                [_text("完成"), self._done("m2")],
            ]
        )
        await run_agent(session, fake, resource_ids=["tool:echo"], user_message="go")
        tool_msg = [m for m in fake.calls[1][0] if m.get("role") == "tool"][0]
        assert tool_msg["content"] == "HI"  # 无钩子:原样


class TestToolExcludes:
    """M51-3 三级开关:exclude 集合中的工具不下发(L3 会话级路径)。"""

    async def test_excluded_tool_not_in_schema(self, session: AsyncSession) -> None:
        await _register_echo(session)
        fake = FakeClient([[_text("直接回答"), StreamEvent(type="done", message_id="m1")]])
        await run_agent(
            session, fake, resource_ids=["tool:echo"], user_message="hi",
            tool_excludes={"tool:echo"},
        )
        _, tools = fake.calls[0]
        assert tools is not None
        assert not any(t["function"]["name"] == "tool__echo" for t in tools)

    async def test_healthy_tool_still_included(self, session: AsyncSession) -> None:
        await _register_echo(session)
        fake = FakeClient([[_text("直接回答"), StreamEvent(type="done", message_id="m1")]])
        await run_agent(
            session, fake, resource_ids=["tool:echo"], user_message="hi",
            tool_excludes={"tool:other"},
        )
        _, tools = fake.calls[0]
        assert any(t["function"]["name"] == "tool__echo" for t in tools)
