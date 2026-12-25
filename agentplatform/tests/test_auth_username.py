"""账号名 + 密码认证 API 测试(SSO 统一账号中心扩展)。"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.auth.model import User
from agentplatform.core.auth.oauth_model import UserIdentity
from agentplatform.core.db.session import get_session
from agentplatform.main import app


@pytest.fixture
async def raw_client(session: AsyncSession) -> AsyncIterator[AsyncClient]:
    """仅覆盖 DB 会话、不干预鉴权的客户端(鉴权走真实 JWT)。"""
    app.dependency_overrides[get_session] = lambda: session
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


REGISTER = {"username": "Stu_001", "password": "password123", "nickname": "小明"}
LOGIN = {"username": "stu_001", "password": "password123"}


class TestUsernameRegister:
    async def test_register_creates_user_and_identity(
        self, raw_client: AsyncClient, session: AsyncSession
    ) -> None:
        resp = await raw_client.post("/api/auth/username/register", json=REGISTER)
        assert resp.status_code == 201
        body = resp.json()
        assert body["email"] == "stu_001@local.ailearning.top"
        assert body["role"] == "user"
        assert body["email_verified"] is True
        assert "password_hash" not in body

        identity = await session.scalar(
            select(UserIdentity).where(
                UserIdentity.provider == "username",
                UserIdentity.provider_uid == "stu_001",
            )
        )
        assert identity is not None
        assert str(identity.user_id) == body["id"]

        user = await session.get(User, identity.user_id)
        assert user is not None
        assert user.nickname == "小明"

    async def test_register_duplicate_case_insensitive_409(
        self, raw_client: AsyncClient
    ) -> None:
        r1 = await raw_client.post("/api/auth/username/register", json=REGISTER)
        assert r1.status_code == 201
        r2 = await raw_client.post(
            "/api/auth/username/register",
            json={"username": "STU_001", "password": "password123"},
        )
        assert r2.status_code == 409
        assert r2.json()["error"]["code"] == "username_exists"

    async def test_register_invalid_username_422(self, raw_client: AsyncClient) -> None:
        resp = await raw_client.post(
            "/api/auth/username/register",
            json={"username": "ab!", "password": "password123"},
        )
        assert resp.status_code == 422
        assert resp.json()["error"]["code"] == "invalid_username"

    async def test_register_short_password_422(self, raw_client: AsyncClient) -> None:
        resp = await raw_client.post(
            "/api/auth/username/register",
            json={"username": "good_user", "password": "123"},
        )
        assert resp.status_code == 422


class TestUsernameLogin:
    async def test_login_and_me_success(self, raw_client: AsyncClient) -> None:
        reg = await raw_client.post("/api/auth/username/register", json=REGISTER)
        assert reg.status_code == 201

        login = await raw_client.post("/api/auth/username/login", json=LOGIN)
        assert login.status_code == 200
        body = login.json()
        assert body["token"]
        assert body["user"]["id"] == reg.json()["id"]
        assert "refresh_token" in login.cookies

        me = await raw_client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {body['token']}"}
        )
        assert me.status_code == 200
        assert me.json()["id"] == reg.json()["id"]

    async def test_login_wrong_password_401(self, raw_client: AsyncClient) -> None:
        await raw_client.post("/api/auth/username/register", json=REGISTER)
        resp = await raw_client.post(
            "/api/auth/username/login", json={**LOGIN, "password": "wrong"}
        )
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "unauthorized"

    async def test_login_unknown_username_401(self, raw_client: AsyncClient) -> None:
        resp = await raw_client.post(
            "/api/auth/username/login",
            json={"username": "nobody_here", "password": "password123"},
        )
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "unauthorized"

    async def test_login_disabled_user_401(
        self, raw_client: AsyncClient, session: AsyncSession
    ) -> None:
        reg = await raw_client.post("/api/auth/username/register", json=REGISTER)
        identity = await session.scalar(
            select(UserIdentity).where(
                UserIdentity.provider == "username",
                UserIdentity.provider_uid == "stu_001",
            )
        )
        assert identity is not None
        user = await session.get(User, identity.user_id)
        assert user is not None
        user.disabled_at = datetime.now(UTC)
        await session.commit()

        resp = await raw_client.post("/api/auth/username/login", json=LOGIN)
        assert resp.status_code == 401
        assert reg.status_code == 201
