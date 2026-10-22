"""通道管理 API(M22 P2-4):飞书机器人凭证 CRUD + 热启停。

绑定模式说明(20261001 用户需求):
- 模式 A(已实现):管理员在此登记已有自建应用的 App ID/Secret,可配 allowlist;
- 模式 B(自动创建):飞书开放平台不提供"创建自建应用"的 API——自建应用只能
  在开放平台控制台手工创建,CLI/接口均无法绕过,故不做。
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.auth.dependencies import get_current_user, require_admin
from agentplatform.core.auth.model import User
from agentplatform.core.channel import feishu as feishu_channel
from agentplatform.core.channel.model import FeishuBot
from agentplatform.core.db.session import get_session as get_db_session
from agentplatform.core.llm.crypto import encrypt

router = APIRouter(prefix="/channel", tags=["channel"])


class BotIn(BaseModel):
    name: str
    app_id: str
    app_secret: str
    allowed_plugins: list[str] | None = None
    enabled: bool = True


def _out(r: FeishuBot) -> dict:
    return {
        "id": str(r.id),
        "name": r.name,
        "app_id": r.app_id,
        "allowed_plugins": r.allowed_plugins,
        "enabled": r.enabled,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


@router.get("/feishu/bots")
async def list_bots(
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_admin),
) -> list[dict]:
    rows = (await session.scalars(select(FeishuBot).order_by(FeishuBot.created_at))).all()
    return [_out(r) for r in rows]


@router.post("/feishu/bots", status_code=201)
async def create_bot(
    payload: BotIn,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_admin),
) -> dict:
    exists = await session.scalar(select(FeishuBot).where(FeishuBot.app_id == payload.app_id))
    if exists is not None:
        raise HTTPException(
            status_code=409,
            detail={"code": "exists", "message": f"app_id 已存在: {payload.app_id}"},
        )
    row = FeishuBot(
        name=payload.name,
        app_id=payload.app_id,
        app_secret_enc=encrypt(payload.app_secret),
        allowed_plugins=payload.allowed_plugins or None,
        enabled=payload.enabled,
    )
    session.add(row)
    await session.commit()
    if row.enabled:
        feishu_channel.start_bot_now(
            {
                "app_id": row.app_id,
                "app_secret": payload.app_secret,
                "allowed": row.allowed_plugins,
                "name": row.name,
            }
        )
    return _out(row)


@router.patch("/feishu/bots/{bot_id}")
async def update_bot(
    bot_id: uuid.UUID,
    payload: BotIn,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_admin),
) -> dict:
    row = await session.get(FeishuBot, bot_id)
    if row is None:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "机器人不存在"})
    row.name = payload.name
    row.allowed_plugins = payload.allowed_plugins or None
    row.enabled = payload.enabled
    if payload.app_secret.strip():
        row.app_secret_enc = encrypt(payload.app_secret)
    await session.commit()
    # 热重载:启用即(重)启,禁用即停
    if row.enabled:
        from agentplatform.core.llm.crypto import decrypt as _dec

        feishu_channel.start_bot_now(
            {
                "app_id": row.app_id,
                "app_secret": _dec(row.app_secret_enc),
                "allowed": row.allowed_plugins,
                "name": row.name,
            }
        )
    else:
        # DB 行仍在(enabled=False):以 DB 状态为准,不触发自愈恢复
        feishu_channel.stop_bot_now(row.app_id, db_row_exists=True)
    return _out(row)


@router.delete("/feishu/bots/{bot_id}")
async def delete_bot(
    bot_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_admin),
) -> dict:
    row = await session.get(FeishuBot, bot_id)
    if row is None:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "机器人不存在"})
    app_id = row.app_id
    await session.delete(row)
    await session.commit()
    # DB 行已删:若与 settings 同 app_id 则允许自愈恢复默认网关
    feishu_channel.stop_bot_now(app_id, db_row_exists=False)
    return {"ok": True}


@router.post("/webhook/{plugin_name}/{access_token}")
async def plugin_webhook(
    plugin_name: str,
    access_token: str,
    payload: dict,
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    """插件 webhook 通道(M49/设计 038-14,channel kind v1·webhook 型)。

    外部系统凭插件访问令牌(白牌入口同款 token,owner 可轮换)推消息,
    平台在「该插件 + payload.user_key」的稳定会话里跑完整 agent 管线,
    同步返回回复。会话属主=插件 owner(审计与配额归属明确)。
    鉴权即 token 本身——勿在 URL 之外泄露;轮换即吊销。
    """
    from fastapi import HTTPException

    from agentplatform.core.chat.service import agent_stream_for_session
    from agentplatform.core.plugin.model import Plugin, PluginStatus
    from agentplatform.core.session.model import Session

    text = str(payload.get("text") or "").strip()
    user_key = str(payload.get("user_key") or "default").strip() or "default"
    if not text:
        raise HTTPException(status_code=400, detail={"message": "text 不能为空"})

    plugin = await session.scalar(
        select(Plugin).where(
            Plugin.name == plugin_name,
            Plugin.access_token == access_token,
            Plugin.status == PluginStatus.active,
        )
    )
    if plugin is None:
        raise HTTPException(status_code=404, detail={"message": "通道不存在或令牌失效"})

    sess = (
        await session.scalars(
            select(Session)
            .where(
                Session.plugin_id == plugin.id,
                Session.title == f"webhook:{user_key}",
            )
            .order_by(Session.created_at.desc())
            .limit(1)
        )
    ).first()
    if sess is None:
        sess = Session(user_id=plugin.owner_id, plugin_id=plugin.id, title=f"webhook:{user_key}")
        session.add(sess)
        await session.commit()

    parts: list[str] = []
    async for ev in agent_stream_for_session(session, sess.id, text):
        if ev.type == "delta" and ev.text:
            parts.append(ev.text)
    return {"ok": True, "session_id": str(sess.id), "reply": "".join(parts).strip()}


# ── M51-8 个人飞书机器人(Octop 用户自绑 bot 吸收·骨架) ──────────────────────
# 凭证 CRUD 对登录用户开放(每人最多 2 个 bot);回调事件按 bot.owner_user_id
# 路由到该用户会话。真实回调联调待飞书应用凭证(设计 038-16),本骨架含
# 单测(mock 事件载荷路由)。


class PersonalBotIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    app_id: str = Field(min_length=5, max_length=64)
    app_secret: str = Field(min_length=8, max_length=128)
    allowed_plugins: list[str] | None = None


@router.get("/feishu/my-bots")
async def my_bots(
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> dict:
    rows = await session.scalars(
        select(FeishuBot).where(FeishuBot.owner_user_id == str(user.id))
    )
    return {
        "bots": [
            {"id": str(b.id), "name": b.name, "app_id": b.app_id,
             "allowed_plugins": b.allowed_plugins, "enabled": b.enabled}
            for b in rows
        ]
    }


@router.post("/feishu/my-bots", status_code=201)
async def create_my_bot(
    payload: PersonalBotIn,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> dict:
    """绑定个人飞书机器人(≤2 个/用户;凭证 Fernet 加密;回调路由到本人会话)。"""
    mine = (
        await session.scalars(
            select(FeishuBot).where(FeishuBot.owner_user_id == str(user.id))
        )
    ).all()
    if len(mine) >= 2:
        raise HTTPException(status_code=400, detail={"message": "每人至多绑定 2 个机器人"})
    exists = await session.scalar(select(FeishuBot).where(FeishuBot.app_id == payload.app_id))
    if exists is not None:
        raise HTTPException(status_code=409, detail={"message": f"app_id 已被绑定: {payload.app_id}"})
    row = FeishuBot(
        name=payload.name,
        app_id=payload.app_id,
        app_secret_enc=encrypt(payload.app_secret),
        allowed_plugins=payload.allowed_plugins or None,
        enabled=True,
        owner_user_id=str(user.id),
    )
    session.add(row)
    await session.commit()
    return {"id": str(row.id), "name": row.name, "app_id": row.app_id}


@router.delete("/feishu/my-bots/{bot_id}")
async def delete_my_bot(
    bot_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> dict:
    row = await session.get(FeishuBot, bot_id)
    if row is None or row.owner_user_id != str(user.id):
        raise HTTPException(status_code=404, detail={"message": "机器人不存在"})
    await session.delete(row)
    await session.commit()
    return {"ok": True}


def route_personal_event(bot: FeishuBot, event: dict) -> tuple[str, str] | None:
    """个人 bot 事件路由(M51-8 骨架):按 bot 属主 + 事件 open_id 派生稳定会话键。

    返回 (owner_user_id, session_title);真实接入时由飞书回调入口调用,
    以 agent_stream_for_session 在「属主用户 + allowed_plugins[0] 或默认助手」
    会话中执行。骨架阶段被单测覆盖。
    """
    owner = bot.owner_user_id
    if not owner:
        return None  # 平台级 bot 不走个人路由
    open_id = (event.get("event") or {}).get("sender", {}).get("sender_id", {}).get("open_id", "")
    if not open_id:
        return None
    plugin = (bot.allowed_plugins or [None])[0]
    return owner, f"feishu-personal:{open_id}:{plugin or 'default'}"
