"""知识库归属 scope 测试(设计 026/ADR 0014,M43 T6)。

助手专属库(owner_kind=plugin,owner_id=插件 name):建库授权、授权链第 5 来源与
跨插件隔离、重部署自动认领、可见性矩阵、配额钳制、官方标记语义。
"""

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.config import settings
from agentplatform.core.auth.model import UserRole
from agentplatform.core.auth.service import create_user
from agentplatform.core.kb.model import KbOwnerKind, KbVisibility
from agentplatform.core.kb.search_tool import resolve_allowed_kb_ids
from agentplatform.core.kb.service import (
    KbError,
    add_document_from_text,
    can_read,
    can_write,
    create_kb,
    list_visible_kbs,
)
from agentplatform.core.plugin.model import Plugin


@pytest.fixture
async def dev_user(session: AsyncSession):
    return await create_user(session, f"scdev-{uuid.uuid4()}@test.dev", "password123", UserRole.developer)


@pytest.fixture
async def normal_user(session: AsyncSession):
    return await create_user(session, f"scu-{uuid.uuid4()}@test.dev", "password123", UserRole.user)


async def _make_plugin(session: AsyncSession, name: str, owner) -> Plugin:
    p = Plugin(name=name, version="1.0.0", manifest={}, owner_id=str(owner.id))
    session.add(p)
    await session.flush()
    return p


class TestCreatePluginKb:
    async def test_author_creates_forced_private(self, session, dev_user) -> None:
        plugin = await _make_plugin(session, "fintech-x", dev_user)
        kb = await create_kb(
            session, name="fintech 语料", slug="fintech_corpus", owner=dev_user,
            owner_kind=KbOwnerKind.plugin, plugin_name=plugin.name,
        )
        assert kb.owner_kind == KbOwnerKind.plugin
        assert kb.owner_id == "fintech-x"  # name 而非 uuid(ADR 0014)
        assert kb.visibility == KbVisibility.private  # 强制 private,不接受声明

    async def test_non_author_rejected(self, session, dev_user, normal_user) -> None:
        await _make_plugin(session, "fintech-y", dev_user)
        with pytest.raises(KbError, match="仅插件作者"):
            await create_kb(
                session, name="偷建", slug="steal", owner=normal_user,
                owner_kind=KbOwnerKind.plugin, plugin_name="fintech-y",
            )

    async def test_unknown_plugin_rejected(self, session, dev_user) -> None:
        with pytest.raises(KbError, match="插件不存在"):
            await create_kb(
                session, name="孤儿", slug="orphan", owner=dev_user,
                owner_kind=KbOwnerKind.plugin, plugin_name="no-such-plugin",
            )


class TestAuthChainFifthSource:
    async def _setup(self, session, dev_user):
        p1 = await _make_plugin(session, "fintech-a", dev_user)
        p2 = await _make_plugin(session, "fintech-b", dev_user)
        kb1 = await create_kb(
            session, name="A 库", slug="plugin_a_corpus", owner=dev_user,
            owner_kind=KbOwnerKind.plugin, plugin_name=p1.name,
        )
        kb2 = await create_kb(
            session, name="B 库", slug="plugin_b_corpus", owner=dev_user,
            owner_kind=KbOwnerKind.plugin, plugin_name=p2.name,
        )
        return p1, p2, kb1, kb2

    async def test_plugin_session_hits_own_kb_only(self, session, dev_user) -> None:
        p1, p2, kb1, kb2 = await self._setup(session, dev_user)
        for plugin in (p1, p2):
            allowed = await resolve_allowed_kb_ids(
                session, mounted_kb_ids=[], plugin_manifest={},
                session_user_id="u-none", plugin_name=plugin.name,
            )
            assert (kb1.id in allowed) == (plugin is p1)
            assert (kb2.id in allowed) == (plugin is p2)

    async def test_no_plugin_no_access(self, session, dev_user, normal_user) -> None:
        _, _, kb1, _ = await self._setup(session, dev_user)
        allowed = await resolve_allowed_kb_ids(
            session, mounted_kb_ids=[], plugin_manifest={},
            session_user_id=str(normal_user.id),
        )
        assert kb1.id not in allowed  # 归属即挂载:无插件上下文=不可见

    async def test_redeploy_claim_by_name(self, session, dev_user) -> None:
        p1, _, kb1, _ = await self._setup(session, dev_user)
        # 重部署:同名插件删旧建新(uuid 变、name 不变)
        old_id = p1.id
        await session.delete(p1)
        await session.flush()
        p1_new = await _make_plugin(session, p1.name, dev_user)
        assert p1_new.id != old_id
        allowed = await resolve_allowed_kb_ids(
            session, mounted_kb_ids=[], plugin_manifest={},
            session_user_id="u-none", plugin_name=p1_new.name,
        )
        assert kb1.id in allowed  # name 挂钩:自动重新认领,零迁移

    async def test_deleted_kb_excluded(self, session, dev_user) -> None:
        p1, _, kb1, _ = await self._setup(session, dev_user)
        kb1.status = "disabled"
        await session.flush()
        allowed = await resolve_allowed_kb_ids(
            session, mounted_kb_ids=[], plugin_manifest={},
            session_user_id="u-none", plugin_name=p1.name,
        )
        assert kb1.id not in allowed  # 防御过滤:下架即时失效


