"""知识库服务(设计 008 §3.3 / 需求 005 §F1、F6)。

库 CRUD、可见性判定、文档增删(hash 去重)、配额校验。
角色说明(001 §2.1:MVP 管理员由开发者兼任):public 建库/发布要求 developer 角色。
"""

import hashlib
import re
import uuid
from pathlib import Path

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.config import settings
from agentplatform.core.auth.dependencies import is_developer
from agentplatform.core.auth.model import User, UserRole
from agentplatform.core.kb.model import (
    KbChunk,
    KbDocument,
    KbDocumentStatus,
    KbMember,
    KbOwnerKind,
    KbVisibility,
    KnowledgeBase,
)

SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")  # 注册表 id 组成部分,与 tool:<name> 同风格
ALLOWED_MIME = {
    "md": "text/markdown",
    "txt": "text/plain",
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    # M51-4 KB 图片 OCR:截图/扫描件入知识库可检索
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "bmp": "image/bmp",
}
# 文本直存(设计 008 §11):from-text 接口的合法 mime,html 由 pipeline 去标签
ALLOWED_TEXT_MIME = {"text/markdown", "text/plain", "text/html"}


class KbError(Exception):
    """知识库业务错误(message 面向 API 转化)。"""


def kb_storage_dir(kb_id: uuid.UUID, doc_id: uuid.UUID) -> Path:
    """原始文档存储路径(~/.agentplatform/kb/<kb>/<doc>);MVP 本地存储。"""
    return Path.home() / ".agentplatform" / "kb" / str(kb_id) / str(doc_id)


def is_owner(kb: KnowledgeBase, user_id: str | None) -> bool:
    """用户是否库 owner(owner_kind=user;ADR 0014:owner_id 语义随归属分叉,严禁裸比较)。"""
    return (
        user_id is not None
        and kb.owner_kind == KbOwnerKind.user
        and str(kb.owner_id) == str(user_id)
    )


async def is_plugin_kb_author(db: AsyncSession, kb: KnowledgeBase, user: User | None) -> bool:
    """插件库作者判定(设计 026):插件 owner 本人或 admin。

    库 owner_id 存插件 name;作者以 plugins.owner_id 为准——插件转让/换 owner 后,
    库随插件行即时换主,无需迁移。
    """
    if kb.owner_kind != KbOwnerKind.plugin or user is None:
        return False
    if user.role == UserRole.admin:
        return True
    from agentplatform.core.plugin.model import Plugin

    row = await db.scalar(select(Plugin).where(Plugin.name == kb.owner_id))
    return row is not None and str(row.owner_id) == str(user.id)


async def member_role(db: AsyncSession, kb_id: uuid.UUID, user_id: str | None) -> str | None:
    """返回成员角色(member/editor/viewer);非成员返回 None。"""
    row = await db.scalar(
        select(KbMember).where(
            KbMember.kb_id == kb_id, KbMember.user_id == str(user_id or "")
        )
    )
    return row.role if row else None


async def is_member(db: AsyncSession, kb_id: uuid.UUID, user_id: str | None) -> bool:
    """shared 库成员判定(设计 008 §12);owner 不入库,由 is_owner 另判。"""
    if user_id is None:
        return False
    row = await db.scalar(
        select(KbMember).where(KbMember.kb_id == kb_id, KbMember.user_id == str(user_id))
    )
    return row is not None


async def can_read(
    db: AsyncSession,
    kb: KnowledgeBase,
    user_id: str | None,
    user: User | None = None,
) -> bool:
    """读权限:public 全员;shared owner+成员;private 仅 owner(需求 005 §F6 / 008 §12.2)。

    设计 026:plugin 库仅作者/admin 经管理面可见——会话检索不走本函数,
    走授权链第 5 来源(owner_kind=plugin ∧ owner_id=当前插件名)。
    """
    if kb.owner_kind == KbOwnerKind.plugin:
        return await is_plugin_kb_author(db, kb, user)
    if kb.visibility == KbVisibility.public:
        return kb.status == "active"
    if kb.visibility == KbVisibility.shared:
        return is_owner(kb, user_id) or await is_member(db, kb.id, user_id)
    return is_owner(kb, user_id)


