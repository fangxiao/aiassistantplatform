"""用户长期记忆 ORM(M15 P1,设计对标豆包类产品的记忆系统)。

agent 经 tool:memory 写入用户偏好/事实;会话组装时注入 system prompt。
"""

import uuid
from datetime import UTC, datetime
from enum import Enum as PyEnum

from sqlalchemy import DateTime, Enum as SAEnum, Index, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from agentplatform.core.db.base import Base


class MemoryLayer(str, PyEnum):
    """记忆分层(M51-7/Octop hierarchical memory 吸收):

    - fact:稳定事实/偏好(默认;注入全量)
    - episode:事件性记忆(带时间;按相关检索,注入配额)
    """

    fact = "fact"
    episode = "episode"


class UserMemory(Base):
    """一条用户记忆(内容短文本;按 user_id 隔离;LLM 通过工具增删查)。"""

    __tablename__ = "user_memories"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)  # 一句话事实/偏好
    layer: Mapped[MemoryLayer] = mapped_column(
        SAEnum(MemoryLayer, name="memory_layer"),
        nullable=False,
        default=MemoryLayer.fact,
        server_default="fact",
    )
    # Python 端微秒时间戳:同秒批量插入时保证"新→旧"排序稳定
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
    )


Index("ix_user_memories_user", UserMemory.user_id)
