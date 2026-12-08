"""助手独立访问通道(T18.20):开发者运营自有用户的白牌入口。

形态:/a/{token} 纯聊天页(无平台 UI),轻注册(昵称即用,自动建号)。
平台 WebUI 保持全员可用(工作台/开发者中心不受影响),本通道是增量分发渠道。
统计:按助手聚合(用户/会话/消息/token),归因经 sessions.plugin_id。

审批约束(015 §5,ADR 0008):未过审助手仅 owner/admin 可经令牌进入,
其余一律 404(不泄露存在性)。
"""

import json
import secrets
import time
import uuid
from collections import defaultdict, deque
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.config import settings
from agentplatform.core.auth.dependencies import (
    get_current_user,
    get_optional_current_user,
)
from agentplatform.core.auth.model import User, UserRole
from agentplatform.core.auth.service import create_user
from agentplatform.core.chat.service import ChatError, agent_stream_for_session
from agentplatform.core.db.session import get_session
from agentplatform.core.kb import service as kb_service
from agentplatform.core.message.model import Message
from agentplatform.core.message.service import save_assistant_message
from agentplatform.core.plugin.loader import is_plugin_owner
from agentplatform.core.plugin.model import Plugin, PluginReviewStatus
from agentplatform.core.session.model import Session
from agentplatform.core.session.service import create_session

router = APIRouter(prefix="/assistant-access", tags=["assistant-access"])


def _is_owner(plugin: Plugin, user: User | None) -> bool:
    """owner/admin 判定(015 §4.2;admin 豁免)。"""
    return user is not None and is_plugin_owner(plugin, user)


async def _plugin_by_token(
    session: AsyncSession,
    token: str,
    user: User | None = None,
) -> Plugin:
    """令牌 → 插件;未过审仅 owner/admin 可见,其余 404(015 §5)。"""
    plugin = await session.scalar(select(Plugin).where(Plugin.access_token == token))
    if plugin is None or str(plugin.status) != "PluginStatus.active":
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "访问链接无效或助手未发布"})
    if plugin.review_status != PluginReviewStatus.approved and not _is_owner(plugin, user):
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "访问链接无效或助手未发布"})
    return plugin


@router.get("/{token}")
async def access_info(
    token: str,
    session: AsyncSession = Depends(get_session),
    user: User | None = Depends(get_optional_current_user),
) -> dict:
    """公开:令牌 → 助手展示信息(落地页渲染用;携带令牌时支持 owner 预览)。"""
    plugin = await _plugin_by_token(session, token, user)
    m = plugin.manifest or {}
    return {
        "plugin_id": str(plugin.id),
        "name": plugin.name,
        "display_name": m.get("display_name") or m.get("title") or plugin.name,
        "description": m.get("description") or "",
        "guidance": m.get("guidance") or [],  # M39:插件方提供的白牌页引导语
        # 20261015 方案 A 轻量版:推荐订阅(前端渲染「订阅」按钮 → 物化用户级任务)
        "recommended_schedule": m.get("recommended_schedule"),
        "review_status": plugin.review_status.value,
    }


class JoinIn(BaseModel):
    nickname: str


@router.post("/{token}/join")
async def join(
    token: str,
    payload: JoinIn,
    session: AsyncSession = Depends(get_session),
    user: User | None = Depends(get_optional_current_user),
) -> dict:
    """轻注册:昵称即用——自动建号(无密码)并签发令牌;老用户凭本地凭据复用。

    仅过审助手开放轻注册(015 §5);未过审一律 404。
    """
    from agentplatform.core.auth.service import create_access_token

    plugin = await _plugin_by_token(session, token, user)
    if plugin.review_status != PluginReviewStatus.approved:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "访问链接无效或助手未发布"})
    nickname = (payload.nickname or "").strip()[:24]
    if not nickname:
        raise HTTPException(status_code=422, detail={"code": "validation_error", "message": "昵称不能为空"})
    email = f"a-{uuid.uuid4().hex[:12]}@assist.local"
    new_user = await create_user(session, email, secrets.token_urlsafe(24), UserRole.user)
    new_user.nickname = nickname
    await session.commit()
    return {
        "token": create_access_token(str(new_user.id), new_user.role.value),
        "user": {"id": str(new_user.id), "nickname": nickname},
        "plugin_id": str(plugin.id),
    }


