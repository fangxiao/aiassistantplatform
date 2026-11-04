"""H2 验收测试夹具(设计 042 §5)。

模块级 run(text, ctx) 供 impl_path 路径(ctx 注入验证 A2);
其余经 executor._DEV_REGISTRY 以 args 字典形态注册。
"""

import time

CAPTURED: dict = {}


def run(text: str = "", ctx=None) -> str:
    """ctx_capture 工具(A2):记录执行时 Context,返回含 session/user 的 JSON。"""
    import json

    CAPTURED.clear()
    CAPTURED["session_id"] = getattr(ctx, "session_id", None)
    CAPTURED["user_id"] = getattr(ctx, "user_id", None)
    CAPTURED["plugin_name"] = getattr(ctx, "plugin_name", None)
    return json.dumps({"ok": True, "captured": dict(CAPTURED)}, ensure_ascii=False)


def slow_a(args: dict) -> str:
    time.sleep(0.15)
    return f"A_DONE({args.get('n', '')})"


def slow_b(args: dict) -> str:
    time.sleep(0.15)
    return f"B_DONE({args.get('n', '')})"


def slow_timeout(args: dict) -> str:
    time.sleep(5)
    return "NEVER"


async def progress_tool(args: dict) -> str:
    from agentplatform.sdk.base import report_progress

    await report_progress("第一步:准备数据")
    time.sleep(0.02)
    await report_progress("第二步:完成处理")
    return "PROGRESS_DONE"