async def can_write(db: AsyncSession, kb: KnowledgeBase, user: User) -> bool:
    """写权限(文档增删):private 仅 owner;shared owner+成员;public 仅 developer(008 §12.2)。

    设计 026:plugin 库=插件作者/admin(运行时助手自写走本语义,经配额钳制)。
    """
    if kb.owner_kind == KbOwnerKind.plugin:
        return await is_plugin_kb_author(db, kb, user)
    if kb.visibility == KbVisibility.private:
        return is_owner(kb, str(user.id))
    if kb.visibility == KbVisibility.shared:
        if is_owner(kb, str(user.id)):
            return True
        # 产品成熟度⑤:viewer 只读,member/editor 可写
        return (await member_role(db, kb.id, str(user.id))) in ("member", "editor")
    return is_developer(user)


def can_manage(kb: KnowledgeBase, user: User) -> bool:
    """管理权限(改名/成员管理/删库):private/shared 仅 owner;public developer(§12.2)。

    plugin 库的管理判定需查插件作者,走 async can_manage_kb(设计 026)。
    """
    if kb.visibility == KbVisibility.public:
        return is_developer(user)
    return is_owner(kb, str(user.id))


async def can_manage_kb(db: AsyncSession, kb: KnowledgeBase, user: User) -> bool:
    """管理权限(含 plugin 库,设计 026):作者/admin 可改名删除。"""
    if kb.owner_kind == KbOwnerKind.plugin:
        return await is_plugin_kb_author(db, kb, user)
    return can_manage(kb, user)


async def create_kb(
    db: AsyncSession,
    *,
    name: str,
    slug: str,
    owner: User,
    visibility: KbVisibility = KbVisibility.private,
    description: str | None = None,
    context_pack: bool = False,
    owner_kind: KbOwnerKind = KbOwnerKind.user,
    plugin_name: str | None = None,
) -> KnowledgeBase:
    """新建库;slug 唯一且格式受限(public 要求 developer 角色)。

    context_pack(M27/需求 016):建为 shared + is_context_pack,并预置四分区
    模板文档(术语表/业务规范/决策记录/常用联系人)——组织上下文包。
    设计 026:owner_kind=plugin 时仅插件作者/admin 可建,visibility 强制 private,
    owner_id 存插件 name(重部署稳定,专属库自动重新认领)。
    """
    if not SLUG_RE.match(slug):
        raise KbError(f"slug 不合法(小写字母开头,字母/数字/下划线,2-64 位): {slug!r}")
    if context_pack and owner_kind == KbOwnerKind.plugin:
        raise KbError("组织上下文包不支持助手专属库")
    if owner_kind == KbOwnerKind.plugin:
        if not plugin_name:
            raise KbError("助手专属库必须指定归属插件(plugin_name)")
        if owner.role != UserRole.admin:
            from agentplatform.core.plugin.model import Plugin

            prow = await db.scalar(select(Plugin).where(Plugin.name == plugin_name))
            if prow is None:
                raise KbError(f"插件不存在: {plugin_name!r}")
            if str(prow.owner_id) != str(owner.id):
                raise KbError("仅插件作者可创建助手专属库")
        visibility = KbVisibility.private
        owner_id = plugin_name
    else:
        if visibility == KbVisibility.public and not is_developer(owner):
            raise KbError("仅 developer 及以上角色可创建公共知识库")
        if context_pack:
            visibility = KbVisibility.shared
        owner_id = str(owner.id)
    existing = await db.scalar(select(KnowledgeBase).where(KnowledgeBase.slug == slug))
    if existing is not None:
        raise KbError(f"slug 已存在: {slug!r}")
    kb = KnowledgeBase(
        name=name,
        slug=slug,
        visibility=visibility,
        owner_id=owner_id,
        description=description,
        is_context_pack=context_pack,
        owner_kind=owner_kind,
    )
    db.add(kb)
    await db.flush()
    if context_pack:
        for title, tpl in CONTEXT_PACK_SECTIONS:
            await add_document_from_text(
                db, kb, owner, title=title, content=tpl.format(org=name),
                source={"app": "context_pack"},
            )
    return kb


