"""多模态图生图 & 交互海报底座能力单测:
- P0-1 tool:image_edit (单图/批量并发/双协议/主备熔断)
- P0-2 用户上传 data:image/* 自动落盘为签名 URL 并透传 tool:image_edit
- P0-3 tool:html_render 自定义视口竖屏长图(不触发多页 deck warning)
"""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from agentplatform.config import settings
from agentplatform.core.agent import html_render, image_edit
from agentplatform.core.chat.service import _persist_data_url_image

_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
_PNG_B64 = base64.b64encode(_PNG_BYTES).decode("ascii")
_PNG_DATA_URL = f"data:image/png;base64,{_PNG_B64}"


async def test_p0_2_persist_data_url_and_image_edit_single(monkeypatch: pytest.MonkeyPatch) -> None:
    image_edit.reset_circuit_breaker()
    monkeypatch.setattr(settings, "image_edit_base_url", "https://primary.test/v1")
    monkeypatch.setattr(settings, "image_edit_api_key", "pk-1")
    monkeypatch.setattr(settings, "image_edit_protocol", "openai_edits")
    monkeypatch.setattr(settings, "fallback_image_edit_base_url", "")
    monkeypatch.setattr(settings, "public_api_base", "")

    # 1. data:image/* 自动落盘为 /api/files/raw 签名 URL
    signed_src = _persist_data_url_image(_PNG_DATA_URL)
    assert signed_src.startswith("/api/files/raw?")

    # 2. 通过 latest_user_image 直接读取落盘原图并调用 /images/edits
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        assert request.url.path.endswith("/images/edits")
        return httpx.Response(200, json={"data": [{"b64_json": _PNG_B64}]})

    res = json.loads(
        await image_edit.run(
            {"source_image_ref": "latest_user_image", "prompt": "换成复古胶片风格"},
            session_images=[signed_src],
            transport=httpx.MockTransport(handler),
        )
    )
    assert res["ok"] is True
    assert res["succeeded"] == 1
    assert res["images"][0]["url"].startswith("/api/files/raw?")
    assert len(seen_urls) == 1


async def test_p0_1_image_edit_batch_partial_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    image_edit.reset_circuit_breaker()
    monkeypatch.setattr(settings, "image_edit_base_url", "https://primary.test/v1")
    monkeypatch.setattr(settings, "image_edit_api_key", "pk-1")
    monkeypatch.setattr(settings, "image_edit_protocol", "openai_edits")
    monkeypatch.setattr(settings, "fallback_image_edit_base_url", "")
    monkeypatch.setattr(settings, "public_api_base", "")

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8", errors="ignore")
        if "FAIL_ME" in body:
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(200, json={"data": [{"b64_json": _PNG_B64}]})

    tasks = [
        {"id": "style-1", "prompt": "暖棕发色"},
        {"id": "style-2", "prompt": "冷茶发色"},
        {"id": "style-3", "prompt": "FAIL_ME"},
        {"id": "style-4", "prompt": "法式慵懒卷"},
        {"id": "style-5", "prompt": "高颅顶锁骨发"},
    ]
    res = json.loads(
        await image_edit.run(
            {"source_image_url": _PNG_DATA_URL, "tasks": tasks},
            transport=httpx.MockTransport(handler),
        )
    )
    assert res["ok"] is True
    assert res["total"] == 5
    assert res["succeeded"] == 4
    by_id = {r["id"]: r for r in res["results"]}
    assert by_id["style-3"]["ok"] is False
    assert by_id["style-1"]["ok"] is True and by_id["style-1"]["url"].startswith("/api/files/raw?")


async def test_p0_1_circuit_breaker_fallback_to_json_generations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image_edit.reset_circuit_breaker()
    monkeypatch.setattr(settings, "image_edit_base_url", "https://primary.test/v1")
    monkeypatch.setattr(settings, "image_edit_api_key", "pk-1")
    monkeypatch.setattr(settings, "image_edit_protocol", "openai_edits")
    monkeypatch.setattr(settings, "fallback_image_edit_base_url", "https://fallback.test/v1")
    monkeypatch.setattr(settings, "fallback_image_edit_api_key", "fk-1")
    monkeypatch.setattr(settings, "fallback_image_edit_protocol", "json_generations")
    monkeypatch.setattr(settings, "image_edit_cb_threshold", 2)
    monkeypatch.setattr(settings, "image_edit_cb_cooldown_s", 60)
    monkeypatch.setattr(settings, "public_api_base", "")

    primary_hits = 0
    fallback_hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal primary_hits, fallback_hits
        if request.url.host == "primary.test":
            primary_hits += 1
            return httpx.Response(502, json={"error": "upstream down"})
        fallback_hits += 1
        assert request.url.path.endswith("/images/generations")
        payload = json.loads(request.content.decode("utf-8"))
        assert payload["image"].startswith("data:image/png;base64,")
        return httpx.Response(200, json={"data": [{"b64_json": _PNG_B64}]})

    transport = httpx.MockTransport(handler)
    # 连续 2 次主通道失败后熔断打开, 第 3 次不再打主通道直接走备通道
    for _ in range(3):
        res = json.loads(
            await image_edit.run(
                {"source_image_url": _PNG_DATA_URL, "prompt": "换装"},
                transport=transport,
            )
        )
        assert res["ok"] is True
        assert res["results"][0]["channel"] == "fallback"

    assert primary_hits == 2
    assert fallback_hits == 3


async def test_p0_3_html_render_custom_vertical_viewport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "render_service_url", "http://render.test:8001")
    monkeypatch.setattr(settings, "public_api_base", "")

    captured_payload: dict = {}

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None):
            captured_payload.update(json or {})
            return httpx.Response(
                200,
                json={"files": {"png": [_PNG_B64]}, "pages": 1},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

    res = json.loads(
        await html_render.run(
            {
                "html": "<html><body><h1>竖屏海报</h1></body></html>",
                "formats": ["png"],
                "width": 750,
                "height": 1334,
                "scale": 2,
                "full_page": True,
            }
        )
    )
    assert res["ok"] is True
    assert "warning" not in res  # 自定义视口竖屏海报不应触发多页 deck warning
    assert len(res["png_urls"]) == 1
    assert captured_payload["width"] == 750
    assert captured_payload["height"] == 1334
    assert captured_payload["full_page"] is True
    assert captured_payload["scale"] == 2
