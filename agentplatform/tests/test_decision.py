"""意图预路由测试(设计 040 A1-A5):裁剪/兜底/置信闸/超时/开关直通。"""

import asyncio

import pytest

from agentplatform.config import settings
from agentplatform.core.agent.decision import (
    DecisionUnavailable,
    LABEL_CHAT,
    MockClient,
    maybe_prune_tools_for_intent,
    set_client,
)

TOOLS = [
    {"type": "function", "function": {"name": "output_block", "parameters": {}}},
    {"type": "function", "function": {"name": "tool:kb_search", "parameters": {}}},
    {"type": "function", "function": {"name": "tool:web_search", "parameters": {}}},
]


@pytest.fixture(autouse=True)
def _decision_on(monkeypatch):
    """默认打开开关与合理阈值;个别用例自行覆盖。"""
    monkeypatch.setattr(settings, "decision_enabled", True)
    monkeypatch.setattr(settings, "decision_timeout_ms", 300)
    monkeypatch.setattr(settings, "decision_confidence_min", 0.6)
    yield
    set_client(None)


async def test_disabled_passthrough(monkeypatch):
    monkeypatch.setattr(settings, "decision_enabled", False)
    set_client(MockClient(result={"label": LABEL_CHAT, "confidence": 0.99}))
    out = await maybe_prune_tools_for_intent(TOOLS, "你好")
    assert out == TOOLS  # 开关关:原样返回(引用不变)


async def test_chat_prunes_to_output_block():
    set_client(MockClient(result={"label": LABEL_CHAT, "confidence": 0.95}))
    out = await maybe_prune_tools_for_intent(TOOLS, "你好呀")
    assert [t["function"]["name"] for t in out] == ["output_block"]


async def test_chat_prune_with_no_output_block():
    set_client(MockClient(result={"label": LABEL_CHAT, "confidence": 0.95}))
    out = await maybe_prune_tools_for_intent(TOOLS[1:], "你好呀")
    assert out == []


async def test_error_falls_back(monkeypatch):
    set_client(MockClient(error=RuntimeError("gateway down")))
    out = await maybe_prune_tools_for_intent(TOOLS, "查一下数据")
    assert out == TOOLS  # 兜底:不裁剪,行为同今日


async def test_unavailable_falls_back():
    set_client(MockClient(error=DecisionUnavailable("规格未接入")))
    out = await maybe_prune_tools_for_intent(TOOLS, "查一下数据")
    assert out == TOOLS


async def test_low_confidence_falls_back():
    set_client(MockClient(result={"label": LABEL_CHAT, "confidence": 0.4}))
    out = await maybe_prune_tools_for_intent(TOOLS, "顺便聊聊")
    assert out == TOOLS


async def test_unknown_label_falls_back():
    set_client(MockClient(result={"label": "banana", "confidence": 0.99}))
    out = await maybe_prune_tools_for_intent(TOOLS, "任意")
    assert out == TOOLS


async def test_timeout_falls_back(monkeypatch):
    monkeypatch.setattr(settings, "decision_timeout_ms", 50)

    class Slow:
        async def request(self, message, history_tail, labels):
            await asyncio.sleep(1)
            return {"label": LABEL_CHAT, "confidence": 0.99}

    set_client(Slow())
    out = await maybe_prune_tools_for_intent(TOOLS, "慢决策")
    assert out == TOOLS


# ── KevJevClient 真实适配器(httpx.MockTransport)─────────────────


def _kevjev(monkeypatch, handler):
    import httpx

    from agentplatform.core.agent.decision import KevJevClient

    monkeypatch.setattr(settings, "decision_endpoint", "https://api.test/v1/systemone")
    monkeypatch.setattr(settings, "decision_api_key", "k-test")
    return KevJevClient(transport=httpx.MockTransport(handler))


async def test_kevjev_happy_path(monkeypatch):
    captured = {}

    def handler(request):
        captured["body"] = __import__("json").loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": "u2-decision",
                "answers": {
                    "intent": {
                        "type": "choice",
                        "choice": "chat",
                        "probabilities": {"chat": 0.91, "tools": 0.09},
                        "confidence": 0.91,
                    }
                },
            },
        )

    import httpx

    client = _kevjev(monkeypatch, handler)
    result = await client.request("你好", ["前文"], ["chat", "tools"])
    assert result == {"label": "chat", "confidence": 0.91}
    # 请求三要素:state 携带消息与历史;choice 显式 criteria(防静默退化 A/B)
    q = captured["body"]["questions"]["intent"]
    assert captured["body"]["state"]["message"] == "你好"
    assert q["type"] == "choice" and set(q["criteria"]) == {"chat", "tools"}


async def test_kevjev_http_error_unavailable(monkeypatch):
    import httpx

    client = _kevjev(monkeypatch, lambda r: httpx.Response(401, json={"code": "invalid_api_key"}))
    with pytest.raises(DecisionUnavailable):
        await client.request("x", [], ["chat", "tools"])


async def test_kevjev_upstream_error_unavailable(monkeypatch):
    import httpx

    client = _kevjev(
        monkeypatch,
        lambda r: httpx.Response(200, json={"base_resp": {"status_code": 100105}}),
    )
    with pytest.raises(DecisionUnavailable):
        await client.request("x", [], ["chat", "tools"])


async def test_kevjev_unknown_choice_unavailable(monkeypatch):
    import httpx

    client = _kevjev(
        monkeypatch,
        lambda r: httpx.Response(
            200, json={"answers": {"intent": {"type": "choice", "choice": "banana", "confidence": 0.9}}}
        ),
    )
    with pytest.raises(DecisionUnavailable):
        await client.request("x", [], ["chat", "tools"])


async def test_kevjev_unconfigured_unavailable(monkeypatch):
    from agentplatform.core.agent.decision import KevJevClient

    monkeypatch.setattr(settings, "decision_endpoint", "")
    with pytest.raises(DecisionUnavailable):
        await KevJevClient().request("x", [], ["chat", "tools"])


async def test_kevjev_end_to_end_prune(monkeypatch):
    """真实适配器 + 预路由闸:200 chat 高置信 → 裁剪落地。"""
    import httpx

    set_client(
        _kevjev(
            monkeypatch,
            lambda r: httpx.Response(
                200,
                json={
                    "answers": {
                        "intent": {"type": "choice", "choice": "chat", "confidence": 0.88}
                    }
                },
            ),
        )
    )
    out = await maybe_prune_tools_for_intent(TOOLS, "简单寒暄")
    assert [t["function"]["name"] for t in out] == ["output_block"]