# 组织上下文包预置四分区(设计 021 §2):标题 + 填写引导模板
CONTEXT_PACK_SECTIONS: list[tuple[str, str]] = [
    (
        "术语表",
        "# {org} · 术语表\n\n> 每行一条:`术语 = 含义(使用场景)`。成员共同维护,助手检索时自动命中。\n\n(示例)OKR = 目标与关键成果法(季度规划使用)\n",
    ),
    (
        "业务规范",
        "# {org} · 业务规范\n\n> 写清团队约定:命名规范、流程红线、审批要求等。条目化,一条一段。\n\n(待补充)\n",
    ),
    (
        "决策记录",
        "# {org} · 决策记录\n\n> 格式:`日期 · 决策 · 背景/理由`。新决策追加在文末,供助手回答\"当时为什么这么定\"。\n\n(待补充)\n",
    ),
    (
        "常用联系人",
        "# {org} · 常用联系人\n\n> 每行一条:`事项 - 角色/部门 - 联系方式`。仅写工作联系信息。\n\n(待补充)\n",
    ),
]


async def get_kb(db: AsyncSession, kb_id: uuid.UUID) -> KnowledgeBase | None:
    return await db.get(KnowledgeBase, kb_id)


async def list_public_kbs(db: AsyncSession) -> list[KnowledgeBase]:
    """全员可读的公共库(public + active);助手挂载候选(设计 008 §4.3)。

    不要求注册表 kb:<slug> 行——那行只服务于插件 depends_on 版本依赖(publish);
    直接建成 public 的库与共享工作区同样全员可读,应可挂载。
    """
    rows = await db.scalars(
        select(KnowledgeBase)
        .where(
            KnowledgeBase.status == "active",
            KnowledgeBase.visibility == KbVisibility.public,
        )
        .order_by(KnowledgeBase.updated_at.desc())
    )
    return list(rows)


async def get_public_kb(
    db: AsyncSession, kb_id: uuid.UUID
) -> KnowledgeBase | None:
    """按 id 取公共库;不存在/非 public/停用均返回 None(助手挂载写入侧校验)。"""
    kb = await get_kb(db, kb_id)
    if (
        kb is None
        or kb.status != "active"
        or kb.visibility != KbVisibility.public
    ):
        return None
    return kb


async def list_visible_kbs(db: AsyncSession, user_id: str) -> list[KnowledgeBase]:
    """当前用户可见库:public(active)+ 自己的 private + 自己为 owner/成员的 shared
    (008 §12.2)+ 自己名下插件的专属库(设计 026:作者可见可管,非作者不可见)。"""
    # 注意:不能用 ORM 实体 select 的 union——union 后 scalars() 只取首列(仅 id)。
    member_kb_ids = select(KbMember.kb_id).where(KbMember.user_id == str(user_id))
    from agentplatform.core.plugin.model import Plugin

    owned_plugin_names = select(Plugin.name).where(Plugin.owner_id == str(user_id))
    rows = await db.scalars(
        select(KnowledgeBase)
        .where(
            or_(
                and_(
                    KnowledgeBase.visibility == KbVisibility.public,
                    KnowledgeBase.status == "active",
                ),
                and_(
                    KnowledgeBase.owner_kind == KbOwnerKind.user,
                    KnowledgeBase.visibility == KbVisibility.private,
                    KnowledgeBase.owner_id == str(user_id),
                ),
                and_(
                    KnowledgeBase.owner_kind == KbOwnerKind.user,
                    KnowledgeBase.visibility == KbVisibility.shared,
                    or_(
                        KnowledgeBase.owner_id == str(user_id),
                        KnowledgeBase.id.in_(member_kb_ids),
                    ),
                ),
                and_(
                    KnowledgeBase.owner_kind == KbOwnerKind.plugin,
                    KnowledgeBase.owner_id.in_(owned_plugin_names),
                ),
            )
        )
        # 设计 026:官方库置顶
        .order_by(KnowledgeBase.is_official.desc(), KnowledgeBase.updated_at.desc())
    )
    return list(rows)


async def update_kb(
    db: AsyncSession, kb: KnowledgeBase, user: User, *, name: str | None = None,
    description: str | None = None,
) -> KnowledgeBase:
    """改名/描述;管理权限校验(§12.2:管理操作 private/shared 仅 owner)。

    设计 026:plugin 库走 can_manage_kb(插件作者/admin)。
    """
    if not await can_manage_kb(db, kb, user):
        raise KbError("无权修改该知识库")
    if name is not None:
        kb.name = name
    if description is not None:
        kb.description = description
    await db.flush()
    return kb


