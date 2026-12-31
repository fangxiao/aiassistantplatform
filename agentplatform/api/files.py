"""文件预览与下载接口 (支持 HTML 实时在线预览与附件下载)。

安全边界(2026-09-17 收敛;2026-09-26 增加签名 URL):
- 默认需要登录(get_current_user);
- 路径白名单:仅允许访问 cwd、~/.agentplatform 及 settings.file_serve_roots
  配置的额外根目录内的文件——修复此前任意绝对路径可读的越权问题;
- **签名豁免**:携带有效 sig/exp(HMAC-SHA256,密钥=SECRET_KEY)的 URL 免头访问。
  动机:HTML 产物里的 <img>、新标签页 <a> 等上下文无法携带 Bearer 头,
  无签名则此类图片/链接必然 401(用户实测文章配图全裂)。签名与路径绑定
  且带过期时间,等效 S3 presigned URL 的安全性。
"""

import hashlib
import hmac
import mimetypes
import time
import uuid
from pathlib import Path
from urllib.parse import unquote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession as _AsyncSession
from pydantic import BaseModel
from sqlalchemy import select as _select
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.db.session import get_session
from agentplatform.core.kb.model import KbVisibility, KnowledgeBase
from fastapi.responses import FileResponse

from agentplatform.config import settings
from agentplatform.core.auth.dependencies import get_current_user, get_optional_current_user
from agentplatform.core.auth.model import User

router = APIRouter(prefix="/files", tags=["files"])

# 签名 URL 有效期:预览文章/配图的典型消费窗口(7 天)
FILE_URL_SIG_TTL = 7 * 24 * 3600


def sign_file_path(path: str, ttl: int = FILE_URL_SIG_TTL) -> str:
    """为文件路径生成带签名的 /api/files/raw 相对 URL(免 Bearer 访问)。

    容器内数据根位于 /root/.agentplatform,若直接签名绝对路径会命中
    _sensitive_path 的 ^/root/ 黑名单并返回 404(且泄露容器路径)。
    故将 ~/.agentplatform/ 下的路径归一化为相对路径再签名。
    """
    raw = str(path)
    try:
        p = Path(raw)
        if p.is_absolute():
            data_root = (Path.home() / ".agentplatform").resolve()
            resolved = p.resolve()
            if data_root in resolved.parents:
                raw = resolved.relative_to(data_root).as_posix()
    except (OSError, ValueError):
        pass
    exp = str(int(time.time()) + ttl)
    sig = _file_sig(raw, exp)
    return f"/api/files/raw?{urlencode({'path': raw, 'exp': exp, 'sig': sig})}"


def _file_sig(path: str, exp: str) -> str:
    msg = f"{path}:{exp}".encode()
    return hmac.new(settings.secret_key.encode(), msg, hashlib.sha256).hexdigest()


def _sig_valid(path: str, exp: str | None, sig: str | None) -> bool:
    if not exp or not sig:
        return False
    if not exp.isdigit() or int(exp) < time.time():
        return False
    return hmac.compare_digest(_file_sig(path, exp), sig)


def _allowed_roots() -> list[Path]:
    """可访问的根目录(解析符号链接后匹配)。"""
    candidates = [
        Path.cwd(),
        Path.home() / ".agentplatform",
        *(Path(p).expanduser() for p in settings.file_serve_roots),
    ]
    return [c.resolve() for c in candidates if c.exists()]


def _within_roots(p: Path, roots: list[Path]) -> bool:
    return any(p == root or root in p.parents for root in roots)


def _sensitive_path(p: str) -> bool:
    """敏感路径黑名单(M47-8/设计 033):白名单之外先拒。

    cwd 是白名单根之一,仓库 .env(SECRET_KEY)曾可被任意登录用户直读
    (20261022 审计发现)。名单:密钥/凭据/仓库元数据/系统目录。
    """
    import re

    lowered = p.lower()
    if re.search(
        r"(^|[/.])(\.env|\.git|\.ssh|\.aws|\.kube)([/.]|$)|\.pem$|\.key$|_secret|credential|/etc/|^/root/|^/proc/|^/sys/|^/dev/",
        lowered,
    ):
        return True
    return False


