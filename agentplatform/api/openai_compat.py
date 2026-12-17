"""OpenAI 兼容薄适配层 (/v1/models, /v1/chat/completions)。

供外部客户端(如浏览器插件、CF Worker、Cursor 等)以标准 OpenAI 协议 + Bearer PAT/JWT
直接发现并调用 AgentPlatform 助手(完整保留服务端 Tool / Skill / KB 能力)。
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.auth.dependencies import get_current_user
from agentplatform.core.auth.model import User
from agentplatform.core.chat.service import ChatError, agent_stream_for_session
from agentplatform.core.db.session import get_session as get_db_session
from agentplatform.core.kb import pipeline as kb_pipeline
from agentplatform.core.kb import service as kb_service
from agentplatform.core.message.service import save_assistant_message
from agentplatform.core.plugin.loader import is_plugin_visible
from agentplatform.core.plugin.manifest import infer_display_name
from agentplatform.core.plugin.model import Plugin, PluginStatus
from agentplatform.core.session.service import create_session

router = APIRouter(prefix="/v1", tags=["openai-compat"])

_DEFAULT_MODELS = {"default", "auto"}


class ChatMessageIn(BaseModel):
    role: str
    content: str | list[dict[str, Any]] | None = ""


class ChatCompletionsRequest(BaseModel):
    model: str = Field(..., min_length=1, description="助手 name / agent:<name> / UUID / default")
    messages: list[ChatMessageIn] = Field(..., min_length=1)
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    user: str | None = None


def _extract_content_and_images(content: str | list[dict[str, Any]] | None) -> tuple[str, list[str]]:
    """兼容 OpenAI string 与多模态 content array。"""
    if content is None:
        return "", []
    if isinstance(content, str):
        return content, []
    texts: list[str] = []
    images: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype == "text" and isinstance(part.get("text"), str):
            texts.append(part["text"])
        elif ptype == "image_url":
            img = part.get("image_url")
            url = img.get("url") if isinstance(img, dict) else (img if isinstance(img, str) else None)
            if isinstance(url, str) and url.startswith("data:image/"):
                images.append(url)
    return "\n".join(texts), images


def _split_openai_messages(
    messages: list[ChatMessageIn],
) -> tuple[str, list[str], list[dict[str, str]]]:
    """把 OpenAI messages 拆为 (当轮用户输入, 图片列表, prior_history)。

    若请求含外部 system 提示(如网页 DOM 上下文),并入当轮用户输入前缀,
    避免覆盖助手自身的 system_prompt。
    """
    system_notes: list[str] = []
    convo: list[tuple[str, str, list[str]]] = []
    for msg in messages:
        text, imgs = _extract_content_and_images(msg.content)
        role = (msg.role or "user").lower()
        if role == "system":
            if text.strip():
                system_notes.append(text.strip())
        elif role in ("user", "assistant"):
            convo.append((role, text, imgs))

    if not convo:
        raise HTTPException(
            status_code=422,
            detail={"code": "validation_error", "message": "messages 中至少包含一条 user 消息"},
        )

    last_role, last_text, last_images = convo[-1]
    if last_role != "user":
        raise HTTPException(
            status_code=422,
            detail={"code": "validation_error", "message": "最后一条消息必须为 user 角色"},
        )

    prior_history = [{"role": r, "content": t} for r, t, _ in convo[:-1] if t.strip()]
    user_input = last_text
    if system_notes:
        prefix = "\n\n".join(system_notes)
        user_input = f"{prefix}\n\n{last_text}" if last_text else prefix
    return user_input, last_images, prior_history


async def _resolve_plugin_by_model(
    session: AsyncSession, model: str, user: User
) -> Plugin | None:
    """按 model 标识符解析可见的激活插件;default/auto 返回 None(平台默认通用助手)。"""
    raw = model.strip()
    if raw.lower() in _DEFAULT_MODELS:
        return None
    lookup = raw[6:].strip() if raw.startswith("agent:") else raw

    plugin: Plugin | None = None
    try:
        pid = uuid.UUID(lookup)
        plugin = await session.get(Plugin, pid)
    except ValueError:
        plugin = await session.scalar(
            select(Plugin).where(Plugin.name == lookup, Plugin.status == PluginStatus.active)
        )

    if plugin is None or plugin.status != PluginStatus.active or not is_plugin_visible(plugin, user):
        raise HTTPException(
            status_code=404,
            detail={"code": "model_not_found", "message": f"助手不存在或无权访问: {model}"},
        )
    return plugin


def _block_fallback_text(blocks: list[dict[str, Any]]) -> str:
    """当助手仅输出结构化 ContentBlock 而无纯文本 delta 时提取可读文本兜底。"""
    parts: list[str] = []
    for b in blocks:
        if not isinstance(b, dict):
            continue
        for key in ("content", "text", "markdown", "title", "message"):
            val = b.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
                break
    return "\n\n".join(parts)


def _format_usage(usage: dict[str, Any] | None) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    pt = int(usage.get("prompt_tokens") or 0)
    ct = int(usage.get("completion_tokens") or 0)
    tt = int(usage.get("total_tokens") or (pt + ct))
    return {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": tt}


@router.get("/models")
async def list_models(
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """OpenAI 兼容模型/助手列表(返回当前用户可见的全部激活助手)。"""
    stmt = (
        select(Plugin)
        .where(Plugin.status == PluginStatus.active)
        .order_by(Plugin.deployed_at.desc())
    )
    rows = [p for p in (await session.scalars(stmt)).all() if is_plugin_visible(p, user)]
    now = int(time.time())

    data: list[dict[str, Any]] = [
        {
            "id": "default",
            "object": "model",
            "created": now,
            "owned_by": "agentplatform",
            "display_name": "AgentPlatform 默认助手",
            "description": "平台内置通用智能助手",
            "assistant_id": None,
            "version": "1.0.0",
        }
    ]
    for p in rows:
        manifest = p.manifest if isinstance(p.manifest, dict) else {}
        display_name = (
            manifest.get("display_name")
            or manifest.get("title")
            or infer_display_name(manifest.get("description"), p.name)
        )
        created = int(p.deployed_at.timestamp()) if p.deployed_at else now
        data.append(
            {
                "id": p.name,
                "object": "model",
                "created": created,
                "owned_by": manifest.get("author") or "agentplatform",
                "display_name": display_name,
                "description": manifest.get("description") or "",
                "assistant_id": str(p.id),
                "version": p.version,
            }
        )
    return {"object": "list", "data": data}


@router.post("/chat/completions")
async def chat_completions(
    payload: ChatCompletionsRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Any:
    """OpenAI 兼容对话接口(支持 stream=true/false,走完整 Agent 循环与工具/KB 能力)。"""
    plugin = await _resolve_plugin_by_model(session, payload.model, user)
    user_input, images, prior_history = _split_openai_messages(payload.messages)

    title_prefix = (payload.user or "API").strip()[:20]
    title = f"[{title_prefix}] {user_input.strip()[:40]}" if user_input.strip() else f"[{title_prefix}]"
    chat_sess = await create_session(
        session,
        plugin_id=plugin.id if plugin else None,
        title=title,
        user_id=str(user.id),
    )
    await session.commit()

    completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    model_name = plugin.name if plugin else payload.model

    if not payload.stream:
        text_parts: list[str] = []
        transition_parts: list[str] = []
        round_buf: list[str] = []
        blocks: list[dict[str, Any]] = []
        usage: dict[str, Any] | None = None
        truncated = False
        try:
            async for ev in agent_stream_for_session(
                session,
                chat_sess.id,
                user_input,
                images=images or None,
                prior_history=prior_history,
            ):
                if ev.type == "delta" and ev.text:
                    round_buf.append(ev.text)
                elif ev.type == "block_meta" and ev.block:
                    blocks.append(ev.block)
                elif ev.type == "round_end":
                    if ev.had_tool_calls:
                        transition_parts.extend(round_buf)
                    else:
                        text_parts.extend(round_buf)
                    round_buf = []
                elif ev.type == "done":
                    if round_buf:
                        text_parts.extend(round_buf)
                        round_buf = []
                    usage = ev.usage
                    truncated = bool(ev.truncated)
        except ChatError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "chat_error", "message": str(exc)},
            ) from exc

        final_text = "".join(text_parts).strip()
        if not final_text and transition_parts:
            final_text = "".join(transition_parts).strip()
        if not final_text and blocks:
            final_text = _block_fallback_text(blocks)

        out_blocks: list[dict[str, Any]] = []
        if final_text:
            out_blocks.append({"type": "text", "text": final_text})
        out_blocks.extend(blocks)
        if out_blocks:
            await save_assistant_message(session, chat_sess.id, out_blocks)
            await session.commit()

        return {
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": model_name,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": final_text},
                    "finish_reason": "length" if truncated else "stop",
                }
            ],
            "usage": _format_usage(usage),
        }

    def _chunk(delta: dict[str, Any], finish_reason: str | None = None, usage: dict[str, Any] | None = None) -> str:
        body: dict[str, Any] = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model_name,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        if usage is not None:
            body["usage"] = _format_usage(usage)
        return f"data: {json.dumps(body, ensure_ascii=False)}\n\n"

    async def sse_gen():
        yield _chunk({"role": "assistant", "content": ""})
        sent_text: list[str] = []
        blocks: list[dict[str, Any]] = []
        usage: dict[str, Any] | None = None
        truncated = False
        try:
            async for ev in agent_stream_for_session(
                session,
                chat_sess.id,
                user_input,
                images=images or None,
                prior_history=prior_history,
            ):
                if ev.type == "delta" and ev.text:
                    sent_text.append(ev.text)
                    yield _chunk({"content": ev.text})
                elif ev.type == "block_meta" and ev.block:
                    blocks.append(ev.block)
                elif ev.type == "done":
                    usage = ev.usage
                    truncated = bool(ev.truncated)
        except Exception as exc:  # noqa: BLE001
            err_payload = {"error": {"message": str(exc), "type": "server_error"}}
            yield f"data: {json.dumps(err_payload, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
            return

        final_text = "".join(sent_text).strip()
        if not final_text and blocks:
            fallback = _block_fallback_text(blocks)
            if fallback:
                final_text = fallback
                yield _chunk({"content": fallback})

        out_blocks: list[dict[str, Any]] = []
        if final_text:
            out_blocks.append({"type": "text", "text": final_text})
        out_blocks.extend(blocks)
        if out_blocks:
            await save_assistant_message(session, chat_sess.id, out_blocks)
            await session.commit()

        yield _chunk({}, finish_reason="length" if truncated else "stop", usage=usage)
        yield "data: [DONE]\n\n"

    return StreamingResponse(sse_gen(), media_type="text/event-stream")


_MAX_CLIP_CHARS = 500_000


class ClipDocumentIn(BaseModel):
    """外部剪藏文本入库请求体(/v1/knowledge-bases/{kb_id}/documents)。"""

    title: str = Field(..., min_length=1, max_length=120)
    content: str = Field(..., min_length=1)
    source_url: str | None = None
    source: str | None = "baize"
    tags: list[str] = Field(default_factory=list)
    replace_existing: bool = Field(
        default=False,
        description="True 时按标题软删同名旧文档后再写入,支持全站文章增量同步幂等更新",
    )


@router.get("/knowledge-bases")
async def list_writable_knowledge_bases(
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """返回当前令牌有写权限的知识库列表(供外部客户端 AI 自动归类推荐)。"""
    rows = await kb_service.list_visible_kbs(session, str(user.id))
    data: list[dict[str, Any]] = []
    for kb in rows:
        if not await kb_service.can_write(session, kb, user):
            continue
        data.append(
            {
                "id": str(kb.id),
                "name": kb.name,
                "description": kb.description or "",
                "doc_count": int(kb.doc_count or 0),
            }
        )
    return {"data": data}


@router.post("/knowledge-bases/{kb_id}/documents", status_code=201)
async def clip_document_to_kb(
    kb_id: str,
    payload: ClipDocumentIn,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """向指定知识库写入一条文本/Markdown 记录并异步切片向量化。"""
    try:
        parsed_kb_id = uuid.UUID(kb_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=404,
            detail={"code": "not_found", "message": f"知识库不存在: {kb_id}"},
        ) from exc

    kb = await kb_service.get_kb(session, parsed_kb_id)
    if kb is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "not_found", "message": f"知识库不存在: {kb_id}"},
        )
    if not await kb_service.can_write(session, kb, user):
        raise HTTPException(
            status_code=403,
            detail={"code": "forbidden", "message": "无权写入该知识库"},
        )

    body_text = payload.content.strip()
    if not body_text:
        raise HTTPException(
            status_code=422,
            detail={"code": "validation_error", "message": "content 不能为空"},
        )
    if len(body_text) > _MAX_CLIP_CHARS:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "payload_too_large",
                "message": f"单条内容超过字数上限({_MAX_CLIP_CHARS} 字符)",
            },
        )

    meta_lines: list[str] = []
    if payload.source_url and payload.source_url.strip():
        meta_lines.append(f"> 来源：{payload.source_url.strip()}")
    clean_tags = [t.strip() for t in payload.tags if isinstance(t, str) and t.strip()]
    if clean_tags:
        meta_lines.append(f"> 标签：{' '.join(f'#{t}' for t in clean_tags)}")
    full_md = ("\n".join(meta_lines) + "\n\n" + body_text) if meta_lines else body_text

    clean_title = payload.title.strip()
    target_filenames = {clean_title, f"{clean_title}.md"}
    replaced_count = 0
    if payload.replace_existing:
        existing_docs = await kb_service.list_documents(session, kb.id)
        for old_doc in existing_docs:
            if (getattr(old_doc, "filename", None) or "").strip() in target_filenames:
                await kb_service.soft_delete_document(session, kb, old_doc, user)
                replaced_count += 1

    try:
        doc = await kb_service.add_document_from_text(
            session,
            kb,
            user,
            title=clean_title,
            content=full_md,
            mime="text/markdown",
            source={"app": (payload.source or "api").strip() or "api"},
        )
    except kb_service.KbError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "kb_error", "message": str(exc)},
        ) from exc

    await session.commit()
    kb_pipeline.enqueue_document(doc.id)
    return {
        "id": str(doc.id),
        "kb_id": str(kb.id),
        "status": "processing",
        "replaced_count": replaced_count,
    }


class DecideRequest(BaseModel):
    """决策模型单题快速判定请求(/v1/decide)。"""

    state: str | dict[str, Any] = Field(..., description="待判定的上下文文本或结构化对象")
    question: str = Field(..., min_length=1, max_length=1000, description="决策指令/题目")
    criteria: dict[str, str] | None = Field(
        default=None,
        description="选择题候选标签 {标签: 一句描述}(≤26个);省略表示是否题(yes_no)",
    )


@router.post("/decide")
async def v1_decide(
    payload: DecideRequest,
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """对外开放的 200ms 级快速决策接口(复用 tool:decide, 支持 PAT/JWT)。"""
    from agentplatform.core.agent.decide_tool import run as decide_run

    if payload.criteria is not None:
        if not payload.criteria:
            raise HTTPException(
                status_code=422,
                detail={"code": "validation_error", "message": "criteria 不能为空对象,省略表示是否题"},
            )
        if len(payload.criteria) > 26:
            raise HTTPException(
                status_code=422,
                detail={"code": "validation_error", "message": "criteria 候选标签不能超过 26 个"},
            )

    raw = await decide_run(
        {
            "state": payload.state,
            "question": payload.question,
            "criteria": payload.criteria,
        },
        user_id=str(user.id),
    )
    return json.loads(raw)
