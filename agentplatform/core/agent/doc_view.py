"""tool:doc_view —— PDF 页面渲染为图像(M44/设计 027,hub 20261021-1736)。

parse_document 只提 PDF 文本,内嵌架构图/流程图对模型不可见;本工具按需渲染
指定页为 PNG(懒加载,只为被追问的页付费),由 loop 特判注入为多模态图像消息,
模型直接"看图"。与 kb_search/web_search 同款 loop 特判分发。

渲染库选 pypdfium2(PDFium,Apache-2.0/BSD):PyMuPDF 为 AGPL,不引入。
产物缓存于 ~/.agentplatform/docview/(path+mtime+page 哈希),同页不重复渲染。
"""

import base64
import re
import hashlib
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from agentplatform.config import settings

DOC_VIEW_TOOL_ID = "tool:doc_view"

RESOURCE: dict = {
    "id": DOC_VIEW_TOOL_ID,
    "kind": "tool",
    "name": "doc_view",
    "version": "1.0.0",
    "description": (
        "查看 PDF 文档指定页面的图像(架构图/流程图/走势图等内嵌图形)。"
        "当用户追问文档中的图表内容、或文本上下文不足以回答版式相关问题时调用;"
        "传入文件 URL 与 1 基页码(单次至多 3 页)。"
    ),
    "schema": {
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "文档的服务端 raw URL(用户消息附件里的 /api/files/raw 链接)"},
                "pages": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "要查看的 1 基页码列表,如 [3, 5]",
                },
            },
            "required": ["url", "pages"],
        },
        "returns": {"type": "string", "description": "渲染结果摘要(图像由平台注入当轮上下文)"},
    },
}

_RENDER_SCALE = 2.0  # 2x 缩放保证小字可读(设计 027 §3-2)


def _local_path_of(url: str) -> Path | None:
    """服务端 raw URL → 本地路径;非平台文件返回 None。

    容错(hub 20261021-2022):模型偶回传纯文件名——按 uploads 目录回退查找,
    免因 URL 形态差一字而全链路报「不可读」。
    """
    try:
        q = parse_qs(urlparse(url).query).get("path", [""])
        p = Path(q[0]) if q and q[0] else None
        if p and p.exists() and p.is_file():
            return p
    except Exception:  # noqa: BLE001 非法 URL 走文件名回退
        pass
    # 纯文件名回退:uploads 下查找(不自造任意路径,只认该目录)
    name = (url or "").strip().split("?")[0].rsplit("/", 1)[-1]
    if name and re.fullmatch(r"[\w.\-]+", name):
        fallback = Path.home() / ".agentplatform" / "uploads" / name
        if fallback.is_file():
            return fallback
    return None


def _cache_file(local: Path, page: int) -> Path:
    """渲染产物缓存路径(path+mtime+page 哈希):文件更新自动失效。"""
    key = f"{local.resolve()}|{local.stat().st_mtime_ns}|{page}"
    digest = hashlib.sha1(key.encode()).hexdigest()[:16]
    d = Path.home() / ".agentplatform" / "docview"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{digest}.png"


def _render_page(local: Path, page: int) -> bytes:
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(local))
    try:
        if page < 1 or page > len(doc):
            raise ValueError(f"页码越界: {page}(共 {len(doc)} 页)")
        bitmap = doc[page - 1].render(scale=_RENDER_SCALE)
        pil = bitmap.to_pil()
        import io

        buf = io.BytesIO()
        pil.save(buf, format="PNG")
        return buf.getvalue()
    finally:
        doc.close()


def pdf_page_count(local: Path) -> int | None:
    """PDF 页数(pypdf,与 parse_document 同源);非 PDF 返回 None。"""
    try:
        from pypdf import PdfReader

        return len(PdfReader(str(local)).pages)
    except Exception:  # noqa: BLE001
        return None


async def run(args: dict) -> dict:
    """渲染指定页;返回 dict(loop 特判消费,图像不进工具结果字符串)。

    {"_doc_view": True, "images": [{"page", "data_url"}], "summary": str}
    """
    url = str(args.get("url") or "")
    pages_raw = args.get("pages") or []
    if isinstance(pages_raw, (str, int)):
        pages_raw = [pages_raw]
    try:
        pages = sorted({int(p) for p in pages_raw})
    except (TypeError, ValueError):
        pages = []
    pages = pages[: max(1, settings.doc_view_max_pages)]
    local = _local_path_of(url)
    if local is None:
        return {"ok": False, "error": "文档 URL 不可读(需为平台服务端文件链接)"}
    if local.suffix.lower() != ".pdf":
        return {"ok": False, "error": f"仅支持 PDF,收到 {local.suffix or '无后缀'}"}
    if not pages:
        return {"ok": False, "error": "pages 不能为空"}

    images: list[dict] = []
    errors: list[str] = []
    for page in pages:
        try:
            cache = _cache_file(local, page)
            if not cache.exists():
                cache.write_bytes(_render_page(local, page))
            data_url = "data:image/png;base64," + base64.b64encode(cache.read_bytes()).decode()
            images.append({"page": page, "data_url": data_url})
        except ValueError as exc:
            errors.append(str(exc))
        except Exception as exc:  # noqa: BLE001 单页失败跳过
            errors.append(f"第 {page} 页渲染失败: {exc}")
    if not images:
        return {"ok": False, "error": ";".join(errors) or "渲染失败"}
    summary = f"已渲染 {local.name} 第 {'、'.join(str(i['page']) for i in images)} 页为图像并附在本消息后,请直接查看。" + (
        f"(部分页失败: {';'.join(errors)})" if errors else ""
    )
    return {"_doc_view": True, "images": images, "summary": summary}


def tool_hint(url: str) -> str:
    """PDF 文档头的 doc_view 提示行(设计 027 §3-3:仅 PDF 会话注入)。"""
    local = _local_path_of(url)
    n = pdf_page_count(local) if local else None
    if not n:
        return ""
    return f"〔本文档共 {n} 页;如需查看某页图像(图表/架构图),调用 tool:doc_view 传入本文件 URL 与页码〕"
