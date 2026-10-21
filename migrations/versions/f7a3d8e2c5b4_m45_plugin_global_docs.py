"""M45:插件全局文档维度(设计 030/hub 20261021-1014)

plugin_data.user_id 置 nullable(NULL=插件全局共享基线,与用户态隔离);
补 partial unique index(user_id IS NULL 时 plugin+collection+doc_id 唯一)。

Revision ID: f7a3d8e2c5b4
Revises: d4b7e2c9f5a1
Create Date: 2026-10-21
"""
import sqlalchemy as sa
from alembic import op

revision = "f7a3d8e2c5b4"
down_revision = "d4b7e2c9f5a1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("plugin_data", "user_id", nullable=True)
    op.create_index(
        "uq_plugin_data_global",
        "plugin_data",
        ["plugin_name", "collection", "doc_id"],
        unique=True,
        postgresql_where=sa.text("user_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_plugin_data_global", table_name="plugin_data")
    op.execute("DELETE FROM plugin_data WHERE user_id IS NULL")
    op.alter_column("plugin_data", "user_id", nullable=False)
