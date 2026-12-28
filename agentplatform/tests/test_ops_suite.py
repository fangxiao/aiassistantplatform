"""运营与稳定性中台(每日巡检、限流预算熔断、热配置、用户反馈、存储清理)单元测试。"""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from agentplatform.core.auth.dependencies import require_admin
from agentplatform.core.db.session import get_session
from agentplatform.core.llm import metrics as llm_metrics
from agentplatform.core.ops import guard as ops_guard
from agentplatform.core.ops import inspect as ops_inspect
from agentplatform.core.ops import service as ops_service
from agentplatform.main import app


@pytest.mark.asyncio
class TestAppGuardAndHotConfig:
    async def test_rpm_limit_and_daily_budget_circuit_breaker(self, monkeypatch) -> None:
        ops_guard.reset_guard_state()
        ops_service.invalidate_config_cache()

        async def _fake_cfg(_db, app_id: str, **_kw):
            if app_id == "travel_guide":
                return {"app_id": app_id, "rpm_limit": 2, "daily_token_budget": 1000, "config": {}}
            return {"app_id": app_id, "rpm_limit": 0, "daily_token_budget": 0, "config": {}}

        monkeypatch.setattr(ops_guard, "get_app_config", _fake_cfg)
        db = SimpleNamespace()

        await ops_guard.enforce_app_guard(db, "travel_guide")
        await ops_guard.enforce_app_guard(db, "travel_guide")
        with pytest.raises(HTTPException) as exc:
            await ops_guard.enforce_app_guard(db, "travel_guide")
        assert exc.value.status_code == 429

        # 其他应用完全不受影响
        await ops_guard.enforce_app_guard(db, "student")

        # 预算 80% 软预警 + 100% 熔断
        ops_guard.reset_guard_state()
        sent: list[str] = []

        async def _fake_alert(title: str, lines: list[str]) -> bool:
            sent.append(title)
            return True

        monkeypatch.setattr(llm_metrics, "_send_feishu_alert", _fake_alert)
        ops_guard.record_app_tokens("travel_guide", 850, daily_budget=1000)
        import asyncio

        await asyncio.sleep(0)
        assert len(sent) == 1

        ops_guard.record_app_tokens("travel_guide", 200, daily_budget=1000)
        with pytest.raises(HTTPException) as exc2:
            await ops_guard.enforce_app_guard(db, "travel_guide")
        assert exc2.value.status_code == 429
        assert ops_guard.get_quota_snapshot()["apps"][0]["today_tokens"] == 1050

    async def test_hot_model_override_priority(self, monkeypatch) -> None:
        async def _fake_cfg(_db, app_id: str, **_kw):
            if app_id == "student":
                return {"config": {"model_overrides": {"fast": "student-fast-v2"}}}
            if app_id == "global":
                return {"config": {"model_overrides": {"fast": "global-fast", "strong": "global-strong"}}}
            return {"config": {}}

        monkeypatch.setattr(ops_service, "get_app_config", _fake_cfg)
        assert await ops_service.resolve_hot_model_override(SimpleNamespace(), app_id="student", tier="fast") == "student-fast-v2"
        assert await ops_service.resolve_hot_model_override(SimpleNamespace(), app_id="student", tier="strong") == "global-strong"
        assert await ops_service.resolve_hot_model_override(SimpleNamespace(), app_id="other", tier="fast") == "global-fast"


