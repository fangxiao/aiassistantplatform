"""运营中台 ORM 模型:AppConfig(应用热配置/预算限流)与 FeedbackEntry(统一反馈/Bad Case 池)。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, Index, Integer, JSON, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from agentplatform.core.db.base import Base


class AppConfig(Base):
    """按 app_id 维度的热配置、模型档位覆盖与限流/每日预算策略。"""

    __tablename__ = "app_configs"

    app_id: Mapped[str] = mapped_column(Text, primary_key=True)
    # 限流与预算(0 = 不限制)
    rpm_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    daily_token_budget: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 热配置 JSON:可含 model_overrides({fast/default/strong/multimodal}), prompts, flags 等
    config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    updated_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class FeedbackEntry(Base):
    """全平台统一用户反馈与 Bad Case 回流表(👍=1 / 👎=-1)。"""

    __tablename__ = "feedback_entries"
    __table_args__ = (
        Index("ix_feedback_app_rating_ts", "app_id", "rating", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    app_id: Mapped[str] = mapped_column(Text, nullable=False, index=True, default="platform_web")
    distinct_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_id: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    request_id: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    plugin_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    rating: Mapped[int] = mapped_column(Integer, nullable=False)  # 1=点赞, -1=点踩
    category: Mapped[str | None] = mapped_column(Text, nullable=True)  # 如 hallucination/slow/tts/other
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    meta: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC), index=True
    )
