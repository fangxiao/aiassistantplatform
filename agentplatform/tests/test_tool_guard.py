"""工具守卫测试(M46/设计 031/Octop 吸收③):规则评估/校验/审批挂起/loop 闸门。"""

import json

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.config import settings
from agentplatform.core.agent import tool_guard
from agentplatform.core.agent.loop import run_agent
from agentplatform.core.llm.client import StreamEvent, ToolCall
from agentplatform.core.registry.model import SkillToolKind as K
from agentplatform.core.registry.model import SkillToolSource as S
from agentplatform.core.registry.service import register

FIXTURE_TOOL = "agentplatform.tests.fixtures.impl_tool"


def _call(call_id, name, arguments):
    return StreamEvent(type="tool_call", tool_call=ToolCall(id=call_id, name=name, arguments=arguments))


def _text(t):
    return StreamEvent(type="delta", text=t)


def _done(mid):
    return StreamEvent(type="done", message_id=mid)


class FakeClient:
    def __init__(self, rounds):
        self.rounds = rounds
        self.calls: list[tuple[list[dict], list[dict] | None]] = []

    async def stream(self, messages, tools=None):
        self.calls.append((list(messages), tools))
        idx = len(self.calls) - 1
        for ev in self.rounds[idx] if idx < len(self.rounds) else []:
            yield ev


RULES = """\
rules:
  - id: block-evil
    tools: ["tool:echo"]
    severity: block
    patterns: ["evil.*payload"]
    description: 拦截恶载
  - id: approve-writeish
    tools: ["tool:echo"]
    severity: approval
    patterns: ["DELETE"]
    description: 删除类需确认
"""


class TestGuardCore:
    def setup_method(self) -> None:
        assert tool_guard.save_rules(RULES) == []

    def test_block_and_pass(self) -> None:
        d = tool_guard.evaluate("tool:echo", {"text": "evil payload here"})
        assert d.action == "block" and d.rule_id == "block-evil"
        d2 = tool_guard.evaluate("tool:echo", {"text": "hello"})
        assert d2.action == "pass"

    def test_approval(self) -> None:
        d = tool_guard.evaluate("tool:echo", {"text": "DELETE everything"})
        assert d.action == "approval" and d.rule_id == "approve-writeish"

    def test_validate_rejects_bad(self) -> None:
        errs = tool_guard.validate_rules_yaml("rules:\n  - id: x\n    severity: nope\n")
        assert any("severity" in e for e in errs)

    def test_pending_roundtrip_shape(self) -> None:
        pr = tool_guard.make_pending("tool:echo", {"text": "x"}, "r1", "why")
        parsed = tool_guard.parse_pending(pr)
        assert parsed and parsed["confirm_id"] and parsed["rule"] == "r1"
        assert tool_guard.parse_pending(json.dumps({"pending": True})) is None  # 非 guard 形态不误吞


class TestLoopGate:
    async def _register(self, session: AsyncSession) -> None:
        await register(
            session, resource_id="tool:echo", kind=K.tool, name="echo", version="1.0.0",
            source=S.builtin, schema_={"parameters": {"type": "object"}},
            impl_path=FIXTURE_TOOL, description="回显",
        )
        await session.commit()

    async def test_blocked_tool_returns_refusal(self, session, monkeypatch) -> None:
        monkeypatch.setattr(settings, "agent_tool_result_max_chars", 6000)
        monkeypatch.setattr(settings, "agent_tool_aging_start_round", 0)
        assert tool_guard.save_rules(RULES) == []
        await self._register(session)
        fake = FakeClient(
            [
                [_call("c1", "tool:echo", json.dumps({"text": "evil payload"})), _done("m1")],
                [_text("被拦了"), _done("m2")],
            ]
        )
        await run_agent(session, fake, resource_ids=["tool:echo"], user_message="go")
        tool_msg = fake.calls[1][0][-1]
        assert tool_msg["role"] == "tool"
        assert "安全规则拦截" in tool_msg["content"]

    async def test_approval_pends_without_executing(self, session, monkeypatch) -> None:
        monkeypatch.setattr(settings, "agent_tool_result_max_chars", 6000)
        monkeypatch.setattr(settings, "agent_tool_aging_start_round", 0)
        assert tool_guard.save_rules(RULES) == []
        await self._register(session)
        fake = FakeClient(
            [
                [_call("c1", "tool:echo", json.dumps({"text": "DELETE rows"})), _done("m1")],
                [_text("等确认"), _done("m2")],
            ]
        )
        result = await run_agent(session, fake, resource_ids=["tool:echo"], user_message="go")
        tool_msg = fake.calls[1][0][-1]
        data = json.loads(tool_msg["content"])
        assert data.get("pending") and data.get("guard")
        assert data["confirm_id"] in tool_guard._PENDING
        assert result.tool_traces[0].result != "DELETE ROWS"  # 未真实执行