class PublishAccessIn(BaseModel):
    """公开应用发布配置(可选服务端静默绑定 default_kb_ids)。"""

    default_kb_ids: list[uuid.UUID] | None = None


@router.post("/plugins/{plugin_id}/publish")
async def publish_access(
    plugin_id: uuid.UUID,
    payload: PublishAccessIn | None = Body(default=None),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """发布/轮换访问令牌(仅 owner/admin),支持同步配置服务端静默绑定的 default_kb_ids。"""
    plugin = await session.get(Plugin, plugin_id)
    if plugin is None or not _is_owner(plugin, user):
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "插件不存在"})
    if payload is not None and payload.default_kb_ids is not None:
        valid_ids: list[str] = []
        for kid in payload.default_kb_ids:
            kb = await kb_service.get_kb(session, kid)
            if kb is None or not await kb_service.can_read(session, kb, str(user.id), user=user):
                raise HTTPException(
                    status_code=404,
                    detail={"code": "not_found", "message": f"知识库不存在或无权绑定: {kid}"},
                )
            valid_ids.append(str(kb.id))
        plugin.mounted_kb_ids = list(dict.fromkeys(valid_ids))
    token = secrets.token_urlsafe(12)
    plugin.access_token = token
    await session.commit()
    return {
        "access_token": token,
        "url": f"/a/{token}",
        "public_chat_url": f"/api/assistant-access/{token}/chat",
        "default_kb_ids": list(plugin.mounted_kb_ids or []),
    }


_PUBLIC_IP_MIN_HITS: dict[str, deque[float]] = defaultdict(deque)
_PUBLIC_IP_DAY_HITS: dict[str, deque[float]] = defaultdict(deque)


def _check_public_rate_limit(client_ip: str, token: str) -> None:
    """公开免登录入口按 IP+token 限流(每分钟 + 每日双门槛)。"""
    if settings.e2e_no_ratelimit:
        return
    now = time.monotonic()
    key = f"{token}:{client_ip}"
    per_min = max(1, int(settings.public_app_rate_limit_per_min))
    per_day = max(per_min, int(settings.public_app_daily_limit))

    min_q = _PUBLIC_IP_MIN_HITS[key]
    while min_q and now - min_q[0] > 60.0:
        min_q.popleft()
    if len(min_q) >= per_min:
        raise HTTPException(
            status_code=429,
            detail={"code": "rate_limited", "message": "请求过于频繁，请稍后再试"},
        )

    day_q = _PUBLIC_IP_DAY_HITS[key]
    while day_q and now - day_q[0] > 86400.0:
        day_q.popleft()
    if len(day_q) >= per_day:
        raise HTTPException(
            status_code=429,
            detail={"code": "daily_quota_exceeded", "message": "今日公开体验次数已达上限"},
        )

    min_q.append(now)
    day_q.append(now)


class PublicChatMessage(BaseModel):
    role: str
    content: str


class PublicChatIn(BaseModel):
    """公开免登录应用对话入参(服务端强制忽略任何客户端 kb_ids,防越权)。"""

    content: str = Field(..., min_length=1, max_length=10000)
    history: list[PublicChatMessage] = Field(default_factory=list)
    images: list[str] = Field(default_factory=list)
    stream: bool = True