class TestMediaStorageCleanupAndReport:
    def test_cleanup_removes_only_expired_files(self, tmp_path: Path) -> None:
        tts_dir = tmp_path / "tts_cache"
        up_dir = tmp_path / "uploads"
        tts_dir.mkdir()
        up_dir.mkdir()

        old_f = tts_dir / "old.mp3"
        new_f = tts_dir / "new.mp3"
        old_u = up_dir / "old.wav"
        old_f.write_bytes(b"a" * 2048)
        new_f.write_bytes(b"b" * 2048)
        old_u.write_bytes(b"c" * 2048)

        expired_ts = time.time() - 40 * 86400
        os.utime(old_f, (expired_ts, expired_ts))
        os.utime(old_u, (expired_ts, expired_ts))

        res = ops_inspect.cleanup_media_storage(tts_ttl_days=30, upload_ttl_days=30, base_dir=tmp_path)
        assert res["removed_files"] == 2
        assert not old_f.exists()
        assert not old_u.exists()
        assert new_f.exists()

    def test_format_inspection_report(self) -> None:
        report = {
            "date": "2026-12-18",
            "overall_status": "ok",
            "infra": {"pg_ok": True, "disk": {"used_percent": 42.5, "free_gb": 28.0}},
            "sites": [{"url": "https://ailearning.top/", "status": "ok", "http_code": 200, "ssl_days_left": 65, "error": None}],
            "yesterday_analytics": {
                "unique_users": 120,
                "activated_users": 48,
                "activation_rate": 0.4,
                "total_tokens": 52000,
                "by_app": [{"app_id": "ailearning_hub", "uv": 80, "activated_uv": 30, "total_tokens": 20000}],
            },
            "llm_24h": {"total_calls": 300, "p95_ms": 1800, "count_429": 0, "count_5xx": 1, "failover_count": 1},
            "storage_cleanup": {"removed_files": 5, "freed_mb": 12.4},
        }
        title, lines = ops_inspect.format_inspection_report(report)
        assert "正常" in title
        text = "\n".join(lines)
        assert "42.5%" in text
        assert "ailearning_hub" in text
        assert "12.4 MB" in text


