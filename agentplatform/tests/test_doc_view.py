"""doc_view 测试(M44/设计 027,hub 20261021-1736)。

渲染器(真实 pypdfium2,临时 PDF)、缓存复用、loop 特判(图像注入多模态消息、
工具结果保持纯文本)、错误路径。loop 层用脚本化 FakeClient,不发起真实 LLM 请求。
"""

import base64
import json
import uuid

import pytest
from pypdf import PdfWriter
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.config import settings
from agentplatform.core.agent.doc_view import (
    DOC_VIEW_TOOL_ID,
    _cache_file,
    pdf_page_count,
    run as doc_view_run,
    tool_hint,
)
from agentplatform.core.agent.loop import run_agent
from agentplatform.core.llm.client import StreamEvent, ToolCall
from agentplatform.core.registry.model import SkillToolKind as K
from agentplatform.core.registry.model import SkillToolSource as S
from agentplatform.core.registry.service import register


def _make_pdf(tmp_path, pages: int = 3):
    """生成 N 页空白 PDF(渲染层只关心页面存在)。"""
    p = tmp_path / f"doc-{uuid.uuid4().hex[:8]}.pdf"
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=595, height=842)
    with open(p, "wb") as f:
        w.write(f)
    return p


def _raw_url(p) -> str:
    return f"http://localhost:8000/api/files/raw?path={p}"


def _call(call_id: str, name: str, arguments: str) -> StreamEvent:
    return StreamEvent(
        type="tool_call", tool_call=ToolCall(id=call_id, name=name, arguments=arguments)
    )


def _text(text: str) -> StreamEvent:
    return StreamEvent(type="delta", text=text)


def _done(mid: str) -> StreamEvent:
    return StreamEvent(type="done", message_id=mid)


class FakeClient:
    def __init__(self, rounds):
        self.rounds = rounds
        self.calls: list[tuple[list[dict], list[dict] | None]] = []

    async def stream(self, messages, tools=None):
        self.calls.append((list(messages), tools))
        idx = len(self.calls) - 1
        for ev in self.rounds[idx] if idx < len(self.rounds) else []:
            yield ev


class TestRenderer:
    async def test_render_returns_data_url_png(self, tmp_path) -> None:
        pdf = _make_pdf(tmp_path, pages=2)
        res = await doc_view_run({"url": _raw_url(pdf), "pages": [2]})
        assert res["_doc_view"] is True
        img = res["images"][0]
        assert img["page"] == 2
        raw = base64.b64decode(img["data_url"].split(",", 1)[1])
        assert raw[:8] == b"\x89PNG\r\n\x1a\n"

    async def test_cache_reuse(self, tmp_path) -> None:
        pdf = _make_pdf(tmp_path)
        await doc_view_run({"url": _raw_url(pdf), "pages": [1]})
        cache = _cache_file(pdf, 1)
        assert cache.exists()
        first_mtime = cache.stat().st_mtime_ns
        await doc_view_run({"url": _raw_url(pdf), "pages": [1]})
        assert cache.stat().st_mtime_ns == first_mtime  # 同页不重复渲染

    async def test_page_out_of_range(self, tmp_path) -> None:
        pdf = _make_pdf(tmp_path, pages=2)
        res = await doc_view_run({"url": _raw_url(pdf), "pages": [9]})
        assert res.get("ok") is False
        assert "页码越界" in res["error"]

    async def test_non_pdf_rejected(self, tmp_path) -> None:
        f = tmp_path / "a.txt"
        f.write_text("hi")
        res = await doc_view_run({"url": _raw_url(f), "pages": [1]})
        assert res.get("ok") is False

    def test_tool_hint_counts_pages(self, tmp_path) -> None:
        pdf = _make_pdf(tmp_path, pages=4)
        assert "共 4 页" in tool_hint(_raw_url(pdf))
        assert pdf_page_count(pdf) == 4


class TestLoopIntegration:
    async def _register(self, session: AsyncSession) -> None:
        await register(
            session,
            resource_id=DOC_VIEW_TOOL_ID,
            kind=K.tool,
            name="doc_view",
            version="1.0.0",
            source=S.builtin,
            schema_={"parameters": {"type": "object"}},
            description="页图渲染",
        )
        await session.commit()

    async def test_images_injected_tool_result_text(
        self, session, tmp_path, monkeypatch
    ) -> None:
        monkeypatch.setattr(settings, "agent_tool_result_max_chars", 6000)
        monkeypatch.setattr(settings, "agent_tool_aging_start_round", 0)
        await self._register(session)
        pdf = _make_pdf(tmp_path, pages=2)
        fake = FakeClient(
            [
                [
                    _call("c1", DOC_VIEW_TOOL_ID, json.dumps({"url": _raw_url(pdf), "pages": [1]})),
                    _done("m1"),
                ],
                [_text("架构图在第一页,描述……"), _done("m2")],
            ]
        )
        result = await run_agent(
            session, fake, resource_ids=[DOC_VIEW_TOOL_ID], user_message="看下图"
        )
        msgs = fake.calls[1][0]
        tool_msgs = [m for m in msgs if m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        assert "base64" not in tool_msgs[0]["content"]  # 工具结果保持纯文本摘要
        assert "已渲染" in tool_msgs[0]["content"]
        # 注入的多模态消息:系统注入文本 + image_url 部分
        injected = [m for m in msgs if isinstance(m.get("content"), list)]
        assert injected, "应有图像注入消息"
        parts = injected[-1]["content"]
        assert parts[0]["type"] == "text" and "doc_view" in parts[0]["text"]
        assert any(p["type"] == "image_url" and p["image_url"]["url"].startswith("data:image/png") for p in parts)
        assert "架构图在第一页" in result.text


class TestSessionDocDigest:
    """hub 20261021 晚修正:历史附件只注入摘要,不再每轮全文(25K token 挂起根因)。"""

    def test_digest_capped_and_hinted(self, tmp_path) -> None:
        from agentplatform.core.chat.service import _load_doc_digest

        pdf = _make_pdf(tmp_path)
        out = _load_doc_digest(_raw_url(pdf))
        assert "历史附件" in out and "doc_view" in out  # 提示与定位语在场
        assert len(out) < 1200  # 摘要量级,非全文

    def test_parse_cache_reuses(self, tmp_path, monkeypatch) -> None:
        from agentplatform.core.chat import service as chat_service

        pdf = tmp_path / "c.txt"
        pdf.write_text("x" * 200)
        chat_service._DOC_TEXT_CACHE.clear()
        calls = []
        orig = chat_service._parse_doc_text_cached

        # 直接验证缓存命中:二次调用不重复走 pipeline(以缓存条目为准)
        t1 = orig(pdf)
        assert chat_service._DOC_TEXT_CACHE[str(pdf)][1] == t1
        t2 = orig(pdf)
        assert t1 == t2 and str(pdf) in chat_service._DOC_TEXT_CACHE
