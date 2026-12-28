"""用户个人音色库 ORM 模型: UserVoiceProfile。

音频本体保存在持久化文件目录 (~/.agentplatform/voice_clones/<user_id>/<id>.wav),
DB 仅保存元数据、归属 user_id、默认风格、授权时间与 sha256。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import Boolean, DateTime, Index, Integer, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from agentplatform.core.db.base import Base


class UserVoiceProfile(Base):
    """用户个人克隆音色档案（跨应用复用：AI 导游、绘本、其他 App）。"""

    __tablename__ = "user_voice_profiles"
    __table_args__ = (
        Index("ix_voice_profiles_user_default", "user_id", "is_default"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    # 相对 ~/.agentplatform/ 的路径，例如 voice_clones/<user_id>/<profile_id>.wav
    file_path: Mapped[str] = mapped_column(Text, nullable=False)
    mime_type: Mapped[str] = mapped_column(Text, nullable=False, default="audio/wav")
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sha256: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    default_style: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    consent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC), index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )
