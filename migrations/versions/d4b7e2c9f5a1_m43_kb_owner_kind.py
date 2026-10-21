"""M43:知识库归属 scope(设计 026/ADR 0014)

knowledge_bases.owner_kind(kb_owner_kind 枚举,存量 'user')+ is_official 官方标记 +
(owner_kind, owner_id) 查询索引。plugin 库 owner_id 存插件 name(ADR 0007 全局唯一,
重部署稳定 → 专属库自动重新认领)。

Revision ID: d4b7e2c9f5a1
Revises: e3a7c9f5b8d1
Create Date: 2026-10-21
"""
import sqlalchemy as sa
from alembic import op

revision = "d4b7e2c9f5a1"
down_revision = "e3a7c9f5b8d1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE TYPE kb_owner_kind AS ENUM ('user', 'plugin')")
    op.add_column(
        "knowledge_bases",
        sa.Column(
            "owner_kind",
            sa.Enum("user", "plugin", name="kb_owner_kind"),
            nullable=False,
            server_default="user",
        ),
    )
    op.add_column(
        "knowledge_bases",
        sa.Column("is_official", sa.Boolean(), nullable=False, server_default="false"),
    )
    op.create_index(
        "ix_kbs_owner_kind_owner_id", "knowledge_bases", ["owner_kind", "owner_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_kbs_owner_kind_owner_id", table_name="knowledge_bases")
    op.drop_column("knowledge_bases", "is_official")
    op.drop_column("knowledge_bases", "owner_kind")
    op.execute("DROP TYPE kb_owner_kind")
