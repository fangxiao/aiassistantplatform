"""团队派发(M48/设计 035,Octop 团队吸收·v1)。

协调者助手在 plugin.yaml 声明编制(team: [助手 name 列表]),平台注入
tool:team_dispatch;调用时以「成员助手的合成子会话」运行成员的完整管线
(其技能/工具/知识库/钩子/守卫全部生效),结果作为工具结果回填协调者会话。

v1 边界:同步派发(结果等待);每次派发新建子会话(审计可见);
成员为协调者时不再下钻(深度 1,防递归烧钱)——异步房间流式留 v2。
"""

import json
import uuid
from contextvars import ContextVar

TEAM_DISPATCH_TOOL_ID = "tool:team_dispatch"

# 当前会话协调者的编制(chat 层注入;contextvar 随 asyncio 上下文复制)
_ctx_roster: ContextVar[tuple] = ContextVar("team_roster", default=())
_ctx_depth: ContextVar[int] = ContextVar("team_depth", default=0)


def set_team_roster(names: list[str] | None) -> None:
    _ctx_roster.set(tuple(n.strip() for n in (names or []) if n.strip()))


def dispatch_depth() -> int:
    return _ctx_depth.get()


RESOURCE: dict = {
    "id": TEAM_DISPATCH_TOOL_ID,
    "kind": "tool",
    "name": "team_dispatch",
    "version": "1.0.0",
    "description": (
        "把子任务派发给团队中的成员助手执行(各自带完整能力:技能/工具/知识库)。"
        "当任务超出你自己的能力范围、或需要其他领域专家产出时调用;"
        "一次派一个成员;复杂任务先拆解再逐个派发,汇总后给用户终答。"
    ),
    "schema": {
        "parameters": {
            "type": "object",
            "properties": {
                "assistant": {"type": "string", "description": "成员助手 name(编制内)"},
                "message": {"type": "string", "description": "派给成员的完整任务说明(自包含,成员看不到我们的对话)"},
            },
            "required": ["assistant", "message"],
        },
        "returns": {"type": "string", "description": "成员回复(JSON):ok/assistant/reply/session_id"},
    },
}


async def run(db, args: dict, *, user_id: str | None = None) -> str:
    """派发执行:编制校验 → 合成成员子会话 → 完整管线运行 → 回填。"""
    from fastapi import HTTPException  # noqa: F401  保留给调用方语义

    target = str(args.get("assistant") or "").strip()
    message = str(args.get("message") or "").strip()
    if not target or not message:
        return json.dumps({"ok": False, "error": "assistant 与 message 不能为空"}, ensure_ascii=False)
    roster = _ctx_roster.get()
    if roster and target not in roster:
        return json.dumps(
            {"ok": False, "error": f"{target} 不在本助手编制内(编制: {', '.join(roster)})"},
            ensure_ascii=False,
        )

    from sqlalchemy import select as _select

    from agentplatform.core.plugin.loader import is_plugin_visible
    from agentplatform.core.plugin.model import Plugin, PluginStatus
    from agentplatform.core.session.model import Session

    plugin = await db.scalar(_select(Plugin).where(Plugin.name == target))
    if plugin is None or plugin.status != PluginStatus.active or not is_plugin_visible(plugin, None):
        # 成员可见性按"过审+激活"判定(协调者的编制已随其发布被审,此处运行时兜底)
        return json.dumps({"ok": False, "error": f"成员助手不可用: {target}"}, ensure_ascii=False)

    sub = Session(user_id=user_id, plugin_id=plugin.id, title=f"团队派发 · {target}")
    db.add(sub)
    await db.commit()

    from agentplatform.core.chat.service import agent_stream_for_session

    parts: list[str] = []
    tok = _ctx_depth.set(_ctx_depth.get() + 1)  # 子运行深度 +1(chat 层据此停注入派发工具)
    # H2-3(设计 042):成员子会话关键节点上报进度(派发/工具调用/生成字数)
    from agentplatform.sdk.base import report_progress

    await report_progress(f"正在派发任务给成员助手 {target}…")
    _reported_len = 0
    try:
        async for ev in agent_stream_for_session(db, sub.id, message, save_input=True):
            if ev.type == "delta" and ev.text:
                parts.append(ev.text)
                _reported_len += len(ev.text)
                if _reported_len % 80 < len(ev.text):
                    await report_progress(f"[{target}] 正在生成回复 ({_reported_len} 字)…")
            elif ev.type == "tool_call" and ev.tool_trace is not None and not getattr(
                ev, "is_progress", False
            ):
                await report_progress(f"[{target}] 调用工具 {ev.tool_trace.id}")
    finally:
        _ctx_depth.reset(tok)
    reply = "".join(parts).strip()
    return json.dumps(
        {"ok": True, "assistant": target, "reply": reply or "(成员无文本输出)", "session_id": str(sub.id)},
        ensure_ascii=False,
    )


def exclude_from_sub_run(resource_ids: list[str]) -> list[str]:
    """子运行剔除派发工具本身(深度 1,防递归)。"""
    return [r for r in resource_ids if r != TEAM_DISPATCH_TOOL_ID]
