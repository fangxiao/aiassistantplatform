"""M51-8:飞书个人机器人(feishu_bots.owner_user_id,null=平台级)。

Revision ID: c3e8a1f5d7b2
Revises: b9d4f7a2c6e8
Create Date: 2026-10-22
"""
import sqlalchemy as sa
from alembic import op

revision = "c3e8a1f5d7b2"
down_revision = "b9d4f7a2c6e8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("feishu_bots", sa.Column("owner_user_id", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("feishu_bots", "owner_user_id")
