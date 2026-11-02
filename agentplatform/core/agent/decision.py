"""意图预路由(设计 040):决策模型先行分类,chat 类裁掉工具省一轮往返。

兜底铁律:决策路径任何异常(未配置/超时/低置信/协议错)一律回落现有
LLM 完整 loop——即"不裁剪",行为与关闭开关时逐位一致。规格未接入前
KevJevClient.request 抛 DecisionUnavailable,开关打开也恒走兜底。
"""

import logging
from dataclasses import dataclass
from typing import Protocol

from agentplatform.config import settings

logger = logging.getLogger(__name__)

LABEL_CHAT = "chat"  # 直接回答,无需工具
LABEL_TOOLS = "tools"  # 需要工具/检索(泛指,二期细分 kb/web/tool)


class DecisionUnavailable(Exception):
    """决策模型不可用(未配置/超时/协议错误)——调用方必须兜底,不得上抛。"""


@dataclass(frozen=True)
class PreRouteResult:
    label: str
    confidence: float
    source: str  # decision | fallback


class DecisionClient(Protocol):
    async def request(self, message: str, history_tail: list[str], labels: list[str]) -> dict:
        """返回 {"label": str, "confidence": float};不可用抛 DecisionUnavailable。"""
        ...


class KevJevClient:
    """AI 网关 /v1/systemone 适配器(设计 040 §6 规格摘要)。

    choice 必须显式传 criteria(不传静默退化 A/B);state 用结构化对象;
    连接池复用 TLS(网关建议);错误统一转 DecisionUnavailable 由上层兜底。
    transport 参数仅供测试注入 httpx.MockTransport。
    """

    _CRITERIA_DESC = {
        LABEL_CHAT: "纯寒暄、闲聊或常识问答,模型凭自身知识即可回答,完全不需要任何工具:不查资料、不检索知识库、不画图、不生成文件、不调用计算器或外部能力",
        LABEL_TOOLS: "解题、画图/图解、生成文档或图片、查询知识库、联网搜索、调用计算器或任何外部工具能力才能完成",
    }

    def __init__(self, transport=None):
        self._transport = transport
        self._http = None  # 懒建连接池,跨请求复用 TLS(网关建议,省握手往返)

    def _get_http(self):
        if self._http is None:
            import httpx

            self._http = httpx.AsyncClient(
                transport=self._transport,
                timeout=settings.decision_timeout_ms / 1000,
                limits=httpx.Limits(max_keepalive_connections=2),
            )
        return self._http

    async def ask(self, state, questions: dict) -> dict:
        """底层透传:state(string/object/数组)+ questions,返回 answers 原始 dict。

        协议错误/网络异常统一转 DecisionUnavailable(设计 041 §4)。
        """
        if not settings.decision_endpoint or not settings.decision_api_key:
            raise DecisionUnavailable("决策端点或密钥未配置")
        import httpx

        try:
            resp = await self._get_http().post(
                settings.decision_endpoint,
                json={"state": state, "questions": questions},
                headers={
                    "Authorization": f"Bearer {settings.decision_api_key}",
                    "User-Agent": "agentplatform/1.0",
                },
            )
        except httpx.HTTPError as exc:  # 含超时/连接错:兜底,不阻塞对话
            raise DecisionUnavailable(f"决策网关网络异常: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            # 401 invalid_api_key / 429 rate_limited / 400 invalid_decision_request
            raise DecisionUnavailable(f"决策网关 HTTP {resp.status_code}")
        data = resp.json()
        base = (data.get("base_resp") or {}).get("status_code")
        if base not in (None, 0):  # 上游错(100001 参数/100105 无权限)
            raise DecisionUnavailable(f"决策上游错误 {base}")
        return data.get("answers") or {}

    async def request(self, message: str, history_tail: list[str], labels: list[str]) -> dict:
        questions = {
            "intent": {
                "type": "choice",
                "instructions": "Select message intent category.",
                "criteria": {lb: self._CRITERIA_DESC.get(lb, lb) for lb in labels},
            }
        }
        answer = (await self.ask({"history": history_tail, "message": message}, questions)).get(
            "intent"
        ) or {}
        label = answer.get("choice")
        if label not in labels:
            raise DecisionUnavailable(f"决策返回未知标签: {label!r}")
        confidence = float(answer.get("confidence") or 0.0)
        return {"label": label, "confidence": confidence}


class MockClient:
    """测试用:注入固定结果或抛错,验证裁剪与兜底语义。"""

    def __init__(self, result: dict | None = None, error: Exception | None = None):
        self._result = result
        self._error = error

    async def request(self, message: str, history_tail: list[str], labels: list[str]) -> dict:
        if self._error is not None:
            raise self._error
        if self._result is None:
            raise DecisionUnavailable("mock 未配置结果")
        return self._result


_client_override: DecisionClient | None = None  # 测试注入口


def set_client(client: DecisionClient | None) -> None:
    """测试/运维注入自定义 client;None 恢复默认 KevJevClient。"""
    global _client_override
    _client_override = client


_default_client: KevJevClient | None = None  # 默认实例复用连接池


def _get_client() -> DecisionClient:
    global _default_client
    if _client_override is not None:
        return _client_override
    if _default_client is None:
        _default_client = KevJevClient()
    return _default_client


async def pre_route(message: str, history_tail: list[str] | None = None) -> PreRouteResult:
    """意图分类;任何失败返回 fallback(tools),绝不抛出。"""
    fallback = PreRouteResult(label=LABEL_TOOLS, confidence=0.0, source="fallback")
    if not settings.decision_enabled:
        return fallback
    try:
        import asyncio

        raw = await asyncio.wait_for(
            _get_client().request(message, history_tail or [], [LABEL_CHAT, LABEL_TOOLS]),
            timeout=settings.decision_timeout_ms / 1000,
        )
        label = raw.get("label")
        confidence = float(raw.get("confidence") or 0.0)
        if label not in (LABEL_CHAT, LABEL_TOOLS):
            return fallback
        if confidence < settings.decision_confidence_min:
            return fallback
        return PreRouteResult(label=label, confidence=confidence, source="decision")
    except DecisionUnavailable:
        return fallback
    except Exception:  # noqa: BLE001  超时/网络/协议错:兜底,不阻塞对话
        logger.debug("pre_route 决策失败,已兜底", exc_info=True)
        return fallback


async def maybe_prune_tools_for_intent(
    tools: list[dict], message: str, history_tail: list[str] | None = None
) -> list[dict]:
    """loop 唯一挂点:chat 意图裁掉非 output_block 工具;其余场景原样返回。"""
    result = await pre_route(message, history_tail)
    if result.label != LABEL_CHAT or result.source != "decision":
        return tools
    kept = [t for t in tools if t.get("function", {}).get("name") == "output_block"]
    logger.info("pre_route=chat(conf=%.2f),裁剪工具 %d→%d", result.confidence, len(tools), len(kept))
    return kept
