"""M42:工具载荷卸载——skill_tools.result_digest(设计 024 §7/ADR 0012)

可选结果语义说明列:工具结果被压缩时进信封头行,帮模型理解截断内容的结构与补救方式。
插件 plugin.yaml 可选声明;存量行为 NULL(走通用头行),无需回填。

Revision ID: e3a7c9f5b8d1
Revises: a1b2c3d4e5f6
Create Date: 2026-10-21
"""
import sqlalchemy as sa
from alembic import op

revision = "e3a7c9f5b8d1"
down_revision = "a1b2c3d4e5f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("skill_tools", sa.Column("result_digest", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("skill_tools", "result_digest")
