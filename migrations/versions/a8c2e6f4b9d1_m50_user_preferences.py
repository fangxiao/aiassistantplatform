"""M50:用户偏好(设计 039 工作台定制)——users.preferences JSONB。

cards 显隐排序 + 快捷区(常用助手/自定义指令)+ 插件卡开关;读取端宽容。

Revision ID: a8c2e6f4b9d1
Revises: f7a3d8e2c5b4
Create Date: 2026-10-22
"""
import sqlalchemy as sa
from alembic import op

revision = "a8c2e6f4b9d1"
down_revision = "f7a3d8e2c5b4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("preferences", sa.JSON().with_variant(sa.dialects.postgresql.JSONB(), "postgresql"), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "preferences")
