"""M54:运营与稳定性中台表(app_configs + feedback_entries)

支撑按 app_id 维度的热配置/限流/每日预算熔断，以及统一用户反馈与 Bad Case 池。

Revision ID: c3e5a7b92014
Revises: b2d4f6a81012
Create Date: 2026-12-18
"""

import sqlalchemy as sa
from alembic import op

revision = "c3e5a7b92014"
down_revision = "b2d4f6a81012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "app_configs",
        sa.Column("app_id", sa.Text(), nullable=False),
        sa.Column("rpm_limit", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("daily_token_budget", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("config", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("updated_by", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("app_id"),
    )

    op.create_table(
        "feedback_entries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("app_id", sa.Text(), nullable=False),
        sa.Column("distinct_id", sa.Text(), nullable=True),
        sa.Column("user_id", sa.Text(), nullable=True),
        sa.Column("request_id", sa.Text(), nullable=True),
        sa.Column("session_id", sa.Text(), nullable=True),
        sa.Column("plugin_id", sa.Text(), nullable=True),
        sa.Column("rating", sa.Integer(), nullable=False),
        sa.Column("category", sa.Text(), nullable=True),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("input_excerpt", sa.Text(), nullable=True),
        sa.Column("output_excerpt", sa.Text(), nullable=True),
        sa.Column("meta", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_feedback_entries_app_id", "feedback_entries", ["app_id"])
    op.create_index("ix_feedback_entries_user_id", "feedback_entries", ["user_id"])
    op.create_index("ix_feedback_entries_request_id", "feedback_entries", ["request_id"])
    op.create_index("ix_feedback_entries_created_at", "feedback_entries", ["created_at"])
    op.create_index(
        "ix_feedback_app_rating_ts",
        "feedback_entries",
        ["app_id", "rating", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_feedback_app_rating_ts", table_name="feedback_entries")
    op.drop_index("ix_feedback_entries_created_at", table_name="feedback_entries")
    op.drop_index("ix_feedback_entries_request_id", table_name="feedback_entries")
    op.drop_index("ix_feedback_entries_user_id", table_name="feedback_entries")
    op.drop_index("ix_feedback_entries_app_id", table_name="feedback_entries")
    op.drop_table("feedback_entries")
    op.drop_table("app_configs")
