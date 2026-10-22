"""长期记忆服务(M15 P1):用户记忆的增删查(工具与注入共用)。"""

import uuid

from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.config import settings
from agentplatform.core.memory.model import MemoryLayer, UserMemory


async def list_memories(db: AsyncSession, user_id: str, limit: int | None = None) -> list[UserMemory]:
    """用户记忆,新→旧;limit 缺省全部(上限受写入侧控制)。"""
    rows = await db.scalars(
        select(UserMemory)
        .where(UserMemory.user_id == str(user_id))
        .order_by(UserMemory.created_at.desc())
    )
    return list(rows)


async def add_memory(
    db: AsyncSession, user_id: str, content: str, layer: str = "fact"
) -> UserMemory:
    """新增记忆(内容清洗 + 每用户上限;超出时淘汰最旧)。"""
    content = (content or "").strip()
    if not content:
        raise ValueError("记忆内容不能为空")
    if len(content) > 200:
        content = content[:200]
    count = await db.scalar(
        select(func.count()).select_from(UserMemory).where(UserMemory.user_id == str(user_id))
    )
    if (count or 0) >= settings.memory_max_per_user:
        oldest = await db.scalar(
            select(UserMemory)
            .where(UserMemory.user_id == str(user_id))
            .order_by(UserMemory.created_at.asc())
            .limit(1)
        )
        if oldest is not None:
            await db.delete(oldest)
    row = UserMemory(
        user_id=str(user_id), content=content,
        layer=MemoryLayer(layer) if layer in ("fact", "episode") else MemoryLayer.fact,
    )
    db.add(row)
    await db.flush()
    return row


async def remove_memory(db: AsyncSession, user_id: str, memory_id: uuid.UUID) -> bool:
    row = await db.get(UserMemory, memory_id)
    if row is None or row.user_id != str(user_id):
        return False
    await db.delete(row)
    await db.flush()
    return True


async def clear_all(db: AsyncSession, user_id: str) -> int:
    result = await db.execute(
        sa_delete(UserMemory).where(UserMemory.user_id == str(user_id))
    )
    return result.rowcount or 0


async def memories_for_prompt(
    db: AsyncSession, user_id: str, limit: int = 20, query: str | None = None
) -> list[str]:
    """注入 system prompt 的记忆文本(M51-7 分层召回)。

    - fact 层:稳定偏好/事实,注入全量(≤limit);
    - episode 层:事件记忆,有 query 时按相似(ILIKE 关键词)取前 5,
      无 query 取最近 5——稳定记忆打底,事件记忆按需补充。
    """
    from sqlalchemy import and_, desc, or_, select

    from agentplatform.core.memory.model import MemoryLayer, UserMemory

    uid = str(user_id)
    facts = (
        await db.scalars(
            select(UserMemory)
            .where(UserMemory.user_id == uid, UserMemory.layer == MemoryLayer.fact)
            .order_by(desc(UserMemory.created_at))
            .limit(limit)
        )
    ).all()

    ep_stmt = select(UserMemory).where(
        UserMemory.user_id == uid, UserMemory.layer == MemoryLayer.episode
    )
    if query:
        # 无嵌入基础设施:ILIKE 词级匹配(每词 OR),够用且零依赖
        # 中文无空格分词:退化为 2-gram 滑窗(信贷/贷审/审批/批排/排查),英文按词
        words = query.split()
        keywords = []
        if len(words) > 1:
            keywords = [w for w in words if len(w) >= 2][:6]
        else:
            q = query.replace(" ", "")
            keywords = [q[i : i + 2] for i in range(len(q) - 1)][:6]
        if keywords:
            ep_stmt = ep_stmt.where(
                or_(*[UserMemory.content.ilike(f"%{w}%") for w in keywords])
            )
    episodes = (
        await db.scalars(ep_stmt.order_by(desc(UserMemory.created_at)).limit(5))
    ).all()

    out = [r.content for r in facts]
    if episodes:
        out.append("〔近期相关事件〕")
        out.extend(f"- {r.content}" for r in episodes)
    return out