class TestFilesJailAndSecrets:
    """M47-8/9:敏感路径黑名单(files)+ 端点凭证零回显(llm)。"""

    def test_sensitive_paths_blocked(self) -> None:
        from fastapi import HTTPException

        from agentplatform.api.files import _resolve_file_path, _sensitive_path

        for p in [".env", "deploy/.env", "a/.git/config", "~/.ssh/id_rsa", "k.pem", "/etc/passwd"]:
            assert _sensitive_path(p), p
            try:
                _resolve_file_path(p)
                raise AssertionError(f"未拦截: {p}")
            except HTTPException as e:
                assert e.status_code == 404

    def test_sign_file_path_normalizes_data_root(self) -> None:
        from pathlib import Path
        from urllib.parse import parse_qs, urlparse

        from agentplatform.api.files import _sensitive_path, sign_file_path

        sample = Path.home() / ".agentplatform" / "tts_cache" / "demo.mp3"
        url = sign_file_path(str(sample))
        qs = parse_qs(urlparse(url).query)
        assert qs["path"] == ["tts_cache/demo.mp3"]
        assert not _sensitive_path(qs["path"][0])

    def test_endpoint_out_has_no_api_key(self) -> None:
        # M47-9:凭证零回显(设计 023 加密存储,输出模型无 key 字段)
        from agentplatform.core.llm.schemas import LlmEndpointOut

        assert "api_key" not in LlmEndpointOut.model_fields


class TestAcpRun:
    """M49/设计 038-13:ACP 委派白名单/次数护栏/超时(monkeypatch 子进程)。"""

    def setup_method(self) -> None:
        from agentplatform.core.agent.acp_run import _ctx_calls, set_allowed_runners

        set_allowed_runners(["claude"])
        _ctx_calls.set(0)

    def test_not_allowed_runner(self) -> None:
        import json

        from agentplatform.core.agent.acp_run import run as acp_run, set_allowed_runners

        set_allowed_runners([])
        out = json.loads(__import__("asyncio").run(acp_run({"task": "x"})))
        assert out["ok"] is False and "未声明" in out["error"]

    def test_runs_and_caps(self, monkeypatch) -> None:
        import asyncio
        import json

        from agentplatform.config import settings as _st
        from agentplatform.core.agent import acp_run as mod

        class _Proc:
            returncode = 0

            async def communicate(self):
                await asyncio.sleep(0)
                return (b"line\n" * 500, b"")

            def kill(self):
                pass

        async def fake_exec(*a, **kw):
            return _Proc()

        monkeypatch.setattr(mod.asyncio, "create_subprocess_exec", fake_exec)
        out = json.loads(asyncio.run(mod.run({"task": "写个脚本"})))
        assert out["ok"] is True and len(out["output"]) <= _st.acp_run_output_max_chars + 60

    def test_call_cap(self, monkeypatch) -> None:
        import asyncio
        import json

        from agentplatform.config import settings as _st
        from agentplatform.core.agent import acp_run as mod

        monkeypatch.setattr(_st, "acp_run_max_per_session", 1)
        mod._ctx_calls.set(1)
        out = json.loads(asyncio.run(mod.run({"task": "x"})))
        assert out["ok"] is False and "上限" in out["error"]