@router.post("/{token}/chat")
async def public_app_chat(
    token: str,
    payload: PublicChatIn,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: User | None = Depends(get_optional_current_user),
) -> Any:
    """公开免登录应用对话(反哺清单 P0-2):

    - 仅过审助手开放(未过审 404,owner 预览除外);
    - 强制使用助手服务端静默绑定的 mounted_kb_ids,忽略客户端 kb_ids 防越权;
    - 内置按 IP 每分钟/每日限流保护上游额度。
    """
    plugin = await _plugin_by_token(session, token, user)
    if plugin.review_status != PluginReviewStatus.approved and not _is_owner(plugin, user):
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "访问链接无效或助手未发布"})

    client_ip = (
        (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        or (request.client.host if request.client else "unknown")
    )
    _check_public_rate_limit(client_ip, token)

    safe_images = [img for img in payload.images[:4] if isinstance(img, str) and img.startswith("data:image/")]
    prior_history = [
        {"role": m.role, "content": m.content}
        for m in payload.history[-16:]
        if m.role in ("user", "assistant") and m.content.strip()
    ]

    # 强制 mounted_kb_ids=[] —— 检索范围严格由 resolve_allowed_kb_ids 从 plugin.mounted_kb_ids 注入
    chat_sess = await create_session(
        session,
        plugin_id=plugin.id,
        title=f"[公开] {payload.content.strip()[:40]}",
        user_id=str(user.id) if user else None,
        mounted_kb_ids=[],
    )
    await session.commit()

    if not payload.stream:
        text_parts: list[str] = []
        transition_parts: list[str] = []
        round_buf: list[str] = []
        usage: dict[str, Any] | None = None
        try:
            async for ev in agent_stream_for_session(
                session,
                chat_sess.id,
                payload.content,
                images=safe_images or None,
                prior_history=prior_history,
            ):
                if ev.type == "delta" and ev.text:
                    round_buf.append(ev.text)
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
        except ChatError as exc:
            raise HTTPException(
                status_code=503, detail={"code": "chat_error", "message": str(exc)}
            ) from exc

        reply = "".join(text_parts).strip() or "".join(transition_parts).strip()
        if reply:
            await save_assistant_message(session, chat_sess.id, [{"type": "text", "text": reply}])
            await session.commit()
        return {
            "session_id": str(chat_sess.id),
            "reply": reply,
            "usage": usage or {},
        }

    def _sse(event: str, data: dict[str, Any]) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    async def sse_gen():
        chunks: list[str] = []
        usage: dict[str, Any] | None = None
        try:
            async for ev in agent_stream_for_session(
                session,
                chat_sess.id,
                payload.content,
                images=safe_images or None,
                prior_history=prior_history,
            ):
                if ev.type == "delta" and ev.text:
                    chunks.append(ev.text)
                    yield _sse("delta", {"text": ev.text})
                elif ev.type == "done":
                    usage = ev.usage
        except Exception as exc:  # noqa: BLE001
            yield _sse("error", {"message": str(exc)})
            return

        reply = "".join(chunks).strip()
        if reply:
            await save_assistant_message(session, chat_sess.id, [{"type": "text", "text": reply}])
            await session.commit()
        yield _sse("done", {"session_id": str(chat_sess.id), "usage": usage or {}})

    return StreamingResponse(sse_gen(), media_type="text/event-stream")


@router.get("/plugins/{plugin_id}/stats")
async def assistant_stats(
    plugin_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """按助手使用统计(owner/admin):用户数/会话数/消息数/token 消耗 + 近 14 天消息序列。"""
    plugin = await session.get(Plugin, plugin_id)
    if plugin is None or not _is_owner(plugin, user):
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "插件不存在"})

    sess_ids = select(Session.id).where(Session.plugin_id == plugin_id)
    users = await session.scalar(
        select(func.count(func.distinct(Session.user_id))).where(Session.plugin_id == plugin_id)
    )
    sessions_n = await session.scalar(
        select(func.count()).select_from(Session).where(Session.plugin_id == plugin_id)
    )
    msgs = await session.scalar(
        select(func.count()).select_from(Message).where(Message.session_id.in_(sess_ids))
    )
    tokens = await session.scalar(
        select(func.coalesce(func.sum(Message.tokens), 0)).where(Message.session_id.in_(sess_ids))
    )
    daily = (
        await session.execute(
            select(
                func.to_char(Message.created_at, "MM-DD").label("day"),
                func.count().label("n"),
            )
            .where(Message.session_id.in_(sess_ids))
            .where(Message.created_at >= func.now() - func.make_interval(0, 0, 0, 14))
            .group_by("day")
            .order_by("day")
        )
    ).all()
    return {
        "users": int(users or 0),
        "sessions": int(sessions_n or 0),
        "messages": int(msgs or 0),
        "tokens": int(tokens or 0),
        "daily": [{"day": d, "messages": int(n)} for d, n in daily],
    }
