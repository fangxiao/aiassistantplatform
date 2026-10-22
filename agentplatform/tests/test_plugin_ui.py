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


class TestPersonalSpace:
    """M48.5/设计 037 一期:保存文档/配额/空间用量。"""

    async def test_save_and_space(self, session: AsyncSession) -> None:
        from agentplatform.api.files import my_space, save_message_as_doc, SaveMessageIn
        from agentplatform.core.message.model import Message, MessageRole
        from agentplatform.core.session.model import Session

        u = await create_user(session, f"sp-{uuid.uuid4()}@t.dev", "p", UserRole.user)
        s = Session(user_id=str(u.id), title="空间测试")
        session.add(s)
        await session.flush()
        m = Message(session_id=s.id, role=MessageRole.assistant,
                    blocks=[{"type": "markdown", "data": {"text": "# 方案\n正文内容……"}}])
        session.add(m)
        await session.commit()

        out = await save_message_as_doc(SaveMessageIn(session_id=s.id, message_id=m.id), session, u)
        assert out["ok"] and out["filename"].endswith(".md")
        from pathlib import Path

        assert Path(out["path"]).read_text(encoding="utf-8").startswith("# 方案")

        space = await my_space(session, u)
        assert space["quota_bytes"] == 200 * 1024 * 1024
        assert any(g["kind"] == "doc" for g in space["generated"])

    async def test_quota_rejected(self, session: AsyncSession, monkeypatch) -> None:
        from agentplatform.api.files import SaveMessageIn, save_message_as_doc
        from agentplatform.config import settings as _st
        from agentplatform.core.message.model import Message, MessageRole
        from agentplatform.core.session.model import Session

        monkeypatch.setattr(_st, "storage_quota_mb", 0)
        u = await create_user(session, f"sp2-{uuid.uuid4()}@t.dev", "p", UserRole.user)
        s = Session(user_id=str(u.id))
        session.add(s)
        await session.flush()
        m = Message(session_id=s.id, role=MessageRole.assistant,
                    blocks=[{"type": "markdown", "data": {"text": "x" * 1024}}])
        session.add(m)
        await session.commit()
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as ei:
            await save_message_as_doc(SaveMessageIn(session_id=s.id, message_id=m.id), session, u)
        assert ei.value.status_code == 400


class TestFileDocTool:
    """M48.5 二期:tool:file_doc 文件产出(扩展名校验/路径拒斥/落盘归档)。"""

    async def test_rejects_path_and_bad_ext(self) -> None:
        import json as _json

        from agentplatform.core.agent.file_doc import run as fd_run

        out = _json.loads(await fd_run({"filename": "../evil.md", "content": "x"}, user_id="u"))
        assert out["ok"] is False
        out2 = _json.loads(await fd_run({"filename": "a.exe", "content": "x"}, user_id="u"))
        assert out2["ok"] is False

    async def test_writes_and_registers(self, session: AsyncSession) -> None:
        import json as _json
        from pathlib import Path

        from agentplatform.core.agent.file_doc import run as fd_run

        u = await create_user(session, f"fd-{uuid.uuid4()}@t.dev", "p", UserRole.user)
        out = _json.loads(
            await fd_run({"filename": "议案.md", "content": "# 议案\n正文", "title": "合作议案"}, user_id=str(u.id))
        )
        assert out["ok"] is True and Path(out["path"]).read_text(encoding="utf-8").startswith("# 议案")


class TestWorkbenchPrefs:
    """设计 039/M50:工作台定制存取 + workbench_cards 校验。"""

    async def test_roundtrip(self, session: AsyncSession) -> None:
        from agentplatform.api.auth import get_workbench_prefs, put_workbench_prefs
        from agentplatform.api.auth import WorkbenchPrefs, WorkbenchCardPref, QuickPrompt

        u = await create_user(session, f"wb-{uuid.uuid4()}@t.dev", "p", UserRole.user)
        await put_workbench_prefs(
            WorkbenchPrefs(
                cards=[WorkbenchCardPref(id="todos", order=1), WorkbenchCardPref(id="files", visible=False, order=2)],
                quick_assistants=["offline-fintech-expert"],
                quick_prompts=[QuickPrompt(id="q1", label="晨报", text="生成今日简报")],
            ),
            session, u,
        )
        # 模拟重新加载(清 identity 后重取)
        session.expunge(u)
        u2 = await session.get(type(u), u.id)
        out = await get_workbench_prefs(u2)
        assert [c["id"] for c in out["cards"]] == ["todos", "files"]
        assert out["cards"][1]["visible"] is False
        assert out["quick_assistants"] == ["offline-fintech-expert"]
        assert out["quick_prompts"][0]["label"] == "晨报"

    def test_workbench_cards_validation(self) -> None:
        from agentplatform.core.plugin.errors import PluginValidationError
        from agentplatform.core.plugin.manifest import PluginManifest, validate_manifest

        m = PluginManifest(name="w", version="1.0.0",
                           workbench_cards=[{"id": "daily", "label": "今日简报", "prompt": "生成今日简报"}])
        validate_manifest(m)  # 合法通过
        bad = PluginManifest(name="w2", version="1.0.0", workbench_cards=[{"id": "x", "label": "无prompt"}])
        try:
            validate_manifest(bad)
            raise AssertionError("未拒")
        except PluginValidationError:
            pass