@pytest.mark.asyncio
class TestOpsApiEndpoints:
    async def test_feedback_submit_and_admin_inspect(self, monkeypatch) -> None:
        saved: list = []

        class _FakeDB:
            def add(self, obj) -> None:
                saved.append(obj)

            async def flush(self) -> None:
                pass

            async def commit(self) -> None:
                pass

        async def _fake_db():
            yield _FakeDB()

        async def _fake_admin():
            return SimpleNamespace(id=uuid.uuid4(), email="admin@test.dev", role="admin")

        async def _fake_inspect(_db, *, push_feishu=False, run_cleanup=True):
            return {"overall_status": "ok", "push_feishu": push_feishu, "run_cleanup": run_cleanup}

        monkeypatch.setattr(ops_inspect, "run_daily_inspection", _fake_inspect)
        app.dependency_overrides[get_session] = _fake_db
        app.dependency_overrides[require_admin] = _fake_admin
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                r_fb = await ac.post(
                    "/api/ops/feedback",
                    headers={"X-App-Id": "student", "X-Request-Id": "req-999"},
                    json={
                        "rating": -1,
                        "category": "hallucination",
                        "comment": "这道数学题答案算错了",
                        "input_excerpt": "求解 x^2=4",
                        "output_excerpt": "x=3",
                    },
                )
                assert r_fb.status_code == 201, r_fb.text
                assert len(saved) == 1
                assert saved[0].app_id == "student"
                assert saved[0].request_id == "req-999"
                assert saved[0].rating == -1

                r_insp = await ac.post("/api/admin/ops/inspect?push_feishu=true")
                assert r_insp.status_code == 200
                assert r_insp.json()["overall_status"] == "ok"
                assert r_insp.json()["push_feishu"] is True
        finally:
            app.dependency_overrides.pop(get_session, None)
            app.dependency_overrides.pop(require_admin, None)

    async def test_inspect_report_persistence_and_history_endpoints(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        from agentplatform.config import settings as cfg

        # 默认巡检 URL 必须覆盖网关 + 墨枢 + 全部上层应用
        urls = [u.strip() for u in cfg.ops_inspect_urls.split(",") if u.strip()]
        for must_have in (
            "api.ailearning.top",
            "ai-api.ailearning.top",
            "agent.ailearning.top",
            "ailearning.top",
            "student.ailearning.top",
            "hairstyle.ailearning.top",
            "guide.ailearning.top",
        ):
            assert any(must_have in u for u in urls), f"missing {must_have} in default ops_inspect_urls"

        sample = {
            "date": "2026-12-21",
            "overall_status": "ok",
            "infra": {"pg_ok": True, "disk": {"used_percent": 74.0, "free_gb": 7.6}, "memory": {"used_percent": 70.0, "avail_mb": 520}},
            "sites": [{"url": "https://student.ailearning.top/", "status": "ok", "http_code": 200, "latency_ms": 120, "ssl_days_left": 86, "error": None}],
            "yesterday_analytics": {"unique_users": 3, "activated_users": 2, "activation_rate": 0.66, "total_tokens": 1200, "by_app": []},
            "llm_24h": {"total_calls": 10, "p95_ms": 900, "count_429": 0, "count_5xx": 0, "failover_count": 0},
            "anomalies_24h": {"bad_feedback_count": 0, "failed_task_runs": 0},
        }
        ops_inspect._save_inspection_report(sample, base_dir=tmp_path)
        report_dir = tmp_path / "inspect_reports"
        monkeypatch.setattr(ops_inspect, "_inspect_report_dir", lambda base_dir=None: report_dir)

        async def _fake_admin():
            return SimpleNamespace(id=uuid.uuid4(), email="admin@test.dev", role="admin")

        app.dependency_overrides[require_admin] = _fake_admin
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                r1 = await ac.get("/api/admin/ops/inspect/latest")
                assert r1.status_code == 200
                assert r1.json()["date"] == "2026-12-21"

                r2 = await ac.get("/api/admin/ops/inspect/history?limit=7")
                assert r2.status_code == 200
                hist = r2.json()
                assert len(hist) == 1
                assert hist[0]["sites_total"] == 1
                assert hist[0]["disk_used_percent"] == 74.0
        finally:
            app.dependency_overrides.pop(require_admin, None)

    async def test_geo_nearby_and_search_api(self, monkeypatch) -> None:
        import json
        from agentplatform.core.auth.dependencies import get_current_user
        from agentplatform.core.registry.builtin import geo_nearby, geo_smart_search

        async def _fake_nearby(**kwargs):
            assert kwargs["lat"] == 39.9163
            return json.dumps({"ok": True, "city": "北京市", "address": "故宫博物院", "pois": [{"name": "太和殿"}]})

        async def _fake_search(**kwargs):
            assert kwargs["place"] == "故宫"
            assert kwargs["keyword"] == "咖啡"
            return json.dumps({"ok": True, "resolved_anchor": "故宫博物院", "pois": [{"name": "角楼咖啡"}]})

        class _FakeDB:
            async def commit(self) -> None:
                pass

        async def _fake_db():
            yield _FakeDB()

        async def _fake_user():
            return SimpleNamespace(id=uuid.uuid4())

        monkeypatch.setattr(geo_nearby, "run", _fake_nearby)
        monkeypatch.setattr(geo_smart_search, "run", _fake_search)
        app.dependency_overrides[get_session] = _fake_db
        app.dependency_overrides[get_current_user] = _fake_user
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                r1 = await ac.post("/api/geo/nearby", json={"lat": 39.9163, "lng": 116.3972})
                assert r1.status_code == 200, r1.text
                assert r1.json()["city"] == "北京市"
                assert r1.json()["pois"][0]["name"] == "太和殿"

                r2 = await ac.post("/api/geo/search", json={"place": "故宫", "keyword": "咖啡", "intent": "food"})
                assert r2.status_code == 200, r2.text
                assert r2.json()["resolved_anchor"] == "故宫博物院"
        finally:
            app.dependency_overrides.pop(get_session, None)
            app.dependency_overrides.pop(get_current_user, None)

    async def test_voice_tts_enforces_app_guard(self, monkeypatch, tmp_path: Path) -> None:
        from agentplatform.api import voice as voice_api
        from agentplatform.core.auth.dependencies import get_current_user
        from agentplatform.core.voice import service as voice_service

        guard_calls: list[str] = []
        tts_calls = 0

        async def _fake_guard(_db, app_id: str) -> None:
            guard_calls.append(app_id)
            if len(guard_calls) == 2:
                raise HTTPException(status_code=429, detail={"code": "rate_limited", "message": "too many requests"})

        fake_audio = tmp_path / "cached.mp3"
        fake_audio.write_bytes(b"ID3-fake")

        async def _fake_synth(*_args, **_kwargs):
            nonlocal tts_calls
            tts_calls += 1
            return b"ID3-fake", "audio/mpeg", True, fake_audio

        class _FakeDB:
            async def commit(self) -> None:
                pass

        async def _fake_db():
            yield _FakeDB()

        async def _fake_user():
            return SimpleNamespace(id=uuid.uuid4())

        monkeypatch.setattr(voice_api, "enforce_app_guard", _fake_guard)
        monkeypatch.setattr(voice_service, "synthesize_speech_cached", _fake_synth)
        app.dependency_overrides[get_session] = _fake_db
        app.dependency_overrides[get_current_user] = _fake_user
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                r1 = await ac.post(
                    "/api/voice/tts",
                    headers={"X-App-Id": "pc_huiben"},
                    json={"text": "小兔子走进森林。", "return_url": True},
                )
                assert r1.status_code == 200, r1.text
                assert r1.json()["cached"] is True

                r2 = await ac.post(
                    "/api/audio/tts",
                    headers={"X-App-Id": "pc_huiben"},
                    json={"text": "第二页旁白。", "return_url": True},
                )
                assert r2.status_code == 429, r2.text

            assert guard_calls == ["pc_huiben", "pc_huiben"]
            assert tts_calls == 1
        finally:
            app.dependency_overrides.pop(get_session, None)
            app.dependency_overrides.pop(get_current_user, None)

    async def test_mimo_voice_clone_and_style(self, monkeypatch) -> None:
        import base64
        from agentplatform.core.voice import service as voice_service

        captured: list[dict] = []

        async def _fake_mimo(cleaned, mimo_voice, timeout_s, *, style=None, reference_audio_data_url=None):
            captured.append(
                {
                    "cleaned": cleaned,
                    "mimo_voice": mimo_voice,
                    "style": style,
                    "ref": reference_audio_data_url,
                }
            )
            return b"ID3-cloned"

        monkeypatch.setattr(voice_service, "_call_mimo_tts", _fake_mimo)
        ref_b64 = base64.b64encode(b"fake-wav-bytes").decode("ascii")
        ref_url = f"data:audio/wav;base64,{ref_b64}"

        audio, media_type, _hit, path1 = await voice_service.synthesize_speech_cached(
            "小兔子晚安。",
            style="温柔舒缓、语速放慢",
            reference_audio=ref_url,
            use_cache=False,
        )
        assert audio == b"ID3-cloned"
        assert media_type == "audio/mpeg"
        assert len(captured) == 1
        assert captured[0]["style"] == "温柔舒缓、语速放慢"
        assert captured[0]["ref"] == ref_url

        # 缓存 key 必须区分不同 style / 参考音频
        _, _, _, path2 = await voice_service.synthesize_speech_cached(
            "小兔子晚安。",
            style="活泼欢快、语速略快",
            reference_audio=ref_url,
            use_cache=False,
        )
        assert path1 != path2

        # 拒绝外网 URL（防 SSRF）
        with pytest.raises(voice_service.VoiceError):
            await voice_service.synthesize_speech_cached(
                "测试",
                reference_audio="https://evil.example.com/a.wav",
                use_cache=False,
            )

        # 克隆失败不静默降级到预设音色
        async def _fail_mimo(*_a, **_kw):
            return None

        monkeypatch.setattr(voice_service, "_call_mimo_tts", _fail_mimo)
        with pytest.raises(voice_service.VoiceError, match="声音克隆合成失败"):
            await voice_service.synthesize_speech_cached(
                "测试",
                reference_audio=ref_url,
                use_cache=False,
            )