async def delete_kb(db: AsyncSession, kb: KnowledgeBase, user: User) -> None:
    """删除库(级联软删文档与物理删片段;public 下架优先走 publish/status)。"""
    if not await can_manage_kb(db, kb, user):
        raise KbError("无权删除该知识库")
    await db.execute(delete(KbChunk).where(KbChunk.kb_id == kb.id))
    await db.execute(delete(KbDocument).where(KbDocument.kb_id == kb.id))
    await db.delete(kb)
    await db.flush()


async def add_document(
    db: AsyncSession,
    kb: KnowledgeBase,
    user: User,
    *,
    filename: str,
    mime: str,
    content: bytes,
) -> KbDocument:
    """上传文档:类型/大小/数量/hash 去重校验 → 落盘 → pending,等待 pipeline。"""
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in ALLOWED_MIME:
        raise KbError(f"不支持的文档类型: {ext!r}(支持 {sorted(ALLOWED_MIME)})")
    return await _create_document(
        db, kb, user,
        filename=filename,
        mime=ALLOWED_MIME[ext],
        content=content,
        origin="upload",
    )


async def add_document_from_text(
    db: AsyncSession,
    kb: KnowledgeBase,
    user: User,
    *,
    title: str,
    content: str,
    mime: str = "text/markdown",
    source: dict | None = None,
) -> KbDocument:
    """文本直存(设计 008 §11):会话产出物物化为标准文档,复用既有校验与 pipeline。

    source = {app, session_id?, message_id?} 消费无关溯源;(kb_id, source_message_id)
    重复收藏拒绝(幂等;软删文档也计入,避免同消息反复重建)。
    """
    if mime not in ALLOWED_TEXT_MIME:
        raise KbError(f"不支持的文本类型: {mime!r}(支持 {sorted(ALLOWED_TEXT_MIME)})")
    if not content.strip():
        raise KbError("内容为空,无法收藏")
    src = source or {}
    message_id = src.get("message_id")
    if message_id:
        dup_msg = await db.scalar(
            select(KbDocument).where(
                KbDocument.kb_id == kb.id,
                KbDocument.source_message_id == str(message_id),
            )
        )
        if dup_msg is not None:
            raise KbError(f"该消息已收藏至本知识库(文档 {dup_msg.filename})")
    suffix = {"text/markdown": ".md", "text/plain": ".txt", "text/html": ".html"}[mime]
    return await _create_document(
        db, kb, user,
        filename=f"{title.strip() or '未命名'}{suffix}",
        mime=mime,
        content=content.encode("utf-8"),
        origin="session",
        source_app=src.get("app"),
        source_session_id=src.get("session_id"),
        source_message_id=message_id,
    )


async def _create_document(
    db: AsyncSession,
    kb: KnowledgeBase,
    user: User,
    *,
    filename: str,
    mime: str,
    content: bytes,
    origin: str,
    source_app: str | None = None,
    source_session_id: str | None = None,
    source_message_id: str | None = None,
) -> KbDocument:
    """共用落库链(设计 008 §3.3/§11.2):can_write → 大小 → 数量 → hash 去重 → 落盘。

    设计 026 §2-1:助手专属库配额前置钳制(运行时可自写,防膨胀)。
    """
    if kb.owner_kind == KbOwnerKind.plugin and kb.doc_count >= settings.kb_plugin_max_docs:
        raise KbError(f"助手专属库文档配额已满({settings.kb_plugin_max_docs}),请清理旧文档")
    if not await can_write(db, kb, user):
        raise KbError("无权向该知识库写入文档")
    max_bytes = settings.kb_max_document_mb * 1024 * 1024
    if len(content) > max_bytes:
        raise KbError(f"文档超过大小上限 {settings.kb_max_document_mb}MB")
    doc_count = await db.scalar(
        select(func.count()).select_from(KbDocument).where(
            KbDocument.kb_id == kb.id, KbDocument.status != KbDocumentStatus.deleted
        )
    )
    if (doc_count or 0) >= settings.kb_max_documents_per_kb:
        raise KbError(f"文档数达到单库上限 {settings.kb_max_documents_per_kb}")
    content_hash = hashlib.sha256(content).hexdigest()
    dup = await db.scalar(
        select(KbDocument).where(
            KbDocument.kb_id == kb.id,
            KbDocument.content_hash == content_hash,
            KbDocument.status != KbDocumentStatus.deleted,
        )
    )
    if dup is not None:
        raise KbError(f"内容重复(已存在文档 {dup.filename})")

    doc = KbDocument(
        kb_id=kb.id,
        filename=filename,
        mime=mime,
        size_bytes=len(content),
        content_hash=content_hash,
        uploaded_by=str(user.id),
        origin=origin,
        source_app=source_app,
        source_session_id=source_session_id,
        source_message_id=source_message_id,
    )
    db.add(doc)
    await db.flush()
    path = kb_storage_dir(kb.id, doc.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)

    kb.doc_count = (kb.doc_count or 0) + 1
    kb.size_bytes = (kb.size_bytes or 0) + len(content)
    await db.flush()
    return doc


