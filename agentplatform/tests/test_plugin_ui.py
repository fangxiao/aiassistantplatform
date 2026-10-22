"""插件自定义渲染器测试(设计 028/Octop 吸收②,M45)。

ui_files 落盘与越界拒止、UI 资产端点(可见性/路径清洗/MIME 白名单)。
"""

import uuid
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.auth.model import UserRole
from agentplatform.core.auth.service import create_user
from agentplatform.core.plugin.errors import PluginValidationError
from agentplatform.core.plugin.loader import _write_plugin_ui_files
from agentplatform.core.plugin.manifest import UiFile
from agentplatform.core.plugin.model import Plugin, PluginReviewStatus, PluginStatus


def _root(name: str) -> Path:
    return Path.home() / ".agentplatform" / "installed_plugins" / name


class TestUiFilesWrite:
    def test_write_and_traversal_guard(self) -> None:
        name = f"ui-e2e-{uuid.uuid4().hex[:6]}"
        _write_plugin_ui_files(
            name,
            [UiFile(path="ui/dist/index.js", content="export default {}")],
        )
        target = _root(name) / "ui" / "dist" / "index.js"
        assert target.read_text(encoding="utf-8") == "export default {}"
        # 越界拒止
        with pytest.raises(PluginValidationError, match="越界"):
            _write_plugin_ui_files(
                name, [UiFile(path="../../evil.js", content="x")]
            )

    def test_empty_noop(self) -> None:
        _write_plugin_ui_files(f"ui-noop-{uuid.uuid4().hex[:6]}", [])


class TestUiAssetEndpoint:
    async def _setup_plugin(self, session: AsyncSession) -> Plugin:
        name = f"ui-api-{uuid.uuid4().hex[:6]}"
        _write_plugin_ui_files(
            name,
            [
                UiFile(path="ui/dist/index.js", content="export default {}"),
                UiFile(path="ui/dist/manifest.json", content='{"renderers": []}'),
            ],
        )
        p = Plugin(
            name=name,
            version="1.0.0",
            manifest={"name": name, "version": "1.0.0", "ui": {"entry": "ui/dist/index.js"}},
            status=PluginStatus.active,
            review_status=PluginReviewStatus.approved,
        )
        session.add(p)
        await session.commit()
        return p

    async def test_serve_js_and_json(self, session: AsyncSession) -> None:
        from agentplatform.api.plugins import plugin_ui_asset

        user = await create_user(session, f"uiu-{uuid.uuid4()}@t.dev", "password123", UserRole.user)
        p = await self._setup_plugin(session)
        r = await plugin_ui_asset(p.name, "ui/dist/index.js", session, user)
        assert r.media_type == "text/javascript"
        r2 = await plugin_ui_asset(p.name, "ui/dist/manifest.json", session, user)
        assert r2.media_type == "application/json"

    async def test_traversal_and_mime_guard(self, session: AsyncSession) -> None:
        from fastapi import HTTPException

        from agentplatform.api.plugins import plugin_ui_asset

        user = await create_user(session, f"uiu2-{uuid.uuid4()}@t.dev", "password123", UserRole.user)
        p = await self._setup_plugin(session)
        with pytest.raises(HTTPException) as ei:
            await plugin_ui_asset(p.name, "../../../etc/passwd", session, user)
        assert ei.value.status_code == 404
        with pytest.raises(HTTPException):
            await plugin_ui_asset(p.name, "tools/impl.py", session, user)  # MIME 白名单外

    async def test_unknown_plugin_404(self, session: AsyncSession) -> None:
        from fastapi import HTTPException

        from agentplatform.api.plugins import plugin_ui_asset

        user = await create_user(session, f"uiu3-{uuid.uuid4()}@t.dev", "password123", UserRole.user)
        with pytest.raises(HTTPException) as ei:
            await plugin_ui_asset(f"nope-{uuid.uuid4().hex[:6]}", "ui/dist/index.js", session, user)
        assert ei.value.status_code == 404


class TestExportTemplate:
    """M48/设计 036:发布快照导出(owner 可导,载荷可重部署)。"""

    async def test_owner_export_returns_manifest(self, session: AsyncSession) -> None:
        from agentplatform.api.plugins import export_plugin
        from agentplatform.core.plugin.model import Plugin, PluginReviewStatus

        dev = await create_user(session, f"exp-{uuid.uuid4()}@t.dev", "password123", UserRole.developer)
        p = Plugin(name=f"exp-{uuid.uuid4().hex[:6]}", version="1.0.0",
                   manifest={"name": "x", "version": "1.0.0"}, owner_id=str(dev.id),
                   review_status=PluginReviewStatus.approved)
        session.add(p)
        await session.commit()
        out = await export_plugin(p.id, session, dev)
        assert out.get("name") == "x"
