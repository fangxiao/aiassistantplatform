"""统一用户行为分析(激活率、D1/D3/D7 留存、转化漏斗、SDK 与上报接口)单元测试。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from agentplatform.core.analytics import service as analytics_service
from agentplatform.core.auth.dependencies import require_admin
from agentplatform.core.db.session import get_session
from agentplatform.main import app


def _row(
    *,
    app_id: str,
    distinct_id: str,
    event_name: str,
    created_at: datetime,
    user_id: str | None = None,
    plugin_id: str | None = None,
    source: str = "web",
    props: dict | None = None,
):
    return SimpleNamespace(
        app_id=app_id,
        distinct_id=distinct_id,
        user_id=user_id,
        event_name=event_name,
        plugin_id=plugin_id,
        source=source,
        props=props,
        created_at=created_at,
    )


class TestAnalyticsAggregationUnit:
    def test_overview_activation_and_token_attribution(self) -> None:
        now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
        rows = [
            _row(app_id="ailearning_hub", distinct_id="anon_1", event_name="page_view", created_at=now),
            _row(
                app_id="ailearning_hub",
                distinct_id="anon_1",
                event_name="tts_play",
                source="server",
                created_at=now,
            ),
            _row(app_id="ailearning_hub", distinct_id="anon_2", event_name="page_view", created_at=now),
            _row(
                app_id="student",
                distinct_id="anon_s1",
                user_id="stu_100",
                event_name="llm_complete",
                source="server",
                props={"tokens": 350},
                created_at=now,
            ),
        ]
        ov = analytics_service.compute_overview(rows, days=14, now=now)
        assert ov["summary"]["unique_users"] == 3
        assert ov["summary"]["activated_users"] == 2
        assert ov["summary"]["activation_rate"] == round(2 / 3, 4)
        assert ov["summary"]["total_tokens"] == 350

        by_app = {r["app_id"]: r for r in ov["by_app"]}
        assert by_app["ailearning_hub"]["uv"] == 2
        assert by_app["ailearning_hub"]["activated_uv"] == 1
        assert by_app["ailearning_hub"]["activation_rate"] == 0.5
        assert by_app["student"]["total_tokens"] == 350

    def test_retention_cohorts_d1_d3_d7(self) -> None:
        d0 = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)
        rows = [
            # u1: D0, D1, D3, D7 全留存
            _row(app_id="student", distinct_id="u1", event_name="page_view", created_at=d0),
            _row(app_id="student", distinct_id="u1", event_name="chat_send", created_at=d0 + timedelta(days=1)),
            _row(app_id="student", distinct_id="u1", event_name="chat_send", created_at=d0 + timedelta(days=3)),
            _row(app_id="student", distinct_id="u1", event_name="chat_send", created_at=d0 + timedelta(days=7)),
            # u2: 仅 D0 访问
            _row(app_id="student", distinct_id="u2", event_name="page_view", created_at=d0),
        ]
        ret = analytics_service.compute_retention(rows, days=14)
        assert len(ret["cohorts"]) == 1
        c = ret["cohorts"][0]
        assert c["cohort_date"] == "2026-12-10"
        assert c["new_users"] == 2
        assert c["d1_rate"] == 0.5
        assert c["d3_rate"] == 0.5
        assert c["d7_rate"] == 0.5

    def test_funnel_ordered_conversion(self) -> None:
        t0 = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
        rows = [
            # u1 完整走通 3 步
            _row(app_id="ailearning_hub", distinct_id="u1", event_name="page_view", created_at=t0),
            _row(app_id="ailearning_hub", distinct_id="u1", event_name="feature_click", created_at=t0 + timedelta(seconds=10)),
            _row(app_id="ailearning_hub", distinct_id="u1", event_name="chat_send", created_at=t0 + timedelta(seconds=20)),
            # u2 只走到第 2 步
            _row(app_id="ailearning_hub", distinct_id="u2", event_name="page_view", created_at=t0),
            _row(app_id="ailearning_hub", distinct_id="u2", event_name="feature_click", created_at=t0 + timedelta(seconds=5)),
            # u3 顺序颠倒(先 chat_send 后 page_view),只计第 1 步
            _row(app_id="ailearning_hub", distinct_id="u3", event_name="chat_send", created_at=t0),
            _row(app_id="ailearning_hub", distinct_id="u3", event_name="page_view", created_at=t0 + timedelta(seconds=5)),
        ]
        f = analytics_service.compute_funnel(
            rows, steps=["page_view", "feature_click", "chat_send"], days=14
        )
        assert [s["users"] for s in f["steps"]] == [3, 2, 1]
        assert f["steps"][2]["conversion_from_prev"] == 0.5


@pytest.mark.asyncio
class TestAnalyticsApiEndpoints:
    async def test_sdk_js_and_public_event_ingest(self) -> None:
        stored: list = []

        class _FakeDB:
            def add(self, obj) -> None:
                stored.append(obj)

            async def flush(self) -> None:
                pass

            async def commit(self) -> None:
                pass

        async def _fake_db():
            yield _FakeDB()

        app.dependency_overrides[get_session] = _fake_db
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                r_sdk = await ac.get("/api/analytics/sdk.js")
                assert r_sdk.status_code == 200
                assert "apTrack" in r_sdk.text
                assert len(r_sdk.content) < 2500

                r_ev = await ac.post(
                    "/api/analytics/events",
                    headers={"X-App-Id": "ailearning_hub"},
                    json={
                        "events": [
                            {"distinct_id": "anon_abc", "event_name": "page_view", "props": {"path": "/"}},
                            {"distinct_id": "anon_abc", "event_name": "tts_play"},
                        ]
                    },
                )
                assert r_ev.status_code == 200, r_ev.text
                assert r_ev.json() == {"ok": True, "accepted": 2}
                assert len(stored) == 2
                assert stored[0].app_id == "ailearning_hub"
        finally:
            app.dependency_overrides.pop(get_session, None)

    async def test_admin_overview_and_funnel_validation(self, monkeypatch) -> None:
        async def _fake_admin():
            return SimpleNamespace(id=uuid.uuid4(), role="admin")

        class _FakeDB:
            pass

        async def _fake_db():
            yield _FakeDB()

        async def _fake_overview(_db, *, days, app_id=None):
            return {"days": days, "summary": {"unique_users": 5}, "by_app": []}

        monkeypatch.setattr(analytics_service, "get_overview", _fake_overview)
        app.dependency_overrides[require_admin] = _fake_admin
        app.dependency_overrides[get_session] = _fake_db
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                r_ov = await ac.get("/api/analytics/overview?days=7")
                assert r_ov.status_code == 200
                assert r_ov.json()["summary"]["unique_users"] == 5

                r_bad = await ac.get("/api/analytics/funnel?steps=only_one")
                assert r_bad.status_code == 422
        finally:
            app.dependency_overrides.pop(require_admin, None)
            app.dependency_overrides.pop(get_session, None)
