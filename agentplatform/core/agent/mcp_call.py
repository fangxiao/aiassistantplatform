"""tool:mcp_call —— 远端 MCP 连接器通用调用(M49/设计 038-15,remote 模式 v1)。

catalog 声明的 remote 连接器,助手经本工具调用其 MCP 工具(list 由模型按
需先 list_tools);连接按次建立(streamable http),超时与输出护栏同平台惯例。
"""

import json

from agentplatform.config import settings

MCP_CALL_TOOL_ID = "tool:mcp_call"

RESOURCE: dict = {
    "id": MCP_CALL_TOOL_ID,
    "kind": "tool",
    "name": "mcp_call",
    "version": "1.0.0",
    "description": (
        "调用平台连接器目录中声明的远端 MCP 服务。先以 method='list_tools' "
        "查看该连接器可用工具,再以 method='call_tool' 执行(带 name 与 arguments)。"
        "用于获取目录未覆盖的外部能力(文档检索/数据源等)。"
    ),
    "schema": {
        "parameters": {
            "type": "object",
            "properties": {
                "connector": {"type": "string", "description": "连接器 id(catalog 声明,如 context7)"},
                "method": {"type": "string", "enum": ["list_tools", "call_tool"]},
                "name": {"type": "string", "description": "call_tool 时的远端工具名"},
                "arguments": {"type": "object", "description": "call_tool 时的参数"},
            },
            "required": ["connector", "method"],
        },
        "returns": {"type": "string", "description": "JSON:ok/data 或 error"},
    },
}


async def run(args: dict) -> str:
    from agentplatform.core.connectors.catalog import get_connector

    cid = str(args.get("connector") or "").strip()
    method = str(args.get("method") or "").strip()
    conn = get_connector(cid)
    if conn is None or conn.get("mode") != "remote":
        return json.dumps({"ok": False, "error": f"连接器不存在或非 remote 模式: {cid}"}, ensure_ascii=False)

    try:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
    except ImportError as exc:  # noqa: BLE001
        return json.dumps({"ok": False, "error": f"mcp 客户端依赖缺失: {exc}"}, ensure_ascii=False)

    import asyncio

    try:
        import httpx as _hx

        _hc = _hx.AsyncClient(timeout=_hx.Timeout(settings.acp_run_timeout_s, connect=15.0))
        async with streamable_http_client(conn["url"], http_client=_hc) as (r, w, *_):
            async with ClientSession(r, w) as sess:
                await sess.initialize()
                if method == "list_tools":
                    resp = await sess.list_tools()
                    data = [{"name": t.name, "description": (t.description or "")[:200]} for t in resp.tools]
                    return json.dumps({"ok": True, "tools": data}, ensure_ascii=False)
                if method == "call_tool":
                    name = str(args.get("name") or "").strip()
                    if not name:
                        return json.dumps({"ok": False, "error": "call_tool 需要 name"}, ensure_ascii=False)
                    result = await sess.call_tool(name, args.get("arguments") or {})
                    texts = [
                        (getattr(c, "text", None) or "")
                        for c in (result.content or [])
                    ]
                    out = "\n".join(t for t in texts if t).strip()
                    return json.dumps(
                        {"ok": not getattr(result, "is_error", False), "output": out[: settings.acp_run_output_max_chars]},
                        ensure_ascii=False,
                    )
                return json.dumps({"ok": False, "error": f"未知 method: {method}"}, ensure_ascii=False)
    except asyncio.TimeoutError:
        return json.dumps({"ok": False, "error": "连接器调用超时"}, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}, ensure_ascii=False)
