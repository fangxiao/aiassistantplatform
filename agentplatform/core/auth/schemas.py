"""认证 API 请求/响应模型(设计 005 §2)。

响应不含 password_hash;错误走统一 {error: {code, message}} 信封。
"""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from agentplatform.core.auth.model import UserRole

# 邮箱不做强格式校验(MVP 不引入 email-validator),仅按长度/必填约束。


class RegisterRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=6)
    role: UserRole = UserRole.user
    invite_code: str = ""  # M24 邀请码制(必填)
    web_base: str = ""  # M33:前端 origin(验证邮件链接跟随访问环境)


class LoginRequest(BaseModel):
    email: str
    password: str
    web_base: str = ""  # M33:被拦补发时链接跟随访问环境


class UsernameRegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=6)
    nickname: str | None = Field(default=None, max_length=64)


class UsernameLoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str


class UserOut(BaseModel):
    """用户对外视图(不含密码哈希)。"""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    role: UserRole
    created_at: datetime
    email_verified: bool = False  # M24 P2:User.email_verified 属性派生
    personas: list[str] = []  # M37:角色画像(多选)  # M24 P2:User.email_verified 属性派生


class TokenOut(BaseModel):
    token: str
    user: UserOut