"""M51-7:记忆分层(user_memories.layer 枚举,存量='fact')。

Revision ID: b9d4f7a2c6e8
Revises: a8c2e6f4b9d1
Create Date: 2026-10-22
"""
import sqlalchemy as sa
from alembic import op

revision = "b9d4f7a2c6e8"
down_revision = "a8c2e6f4b9d1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE TYPE memory_layer AS ENUM ('fact', 'episode')")
    op.add_column(
        "user_memories",
        sa.Column("layer", sa.Enum("fact", "episode", name="memory_layer"),
                  nullable=False, server_default="fact"),
    )


def downgrade() -> None:
    op.drop_column("user_memories", "layer")
    op.execute("DROP TYPE memory_layer")
