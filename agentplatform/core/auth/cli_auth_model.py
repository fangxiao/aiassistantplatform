"""CLI 浏览器授权码模型(设计 039 / 需求 019)。

授权码一次性、10 分钟有效、sha256 落库;换令牌端点校验
未用 + 未过期 + state 匹配 + 用户未禁用(dependencies 层)。
"""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import DateTime, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from agentplatform.core.db.base import Base

CODE_TTL = timedelta(minutes=10)
CODE_PREFIX = "ca_"


class CliAuthCode(Base):
    __tablename__ = "cli_auth_codes"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    code_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True, index=True)
    state: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    cli_label: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_ip: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )

    @staticmethod
    def new_expiry() -> datetime:
        return datetime.now(UTC) + CODE_TTL
