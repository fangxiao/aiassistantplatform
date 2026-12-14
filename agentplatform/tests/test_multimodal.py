"""多模态输入测试(设计 012):schema 校验/消息块/多部分 content/模型路由。"""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.agent.messages import build_messages
from agentplatform.core.message.service import save_user_message

TINY_PNG = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="


class TestBuildMessages:
    def test_images_multi_part_content(self) -> None:
        """含图消息:最新 user content 转多部分(text + image_url)。"""
        msgs = build_messages(None, [], "这是什么", images=[TINY_PNG])
        assert len(msgs) == 1 and msgs[0]["role"] == "user"
        parts = msgs[0]["content"]
        assert parts[0] == {"type": "text", "text": "这是什么"}
        assert parts[1]["type"] == "image_url"
        assert parts[1]["image_url"]["url"] == TINY_PNG

    def test_images_without_text(self) -> None:
        msgs = build_messages(None, [], "", images=[TINY_PNG])
        assert msgs[0]["content"][0]["text"] == "请看这些图片"

    def test_no_images_stays_plain(self) -> None:
        msgs = build_messages(None, [], "纯文本")
        assert msgs[0]["content"] == "纯文本"

    def test_history_unaffected(self) -> None:
        """历史不含图(设计取舍:base64 不进后续上下文)。"""
        msgs = build_messages(None, [{"role": "user", "content": "前文"}], "带图问", images=[TINY_PNG])
        assert msgs[0]["content"] == "前文"
        assert isinstance(msgs[1]["content"], list)


class TestSaveUserMessage:
    async def _make_session(self, session: AsyncSession) -> uuid.UUID:
        from agentplatform.core.session.service import create_session

        s = await create_session(session, plugin_id=None)
        return s.id

    async def test_blocks_with_images(self, session: AsyncSession) -> None:
        sid = await self._make_session(session)
        msg = await save_user_message(session, sid, "看这张图", images=[TINY_PNG])
        types = [b["type"] for b in msg.blocks]
        assert types == ["markdown", "image"]
        assert msg.blocks[1]["data"]["url"] == TINY_PNG

    async def test_image_only_message(self, session: AsyncSession) -> None:
        sid = await self._make_session(session)
        msg = await save_user_message(session, sid, "", images=[TINY_PNG])
        assert [b["type"] for b in msg.blocks] == ["image"]


@pytest.mark.asyncio
class TestSendImageValidation:
    async def test_reject_non_image_data(self, client: AsyncClient) -> None:
        sid = (await client.post("/api/chat/sessions", json={})).json()["id"]
        r = await client.post(
            f"/api/chat/sessions/{sid}/messages",
            json={"content": "x", "images": ["data:text/html;base64,PGI+"]},
        )
        assert r.status_code == 422

    async def test_reject_oversize(self, client: AsyncClient) -> None:
        import base64

        big = base64.b64encode(b"x" * (5 * 1024 * 1024 + 1)).decode()
        sid = (await client.post("/api/chat/sessions", json={})).json()["id"]
        r = await client.post(
            f"/api/chat/sessions/{sid}/messages",
            json={"content": "x", "images": [f"data:image/png;base64,{big}"]},
        )
        assert r.status_code == 422

    async def test_accept_valid_image_sse(self, client: AsyncClient) -> None:
        sid = (await client.post("/api/chat/sessions", json={})).json()["id"]
        r = await client.post(
            f"/api/chat/sessions/{sid}/messages",
            json={"content": "这是什么", "images": [TINY_PNG]},
        )
        assert r.status_code == 200
        assert "event:" in r.text  # SSE 流


TINY_WAV_B64 = "UklGRiQAAABXQVZFZm10IBAAAAABAAEARKwAAIhYAQACABAAZGF0YQAAAAA="
TINY_WAV = f"data:audio/wav;base64,{TINY_WAV_B64}"


class TestAudioMultimodalUnit:
    def test_build_messages_with_audios(self) -> None:
        msgs = build_messages(
            None, [], "帮我评测这段发音", audios=[{"data": TINY_WAV_B64, "format": "wav"}]
        )
        assert len(msgs) == 1 and msgs[0]["role"] == "user"
        parts = msgs[0]["content"]
        assert parts[0] == {"type": "text", "text": "帮我评测这段发音"}
        assert parts[1] == {
            "type": "input_audio",
            "input_audio": {"data": TINY_WAV_B64, "format": "wav"},
        }

    def test_build_messages_audio_only_default_text(self) -> None:
        msgs = build_messages(None, [], "", audios=[{"data": TINY_WAV_B64, "format": "wav"}])
        assert msgs[0]["content"][0]["text"] == "请听这段音频"

    def test_build_messages_images_and_audios(self) -> None:
        msgs = build_messages(
            None, [], "", images=[TINY_PNG], audios=[{"data": TINY_WAV_B64, "format": "mp3"}]
        )
        parts = msgs[0]["content"]
        assert parts[0]["text"] == "请看这些图片并听这些音频"
        assert [p["type"] for p in parts] == ["text", "image_url", "input_audio"]

    def test_inline_audio_wav_and_mp3(self) -> None:
        from agentplatform.core.chat.service import _inline_audio, _persist_data_url_audio

        signed = _persist_data_url_audio(TINY_WAV)
        assert "/api/files/raw" in signed
        inlined = _inline_audio(signed)
        assert inlined == {"data": TINY_WAV_B64, "format": "wav"}

        mp3_data = f"data:audio/mpeg;base64,{TINY_WAV_B64}"
        assert _inline_audio(mp3_data) == {"data": TINY_WAV_B64, "format": "mp3"}

    async def test_save_user_message_audio_not_collected_as_doc(
        self, session: AsyncSession
    ) -> None:
        from agentplatform.core.chat.service import _collect_session_doc_urls
        from agentplatform.core.session.service import create_session

        s = await create_session(session, plugin_id=None)
        msg = await save_user_message(
            session, s.id, "听一下", audios=["/api/files/raw?path=/tmp/demo.webm"]
        )
        assert [b["type"] for b in msg.blocks] == ["markdown", "file"]
        assert msg.blocks[1]["data"]["mime"] == "audio/webm"
        assert _collect_session_doc_urls([msg], None) == []