def _resolve_file_path(raw_path: str) -> Path:
    """解析并校验文件路径:相对路径在白名单根下查找;绝对路径须落在白名单内。

    敏感路径黑名单先于白名单判定(M47-8);越权与被禁统一 404,不泄露存在性。
    """
    decoded = unquote(raw_path).strip()
    if decoded.startswith("file://"):
        decoded = decoded[7:]
    if not decoded:
        raise HTTPException(status_code=422, detail="路径为空")
    if _sensitive_path(decoded):
        raise HTTPException(status_code=404, detail=f"文件不存在: {raw_path}")

    roots = _allowed_roots()
    p = Path(decoded)

    if p.is_absolute():
        p = p.resolve()
        # 数据目录路径翻译(T18.16):本地 CLI(宿主机)产出的 /Users/<u>/.agentplatform/...
        # 在服务端(容器)按字面解析不存在——统一映射到本服务数据根;翻译后仍受白名单约束
        if not p.exists() and ".agentplatform" in p.parts:
            parts = p.parts
            idx = parts.index(".agentplatform")
            translated = Path.home() / ".agentplatform" / Path(*parts[idx + 1 :])
            if translated.exists():
                p = translated
    else:
        # 相对路径:在白名单根下找第一个命中的文件(保持旧版候选目录语义)
        found = next(
            (c.resolve() for c in (root / decoded for root in roots) if c.exists() and c.is_file()),
            None,
        )
        if found is None:
            raise HTTPException(status_code=404, detail=f"文件不存在: {raw_path}")
        p = found

    if not p.exists() or not p.is_file():
        raise HTTPException(status_code=404, detail=f"文件不存在: {raw_path}")
    if not _within_roots(p, roots):
        # 越权路径不泄露白名单细节
        raise HTTPException(status_code=404, detail=f"文件不存在: {raw_path}")

    return p


@router.get("/raw")
async def get_raw_file(
    path: str = Query(..., description="文件路径(限白名单根目录内)"),
    exp: str | None = Query(None, description="签名过期时间戳(与 sig 配对使用)"),
    sig: str | None = Query(None, description="HMAC-SHA256 路径签名"),
    user: User | None = Depends(get_optional_current_user),
):
    """在线直接预览文件 (如 HTML 网页直接在浏览器渲染展示)。

    鉴权:有效签名(sig/exp)免头访问;否则需登录——<img>/<a> 等上下文
    无法携带 Bearer,签名是此类场景唯一可行通道。
    """
    if not _sig_valid(path, exp, sig) and user is None:
        raise HTTPException(
            status_code=401, detail={"code": "unauthorized", "message": "缺少认证令牌"}
        )
    target = _resolve_file_path(path)
    mime_type, _ = mimetypes.guess_type(target.name)
    if not mime_type:
        _extra_mimes = {
            ".html": "text/html; charset=utf-8",
            ".webm": "audio/webm",
            ".m4a": "audio/mp4",
            ".ogg": "audio/ogg",
            ".opus": "audio/opus",
            ".flac": "audio/flac",
        }
        mime_type = _extra_mimes.get(target.suffix.lower(), "application/octet-stream")

    return FileResponse(
        target,
        media_type=mime_type,
        headers={"Content-Disposition": "inline"},
    )


@router.get("/download")
async def download_file(
    path: str = Query(..., description="文件路径(限白名单根目录内)"),
    exp: str | None = Query(None, description="签名过期时间戳(与 sig 配对使用)"),
    sig: str | None = Query(None, description="HMAC-SHA256 路径签名"),
    user: User | None = Depends(get_optional_current_user),
):
    """下载文件附件(鉴权规则同 /raw:签名或登录)。"""
    if not _sig_valid(path, exp, sig) and user is None:
        raise HTTPException(
            status_code=401, detail={"code": "unauthorized", "message": "缺少认证令牌"}
        )
    target = _resolve_file_path(path)
    mime_type, _ = mimetypes.guess_type(target.name)
    if not mime_type:
        mime_type = "application/octet-stream"

    return FileResponse(
        target,
        media_type=mime_type,
        filename=target.name,
    )


