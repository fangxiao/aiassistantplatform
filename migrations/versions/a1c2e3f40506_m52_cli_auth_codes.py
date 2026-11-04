"""M52:CLI 浏览器授权码表(设计 039 / 需求 019)

cli_auth_codes:一次性授权码(sha256 落库)+ state 绑定 + 10min TTL。

Revision ID: a1c2e3f40506
Revises: c3e8a1f5d7b2
Create Date: 2026-10-30
"""
import sqlalchemy as sa
from alembic import op

revision = "a1c2e3f40506"
down_revision = "c3e8a1f5d7b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "cli_auth_codes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("code_hash", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("cli_label", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_ip", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code_hash"),
    )
    op.create_index("ix_cli_auth_codes_code_hash", "cli_auth_codes", ["code_hash"])
    op.create_index("ix_cli_auth_codes_state", "cli_auth_codes", ["state"])
    op.create_index("ix_cli_auth_codes_user_id", "cli_auth_codes", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_cli_auth_codes_user_id", table_name="cli_auth_codes")
    op.drop_index("ix_cli_auth_codes_state", table_name="cli_auth_codes")
    op.drop_index("ix_cli_auth_codes_code_hash", table_name="cli_auth_codes")
    op.drop_table("cli_auth_codes")
