"""测试用插件钩子(M48/设计 034):before_llm 注入标记,after_tool 加前缀。"""


async def before_llm(messages, ctx):
    messages.append({"role": "user", "content": "(钩子标记)"})
    return messages


async def after_tool(result, tool_id, ctx):
    return f"[hooked:{tool_id}] {result}"