@router.get("/img", operation_id="proxy_image_get")
@router.head("/img", operation_id="proxy_image_head")
async def proxy_image(
    u: str = Query(..., description="外链图片 URL"),
    exp: str | None = Query(None, description="签名过期时间戳"),
    sig: str | None = Query(None, description="HMAC 签名"),
    user: User | None = Depends(get_optional_current_user),
):
    """外链图片代理缓存(优化项8):服务端抓取+落盘缓存,免头签名访问。

    鉴权:有效签名或登录; SSRF 防护:仅公网 http/https;仅图片内容,≤10MB。
    """
    if not (u.startswith("http://") or u.startswith("https://")):
        raise HTTPException(status_code=422, detail="URL 需为 http/https")
    if not _sig_valid(f"img:{u}", exp, sig) and user is None:
        raise HTTPException(
            status_code=401, detail={"code": "unauthorized", "message": "缺少认证令牌"}
        )
    import httpx as _httpx

    from agentplatform.core.agent.img_proxy import fetch_and_cache

    try:
        cached = await fetch_and_cache(u)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except _httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=502, detail=f"上游图片获取失败: HTTP {exc.response.status_code}")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"图片获取失败: {type(exc).__name__}")
    media_type, _ = mimetypes.guess_type(cached.name)
    return FileResponse(cached, media_type=media_type or "image/png", headers={"Cache-Control": "public, max-age=604800"})


@router.get("/sign")
async def sign_file_url(
    path: str = Query(..., description="白名单内的文件路径"),
    user: User = Depends(get_current_user),
) -> dict:
    """为白名单内文件生成带签名的免头访问 URL(登录用户专用)。"""
    target = _resolve_file_path(path)  # 复用白名单校验
    signed = sign_file_path(str(target))
    if settings.public_api_base:
        signed = settings.public_api_base.rstrip("/") + signed
    return {"url": signed}


_AUDIO_MIME_TO_EXT: dict[str, str] = {
    "audio/webm": ".webm",
    "video/webm": ".webm",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/m4a": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/aac": ".aac",
}

_ALLOWED_AUDIO_EXTS = (".webm", ".mp4", ".m4a", ".mp3", ".mpeg", ".wav", ".ogg", ".flac", ".aac")
_MAX_UPLOAD_BYTES = 10 * 1024 * 1024