class TestVisibilityMatrix:
    async def test_author_sees_others_dont(self, session, dev_user, normal_user) -> None:
        p = await _make_plugin(session, "fintech-c", dev_user)
        kb = await create_kb(
            session, name="C 库", slug="plugin_c_corpus", owner=dev_user,
            owner_kind=KbOwnerKind.plugin, plugin_name=p.name,
        )
        author_list = await list_visible_kbs(session, str(dev_user.id))
        other_list = await list_visible_kbs(session, str(normal_user.id))
        assert kb.id in {k.id for k in author_list}
        assert kb.id not in {k.id for k in other_list}

    async def test_rw_gates(self, session, dev_user, normal_user) -> None:
        p = await _make_plugin(session, "fintech-d", dev_user)
        kb = await create_kb(
            session, name="D 库", slug="plugin_d_corpus", owner=dev_user,
            owner_kind=KbOwnerKind.plugin, plugin_name=p.name,
        )
        assert await can_write(session, kb, dev_user)
        assert not await can_write(session, kb, normal_user)
        assert await can_read(session, kb, str(dev_user.id), user=dev_user)
        assert not await can_read(session, kb, str(normal_user.id), user=normal_user)


class TestPluginQuota:
    async def test_quota_blocks_excess_docs(self, session, dev_user, monkeypatch) -> None:
        monkeypatch.setattr(settings, "kb_plugin_max_docs", 2)
        p = await _make_plugin(session, "fintech-e", dev_user)
        kb = await create_kb(
            session, name="E 库", slug="plugin_e_corpus", owner=dev_user,
            owner_kind=KbOwnerKind.plugin, plugin_name=p.name,
        )
        for i in range(2):
            await add_document_from_text(
                session, kb, dev_user, title=f"t{i}", content=f"第 {i} 份资料"
            )
        with pytest.raises(KbError, match="配额已满"):
            await add_document_from_text(
                session, kb, dev_user, title="t3", content="超额"
            )

    async def test_user_kb_unaffected_by_quota(self, session, dev_user, monkeypatch) -> None:
        monkeypatch.setattr(settings, "kb_plugin_max_docs", 1)
        kb = await create_kb(session, name="普通库", slug=f"user_kb_{uuid.uuid4().hex[:8]}", owner=dev_user)
        for i in range(3):
            await add_document_from_text(
                session, kb, dev_user, title=f"t{i}", content=f"用户库不受助手配额限制(第 {i} 份)"
            )


class TestUserMountRestriction:
    """20261022 用户裁决:普通用户会话挂载仅限自己的库;public/shared 403。"""

    async def test_user_cannot_mount_public(self, session, dev_user, normal_user) -> None:
        from fastapi import HTTPException

        from agentplatform.api.chat import _validate_mounted_kbs
        from agentplatform.core.kb.service import create_kb

        pub = await create_kb(
            session, name="公共", slug=f"pub_{uuid.uuid4().hex[:8]}",
            owner=dev_user, visibility=KbVisibility.public,
        )
        mine = await create_kb(
            session, name="我的", slug=f"mine_{uuid.uuid4().hex[:8]}", owner=normal_user
        )
        with pytest.raises(HTTPException) as ei:
            await _validate_mounted_kbs(session, [pub.id], normal_user)
        assert ei.value.status_code == 403
        # 自己的 private 可挂
        assert await _validate_mounted_kbs(session, [mine.id], normal_user) == [mine.id]
        # developer 不受限
        assert await _validate_mounted_kbs(session, [pub.id], dev_user) == [pub.id]
