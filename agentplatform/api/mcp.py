"""MCP server(M17,设计 014 §2):平台能力经 Model Context Protocol 对外暴露。

手写最小 JSON-RPC(streamable HTTP:单 POST 端点,server 直接回 JSON 响应),
零新依赖。协议面:initialize / notifications/initialized / tools/list / tools/call。
鉴权:Bearer JWT(get_current_user)——tools/call 以该用户身份执行,
知识库检索范围 = 该用户可见库(M12 权限同源)。

Claude Code 配置示例(mcpServers):
{
  "agentplatform": {
    "type": "http",
    "url": "http://localhost:8000/api/mcp",
    "headers": {"Authorization": "Bearer <token>"}
  }
}
"""

import json
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.auth.dependencies import get_current_user
from agentplatform.core.auth.model import User
from agentplatform.core.db.session import get_session
from agentplatform.core.kb import service as kb_service
from agentplatform.core.kb.model import KnowledgeBase
from agentplatform.core.kb.search_tool import run_kb_search

router = APIRouter(prefix="/mcp", tags=["mcp"])

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "agentplatform", "version": "0.1.0"}

TOOLS_SPEC = [
    {
        "name": "platform_kb_search",
        "description": "在 AgentPlatform 的知识库中做语义检索(仅当前用户可见的库),返回带文档名与来源的片段",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索问题"},
                "top_k": {"type": "integer", "description": "返回条数,默认 5"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "platform_list_kbs",
        "description": "列出当前用户可见的知识库(名称/描述/文档数)",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "platform_list_assistants",
        "description": "列出可用的平台助手(已过审且激活),返回 name/显示名/描述——供 call_assistant 选择",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "platform_call_assistant",
        "description": "调用一个平台助手对话(走平台完整 agent 管线:技能/工具/知识库)。传 assistant 的 name;返回助手回复文本与 session_id(续聊时回传)",
        "inputSchema": {
            "type": "object",
            "properties": {
                "assistant": {"type": "string", "description": "助手 name(platform_list_assistants 返回的)"},
                "message": {"type": "string", "description": "用户消息"},
                "session_id": {"type": "string", "description": "续聊时回传上一轮返回的 session_id"},
            },
            "required": ["assistant", "message"],
        },
    },
]


def _rpc_result(id_, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _rpc_error(id_, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _mcp_text(text: str, *, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


async def _tool_list_kbs(db: AsyncSession, user: User, args: dict) -> dict:
    rows = await kb_service.list_visible_kbs(db, str(user.id))
    lines = [
        f"- {k.name}(docs: {k.doc_count}, chunks: {k.chunk_count}, visibility: {k.visibility.value})"
        + (f" — {k.description}" if k.description else "")
        for k in rows
    ]
    return _mcp_text("\n".join(lines) or "当前用户没有可见知识库")


async def _tool_kb_search(db: AsyncSession, user: User, args: dict) -> dict:
    query = str(args.get("query") or "").strip()
    if not query:
        return _mcp_text("query 不能为空", is_error=True)
    rows = await kb_service.list_visible_kbs(db, str(user.id))
    allowed = [k.id for k in rows if k.status == "active"]
    if not allowed:
        return _mcp_text("当前用户没有可见知识库,无法检索", is_error=True)
    raw = await run_kb_search(db, allowed, {"query": query, "top_k": args.get("top_k") or 5})
    data = json.loads(raw)
    return _mcp_text(json.dumps(data, ensure_ascii=False))


async def _tool_list_assistants(db: AsyncSession, user: User, args: dict) -> dict:
    """可用助手清单(M47/设计 014 扩展:Agent-as-MCP 入口)。"""
    from agentplatform.core.plugin.loader import is_plugin_visible
    from agentplatform.core.plugin.model import Plugin, PluginStatus

    rows = await db.scalars(
        select(Plugin).where(Plugin.status == PluginStatus.active).order_by(Plugin.deployed_at.desc())
    )
    lines = [
        f"- {p.name}({(p.manifest or {}).get('display_name') or p.name}): {(p.manifest or {}).get('description') or ''}"
        for p in rows
        if is_plugin_visible(p, user)
    ]
    return _mcp_text("\n".join(lines) or "暂无可用助手")


async def _tool_call_assistant(db: AsyncSession, user: User, args: dict) -> dict:
    """调用助手对话(M47):走 chat 服务完整管线(技能/工具/KB/守卫),非流式聚合。"""
    from agentplatform.core.plugin.model import Plugin, PluginStatus
    from agentplatform.core.session.model import Session

    name = str(args.get("assistant") or "").strip()
    message = str(args.get("message") or "").strip()
    if not name or not message:
        return _mcp_text("assistant 与 message 不能为空", is_error=True)
    plugin = await db.scalar(select(Plugin).where(Plugin.name == name))
    if plugin is None or not plugin.status == PluginStatus.active:
        return _mcp_text(f"助手不存在或未激活: {name}", is_error=True)

    sid = args.get("session_id")
    sess = None
    if sid:
        try:
            sess = await db.get(Session, uuid.UUID(str(sid)))
        except Exception:  # noqa: BLE001 非法 id 当新建
            sess = None
        if sess is not None and str(sess.user_id) != str(user.id):
            return _mcp_text("session_id 不属于当前用户", is_error=True)
    if sess is None:
        sess = Session(user_id=user.id, plugin_id=plugin.id, title=f"MCP · {name}")
        db.add(sess)
        await db.commit()

    from agentplatform.core.chat.service import agent_stream_for_session

    parts: list[str] = []
    async for ev in agent_stream_for_session(db, sess.id, message):
        if ev.type == "delta" and ev.text:
            parts.append(ev.text)
    text = "".join(parts).strip() or "(助手无文本输出,可能为纯组件交付)"
    return _mcp_text(json.dumps({"session_id": str(sess.id), "reply": text}, ensure_ascii=False))


@router.post("")
async def mcp_endpoint(
    request: Request,
    db: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """MCP streamable HTTP 单端点(手写最小 JSON-RPC;Bearer JWT 鉴权)。"""
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="invalid json") from exc

    if isinstance(body, list):  # batch:逐个处理(协议允许)
        results = [await _handle(msg, db, user) for msg in body if isinstance(msg, dict)]
        return [r for r in results if r is not None]
    result = await _handle(body, db, user)
    if result is None:  # notification:无响应
        from fastapi import Response

        return Response(status_code=202)
    return result


async def _handle(msg: dict, db: AsyncSession, user: User):
    method = msg.get("method", "")
    id_ = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        return _rpc_result(
            id_,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        )
    if method.startswith("notifications/"):
        return None  # 通知无响应
    if method == "tools/list":
        return _rpc_result(id_, {"tools": TOOLS_SPEC})
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        if name == "platform_list_kbs":
            return _rpc_result(id_, await _tool_list_kbs(db, user, args))
        if name == "platform_kb_search":
            return _rpc_result(id_, await _tool_kb_search(db, user, args))
        if name == "platform_list_assistants":
            return _rpc_result(id_, await _tool_list_assistants(db, user, args))
        if name == "platform_call_assistant":
            return _rpc_result(id_, await _tool_call_assistant(db, user, args))
        return _rpc_error(id_, -32602, f"未知工具: {name}")
    if id_ is None:
        return None
    return _rpc_error(id_, -32601, f"未知方法: {method}")
