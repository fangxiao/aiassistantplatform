"""消息服务(设计 004 §messages / 003 v2.0 §3 消息信封)。

保存/查询消息;从 blocks(ContentBlock 列表)提取文本供 agent 历史使用,
无 blocks 时回退历史 content(003 v2.0 §3.4 兼容)。
"""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.config import settings
from agentplatform.core.message.model import Message, MessageRole


def blocks_to_text(blocks: list | None) -> str:
    """从 ContentBlock 列表提取 markdown 文本。"""
    if not blocks:
        return ""
    parts: list[str] = []
    for b in blocks:
        if isinstance(b, dict) and b.get("type") == "markdown":
            text = (b.get("data") or {}).get("text", "")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def message_text(m: Message) -> str:
    """消息文本:优先 blocks,回退历史 content。"""
    text = blocks_to_text(m.blocks)
    if text:
        return text
    if isinstance(m.content, dict):
        return str(m.content.get("text", ""))
    if isinstance(m.content, str):
        return m.content
    return ""


def _audio_block_meta(url: str) -> tuple[str, str]:
    """从音频 URL 或 data:audio/* 提取文件名与 MIME 类型。"""
    from urllib.parse import parse_qs, urlparse

    ext_to_mime = {
        ".webm": "audio/webm",
        ".mp4": "audio/mp4",
        ".m4a": "audio/mp4",
        ".mp3": "audio/mpeg",
        ".mpeg": "audio/mpeg",
        ".wav": "audio/wav",
        ".ogg": "audio/ogg",
        ".flac": "audio/flac",
        ".aac": "audio/aac",
    }
    if url.startswith("data:audio/"):
        mime = url.split(",", 1)[0].split(";")[0].replace("data:", "").strip().lower() or "audio/webm"
        ext = next((k for k, v in ext_to_mime.items() if v == mime), ".webm")
        return f"audio{ext}", mime
    parsed = urlparse(url)
    raw_path = parse_qs(parsed.query).get("path", [""])[0]
    name = (raw_path.rsplit("/", 1)[-1] if raw_path else url.rsplit("/", 1)[-1].split("?")[0]) or "audio.webm"
    lower = name.lower()
    mime = next((v for k, v in ext_to_mime.items() if lower.endswith(k)), "audio/webm")
    return name, mime


async def save_user_message(
    session: AsyncSession,
    session_id: uuid.UUID,
    content: str,
    images: list[str] | None = None,
    docs: list[str] | None = None,
    audios: list[str] | None = None,
) -> Message:
    """用户消息落库;images(图片)、audios(音频)与 docs(服务端文档 URL)。"""
    blocks: list[dict] = []
    if content:
        blocks.append({"type": "markdown", "data": {"text": content}})
    for url in images or []:
        blocks.append({"type": "image", "data": {"url": url}})
    for url in audios or []:
        name, mime = _audio_block_meta(url)
        blocks.append({"type": "file", "data": {"name": name, "url": url, "mime": mime}})
    for url in docs or []:
        name = url.rsplit("/", 1)[-1].split("?")[0] or "document"
        blocks.append({"type": "file", "data": {"name": name, "url": url, "mime": "application/octet-stream"}})
    if not blocks:
        blocks = [{"type": "markdown", "data": {"text": ""}}]
    msg = Message(
        session_id=session_id,
        role=MessageRole.user,
        blocks=blocks,
    )
    session.add(msg)
    await session.flush()
    return msg


async def save_assistant_message(
    session: AsyncSession,
    session_id: uuid.UUID,
    content: str | list[dict],
    tokens: int | None = None,
    is_draft: bool = False,
) -> Message:
    if isinstance(content, list):
        blocks = content
    else:
        blocks = [{"type": "markdown", "data": {"text": content}}]
    msg = Message(
        session_id=session_id,
        role=MessageRole.assistant,
        blocks=blocks,
        tokens=tokens,
        is_draft=is_draft,
    )
    session.add(msg)
    await session.flush()
    return msg


async def latest_draft_message(
    session: AsyncSession, session_id: uuid.UUID
) -> Message | None:
    """会话中最后一条草稿助手消息(ADR 0009 检查点;无则 None)。"""
    return await session.scalar(
        select(Message)
        .where(
            Message.session_id == session_id,
            Message.role == MessageRole.assistant,
            Message.is_draft.is_(True),
        )
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(1)
    )


def message_text_of(m: Message) -> str:
    """提取消息正文文本(blocks 内 markdown 拼接)。"""
    parts = []
    for b in m.blocks or []:
        if isinstance(b, dict) and b.get("type") == "markdown":
            parts.append((b.get("data") or {}).get("text", ""))
    return "".join(parts)


async def finalize_draft_message(
    session: AsyncSession,
    draft: Message,
    blocks: list[dict],
    tokens: int | None = None,
) -> Message:
    """草稿 finalize:以最终内容覆盖草稿行并转正式消息(ADR 0009 收口)。"""
    draft.blocks = blocks or [{"type": "markdown", "data": {"text": ""}}]
    if tokens is not None:
        draft.tokens = (draft.tokens or 0) + tokens
    draft.is_draft = False
    await session.flush()
    return draft


async def update_draft_progress(
    session: AsyncSession,
    draft: Message,
    blocks: list[dict],
) -> None:
    """检查点 flush:以累计内容覆盖草稿行(调用方负责 commit)。"""
    draft.blocks = blocks or [{"type": "markdown", "data": {"text": ""}}]
    await session.flush()



