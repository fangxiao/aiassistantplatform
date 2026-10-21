"""插件数据存储表(M34):平台域无关存储原语,按 插件/用户/集合 隔离。"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from agentplatform.core.db.base import Base


class PluginData(Base):
    """一条插件文档。字段结构由各插件在 data(jsonb) 内自定义——平台不感知领域。

    user_id NULL = 插件全局文档(设计 030/hub 1014):全插件共享的公共基线,
    与用户态隔离(NULL 语义显式,不用哨兵值污染按 user 的审计/清理)。
    """

    __tablename__ = "plugin_data"
    __table_args__ = (
        UniqueConstraint("plugin_name", "user_id", "collection", "doc_id", name="uq_plugin_data_doc"),
        # 插件全局维度唯一(user_id IS NULL 行;partial index 两方言分别声明)
        Index(
            "uq_plugin_data_global",
            "plugin_name",
            "collection",
            "doc_id",
            unique=True,
            sqlite_where=text("user_id IS NULL"),
            postgresql_where=text("user_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    plugin_name: Mapped[str] = mapped_column(Text, nullable=False)
    user_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    collection: Mapped[str] = mapped_column(Text, nullable=False)
    doc_id: Mapped[str] = mapped_column(Text, nullable=False)
    data: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
