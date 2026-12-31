"""M56:跨应用统一积分账本表(user_points_accounts + points_ledger)

支撑各应用（学生端、绘本、导游、英语等）统一的积分赚取、核销兑换、幂等防刷与每日限额。

Revision ID: e5a7c9d14236
Revises: d4f6b8c03125
Create Date: 2026-12-31
"""

import sqlalchemy as sa
from alembic import op

revision = "e5a7c9d14236"
down_revision = "d4f6b8c03125"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_points_accounts",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("balance", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("lifetime_earned", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("balance >= 0", name="ck_user_points_balance_non_negative"),
        sa.PrimaryKeyConstraint("user_id"),
    )

    op.create_table(
        "points_ledger",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("app_id", sa.Text(), nullable=False),
        sa.Column("direction", sa.Text(), nullable=False),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("balance_after", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("meta", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("amount > 0", name="ck_points_ledger_amount_positive"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id",
            "app_id",
            "idempotency_key",
            name="uq_points_ledger_user_app_idem",
        ),
    )
    op.create_index("ix_points_ledger_user_id", "points_ledger", ["user_id"])
    op.create_index("ix_points_ledger_app_id", "points_ledger", ["app_id"])
    op.create_index("ix_points_ledger_event_type", "points_ledger", ["event_type"])
    op.create_index("ix_points_ledger_created_at", "points_ledger", ["created_at"])
    op.create_index(
        "ix_points_ledger_user_app_dir_ts",
        "points_ledger",
        ["user_id", "app_id", "direction", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_points_ledger_user_app_dir_ts", table_name="points_ledger")
    op.drop_index("ix_points_ledger_created_at", table_name="points_ledger")
    op.drop_index("ix_points_ledger_event_type", table_name="points_ledger")
    op.drop_index("ix_points_ledger_app_id", table_name="points_ledger")
    op.drop_index("ix_points_ledger_user_id", table_name="points_ledger")
    op.drop_table("points_ledger")
    op.drop_table("user_points_accounts")