@pytest.mark.asyncio
class TestAudioUploadAndSendValidation:
    async def test_upload_common_audio_mimes(self, client: AsyncClient) -> None:
        for fname, mime in [
            ("rec.webm", "audio/webm;codecs=opus"),
            ("rec.m4a", "audio/mp4"),
            ("rec.mp3", "audio/mpeg"),
            ("rec.wav", "audio/wav"),
        ]:
            r = await client.post(
                "/api/files/upload",
                files={"file": (fname, b"RIFF....WAVEfmt ", mime)},
            )
            assert r.status_code == 200, (fname, r.text)
            body = r.json()
            assert "/api/files/raw" in body["url"]

    async def test_upload_audio_up_to_10mb_and_reject_over_10mb(
        self, client: AsyncClient
    ) -> None:
        r_ok = await client.post(
            "/api/files/upload",
            files={"file": ("mid.wav", b"0" * (6 * 1024 * 1024), "audio/wav")},
        )
        assert r_ok.status_code == 200

        r_big = await client.post(
            "/api/files/upload",
            files={"file": ("big.wav", b"0" * (10 * 1024 * 1024 + 1), "audio/wav")},
        )
        assert r_big.status_code == 422

    async def test_reject_invalid_audio_in_chat(self, client: AsyncClient) -> None:
        sid = (await client.post("/api/chat/sessions", json={})).json()["id"]
        r = await client.post(
            f"/api/chat/sessions/{sid}/messages",
            json={"content": "x", "audios": ["data:text/plain;base64,aGk="]},
        )
        assert r.status_code == 422

    async def test_reject_oversize_audio_in_chat(self, client: AsyncClient) -> None:
        import base64

        big = base64.b64encode(b"x" * (10 * 1024 * 1024 + 1)).decode()
        sid = (await client.post("/api/chat/sessions", json={})).json()["id"]
        r = await client.post(
            f"/api/chat/sessions/{sid}/messages",
            json={"content": "x", "audios": [f"data:audio/wav;base64,{big}"]},
        )
        assert r.status_code == 422

    async def test_accept_uploaded_audio_and_data_url_sse(self, client: AsyncClient) -> None:
        up = await client.post(
            "/api/files/upload",
            files={"file": ("speak.wav", b"RIFF....WAVEfmt ", "audio/wav")},
        )
        assert up.status_code == 200
        audio_url = up.json()["url"]

        sid = (await client.post("/api/chat/sessions", json={})).json()["id"]
        r = await client.post(
            f"/api/chat/sessions/{sid}/messages",
            json={"content": "评测这段录音", "audios": [audio_url, TINY_WAV]},
        )
        assert r.status_code == 200
        assert "event:" in r.text


@pytest.mark.asyncio
class TestAudioUploadNoDb:
    """无 PG 环境下直测 /api/files/upload 音频 MIME 放行与 10MB 上限。"""

    async def test_upload_audio_mimes_and_10mb_limit(self) -> None:
        from types import SimpleNamespace
        from httpx import ASGITransport
        from agentplatform.core.auth.dependencies import get_current_user
        from agentplatform.core.db.session import get_session
        from agentplatform.main import app

        class _FakeDB:
            def add(self, _obj) -> None:
                pass

            async def commit(self) -> None:
                pass

        async def _fake_user():
            return SimpleNamespace(id=uuid.uuid4())

        async def _fake_db():
            yield _FakeDB()

        app.dependency_overrides[get_current_user] = _fake_user
        app.dependency_overrides[get_session] = _fake_db
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                for fname, mime in [
                    ("rec.webm", "audio/webm;codecs=opus"),
                    ("rec.m4a", "audio/mp4"),
                    ("rec.mp3", "audio/mpeg"),
                    ("rec.wav", "audio/wav"),
                ]:
                    r = await ac.post(
                        "/api/files/upload",
                        files={"file": (fname, b"RIFF....WAVEfmt ", mime)},
                    )
                    assert r.status_code == 200, (fname, r.text)
                    assert "/api/files/raw" in r.json()["url"]

                r_mid = await ac.post(
                    "/api/files/upload",
                    files={"file": ("mid.wav", b"0" * (6 * 1024 * 1024), "audio/wav")},
                )
                assert r_mid.status_code == 200

                r_big = await ac.post(
                    "/api/files/upload",
                    files={"file": ("big.wav", b"0" * (10 * 1024 * 1024 + 1), "audio/wav")},
                )
                assert r_big.status_code == 422

                r_bad = await ac.post(
                    "/api/files/upload",
                    files={"file": ("bad.exe", b"MZ", "application/x-msdownload")},
                )
                assert r_bad.status_code == 422
        finally:
            app.dependency_overrides.pop(get_current_user, None)
            app.dependency_overrides.pop(get_session, None)
