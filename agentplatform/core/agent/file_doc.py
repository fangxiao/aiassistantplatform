"""tool:file_doc —— 助手直接产出文件(M48.5 二期/设计 037)。

长篇议案/报表不再挤在消息流:助手调用本工具把成品写为文件,归档到
当前用户的个人工作空间(uploads + artifacts 登记),返回签名 URL 供前端
直接打开。与 html_render(渲染引擎)互补:本工具处理纯文本格式直写。
"""

import json
from datetime import UTC, datetime
from pathlib import Path

FILE_DOC_TOOL_ID = "tool:file_doc"

ALLOWED_EXT = {  # v1 纯文本格式(二进制 xlsx 留三期)
    "md": "text/markdown",
    "txt": "text/plain",
    "csv": "text/csv",
    "html": "text/html",
}

RESOURCE: dict = {
    "id": FILE_DOC_TOOL_ID,
    "kind": "tool",
    "name": "file_doc",
    "version": "1.0.0",
    "description": (
        "把完整成稿写入文件并交付给用户(个人工作空间归档)。当产出为长文档、"
        "报表或可下载交付物时调用:filename 含扩展名(md/txt/csv/html),"
        "content 为完整文件内容(不要截断);返回下载链接后在回复中告知用户。"
    ),
    "schema": {
        "parameters": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "文件名,如 合作机构议案.md"},
                "content": {"type": "string", "description": "完整文件内容"},
                "title": {"type": "string", "description": "交付物标题(可省,默认取文件名)"},
            },
            "required": ["filename", "content"],
        },
        "returns": {"type": "string", "description": "JSON:ok/filename/url"},
    },
}


async def run(args: dict, *, user_id: str = "", session_id: str | None = None) -> str:
    from fastapi import HTTPException

    filename = str(args.get("filename") or "").strip()
    content = str(args.get("content") or "")
    title = str(args.get("title") or "").strip() or filename
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if not filename or not content.strip():
        return json.dumps({"ok": False, "error": "filename 与 content 不能为空"}, ensure_ascii=False)
    # 路径清洗:仅取文件名,禁目录与特殊段
    safe_name = Path(filename).name
    if safe_name != filename or ".." in filename or "/" in filename:
        return json.dumps({"ok": False, "error": "filename 仅允许纯文件名(不含路径)"}, ensure_ascii=False)
    if ext not in ALLOWED_EXT:
        return json.dumps({"ok": False, "error": f"仅支持 {'/'.join(sorted(ALLOWED_EXT))},收到 .{ext}"}, ensure_ascii=False)
    if not user_id:
        return json.dumps({"ok": False, "error": "缺少会话用户上下文"}, ensure_ascii=False)

    from agentplatform.api.files import _quota_bytes, _used_bytes
    from agentplatform.core.artifacts.model import Artifact

    from sqlalchemy.ext.asyncio import AsyncSession
    from agentplatform.core.db.engine import SessionLocal

    kind = "doc" if ext in ("md", "txt", "csv") else "html"
    async with SessionLocal() as db:
        blob = content.encode("utf-8")
        used = await _used_bytes(db, user_id)
        if used + len(blob) > _quota_bytes():
            return json.dumps({"ok": False, "error": "用户个人空间配额已满,请提示用户清理"}, ensure_ascii=False)
        uploads = Path.home() / ".agentplatform" / "uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        target = uploads / f"gen-{stamp}-{Path(safe_name).stem}-{hash(safe_name) % 10000:x}.{ext}"
        target.write_bytes(blob)
        db.add(
            Artifact(
                user_id=_to_uuid(user_id), session_id=_to_uuid(session_id) if session_id else None,
                kind=kind, title=title, path=str(target),
            )
        )
        await db.commit()

    from agentplatform.api.files import sign_file_path

    return json.dumps(
        {"ok": True, "filename": safe_name, "path": str(target), "url": sign_file_path(str(target))},
        ensure_ascii=False,
    )


def _to_uuid(v: str | None):
    import uuid as _u

    try:
        return _u.UUID(str(v)) if v else None
    except Exception:  # noqa: BLE001
        return None
