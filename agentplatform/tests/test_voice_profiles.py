"""用户个人音色库 CRUD、隔离、限额与 TTS voice_profile_id 集成测试（真实 PG）。"""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.config import settings
from agentplatform.core.auth.dependencies import get_current_user
from agentplatform.core.db.session import get_session
from agentplatform.core.voice import profiles as voice_profiles
from agentplatform.core.voice import service as voice_service
from agentplatform.main import app


@pytest.mark.asyncio
async def test_voice_profiles_crud_isolation_limits_and_tts(
    session: AsyncSession,
    monkeypatch,
    tmp_path: Path,
) -> None:
    clones_root = (tmp_path / "voice_clones").resolve()
    clones_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(voice_profiles, "_voice_clones_root", lambda: clones_root)
    monkeypatch.setattr(
        voice_profiles,
        "_resolve_profile_path",
        lambda rel_path: (tmp_path / rel_path).resolve(),
    )
    monkeypatch.setattr(voice_service, "_transcode_to_wav_16k", lambda raw, _suffix: b"RIFF-fake-wav-" + raw[:8])
    monkeypatch.setattr(settings, "voice_profile_max_per_user", 2)

    user_a = SimpleNamespace(id=uuid.uuid4())
    user_b = SimpleNamespace(id=uuid.uuid4())
    current_user_holder = {"u": user_a}

    async def _override_db():
        yield session

    async def _override_user():
        return current_user_holder["u"]

    app.dependency_overrides[get_session] = _override_db
    app.dependency_overrides[get_current_user] = _override_user

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            # 1. 未确认授权拒绝创建
            r_no_consent = await ac.post(
                "/api/voice/profiles",
                files={"file": ("a.wav", b"1234567890", "audio/wav")},
                data={"label": "我的声音", "consent": "false"},
            )
            assert r_no_consent.status_code == 400

            # 2. 创建首个音色（自动设为默认）
            r1 = await ac.post(
                "/api/voice/profiles",
                files={"file": ("a.mp3", b"aaaaaaaaaa", "audio/mpeg")},
                data={"label": "温柔旁白", "default_style": "温柔舒缓", "consent": "true"},
            )
            assert r1.status_code == 201, r1.text
            p1 = r1.json()
            assert p1["is_default"] is True
            assert p1["default_style"] == "温柔舒缓"
            assert "/api/files/raw" in p1["preview_url"]

            file1 = clones_root / str(user_a.id) / f"{p1['id']}.wav"
            assert file1.is_file()

            # 3. 创建第二个音色并设为默认 -> 第一个自动取消默认
            r2 = await ac.post(
                "/api/voice/profiles",
                files={"file": ("b.wav", b"bbbbbbbbbb", "audio/wav")},
                data={"label": "导游活力", "default_style": "热情轻快", "is_default": "true", "consent": "true"},
            )
            assert r2.status_code == 201, r2.text
            p2 = r2.json()
            assert p2["is_default"] is True

            lst = (await ac.get("/api/voice/profiles")).json()
            assert len(lst) == 2
            by_id = {x["id"]: x for x in lst}
            assert by_id[p1["id"]]["is_default"] is False
            assert by_id[p2["id"]]["is_default"] is True

            # 4. 超出单用户上限拦截
            r3 = await ac.post(
                "/api/voice/profiles",
                files={"file": ("c.wav", b"cccccccccc", "audio/wav")},
                data={"label": "第三个", "consent": "true"},
            )
            assert r3.status_code == 400
            assert r3.json()["error"]["code"] == "voice_profile_limit_exceeded"

            # 5. 更新名称与清空 default_style
            r_patch = await ac.patch(
                f"/api/voice/profiles/{p1['id']}",
                json={"label": "睡前故事", "default_style": None, "is_default": True},
            )
            assert r_patch.status_code == 200, r_patch.text
            assert r_patch.json()["label"] == "睡前故事"
            assert r_patch.json()["default_style"] is None
            assert r_patch.json()["is_default"] is True

            # 6. 跨用户越权隔离
            current_user_holder["u"] = user_b
            assert (await ac.get("/api/voice/profiles")).json() == []
            assert (await ac.patch(f"/api/voice/profiles/{p1['id']}", json={"label": "偷改"})).status_code == 404
            assert (await ac.delete(f"/api/voice/profiles/{p1['id']}")).status_code == 404
            r_cross_tts = await ac.post(
                "/api/voice/tts",
                json={"text": "越权测试", "voice_profile_id": p1["id"], "return_url": True},
            )
            assert r_cross_tts.status_code == 404

            # 7. 本人调用 POST /api/voice/tts 传 voice_profile_id（使用 p2 默认 style）
            current_user_holder["u"] = user_a
            captured: dict = {}
            fake_out = tmp_path / "out.mp3"
            fake_out.write_bytes(b"ID3-ok")

            async def _fake_synth(text, **kwargs):
                captured["text"] = text
                captured.update(kwargs)
                return b"ID3-ok", "audio/mpeg", False, fake_out

            monkeypatch.setattr(voice_service, "synthesize_speech_cached", _fake_synth)
            r_tts = await ac.post(
                "/api/voice/tts",
                headers={"X-App-Id": "travel_guide"},
                json={"text": "欢迎来到故宫。", "voice_profile_id": p2["id"], "return_url": True},
            )
            assert r_tts.status_code == 200, r_tts.text
            assert captured["style"] == "热情轻快"
            assert captured["reference_audio"].startswith("data:audio/wav;base64,")

            # 8. 删除音色 -> DB 记录与物理文件一并删除
            r_del = await ac.delete(f"/api/voice/profiles/{p1['id']}")
            assert r_del.status_code == 200
            assert not file1.exists()
            remaining = (await ac.get("/api/voice/profiles")).json()
            assert [x["id"] for x in remaining] == [p2["id"]]
    finally:
        app.dependency_overrides.pop(get_session, None)
        app.dependency_overrides.pop(get_current_user, None)
