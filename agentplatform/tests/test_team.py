"""团队派发测试(M48/设计 035):编制闸门/子会话绑定/深度防递归/不可用成员。"""

import json
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.agent import team
from agentplatform.core.plugin.model import Plugin, PluginReviewStatus, PluginStatus


def _plugin_row(name: str, manifest: dict | None = None) -> Plugin:
    return Plugin(
        name=name, version="1.0.0", manifest=manifest or {"name": name},
        status=PluginStatus.active, review_status=PluginReviewStatus.approved,
    )


class _FakeStream:
    """替身 agent_stream_for_session:记录入参,回放固定 delta。"""

    def __init__(self):
        self.calls: list[dict] = []

    async def __call__(self, db, sid, message, save_input=True):
        from agentplatform.core.agent.loop import AgentEvent

        self.calls.append({"session_id": sid, "message": message})
        yield AgentEvent(type="delta", text=f"成员回复:{message}")


@pytest.fixture
def fake_stream(monkeypatch):
    fs = _FakeStream()
    monkeypatch.setattr("agentplatform.core.agent.team.agent_stream_for_session", fs, raising=False)
    # team.run 里是延迟 import,patch chat.service 的原函数即被引用共享
    import agentplatform.core.chat.service as chat_service

    monkeypatch.setattr(chat_service, "agent_stream_for_session", fs)
    return fs


class TestTeamDispatch:
    async def test_roster_gate(self, session: AsyncSession) -> None:
        team.set_team_roster(["member-a"])
        out = json.loads(await team.run(session, {"assistant": "member-b", "message": "x"}))
        assert out["ok"] is False and "编制" in out["error"]

    async def test_dispatch_creates_member_subsession(self, session, fake_stream) -> None:
        member = _plugin_row("member-a")
        session.add(member)
        await session.commit()
        team.set_team_roster(["member-a"])
        out = json.loads(await team.run(session, {"assistant": "member-a", "message": "算个ROI"}, user_id="u1"))
        assert out["ok"] is True and out["reply"].startswith("成员回复")
        assert fake_stream.calls[0]["message"] == "算个ROI"

    async def test_unavailable_member_rejected(self, session) -> None:
        team.set_team_roster([])  # 无编制 = 允许任一(声明留空语义);成员不存在仍拒
        out = json.loads(await team.run(session, {"assistant": "ghost", "message": "x"}))
        assert out["ok"] is False and "不可用" in out["error"]

    async def test_depth_flag_and_reset(self, session, fake_stream) -> None:
        member = _plugin_row("member-c")
        session.add(member)
        await session.commit()
        team.set_team_roster(["member-c"])
        assert team.dispatch_depth() == 0
        await team.run(session, {"assistant": "member-c", "message": "x"})
        assert team.dispatch_depth() == 0  # 子运行结束深度复位

    async def test_exclude_helper(self) -> None:
        ids = [team.TEAM_DISPATCH_TOOL_ID, "tool:echo"]
        assert team.exclude_from_sub_run(ids) == ["tool:echo"]
