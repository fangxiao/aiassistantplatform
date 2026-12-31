"""共享测试基础设施:真实 PostgreSQL 测试库引擎与会话 fixture。

PG 不可达时跳过依赖它的测试(测试不要求常驻基础设施);
NullPool 避免 asyncpg 连接跨事件循环复用(循环绑定)。
"""

from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from agentplatform.core.auth.dependencies import get_current_user
from agentplatform.core.auth.model import User, UserRole  # noqa: F401  表注册进 metadata
from agentplatform.core.auth.service import create_access_token, create_user
from agentplatform.core.db.base import Base
from agentplatform.core.db.session import get_session
from agentplatform.core.interact.model import InteractEvent  # noqa: F401
from agentplatform.core.llm.model import LlmEndpoint  # noqa: F401
from agentplatform.core.agent.trace_model import AgentRoundTrace  # noqa: F401  表注册进 metadata
from agentplatform.core.analytics.model import AnalyticsEvent  # noqa: F401  表注册进 metadata
from agentplatform.core.ops.model import AppConfig, FeedbackEntry  # noqa: F401  表注册进 metadata
from agentplatform.core.points.model import PointsLedgerEntry, UserPointsAccount  # noqa: F401  表注册进 metadata
from agentplatform.core.voice.model import UserVoiceProfile  # noqa: F401  表注册进 metadata
from agentplatform.core.message.model import Message  # noqa: F401
from agentplatform.core.plugin.model import Plugin  # noqa: F401
from agentplatform.core.registry.model import SkillTool  # noqa: F401
from agentplatform.core.session.model import Session as ChatSession  # noqa: F401
from agentplatform.config import settings
from agentplatform.main import app

ADMIN_URL = "postgresql+asyncpg://agentplatform:agentplatform@localhost:5432/agentplatform"
TEST_URL = "postgresql+asyncpg://agentplatform:agentplatform@localhost:5432/agentplatform_test"


async def _ensure_test_db() -> None:
    admin = create_async_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            exists = await conn.scalar(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": "agentplatform_test"},
            )
            if not exists:
                await conn.execute(text('CREATE DATABASE "agentplatform_test"'))
    finally:
        await admin.dispose()
    # 知识库(M12)需要 pgvector 扩展(按库安装);在 test 库上启用
    test_admin = create_async_engine(TEST_URL, isolation_level="AUTOCOMMIT")
    try:
        async with test_admin.connect() as conn:
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    finally:
        await test_admin.dispose()


@pytest.fixture(autouse=True)
def _isolate_dev_settings() -> "object":
    """强制本机开发开关在测试中关闭,隔离开发者 ~/.agentplatform/.env 的污染。

    例如 BROWSER_DEV_ROUTE_ANY=true 会让 BrowserBridge 跨用户回退路由,
    导致 bridge/tunnel 的严格鉴权单测随本机配置飘移。
    """
    settings.browser_dev_route_any = False
    # M24:默认旁路邀请码与限频(专项测试 test_auth_hardening 自行恢复)
    settings.invite_required = False
    # M33(20261010):默认关邮箱强制验证(专项测试 test_email_gate 自行打开)
    settings.email_verification_required = False
    import agentplatform.api.auth_ext as _ax
    import agentplatform.core.auth.ratelimit as _rl

    _orig = {
        m: {k: getattr(m, k) for k in ("allow_ip_auth", "allow_ip_register", "account_locked")}
        for m in (_rl, _ax)
    }
    for m in (_rl, _ax):
        m.allow_ip_auth = lambda ip: True
        m.allow_ip_register = lambda ip: True
        m.account_locked = lambda email: False
    yield
    for m, kv in _orig.items():
        for k, v in kv.items():
            setattr(m, k, v)


@pytest.fixture(scope="session")
async def db_engine():
    try:
        await _ensure_test_db()
    except Exception as exc:  # noqa: BLE001  PG 不可达则跳过整套 DB 测试
        pytest.skip(f"PostgreSQL 不可用,跳过数据库测试: {exc}")
    engine = create_async_engine(TEST_URL, poolclass=NullPool)
    # 建表前集中注册全部模型:此前依赖"恰好有测试模块导入"的传递注册,
    # 任意子集运行(-k/单文件)会漏表(20261021 action_logs/plugin_data 两次踩坑)
    import agentplatform.core.agent.action_log  # noqa: F401
    import agentplatform.core.agent.trace_model  # noqa: F401
    import agentplatform.core.artifacts.model  # noqa: F401
    import agentplatform.core.files.model  # noqa: F401
    import agentplatform.core.storage.service  # noqa: F401(含 plugin_data 模型)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        # 打磨①:混合检索依赖 pg_trgm(contrib 自带;生产由迁移 d6f3a8b21c95 建)
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    # ORM SAEnum 的 PG 枚举:create_all 不自动建;独立事务建(CREATE TYPE
    # 非幂等,用 DO 块幂等化)
    async with engine.begin() as conn2:
        await conn2.execute(text(
            "DO $$ BEGIN CREATE TYPE llm_endpoint_type AS ENUM('chat', 'embedding');"
            " EXCEPTION WHEN duplicate_object THEN NULL; END $$;"
        ))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.fixture
async def session(db_engine) -> AsyncIterator[AsyncSession]:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as s:
        # 每个测试独立数据:清空所有业务表(倒序以满足外键约束)
        for table in reversed(Base.metadata.sorted_tables):
            await s.execute(table.delete())
        await s.commit()
        yield s


@pytest.fixture
async def client(session: AsyncSession) -> AsyncIterator[AsyncClient]:
    """API 测试客户端:get_session 依赖覆盖为测试库会话。

    同时覆盖 get_current_user 固定返回一个 admin 测试用户(层级制下同时满足
    require_admin/require_developer,015 §3),使现有业务 API 测试默认携带
    合法身份;认证本身的 401/注册/登录见 test_auth_api,角色矩阵见
    test_user_roles_api(低权限用例自建身份并切换 override)。
    """
    user = await create_user(session, f"unit-{id(session)}@test.dev", "password123", UserRole.admin)
    await session.commit()
    # 20261022 用户裁决:远程部署默认关闭——单测域打开以覆盖部署链路
    # (默认关闭的行为由 test_plugins_api 钉死)
    from agentplatform.config import settings as _s

    _orig_deploy = _s.plugin_remote_deploy_enabled
    _s.plugin_remote_deploy_enabled = True

    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: user
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
async def auth_token(session: AsyncSession) -> str:
    """创建测试用户,返回合法 JWT(供受保护 API 测试携带)。"""
    import uuid

    user = await create_user(session, f"user-{uuid.uuid4()}@test.dev", "password123")
    await session.commit()
    return create_access_token(str(user.id), user.role.value)


@pytest.fixture
async def auth_headers(auth_token: str) -> dict[str, str]:
    """带 Bearer 的请求头。"""
    return {"Authorization": f"Bearer {auth_token}"}
