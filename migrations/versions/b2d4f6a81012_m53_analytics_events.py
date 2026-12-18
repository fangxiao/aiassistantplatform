"""M53:统一用户行为事件表(analytics_events)

支撑多垂直应用(AI Learning Hub/学生工作台/AI导游/AI造型/白泽)与平台插件的
激活率、D1/D3/D7 留存、转化漏斗与 Token 成本归因。

Revision ID: b2d4f6a81012
Revises: a1c2e3f40506
Create Date: 2026-12-18
"""

import sqlalchemy as sa
from alembic import op

revision = "b2d4f6a81012"
down_revision = "a1c2e3f40506"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analytics_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("app_id", sa.Text(), nullable=False),
        sa.Column("distinct_id", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=True),
        sa.Column("session_id", sa.Text(), nullable=True),
        sa.Column("event_name", sa.Text(), nullable=False),
        sa.Column("plugin_id", sa.Text(), nullable=True),
        sa.Column("source", sa.Text(), nullable=False, server_default="web"),
        sa.Column("props", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_analytics_events_app_id", "analytics_events", ["app_id"])
    op.create_index("ix_analytics_events_distinct_id", "analytics_events", ["distinct_id"])
    op.create_index("ix_analytics_events_user_id", "analytics_events", ["user_id"])
    op.create_index("ix_analytics_events_event_name", "analytics_events", ["event_name"])
    op.create_index("ix_analytics_events_plugin_id", "analytics_events", ["plugin_id"])
    op.create_index("ix_analytics_events_created_at", "analytics_events", ["created_at"])
    op.create_index(
        "ix_analytics_events_app_event_ts",
        "analytics_events",
        ["app_id", "event_name", "created_at"],
    )
    op.create_index(
        "ix_analytics_events_app_distinct_ts",
        "analytics_events",
        ["app_id", "distinct_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_analytics_events_app_distinct_ts", table_name="analytics_events")
    op.drop_index("ix_analytics_events_app_event_ts", table_name="analytics_events")
    op.drop_index("ix_analytics_events_created_at", table_name="analytics_events")
    op.drop_index("ix_analytics_events_plugin_id", table_name="analytics_events")
    op.drop_index("ix_analytics_events_event_name", table_name="analytics_events")
    op.drop_index("ix_analytics_events_user_id", table_name="analytics_events")
    op.drop_index("ix_analytics_events_distinct_id", table_name="analytics_events")
    op.drop_index("ix_analytics_events_app_id", table_name="analytics_events")
    op.drop_table("analytics_events")
