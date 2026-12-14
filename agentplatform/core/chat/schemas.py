"""对话 API 模型(设计 005 §4)。"""

import uuid
from datetime import datetime

from pydantic import BaseModel, Field, ConfigDict


class CreateSession(BaseModel):
    plugin_id: uuid.UUID | None = None
    mounted_kb_ids: list[uuid.UUID] = []  # 会话挂载知识库(M12,设计 008 §4.2)


class SessionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    model_override: str | None = None  # 会话级模型(T18.19)

    id: uuid.UUID
    plugin_id: uuid.UUID | None = None
    title: str | None = None
    mounted_kb_ids: list[uuid.UUID] = []
    created_at: datetime
    updated_at: datetime


class UpdateSession(BaseModel):
    title: str | None = None
    mounted_kb_ids: list[uuid.UUID] | None = None  # None=不修改;[] =清空挂载
    model_override: str | None = None  # 会话级模型切换(T18.19);model_override_clear=True 恢复默认
    model_override_clear: bool = False


class SendMessage(BaseModel):
    content: str
    # 多模态输入(设计 012):data:image/* dataURL,最多 4 张、单张 ≤5MB
    images: list[str] = Field(default_factory=list, max_length=4)
    # 多模态音频输入:data:audio/* dataURL 或 /api/files/raw 服务端音频 URL,最多 2 段、单段 ≤10MB
    audios: list[str] = Field(default_factory=list, max_length=2)
    # 单文档即问(打磨⑥):/api/files/raw 服务端 URL,最多 2 个(临时解析,不入库)
    docs: list[str] = Field(default_factory=list, max_length=2)


class MessageOut(BaseModel):
    id: uuid.UUID
    role: str
    text: str
    blocks: list[dict] | None = None
    created_at: datetime