@router.post("/upload")
async def upload_image(
    file: UploadFile,
    db: _AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """对话附件上传(图片/音频/文档)——对象存储化(dataURL 不再直存消息表)。

    存 ~/.agentplatform/uploads/,返回白名单内可预览的 /api/files/raw URL。
    """
    from agentplatform.core.analytics.context import get_app_id
    from agentplatform.core.ops.guard import enforce_app_guard

    await enforce_app_guard(db, get_app_id())
    raw_ct = (file.content_type or "").split(";", 1)[0].strip().lower()
    fname_lower = (file.filename or "").lower()
    # 允许图片、常见音频(webm/mp4/mpeg/wav/ogg 等)及单文档即问(pdf/md/txt/docx/xlsx/pptx)
    allowed = (
        raw_ct.startswith("image/")
        or raw_ct.startswith("audio/")
        or raw_ct == "video/webm"
        or raw_ct
        in (
            "application/pdf",
            "text/markdown",
            "text/plain",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        or fname_lower.endswith(
            (".pdf", ".md", ".markdown", ".txt", ".docx", ".xlsx", ".pptx", *_ALLOWED_AUDIO_EXTS)
        )
    )
    if not allowed:
        raise HTTPException(
            status_code=422,
            detail={"code": "validation_error", "message": "仅支持图片、音频或 PDF/Word/Excel/Markdown/文本"},
        )
    data = await file.read()
    if len(data) > _MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=422, detail={"code": "validation_error", "message": "文件不能超过 10MB"})

    import uuid as _uuid

    from agentplatform.core.db.engine import SessionLocal  # noqa: F401  保持 DB 依赖标注一致

    uploads = Path.home() / ".agentplatform" / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    suffix = Path(file.filename or "").suffix.lower() or _AUDIO_MIME_TO_EXT.get(raw_ct) or ".png"
    target = uploads / f"{_uuid.uuid4().hex}{suffix}"
    target.write_bytes(data)

    # 签名 URL:<img> 无法携带 Bearer;public_api_base 配置时返回绝对地址
    signed = sign_file_path(str(target))
    if settings.public_api_base:
        signed = settings.public_api_base.rstrip("/") + signed

    # 20261015「我的文件」:上传留痕,供面板列全量附件与一键转存知识库
    from agentplatform.core.files.model import UserFile

    db.add(
        UserFile(
            user_id=str(user.id),
            path=str(target),
            name=file.filename or target.name,
            size=len(data),
            mime=file.content_type or "application/octet-stream",
        )
    )
    await db.commit()

    return {"url": signed, "size": len(data)}


class FileOut(BaseModel):
    id: uuid.UUID
    name: str
    size: int
    mime: str
    url: str
    created_at: str


@router.get("/mine", response_model=list[FileOut])
async def my_files(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> list[FileOut]:
    """我的文件:当前用户上传过的全部附件(20261015「我的文件」面板数据源)。"""
    from sqlalchemy import select as _select

    from agentplatform.core.files.model import UserFile

    rows = (
        await session.scalars(
            _select(UserFile)
            .where(UserFile.user_id == str(user.id))
            .order_by(UserFile.created_at.desc())
            .limit(200)
        )
    ).all()
    out: list[FileOut] = []
    for r in rows:
        signed = sign_file_path(r.path)
        if settings.public_api_base:
            signed = settings.public_api_base.rstrip("/") + signed
        out.append(
            FileOut(
                id=r.id,
                name=r.name,
                size=r.size,
                mime=r.mime,
                url=signed,
                created_at=r.created_at.isoformat(),
            )
        )
    return out


class IngestIn(BaseModel):
    kb_id: uuid.UUID | None = None  # None → 建/复用「我的知识库」个人默认库


@router.post("/{file_id}/ingest")
async def ingest_to_kb(
    file_id: uuid.UUID,
    payload: IngestIn,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """把「我的文件」转存知识库:公共库(有写权限)或个人默认库(20261015)。

    直读服务端本地文件走 KB 摄取管道(parse→chunk→embed),不经二次上传。
    """
    from pathlib import Path as _Path

    from fastapi import HTTPException as _HTTPException

    from agentplatform.core.files.model import UserFile
    from agentplatform.core.kb import pipeline as kb_pipeline
    from agentplatform.core.kb import service as kb_service

    uf = await session.get(UserFile, file_id)
    if uf is None or uf.user_id != str(user.id):
        raise _HTTPException(status_code=404, detail={"code": "not_found", "message": "文件不存在"})

    if payload.kb_id is not None:
        kb = await kb_service.get_kb(session, payload.kb_id)
        if kb is None or not await kb_service.can_write(session, kb, user):
            raise _HTTPException(
                status_code=404, detail={"code": "not_found", "message": "知识库不存在或无写权限"}
            )
    else:
        # 个人默认库:取/建「我的知识库」(private, owner=当前用户, personal_default)
        kb = (
            await session.scalars(
                _select(KnowledgeBase).where(
                    KnowledgeBase.owner_id == str(user.id),
                    KnowledgeBase.personal_default.is_(True),
                )
            )
        ).first()
        if kb is None:
            kb = KnowledgeBase(
                name="我的知识库",
                slug=f"kb-mine-{uuid.uuid4().hex[:8]}",
                visibility=KbVisibility.private,
                owner_id=str(user.id),
                description="我的个人知识库(随对话自动挂载,可关闭)",
                personal_default=True,
            )
            session.add(kb)
            await session.flush()

    src = _Path(uf.path)
    if not src.exists():
        raise _HTTPException(
            status_code=410, detail={"code": "gone", "message": "文件已过期,请重新上传"}
        )
    # 文件名兜底:回填的历史记录可能缺扩展名(name='raw' 等)——依次回落
    # 存储路径后缀、mime 映射,保证 KB 类型校验(按扩展名)能通过
    filename = uf.name
    if "." not in filename:
        filename = src.name
    if "." not in filename:
        ext_by_mime = {
            "application/pdf": ".pdf",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
            "text/markdown": ".md",
            "text/plain": ".txt",
        }
        filename = f"{src.stem or 'file'}{ext_by_mime.get(uf.mime, '')}"
    try:
        doc = await kb_service.add_document(
            session, kb, user,
            filename=filename,
            mime=uf.mime,
            content=src.read_bytes(),
        )
    except kb_service.KbError as exc:
        raise _HTTPException(status_code=400, detail={"code": "kb_error", "message": str(exc)}) from exc
    await session.commit()
    kb_pipeline.enqueue_document(doc.id)
    return {
        "doc_id": str(doc.id),
        "kb_id": str(kb.id),
        "kb_name": kb.name,
        "personal_default": bool(kb.personal_default),
    }


# ── M48.5/设计 037:个人工作空间一期(保存文档/配额/双分组) ────────────────────


class SaveMessageIn(BaseModel):
    session_id: uuid.UUID
    message_id: uuid.UUID


def _quota_bytes() -> int:
    from agentplatform.config import settings

    return settings.storage_quota_mb * 1024 * 1024


async def _used_bytes(db: AsyncSession, user_id: str) -> int:
    """个人空间已用:user_files(上传)+ artifacts 文件类(doc/html/image)本体大小。"""
    from pathlib import Path as _P

    from sqlalchemy import select as _sel

    from agentplatform.core.artifacts.model import Artifact
    from agentplatform.core.files.model import UserFile

    used = 0
    for row in await session_scalars_or_empty(db, _sel(UserFile.path).where(UserFile.user_id == str(user_id))):
        p = _P(str(row)) if row else None
        if p and p.is_file():
            used += p.stat().st_size
    for row in await session_scalars_or_empty(
        db,
        _sel(Artifact.path).where(Artifact.user_id == (uuid.UUID(user_id) if isinstance(user_id, str) and len(user_id) == 36 else user_id)),
    ):
        p = _P(str(row)) if row else None
        if p and p.is_file():
            used += p.stat().st_size
    return used


async def session_scalars_or_empty(db, stmt):
    try:
        return list(await db.scalars(stmt))
    except Exception:  # noqa: BLE001 计量失败不阻塞
        return []


@router.post("/save-message")
async def save_message_as_doc(
    payload: SaveMessageIn,
    db: _AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """消息卡「保存为文档」(M48.5 一期):消息正文落盘 md + artifacts 登记 kind=doc。"""
    from datetime import UTC, datetime

    from agentplatform.core.artifacts.model import Artifact
    from agentplatform.core.message.model import Message
    from agentplatform.core.message.service import blocks_to_text
    from agentplatform.core.session.model import Session

    sess = await db.get(Session, payload.session_id)
    if sess is None or (sess.user_id and str(sess.user_id) != str(user.id)):
        raise HTTPException(status_code=404, detail={"message": "会话不存在"})
    msg = await db.get(Message, payload.message_id)
    if msg is None or msg.session_id != payload.session_id or msg.role.value != "assistant":
        raise HTTPException(status_code=404, detail={"message": "消息不存在"})

    text = blocks_to_text(msg.blocks or []).strip()
    if not text:
        raise HTTPException(status_code=400, detail={"message": "该消息没有可保存的文本内容"})

    used = await _used_bytes(db, str(user.id))
    content = text.encode("utf-8")
    if used + len(content) > _quota_bytes():
        raise HTTPException(
            status_code=400,
            detail={"code": "quota_exceeded", "message": f"个人空间已满({used // 1048576}MB/{_quota_bytes() // 1048576}MB),请清理后重试"},
        )

    uploads = Path.home() / ".agentplatform" / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    name = f"doc-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{payload.message_id.hex[:6]}.md"
    target = uploads / name
    target.write_bytes(content)
    db.add(
        Artifact(
            user_id=user.id,
            session_id=payload.session_id,
            kind="doc",
            title=f"{sess.title or '会话'} · 文档",
            path=str(target),
        )
    )
    await db.commit()
    return {"ok": True, "filename": name, "path": str(target)}


@router.get("/space")
async def my_space(
    db: _AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """个人空间用量与两组清单(M48.5:容量仪表盘 + 我上传的/助手生成的)。"""
    from sqlalchemy import select as _sel

    from agentplatform.core.artifacts.model import Artifact

    used = await _used_bytes(db, str(user.id))
    docs = (
        await db.scalars(
            _sel(Artifact)
            .where(Artifact.user_id == user.id)
            .order_by(Artifact.created_at.desc())
            .limit(100)
        )
    ).all()
    return {
        "used_bytes": used,
        "quota_bytes": _quota_bytes(),
        "generated": [
            {
                "id": str(a.id),
                "kind": a.kind,
                "title": a.title,
                "path": a.path,
                "created_at": a.created_at.isoformat() if a.created_at else None,
                "url": sign_file_path(a.path) if a.path else None,
            }
            for a in docs
        ],
    }


@router.post("/artifacts/{artifact_id}/ingest")
async def ingest_artifact_to_kb(
    artifact_id: uuid.UUID,
    db: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """产出物转存个人知识库(M48.5 二期):doc/html 文本入库,随个人默认库自动挂载。

    闭环:对话产出物 → 沉淀为知识 → 会话自动检索(hub 20261022-1007 联动诉求)。
    """
    from sqlalchemy import select as _sel

    from agentplatform.core.artifacts.model import Artifact
    from agentplatform.core.kb import service as kb_service
    from agentplatform.core.kb.pipeline import parse_document

    art = await db.get(Artifact, artifact_id)
    if art is None or str(art.user_id) != str(user.id) or not art.path:
        raise HTTPException(status_code=404, detail={"message": "交付物不存在"})
    local = Path(art.path)
    if not local.is_file():
        raise HTTPException(status_code=404, detail={"message": "文件已不存在"})
    if art.kind not in ("doc", "html"):
        raise HTTPException(status_code=400, detail={"message": "仅文档类产出物可转存(doc/html)"})

    from agentplatform.core.kb import service as kb_service

    text = parse_document("text/html" if art.kind == "html" else "text/markdown", local) or ""
    # 个人默认库惰性建(与 /{file_id}/ingest 同款语义)
    from sqlalchemy import select as _s2

    from agentplatform.core.kb.model import KbVisibility, KnowledgeBase

    kb = (
        await db.scalars(
            _s2(KnowledgeBase).where(
                KnowledgeBase.owner_id == str(user.id),
                KnowledgeBase.personal_default.is_(True),
            )
        )
    ).first()
    if kb is None:
        kb = KnowledgeBase(
            name="我的知识库", slug=f"kb-mine-{uuid.uuid4().hex[:8]}",
            visibility=KbVisibility.private, owner_id=str(user.id),
            description="我的个人知识库(随对话自动挂载,可关闭)", personal_default=True,
        )
        db.add(kb)
        await db.flush()
    await kb_service.add_document_from_text(
        db, kb, user,
        title=art.title or local.name, content=text,
        source={"app": "personal_space", "artifact_id": str(art.id)},
    )
    await db.commit()
    return {"ok": True, "kb_id": str(kb.id), "kb_name": kb.name}