async def list_messages(
    session: AsyncSession, session_id: uuid.UUID
) -> list[Message]:
    rows = await session.scalars(
        select(Message)
        .where(Message.session_id == session_id)
        .order_by(Message.created_at, Message.id)
    )
    return list(rows)


async def _nearest_artifact_ref(
    session: AsyncSession, session_id: uuid.UUID, at: datetime, window_seconds: int = 120
) -> str | None:
    """设计 024 L2:与消息时间邻近(±window 秒)的会话交付物名,无则 None。

    邻近匹配,匹配不到不附引用(不引入强依赖);失败静默,不影响历史组装。
    """
    try:
        from agentplatform.core.artifacts.model import Artifact

        rows = await session.scalars(
            select(Artifact).where(Artifact.session_id == session_id)
        )
        best, best_dt = None, None
        for a in rows:
            if a.created_at is None:
                continue
            dt = abs((a.created_at - at).total_seconds())
            if dt <= window_seconds and (best_dt is None or dt < best_dt):
                best, best_dt = a, dt
        if best is None:
            return None
        return best.title or (best.path or "").rsplit("/", 1)[-1] or "未命名交付物"
    except Exception:  # noqa: BLE001 引用失败仅降级为无引用
        return None


async def build_history(
    session: AsyncSession, session_id: uuid.UUID
) -> list[dict]:
    """组装 agent 输入历史 [{role, content}],仅 user/assistant 且非空且无思考标签消息。

    M21 P3(ADR 0011):存在 summary 行时,仅取其之后的消息 + 摘要以
    "(系统注入)"消息前置——压缩结果成为历史组装基线,不再回涨。
    """
    import re

    msgs = await list_messages(session, session_id)
    summary_row = None
    for m in reversed(msgs):
        if m.role == MessageRole.summary:
            summary_row = m
            break

    history: list[dict] = []
    if summary_row is not None:
        sm = message_text(summary_row)
        if sm.strip():
            history.append(
                {"role": "user", "content": f"(系统注入:此前对话的上下文摘要,作为背景知识)\n{sm}"}
            )
        msgs = [m for m in msgs if m.created_at > summary_row.created_at]

    for m in msgs:
        if m.role not in (MessageRole.user, MessageRole.assistant):
            continue
        txt = message_text(m)
        if not txt or not txt.strip():
            continue
        # 剔除思考过程与松散标签
        clean_txt = re.sub(r"<think>[\s\S]*?</think>", "", txt)
        clean_txt = re.sub(r"</?think>", "", clean_txt).strip()
        if not clean_txt:
            continue
        # 设计 024 L2:巨幅 assistant 产物投影瘦身——只改给模型的副本,
        # DB blocks 原文不动(前端历史/导出/摘要不受影响);有交付物登记则附引用
        if m.role == MessageRole.assistant and len(clean_txt) > settings.history_message_max_chars > 0:
            from agentplatform.core.agent.payload_compact import compact_history_text

            clean_txt = compact_history_text(clean_txt, max_chars=settings.history_message_max_chars)
            ref = await _nearest_artifact_ref(session, session_id, m.created_at)
            if ref:
                clean_txt += f"\n〔完整内容已作为交付物保存:{ref}〕"
        history.append({"role": m.role.value, "content": clean_txt})
    # 打磨:超长历史截断(最近 30 条),最早位置注入省略说明——避免 token 爆炸;
    # 完整的摘要压缩(早期轮次 LLM 摘要)留后续按需启用
    if len(history) > 30:
        omitted = len(history) - 30
        history = history[-30:]
        first = history[0]
        history[0] = {
            "role": first["role"],
            "content": f"(更早的 {omitted} 条对话已省略)\n{first['content']}",
        }
    return history


async def generate_session_title(
    session: AsyncSession, session_id: uuid.UUID, first_user_message: str
) -> str | None:
    """为会话生成短标题(打磨:告别"未命名会话")。

    用一次轻量 LLM 调用;失败静默(标题保持 null,不阻塞对话)。
    返回生成后的标题。
    """
    brief = first_user_message.strip().replace("\n", " ")[:200]
    if not brief:
        return None
    try:
        from agentplatform.core.chat.service import make_llm_client
        from agentplatform.core.session.service import get_session

        sess = await get_session(session, session_id)
        if sess is None or (sess.title and not sess.title.startswith("未命名")):
            return sess.title if sess else None  # 已有标题不覆盖
        client = await make_llm_client(session, None)
        # M41:读事务在长流式 LLM 调用前提交释放——事务横跨 30s+ 流式会触发
        # idle_in_transaction_session_timeout 被 PG 断连,session close 时 rollback
        # 报 InterfaceError 且标题丢失(20261014 错误日志分析实证;同 M40 loop 修复模式)
        await session.commit()
        parts: list[str] = []
        from agentplatform.core.agent.loop import _stream

        async for ev in _stream(
            client,
            [
                {
                    "role": "user",
                    "content": (
                        f"为下面的用户请求生成一个不超过 12 个字的中文会话标题,"
                        f"直接输出标题本身,不要引号和解释:\n\n{brief}"
                    ),
                }
            ],
            None,
        ):
            if ev.type == "delta" and ev.text:
                parts.append(ev.text)
        title = "".join(parts).strip().strip('"“”').replace("\n", " ")[:24]
        if title:
            sess.title = title
            await session.commit()
            return title
        return None
    except Exception:  # noqa: BLE001  标题失败不影响对话
        await session.rollback()
        return None
