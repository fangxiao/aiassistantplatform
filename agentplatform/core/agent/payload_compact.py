"""工具载荷卸载(设计 024/ADR 0012):模型副本瘦身,数据面不变。

压缩只发生在「给模型看的副本」上——完整结果仍随 ToolTrace 事件下发前端
(事件先于 messages.append),原文仍落 DB blocks;三阈值均可置 0 关闭。
字符计数口径:Unicode 字符(与 chat.service._MAX_DOC_CONTEXT_CHARS 一致)。
"""

# L1:单条工具结果压缩(超阈值时保留首尾摘录)
TOOL_RESULT_HEAD_CHARS = 3000
TOOL_RESULT_TAIL_CHARS = 1000
# L1.5:轮次老化(较早轮次工具消息的归档摘要预算)
AGING_HEAD_CHARS = 800
AGING_TAIL_CHARS = 200
AGING_KEEP_RECENT_ROUNDS = 2
AGED_MARKER = "【早期工具结果已归档,如需完整数据可再次调用该工具】"
# L2:跨轮历史瘦身(仅投影,DB 原文不动)
HISTORY_HEAD_CHARS = 2000
HISTORY_TAIL_CHARS = 500

# 平台内置工具的结果语义说明:压缩信封头行追加,帮模型理解截断内容的结构与补救方式。
# 插件可在 plugin.yaml 资源条目声明 result_digest 覆盖自己的(设计 024 §7)。
BUILTIN_RESULT_DIGESTS = {
    "tool:kb_search": "知识库检索命中的文档片段原文(含来源与摘要);如需其余片段请缩小检索词重新调用",
    "tool:web_search": "联网搜索结果列表(标题/摘要/链接);需要具体条目详情请说明基于哪条结果",
    "tool:http_request": "外部接口响应原文;如需完整响应请缩小请求参数重新调用",
}


def _clip_head_tail(text: str, head: int, tail: int) -> str:
    """首尾摘录拼接:头部 head 字符 + 省略说明 + 尾部 tail 字符。"""
    omitted = len(text) - head - tail
    parts = [text[:head], f"……(中段 {omitted} 字符省略)……", text[len(text) - tail :]]
    return "\n".join(parts)


def compact_tool_result(
    text: str,
    *,
    max_chars: int,
    digest_hint: str | None = None,
    head: int = TOOL_RESULT_HEAD_CHARS,
    tail: int = TOOL_RESULT_TAIL_CHARS,
) -> str:
    """L1:超阈值的工具结果 → 压缩信封;未超阈值原样返回。

    digest_hint:工具声明的结果语义说明(plugin.yaml result_digest 或内置映射),
    声明了就进头行,没声明走通用头行。max_chars<=0 视为关闭。
    """
    stripped = (text or "").strip()
    if max_chars <= 0 or len(stripped) <= max_chars:
        return text
    header = f"【工具结果已压缩:完整 {len(stripped)} 字符,保留首尾摘录"
    if digest_hint:
        header += f";{digest_hint}"
    header += "】"
    return f"{header}\n{_clip_head_tail(stripped, head, tail)}"


def age_tool_result(
    text: str,
    *,
    head: int = AGING_HEAD_CHARS,
    tail: int = AGING_TAIL_CHARS,
) -> str:
    """L1.5:较早轮次工具消息 → 归档信封(首 800 + 尾 200 + 补救提示)。

    作用于当前内容:已过 L1 的信封再归档,天然保留其头部语义行。
    """
    stripped = (text or "").strip()
    if len(stripped) <= head + tail + len(AGED_MARKER):
        return text  # 本就很短,归档无收益
    body = _clip_head_tail(stripped, head, tail)
    return f"{AGED_MARKER}\n{body}"


def compact_history_text(
    text: str,
    *,
    max_chars: int,
    head: int = HISTORY_HEAD_CHARS,
    tail: int = HISTORY_TAIL_CHARS,
) -> str:
    """L2:超阈值的 assistant 历史文本 → 头 2000 + 尾 500 + 截断标记。

    只用于 build_history 投影;DB blocks 原文不动。max_chars<=0 视为关闭。
    """
    stripped = (text or "").strip()
    if max_chars <= 0 or len(stripped) <= max_chars:
        return text
    omitted = len(stripped) - head - tail
    return (
        f"〔本条内容较长,进入上下文时已截断(完整 {len(stripped)} 字符,前端历史可见原文)〕\n"
        f"{stripped[:head]}\n……(中段 {omitted} 字符省略)……\n{stripped[len(stripped) - tail :]}"
    )


def apply_tool_result_aging(
    messages: list[dict],
    tool_msg_rounds: list[list[int]],
    aged_indices: set[int],
    *,
    current_round: int,
    start_round: int,
    keep_recent: int = AGING_KEEP_RECENT_ROUNDS,
) -> None:
    """L1.5 老化:原地改写较早轮次工具消息为归档信封(幂等)。

    messages 为 loop 的请求列表;tool_msg_rounds[i] 是第 i+1 轮(1 基)工具消息的
    索引簿记——只原地改写 content,不增删条目,索引在拦截器重绑定 messages 前有效。
    current_round/start_round 为 1 基轮号;start_round<=0 视为关闭。
    """
    if start_round <= 0 or current_round < start_round:
        return
    completed = len(tool_msg_rounds)
    if completed <= keep_recent:
        return
    # 已完成轮次中保留最近 keep_recent 轮,更早的归档(tool_msg_rounds 1 基)
    last_keep = completed - keep_recent  # 轮号 ≤ last_keep 的归档
    for round_no in range(1, last_keep + 1):
        for idx in tool_msg_rounds[round_no - 1]:
            if idx in aged_indices or idx >= len(messages):
                continue
            msg = messages[idx]
            if msg.get("role") != "tool":
                continue  # 簿记失配防御:位置已不是 tool 消息则跳过
            msg["content"] = age_tool_result(msg.get("content") or "")
            aged_indices.add(idx)
