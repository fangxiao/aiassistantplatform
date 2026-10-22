"""插件部署与管理 API 测试(设计 005 §5)。"""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.registry.service import seed_builtin

MANIFEST = {
    "name": "prd-review-assistant",
    "version": "0.1.0",
    "description": "PRD 文档评审助手",
    "model": "glm-5.2",
    "depends_on": ["tool:pdf_parse@^1.0", "skill:summarize@^1.0"],
    "skills": [
        {
            "id": "skill:prd_review",
            "file": "./skills/prd_review.py",
            "schema": {"parameters": {"type": "object"}},
        }
    ],
    "tools": [],
}


@pytest.fixture
async def seeded_client(client: AsyncClient, session: AsyncSession):
    await seed_builtin(session)
    yield client


class TestDeployGate:
    async def test_remote_deploy_disabled_by_default(
        self, client: AsyncClient, monkeypatch
    ) -> None:
        """20261022 用户裁决:远程部署默认关闭(开发者资质审核后开放)。"""
        from agentplatform.config import settings

        monkeypatch.setattr(settings, "plugin_remote_deploy_enabled", False)
        resp = await client.post("/api/plugins/deploy", json=MANIFEST)
        assert resp.status_code == 403
        body = resp.json()
        msg = str(body.get("detail") or body.get("message") or body)
        assert "暂未开放" in msg


class TestDeploy:
    async def test_deploy_success(self, seeded_client: AsyncClient) -> None:
        resp = await seeded_client.post("/api/plugins/deploy", json=MANIFEST)
        assert resp.status_code == 201
        body = resp.json()
        assert body["name"] == "prd-review-assistant"
        assert body["version"] == "0.1.0"
        assert body["status"] == "active"
        assert body["model"] == "glm-5.2"

    async def test_deploy_missing_dependency_422(self, seeded_client: AsyncClient) -> None:
        bad = {**MANIFEST, "depends_on": ["skill:missing@^1.0"]}
        resp = await seeded_client.post("/api/plugins/deploy", json=bad)
        assert resp.status_code == 422
        body = resp.json()
        assert body["error"]["code"] == "dependency_missing"
        assert "missing" in body["error"]["message"]

    async def test_deploy_invalid_manifest_422(self, seeded_client: AsyncClient) -> None:
        bad = {**MANIFEST, "version": "not-a-semver"}
        resp = await seeded_client.post("/api/plugins/deploy", json=bad)
        assert resp.status_code == 422
        assert resp.json()["error"]["code"] == "plugin_invalid"

    async def test_redeploy_same_name_overwrites_in_place(
        self, seeded_client: AsyncClient
    ) -> None:
        """ADR 0007:同名重部署原地覆盖,UUID 稳定,仅保留最新版本与最新资源。"""
        first = (await seeded_client.post("/api/plugins/deploy", json=MANIFEST)).json()

        v2 = {
            **MANIFEST,
            "version": "0.2.0",
            "description": "PRD 评审助手 v2",
            "skills": [
                {
                    "id": "skill:prd_review_v2",
                    "file": "./skills/prd_review_v2.py",
                    "schema": {"parameters": {"type": "object"}},
                }
            ],
        }
        resp = await seeded_client.post("/api/plugins/deploy", json=v2)
        assert resp.status_code == 201
        body = resp.json()
        assert body["id"] == first["id"]  # 行 UUID 保留,历史会话不悬挂
        assert body["version"] == "0.2.0"
        assert body["description"] == "PRD 评审助手 v2"
        assert body["status"] == "active"

        # 列表中只剩一个插件行(无历史版本堆积)
        listed = await seeded_client.get("/api/plugins")
        assert len(listed.json()) == 1

        # 旧私有资源(含旧版本)清除,新资源生效(私有资源走 resolve 详情端点)
        new_res = await seeded_client.get("/api/registry/skill/prd_review_v2")
        assert new_res.status_code == 200
        assert new_res.json()["version"] == "0.2.0"
        old_res = await seeded_client.get("/api/registry/skill/prd_review")
        assert old_res.status_code == 404


class TestManage:
    async def test_list(self, seeded_client: AsyncClient) -> None:
        await seeded_client.post("/api/plugins/deploy", json=MANIFEST)
        resp = await seeded_client.get("/api/plugins")
        assert resp.status_code == 200
        assert len(resp.json()) == 1

    async def test_disable_enable(self, seeded_client: AsyncClient) -> None:
        pid = (await seeded_client.post("/api/plugins/deploy", json=MANIFEST)).json()["id"]
        resp = await seeded_client.post(f"/api/plugins/{pid}/disable")
        assert resp.status_code == 200
        assert resp.json()["status"] == "disabled"
        resp = await seeded_client.post(f"/api/plugins/{pid}/enable")
        assert resp.json()["status"] == "active"

    async def test_uninstall_removes_resources(self, seeded_client: AsyncClient) -> None:
        pid = (await seeded_client.post("/api/plugins/deploy", json=MANIFEST)).json()["id"]
        resp = await seeded_client.delete(f"/api/plugins/{pid}")
        assert resp.status_code == 204
        # 私有资源已从注册表移除
        skills = await seeded_client.get("/api/registry/skills")
        ids = {r["id"] for r in skills.json()}
        assert "skill:prd_review" not in ids

    async def test_manage_missing_404(self, seeded_client: AsyncClient) -> None:
        resp = await seeded_client.post("/api/plugins/00000000-0000-0000-0000-000000000000/disable")
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "not_found"
