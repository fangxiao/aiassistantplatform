"""插件级 http_request 白名单测试(设计 029/hub 20261021-1834,M45)。

manifest 声明校验(格式/数量)、全局∪插件并集、contextvar 注入链路。
"""

import pytest

from agentplatform.config import settings
from agentplatform.core.agent.http_action import _allowlisted, run as http_action_run
import agentplatform.core.storage.service  # noqa: F401 确保建表前模型已注册
from agentplatform.core.agent.http_action import (
    set_extra_allowlist as set_extra,
)
from agentplatform.core.plugin.errors import PluginValidationError
from agentplatform.core.plugin.manifest import PluginManifest, validate_manifest


class TestManifestValidation:
    def _manifest(self, hosts: list[str]) -> PluginManifest:
        return PluginManifest(name="p1", version="1.0.0", http_allowlist=hosts)

    def test_valid_hosts_pass(self) -> None:
        validate_manifest(self._manifest(["kayingai.com", "docs.bigmodel.cn"]))

    def test_wildcard_and_ip_rejected(self) -> None:
        with pytest.raises(PluginValidationError, match="域名非法"):
            validate_manifest(self._manifest(["*.example.com"]))
        with pytest.raises(PluginValidationError, match="域名非法"):
            validate_manifest(self._manifest(["192.168.1.1"]))

    def test_uppercase_rejected(self) -> None:
        with pytest.raises(PluginValidationError, match="域名非法"):
            validate_manifest(self._manifest(["Kayingai.com"]))

    def test_max_ten(self) -> None:
        with pytest.raises(PluginValidationError, match="至多"):
            validate_manifest(self._manifest([f"h{i}.example.com" for i in range(11)]))


class TestAllowlistMerge:
    def setup_method(self) -> None:
        self._orig = list(settings.action_http_allowlist)
        settings.action_http_allowlist = []
        set_extra([])

    def teardown_method(self) -> None:
        settings.action_http_allowlist = self._orig
        set_extra([])

    def test_extra_alone_enables(self) -> None:
        set_extra(["kayingai.com"])
        ok, reason = _allowlisted("https://kayingai.com/freellm")
        assert ok, reason

    def test_unlisted_rejected(self) -> None:
        set_extra(["kayingai.com"])
        ok, _ = _allowlisted("https://evil.example.org/x")
        assert not ok

    def test_union_with_global(self) -> None:
        settings.action_http_allowlist = ["global.example.com"]
        set_extra(["plugin.example.com"])
        assert _allowlisted("https://global.example.com/a")[0]
        assert _allowlisted("https://plugin.example.com/b")[0]
        assert not _allowlisted("https://other.example.com/c")[0]

    async def test_run_respects_extra(self) -> None:
        import json

        set_extra(["kayingai.com"])
        out = json.loads(await http_action_run({"url": "https://nope.example.org/x", "method": "GET"}))
        assert out.get("ok") is False and "不在动作白名单" in out.get("error", "")


class TestPluginGlobalDocs:
    """插件全局文档(设计 030/hub 1014):NULL user_id 维度与用户态隔离。"""

    async def test_put_get_list_delete_and_isolation(self, session) -> None:
        from agentplatform.core.storage import service as storage

        r = await storage.put_plugin_doc(
            session, plugin="savetoken", collection="baseline",
            doc_id="free-for-dev", data={"items": 3, "v": 1},
        )
        assert r["created"] is True
        # 覆盖语义
        r2 = await storage.put_plugin_doc(
            session, plugin="savetoken", collection="baseline",
            doc_id="free-for-dev", data={"items": 4, "v": 2},
        )
        assert r2["created"] is False
        got = await storage.get_plugin_doc(
            session, plugin="savetoken", collection="baseline", doc_id="free-for-dev"
        )
        assert got == {"items": 4, "v": 2}
        rows = await storage.list_plugin_docs(session, plugin="savetoken", collection="baseline")
        assert rows and rows[0]["doc_id"] == "free-for-dev"
        # 用户态隔离:用户维度的 list/get 不见全局行(反向由既有用例守护)
        user_rows = await storage.list_docs(
            session, plugin="savetoken", user_id="u-1", collection="baseline"
        )
        assert all(row.get("items") != 4 for row in user_rows)
        assert await storage.delete_plugin_doc(
            session, plugin="savetoken", collection="baseline", doc_id="free-for-dev"
        )
        assert await storage.get_plugin_doc(
            session, plugin="savetoken", collection="baseline", doc_id="free-for-dev"
        ) is None