async def soft_delete_document(
    db: AsyncSession, kb: KnowledgeBase, doc: KbDocument, user: User
) -> None:
    """软删文档:检索层 join 过滤即时生效;片段物理删除释放空间。"""
    if not await can_write(db, kb, user):
        raise KbError("无权删除该文档")
    await db.execute(delete(KbChunk).where(KbChunk.document_id == doc.id))
    doc.status = KbDocumentStatus.deleted
    kb.doc_count = max(0, (kb.doc_count or 0) - 1)
    kb.size_bytes = max(0, (kb.size_bytes or 0) - doc.size_bytes)
    kb.chunk_count = await db.scalar(
        select(func.count()).select_from(KbChunk).where(KbChunk.kb_id == kb.id)
    ) or 0
    await db.flush()


async def list_documents(
    db: AsyncSession, kb_id: uuid.UUID, include_deleted: bool = False
) -> list[KbDocument]:
    """文档列表(默认不含已删)。"""
    stmt = select(KbDocument).where(KbDocument.kb_id == kb_id)
    if not include_deleted:
        stmt = stmt.where(KbDocument.status != KbDocumentStatus.deleted)
    rows = await db.scalars(stmt.order_by(KbDocument.created_at.desc()))
    return list(rows)


# ---------------------------------------------------------------- 成员管理(设计 008 §12)


async def list_members(db: AsyncSession, kb_id: uuid.UUID) -> list[KbMember]:
    """成员列表(owner 不入库,不在此列)。"""
    rows = await db.scalars(
        select(KbMember).where(KbMember.kb_id == kb_id).order_by(KbMember.created_at)
    )
    return list(rows)


async def add_member(
    db: AsyncSession, kb: KnowledgeBase, user: User, *, member: User, role: str = "member"
) -> KbMember:
    """添加成员(仅 owner);重复加入拒绝。role: member/editor(可写)/viewer(只读)。"""
    if not can_manage(kb, user):
        raise KbError("仅库所有者可管理成员")
    if str(member.id) == str(kb.owner_id):
        raise KbError("该用户已是库所有者")
    if role not in ("member", "editor", "viewer"):
        raise KbError(f"不支持的成员角色: {role!r}(member/editor/viewer)")
    existing = await db.scalar(
        select(KbMember).where(KbMember.kb_id == kb.id, KbMember.user_id == str(member.id))
    )
    if existing is not None:
        raise KbError("该用户已是成员")
    row = KbMember(kb_id=kb.id, user_id=str(member.id), role=role)
    db.add(row)
    await db.flush()
    return row


async def remove_member(
    db: AsyncSession, kb: KnowledgeBase, user: User, *, member_user_id: str
) -> None:
    """移除成员(仅 owner)。"""
    if not can_manage(kb, user):
        raise KbError("仅库所有者可管理成员")
    row = await db.scalar(
        select(KbMember).where(KbMember.kb_id == kb.id, KbMember.user_id == str(member_user_id))
    )
    if row is None:
        raise KbError("该用户不是成员")
    await db.delete(row)
    await db.flush()