class TestUserKbMounts:
    """设计 040:用户级默认挂载(挂一次,以后都挂)+ 权限规则同会话挂载。"""

    async def test_roundtrip_and_permission(self, session: AsyncSession) -> None:
        from agentplatform.api.auth import KbMountsIn, get_kb_mounts, put_kb_mounts
        from agentplatform.core.auth.model import UserRole as _R
        from agentplatform.core.kb.service import create_kb

        dev = await create_user(session, f"km-d-{uuid.uuid4()}@t.dev", "p", _R.developer)

        u = await create_user(session, f"km-{uuid.uuid4()}@t.dev", "p", UserRole.user)
        mine = await create_kb(session, name="我的资料", slug=f"km_{uuid.uuid4().hex[:8]}", owner=u)
        await session.commit()

        out = await put_kb_mounts(KbMountsIn(kb_ids=[str(mine.id)]), session, u)
        assert out["ok"] is True
        got = await get_kb_mounts(u)
        assert got["kb_ids"] == [str(mine.id)]

        other_kb = await create_kb(session, name="他人", slug=f"ot_{uuid.uuid4().hex[:8]}", owner=dev)
        await session.commit()
        from fastapi import HTTPException

        try:
            await put_kb_mounts(KbMountsIn(kb_ids=[str(other_kb.id)]), session, u)
            raise AssertionError("未拒")
        except HTTPException as e:
            assert e.status_code == 404


class TestKbImageOcr:
    """M51-4 KB 图片 OCR:英文/中文识别 + 空图返回空串。"""

    def _make_img(self, text: str, tmp):
        from PIL import Image, ImageDraw, ImageFont

        img = Image.new("RGB", (600, 200), "white")
        d = ImageDraw.Draw(img)
        font = ImageFont.truetype("/System/Library/Fonts/Hiragino Sans GB.ttc", 48)
        d.text((30, 50), text, fill="black", font=font)
        p = tmp / f"ocr-{abs(hash(text)) % 9999}.png"
        img.save(p)
        return p

    def test_ocr_en_cn_and_blank(self, tmp_path) -> None:
        import agentplatform.core.kb.pipeline as pl

        pl._OCR = None  # 惰性初始化从零
        en = pl.parse_document("image/png", self._make_img("Hello OCR 12345", tmp_path))
        assert "Hello OCR" in en
        cn = pl.parse_document("image/png", self._make_img("授信通过率提升", tmp_path))
        assert "授信" in cn
        # 空白图 → 空串
        blank = self._make_img("", tmp_path)
        from PIL import Image

        Image.new("RGB", (100, 100), "white").save(blank)
        assert pl.parse_document("image/png", blank) == ""


class TestBackup:
    """M51-5 备份子系统:清单/保留策略(manifest 层单测,pg_dump 在容器内验证)。"""

    def test_list_and_prune(self, tmp_path, monkeypatch) -> None:
        import json as _json

        from agentplatform.core.backup import service as bs

        monkeypatch.setattr(bs, "BACKUP_DIR", tmp_path)
        # 造 7 份假备份
        for i in range(7):
            bid = f"bk-fake-{i:04d}"
            (tmp_path / f"{bid}.manifest.json").write_text(_json.dumps({"backup_id": bid, "n": i}))
            (tmp_path / f"{bid}.tar.gz").write_bytes(b"x")
        removed = bs._prune_old(keep=5)
        assert removed == 2
        assert len(bs.list_backups()) == 5  # 保留最近 5,旧的连带归档删掉
        files = list(tmp_path.glob("*.tar.gz"))
        assert len(files) == 5


class TestMemoryLayers:
    """M51-7 记忆分层:fact 全量 + episode 按相关检索。"""

    async def test_layered_recall(self, session: AsyncSession) -> None:
        from agentplatform.core.memory import service as mem

        uid = f"mem-{uuid.uuid4().hex[:8]}"
        await mem.add_memory(session, uid, "偏好简洁回答")  # 默认 fact
        await mem.add_memory(session, uid, "上周完成了信贷审批流程梳理", layer="episode")
        await mem.add_memory(session, uid, "上月团建去了莫干山", layer="episode")
        await session.commit()

        # 无 query:fact 全量 + episode 最近(列表元素是整句,in 是子串检查需 join)
        base = "\n".join(await mem.memories_for_prompt(session, uid))
        assert "偏好简洁回答" in base and "信贷" in base and "团建" in base

        # 有 query:episode 按关键词过滤(团建不命中「信贷」)
        focused = "\n".join(await mem.memories_for_prompt(session, uid, query="信贷审批排查"))
        assert "信贷" in focused
        assert "团建" not in focused
        assert "偏好简洁回答" in focused  # fact 恒在
