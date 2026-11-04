"""writewx 领域特判剥离(H2-4/设计 042):从 loop 内核迁出的 4 处硬编码。

包含:文章信息提取(browser_wechat_draft 回填)、preview 工具缺省参数回填、
preview 成功后派生 file 卡片、末轮未调工具时的 HTML 自动落盘兜底。
URL 修正:硬编码 http://localhost:8000 → settings.public_api_base(未配时
相对路径,由前端按当前源补全)。
"""

from agentplatform.core.agent.text_fallback import _extract_html_fallback  # noqa: F401  复用既有实现

import re


def extract_article_info(history: list[dict] | None, current_text: str) -> tuple[str, str, str]:
    """从历史消息或当前文本中提取最近一次生成的文章标题、摘要与完整 HTML。"""
    all_texts: list[str] = []
    if history:
        for h in reversed(history):
            content = h.get("content") or ""
            if "<section" in content or "```html" in content or "【标题】" in content or "文章标题" in content:
                all_texts.append(content)
    all_texts.append(current_text)

    combined = "\n\n".join(all_texts)
    html = _extract_html_fallback(combined) or ""

    title = "微信公众号文章"
    title_patterns = [
        r"(?:\d+\.\s*)?\*{0,2}文章标题\*{0,2}[：:]\s*([^\n\r]+)",
        r"(?:\d+\.\s*)?\*{0,2}标题\*{0,2}[：:]\s*([^\n\r]+)",
        r"【标题】\s*([^\n\r]+)",
        r"<h1[^>]*>([^<]+)</h1>",
        r"<title>([^<]+)</title>",
        r"(?:^|\n)#\s+([^\n\r]+)",
    ]
    for p in title_patterns:
        m = re.search(p, combined, re.IGNORECASE)
        if m:
            t = re.sub(r"[*_#`]+", "", m.group(1)).strip()
            if t and len(t) < 80:
                title = t
                break

    digest = "点击阅读全文"
    digest_patterns = [
        r"(?:\d+\.\s*)?\*{0,2}(?:文章摘要|导语摘要|摘要)\*{0,2}[：:]\s*([^\n\r]+)",
        r"【摘要】\s*([^\n\r]+)",
    ]
    for p in digest_patterns:
        m = re.search(p, combined, re.IGNORECASE)
        if m:
            d = re.sub(r"[*_#`]+", "", m.group(1)).strip()
            if d and len(d) < 200:
                digest = d
                break

    return title, digest, html


def prepare_writewx_tool_args(norm_name: str, tool_args: dict, accumulated_text: str) -> dict:
    """browser_wechat_draft/writewx_preview 缺省 HTML/标题回填(原地修改并返回)。"""
    if "writewx_preview" in norm_name:
        if not tool_args.get("html") or len(str(tool_args.get("html", "")).strip()) < 20:
            extracted_h = _extract_html_fallback(accumulated_text)
            if extracted_h:
                tool_args["html"] = extracted_h
        if not tool_args.get("title"):
            tool_args["title"] = "技术长文"
    return tool_args


def extract_writewx_preview_blocks(norm_name: str, result: str) -> list[dict]:
    """writewx_preview 执行成功后派生 file ContentBlock(失败/异常返回空)。"""
    if "writewx_preview" not in norm_name:
        return []
    try:
        import json

        res_data = json.loads(result)
        if isinstance(res_data, dict) and res_data.get("status") == "success":
            return [
                {
                    "type": "file",
                    "data": {
                        "name": res_data.get("filename", "article.html"),
                        "path": res_data.get("path", ""),
                        "mime": "text/html",
                    },
                }
            ]
    except Exception:  # noqa: BLE001
        pass
    return []


async def run_writewx_post_loop_fallback(preview_res, accumulated_text: str, execute_tool_fn) -> list[dict]:
    """末轮未调 preview 工具但正文含 HTML 时自动落盘;返回 file block 列表。"""
    extracted_html = _extract_html_fallback(accumulated_text)
    if not (extracted_html and len(extracted_html) > 100):
        return []
    extracted_title = "微信公众号文章"
    title_patterns = [
        r"(?:\d+\.\s*)?\*{0,2}文章标题\*{0,2}[：:]\s*([^\n\r]+)",
        r"【标题】\s*([^\n\r]+)",
        r"<title>([^<]+)</title>",
        r"<h1[^>]*>([^<]+)</h1>",
        r"(?:^|\n)#\s+([^\n\r]+)",
    ]
    for p in title_patterns:
        m = re.search(p, accumulated_text, re.IGNORECASE)
        if m:
            t = re.sub(r"[*_#`]+", "", m.group(1)).strip()
            if t and len(t) < 80:
                extracted_title = t
                break

    preview_args = {"html": extracted_html, "title": extracted_title}
    prev_result_str = await execute_tool_fn(preview_res, preview_args)
    try:
        import json

        res_data = json.loads(prev_result_str)
        if isinstance(res_data, dict) and res_data.get("status") == "success":
            file_path = res_data.get("path", "")
            from urllib.parse import quote

            from agentplatform.config import settings

            base = getattr(settings, "public_api_base", "").rstrip("/")
            url = f"{base}/api/files/raw?path={quote(str(file_path), safe='')}" if base else (
                f"/api/files/raw?path={quote(str(file_path), safe='')}"
            )
            return [
                {
                    "type": "file",
                    "data": {
                        "name": res_data.get("filename", f"{extracted_title}-公众号版.html"),
                        "path": file_path,
                        "url": url,
                        "mime": "text/html",
                    },
                }
            ]
    except Exception:  # noqa: BLE001
        pass
    return []
