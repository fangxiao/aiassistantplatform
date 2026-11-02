"""tool:decide 内置工具测试(设计 041):题型映射/参数校验/兜底/限频/种子。"""

import json

import httpx
import pytest

from agentplatform.config import settings
from agentplatform.core.agent.decide_tool import DECIDE_TOOL_ID, RESOURCE, run


@pytest.fixture(autouse=True)
def _gw_configured(monkeypatch):
    monkeypatch.setattr(settings, "decision_endpoint", "https://api.test/v1/systemone")
    monkeypatch.setattr(settings, "decision_api_key", "k-test")
    monkeypatch.setattr(settings, "decision_enabled", True)
    yield


def _gw(handler):
    """带 MockTransport 的网关:替换 decide_tool 内新建的 KevJevClient 连接层。"""
    from agentplatform.core.agent import decision as d

    client = d.KevJevClient(transport=httpx.MockTransport(handler))
    orig = d.KevJevClient
    d.KevJevClient = lambda transport=None: client
    return orig


class TestValidation:
    async def test_missing_state(self):
        out = json.loads(await run({"question": "q"}))
        assert out == {"ok": False, "error": "state 与 question 必填"}

    async def test_bad_criteria(self):
        out = json.loads(await run({"state": "s", "question": "q", "criteria": {}}))
        assert out["ok"] is False

    async def test_too_many_labels(self):
        out = json.loads(
            await run({"state": "s", "question": "q", "criteria": {f"l{i}": str(i) for i in range(27)}})
        )
        assert out["ok"] is False


class TestChoice:
    async def test_happy_path(self, monkeypatch):
        captured = {}

        def handler(request):
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "answers": {
                        "decision": {
                            "type": "choice",
                            "choice": "investigate",
                            "probabilities": {"investigate": 0.82, "refund": 0.18},
                            "confidence": 0.82,
                        }
                    }
                },
            )

        orig = _gw(handler)
        try:
            out = json.loads(
                await run(
                    {"state": "订单显示已签收但用户说没收到", "question": "Select category.",
                     "criteria": {"refund": "退款", "investigate": "物流核查"}},
                    user_id="u1",
                )
            )
        finally:
            import agentplatform.core.agent.decision as d

            d.KevJevClient = orig
        assert out == {
            "ok": True, "type": "choice", "answer": "investigate",
            "confidence": 0.82, "probabilities": {"investigate": 0.82, "refund": 0.18},
        }
        # 协议正确性:choice 显式带 criteria
        q = captured["body"]["questions"]["decision"]
        assert q["type"] == "choice" and q["criteria"]["investigate"] == "物流核查"
        assert captured["body"]["state"] == "订单显示已签收但用户说没收到"

    async def test_unknown_choice_fallback(self):
        orig = _gw(
            lambda r: httpx.Response(
                200, json={"answers": {"decision": {"type": "choice", "choice": "banana", "confidence": 0.9}}}
            )
        )
        try:
            out = json.loads(await run({"state": "s", "question": "q", "criteria": {"a": "甲"}}))
        finally:
            import agentplatform.core.agent.decision as d

            d.KevJevClient = orig
        assert out["fallback"] is True and out["answer"] is None


class TestYesNo:
    async def test_p_true(self):
        orig = _gw(lambda r: httpx.Response(200, json={"answers": {"decision": {"type": "noul", "noul": 0.87}}}))
        try:
            out = json.loads(await run({"state": "用户语气激烈", "question": "Need priority handling?"}))
        finally:
            import agentplatform.core.agent.decision as d

            d.KevJevClient = orig
        assert out == {"ok": True, "type": "yes_no", "answer": True, "probability": 0.87}

    async def test_p_false(self):
        orig = _gw(lambda r: httpx.Response(200, json={"answers": {"decision": {"type": "noul", "noul": 0.2}}}))
        try:
            out = json.loads(await run({"state": "普通咨询", "question": "Need priority handling?"}))
        finally:
            import agentplatform.core.agent.decision as d

            d.KevJevClient = orig
        assert out["answer"] is False


class TestFallback:
    async def test_gateway_down(self):
        orig = _gw(lambda r: httpx.Response(503))
        try:
            out = json.loads(await run({"state": "s", "question": "q", "criteria": {"a": "甲"}}))
        finally:
            import agentplatform.core.agent.decision as d

            d.KevJevClient = orig
        assert out["ok"] is False and out["fallback"] is True

    async def test_unconfigured(self, monkeypatch):
        monkeypatch.setattr(settings, "decision_endpoint", "")
        out = json.loads(await run({"state": "s", "question": "q", "criteria": {"a": "甲"}}))
        assert out["fallback"] is True

    async def test_rate_limited(self, monkeypatch):
        from agentplatform.core.auth import ratelimit

        monkeypatch.setattr(ratelimit, "allow_decide_tool", lambda uid: False)
        out = json.loads(await run({"state": "s", "question": "q", "criteria": {"a": "甲"}}, user_id="u1"))
        assert out["fallback"] is True and "频繁" in out["hint"]


class TestRegistry:
    async def test_seeded(self, session):
        from agentplatform.core.registry.service import resolve, seed_builtin

        await seed_builtin(session)
        row = await resolve(session, DECIDE_TOOL_ID)
        assert row is not None and row.version == RESOURCE["version"]

    def test_resource_shape(self):
        assert RESOURCE["id"] == "tool:decide"
        params = RESOURCE["schema"]["parameters"]
        assert params["required"] == ["state", "question"]
        assert "criteria" in params["properties"]
