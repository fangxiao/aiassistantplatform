"""tool:decide —— 决策模型内置工具(设计 041,T2)。

封装 u2-decision(choice/yes_no 两题型)供插件 skill 对话中途做高频小决策;
Kev/Jev 协议平台持有(插件环境无网关 key,Client-Server 解耦红线)。
兜底铁律:网关不可用时返回 {"ok": false, "fallback": true} 绝不抛错,
skill 自行回退(与 040 预路由兜底同宗)。score 题型留 v2。
"""

import json

from agentplatform.config import settings

DECIDE_TOOL_ID = "tool:decide"

_FALLBACK = {
    "ok": False,
    "fallback": True,
    "answer": None,
    "hint": "决策模型不可用,请按你的既有逻辑继续(规则/大模型/跳过)",
}

RESOURCE: dict = {
    "id": DECIDE_TOOL_ID,
    "kind": "tool",
    "name": "decide",
    "version": "1.0.0",
    "description": (
        "快速决策:对给定上下文做单题选择或是否判断,比让大模型推理快约 10 倍、"
        "便宜约 5 倍。传 criteria 为选择题(开放标签,键=标签值=一句描述);"
        "不传 criteria 为是否题(返回 true/false 与置信概率)。"
        "适合:分类路由、方案取舍、是否需要升级处理等小决策;"
        "不适合:需要生成文本、多步推理的任务。"
        "返回 fallback=true 时请按你的既有逻辑回退。"
    ),
    "schema": {
        "parameters": {
            "type": "object",
            "properties": {
                "state": {
                    "type": ["string", "object"],
                    "description": "任务上下文:一句话或结构化对象(待分类的文本/业务数据)",
                },
                "question": {
                    "type": "string",
                    "description": "题目指令,如:Select handling category.(是否题写明判真条件)",
                },
                "criteria": {
                    "type": "object",
                    "description": "候选标签集 {标签: 一句描述};传则为选择题,不传为是否题。标签数 ≤26",
                },
            },
            "required": ["state", "question"],
        },
        "returns": {
            "type": "string",
            "description": "JSON:{ok, type: choice|yes_no, answer, confidence|probability, probabilities?, fallback?}",
        },
    },
}


def is_configured() -> bool:
    return bool(settings.decision_endpoint and settings.decision_api_key)


async def run(args: dict, user_id: str = "") -> str:
    """执行决策;任何失败返回 fallback JSON,绝不抛错(loop 回填给 skill)。"""
    from agentplatform.core.auth.ratelimit import allow_decide_tool

    state = args.get("state")
    question = (args.get("question") or "").strip()
    criteria = args.get("criteria")
    if state in (None, "", {}) or not question:
        return json.dumps(
            {"ok": False, "error": "state 与 question 必填"}, ensure_ascii=False
        )
    if criteria is not None and (not isinstance(criteria, dict) or not criteria):
        return json.dumps(
            {"ok": False, "error": "criteria 需为非空 {标签: 描述} 对象,或省略表示是否题"},
            ensure_ascii=False,
        )
    if isinstance(criteria, dict) and len(criteria) > 26:
        return json.dumps({"ok": False, "error": "候选标签不超过 26 个"}, ensure_ascii=False)
    if user_id and not allow_decide_tool(user_id):
        return json.dumps({**_FALLBACK, "hint": "决策调用过于频繁(60 次/分钟)"}, ensure_ascii=False)

    # choice 必须显式传 criteria(协议防 A/B 静默退化,设计 040 §6)
    q: dict = {"type": "choice", "instructions": question, "criteria": criteria}
    if criteria is None:
        q = {"type": "noul", "instructions": question}

    # 惰性取模块属性(而非顶部 from-import 固化绑定):测试注入与未来实现替换友好
    from agentplatform.core.agent import decision as _decision

    client = _decision.KevJevClient()
    try:
        answers = await client.ask(state, {"decision": q})
    except _decision.DecisionUnavailable:
        return json.dumps(_FALLBACK, ensure_ascii=False)

    answer = answers.get("decision") or {}
    if criteria is not None:
        choice = answer.get("choice")
        if choice not in criteria:
            return json.dumps(_FALLBACK, ensure_ascii=False)
        return json.dumps(
            {
                "ok": True,
                "type": "choice",
                "answer": choice,
                "confidence": float(answer.get("confidence") or 0.0),
                "probabilities": answer.get("probabilities") or {},
            },
            ensure_ascii=False,
        )
    p = float(answer.get("noul") or 0.0)
    return json.dumps(
        {"ok": True, "type": "yes_no", "answer": p >= 0.5, "probability": p},
        ensure_ascii=False,
    )
