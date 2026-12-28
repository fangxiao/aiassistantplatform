"""M55:用户个人音色库表(user_voice_profiles)

支撑跨应用复用的克隆音色元数据管理；音频本体存 ~/.agentplatform/voice_clones/。

Revision ID: d4f6b8c03125
Revises: c3e5a7b92014
Create Date: 2026-12-28
"""

import sqlalchemy as sa
from alembic import op

revision = "d4f6b8c03125"
down_revision = "c3e5a7b92014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_voice_profiles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("file_path", sa.Text(), nullable=False),
        sa.Column("mime_type", sa.Text(), nullable=False, server_default="audio/wav"),
        sa.Column("size_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("default_style", sa.Text(), nullable=True),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("consent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_user_voice_profiles_user_id", "user_voice_profiles", ["user_id"])
    op.create_index("ix_user_voice_profiles_sha256", "user_voice_profiles", ["sha256"])
    op.create_index("ix_user_voice_profiles_created_at", "user_voice_profiles", ["created_at"])
    op.create_index(
        "ix_voice_profiles_user_default",
        "user_voice_profiles",
        ["user_id", "is_default"],
    )


def downgrade() -> None:
    op.drop_index("ix_voice_profiles_user_default", table_name="user_voice_profiles")
    op.drop_index("ix_user_voice_profiles_created_at", table_name="user_voice_profiles")
    op.drop_index("ix_user_voice_profiles_sha256", table_name="user_voice_profiles")
    op.drop_index("ix_user_voice_profiles_user_id", table_name="user_voice_profiles")
    op.drop_table("user_voice_profiles")
