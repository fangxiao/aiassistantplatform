"""跨应用统一积分账本 ORM 模型（M56）。

- user_points_accounts: 用户积分账户汇总表（balance >= 0，行级锁更新）
- points_ledger:        不可变积分流水账本（(user_id, app_id, idempotency_key) 唯一防重）
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    JSON,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from agentplatform.core.db.base import Base


class UserPointsAccount(Base):
    """用户积分总账户（跨应用共用）。"""

    __tablename__ = "user_points_accounts"
    __table_args__ = (
        CheckConstraint("balance >= 0", name="ck_user_points_balance_non_negative"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    balance: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lifetime_earned: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class PointsLedgerEntry(Base):
    """积分发放/核销不可变流水。"""

    __tablename__ = "points_ledger"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_points_ledger_amount_positive"),
        UniqueConstraint(
            "user_id",
            "app_id",
            "idempotency_key",
            name="uq_points_ledger_user_app_idem",
        ),
        Index("ix_points_ledger_user_app_dir_ts", "user_id", "app_id", "direction", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    app_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    # earn | redeem
    direction: Mapped[str] = mapped_column(Text, nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    # 兑换时的份数（earn 固定为 1）
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    balance_after: Mapped[int] = mapped_column(Integer, nullable=False)
    # 业务事件或奖励类型，如 arcade_clear / extra_ai_quota
    event_type: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    meta: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC), index=True
    )
