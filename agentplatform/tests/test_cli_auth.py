"""CLI 浏览器授权测试(019/设计 039):签发/换发/复用/过期/角色闸/CLI 工具函数。

本模块 autouse 去掉 conftest 的 get_current_user→admin 覆盖,
使 Bearer 令牌与角色语义真实生效(认证矩阵本文件自证)。
"""

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from agentplatform.main import app
from agentplatform.core.auth.cli_auth_model import CODE_TTL, CliAuthCode
from agentplatform.core.auth.dependencies import get_current_user
from agentplatform.core.auth.model import User
from agentplatform.core.auth.service import create_user

PREFIX = "/api/auth"


@pytest.fixture(autouse=True)
async def _real_auth(client):
    """弹出 admin 固定身份覆盖;结束时恢复,不污染其他测试模块。"""
    override = app.dependency_overrides.pop(get_current_user, None)
    yield
    if override is not None:
        app.dependency_overrides[get_current_user] = override


async def _make_user(email: str, role: str, session) -> User:
    u = await create_user(session, email, "password123")
    if role != "user":
        u.role = role
        await session.commit()
    return u


async def _login(client, email: str) -> str:
    resp = await client.post(f"{PREFIX}/login", json={"email": email, "password": "password123"})
    return resp.json()["token"]


async def _issue_code(client, token: str, state: str = "st-123"):
    return await client.post(
        f"{PREFIX}/cli/codes", json={"state": state}, headers={"Authorization": f"Bearer {token}"}
    )


class TestCliCodeIssue:
    async def test_developer_can_issue(self, client, session):
        await _make_user("cli-dev@test.dev", "developer", session)
        token = await _login(client, "cli-dev@test.dev")
        resp = await _issue_code(client, token)
        assert resp.status_code in (200, 201)
        code = resp.json()["code"]
        assert code.startswith("ca_")

    async def test_admin_passes_hierarchy(self, client, session):
        await _make_user("cli-admin@test.dev", "admin", session)
        token = await _login(client, "cli-admin@test.dev")
        resp = await _issue_code(client, token)
        assert resp.status_code in (200, 201)

    async def test_plain_user_403(self, client, session):
        await _make_user("cli-plain@test.dev", "user", session)
        token = await _login(client, "cli-plain@test.dev")
        resp = await _issue_code(client, token)
        assert resp.status_code == 403

    async def test_anonymous_401(self, client):
        resp = await client.post(f"{PREFIX}/cli/codes", json={"state": "s"})
        assert resp.status_code == 401


class TestCliTokenExchange:
    async def test_happy_path(self, client, session):
        await _make_user("cli-ex@test.dev", "developer", session)
        token = await _login(client, "cli-ex@test.dev")
        code = (await _issue_code(client, token, state="st-a")).json()["code"]
        resp = await client.post(f"{PREFIX}/cli/token", json={"code": code, "state": "st-a"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["token"] and body["token_type"] == "bearer"
        me = await client.get(f"{PREFIX}/me", headers={"Authorization": f"Bearer {body['token']}"})
        assert me.status_code == 200

    async def test_code_single_use(self, client, session):
        await _make_user("cli-reuse@test.dev", "developer", session)
        token = await _login(client, "cli-reuse@test.dev")
        code = (await _issue_code(client, token, state="st-b")).json()["code"]
        first = await client.post(f"{PREFIX}/cli/token", json={"code": code, "state": "st-b"})
        assert first.status_code == 200
        second = await client.post(f"{PREFIX}/cli/token", json={"code": code, "state": "st-b"})
        assert second.status_code == 400

    async def test_state_mismatch_rejected(self, client, session):
        await _make_user("cli-mis@test.dev", "developer", session)
        token = await _login(client, "cli-mis@test.dev")
        code = (await _issue_code(client, token, state="right")).json()["code"]
        resp = await client.post(f"{PREFIX}/cli/token", json={"code": code, "state": "wrong"})
        assert resp.status_code == 400

    async def test_expired_code_rejected(self, client, session):
        u = await _make_user("cli-exp@test.dev", "developer", session)
        stale = CliAuthCode(
            code_hash=hashlib.sha256(b"ca_stale").hexdigest(),
            state="st-old",
            user_id=u.id,
            expires_at=datetime.now(UTC) - timedelta(minutes=1),
        )
        session.add(stale)
        await session.commit()
        resp = await client.post(f"{PREFIX}/cli/token", json={"code": "ca_stale", "state": "st-old"})
        assert resp.status_code == 400

    async def test_disabled_user_exchange_403(self, client, session):
        from agentplatform.api.auth_ext import _hash_token

        u = await _make_user("cli-dis@test.dev", "developer", session)
        code = "ca_disabled_user"
        session.add(
            CliAuthCode(
                code_hash=_hash_token(code),
                state="st-d",
                user_id=u.id,
                expires_at=datetime.now(UTC) + CODE_TTL,
            )
        )
        u.disabled_at = datetime.now(UTC)
        await session.commit()
        resp = await client.post(f"{PREFIX}/cli/token", json={"code": code, "state": "st-d"})
        assert resp.status_code == 403


class TestCliHelpers:
    async def test_derive_web_url(self):
        from agentplatform.cli.auth import derive_web_url

        assert derive_web_url("http://localhost:8000") == "http://localhost:3000"
        assert derive_web_url("https://ai-api.example.com") == "https://ai-web.example.com"
        assert derive_web_url("http://api.example.com", explicit="http://w:1/") == "http://w:1"
        assert derive_web_url("http://other.example.com") == "http://other.example.com"
