"""认证 API(设计 005 §2)。

POST /auth/register  注册,201 返回用户;成功后异步发验证邮件(M24 P2)
POST /auth/login     登录,返回 {token, user};双令牌:access 2h + refresh cookie
POST /auth/refresh   cookie 轮换 refresh → 新双令牌(M24 P2)
POST /auth/logout    吊销令牌族 + 清 cookie(M24 P2)
POST /auth/verify-email / resend-verification 邮箱验证(M24 P2)
GET  /auth/me        当前用户(受保护)
错误走统一 {error: {code, message}} 信封(AuthError / HTTPException)。
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.api.auth_session import (
    clear_refresh_cookie,
    issue_session,
    read_refresh_cookie,
    set_refresh_cookie,
)
from agentplatform.core.auth.dependencies import get_current_user
from agentplatform.core.auth.errors import AuthError
from agentplatform.core.auth.model import User, UserRole
from agentplatform.core.auth.schemas import (
    LoginRequest,
    RegisterRequest,
    TokenOut,
    UsernameLoginRequest,
    UsernameRegisterRequest,
    UserOut,
)
from agentplatform.core.auth.service import authenticate, create_user
from agentplatform.core.auth.tokens import (
    create_access_token,
    create_email_verify_token,
    decode_email_verify_token,
    revoke_family,
    rotate_refresh,
    user_for_refresh,
)
from agentplatform.core.db.session import get_session

router = APIRouter(prefix="/auth", tags=["auth"])


def _check_email_domain(email: str) -> None:
    """注册域名白名单:不在支持列表的服务商拒绝(保证验证邮件可达)。"""
    from agentplatform.config import settings

    domain = email.rsplit("@", 1)[-1].lower().strip()
    allowed = {d.strip().lower() for d in settings.supported_email_domains.split(",") if d.strip()}
    if domain not in allowed:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "email_domain_unsupported",
                "message": f"暂不支持 {domain} 邮箱注册(验证邮件可能无法送达)。"
                f"请使用:{'、'.join(sorted(allowed)[:6])} 等主流邮箱",
            },
        )


def _try_resend_verification(user_id: str, email: str, web_base: str = "") -> None:
    """登录被验证闸门拦截时自动补发(轻限频:1 次/分钟/账号,静默失败)。"""
    from agentplatform.core.auth.ratelimit import allow_resend

    if not allow_resend(user_id):
        return
    _send_verification_email_bg(user_id, email, web_base=web_base)


def _auth_error_to_http(exc: AuthError) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}
    )


@router.post("/register", response_model=UserOut, status_code=201)
async def register(
    payload: RegisterRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> User:
    """注册新用户;email 冲突 409;邀请码制+限频(M24/需求 013)。

    角色收紧(2026-09-17):自选 developer 仅在 settings.allow_self_promote_developer
    显式开启(本地开发)时生效;默认一律注册为普通 user,防止接口自行提权。
    """
    from agentplatform.api.auth_ext import (
        _client_ip,
        allow_ip_auth,
        allow_ip_register,
        consume_invite,
    )
    from agentplatform.config import settings

    ip = _client_ip(request)
    if not settings.e2e_no_ratelimit and (not allow_ip_auth(ip) or not allow_ip_register(ip)):
        raise HTTPException(
            status_code=429, detail={"code": "rate_limited", "message": "操作过于频繁,请稍后再试"}
        )
    if settings.email_verification_required:
        # 域名白名单与 SMTP fail-fast 仅在强制验证模式下生效(不开验证则无送达性诉求)
        _check_email_domain(payload.email)
        if not settings.notify_smtp_host:
            raise HTTPException(
                status_code=503,
                detail={"code": "smtp_not_configured", "message": "平台要求邮箱验证但未配置邮件服务,请联系管理员(SMTP)"},
            )
    if settings.invite_required:
        if not getattr(payload, "invite_code", ""):
            raise HTTPException(
                status_code=403, detail={"code": "invite_required", "message": "注册需邀请码(向管理员索取)"}
            )
        try:
            await consume_invite(session, payload.invite_code)
        except AuthError as exc:
            raise _auth_error_to_http(exc) from exc
    role = payload.role
    if role == UserRole.developer and not settings.allow_self_promote_developer:
        role = UserRole.user
    try:
        user = await create_user(session, payload.email, payload.password, role)
    except AuthError as exc:
        raise _auth_error_to_http(exc) from exc
    # 冷启动:预置平台向导会话(失败静默)
    from agentplatform.core.onboarding import seed_onboarding

    await seed_onboarding(session, str(user.id))
    await session.commit()
    # 验证邮件线程投递(SMTP 未配置/失败不阻断注册;M24 P2;M33 链接随 origin)
    _send_verification_email_bg(str(user.id), user.email, web_base=payload.web_base)
    return user


@router.post("/login", response_model=TokenOut)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> TokenOut:
    """登录;凭据错误 401;限频+账号锁定(M24/需求 013 A5)。"""
    from agentplatform.api.auth_ext import (
        _client_ip,
        account_locked,
        allow_ip_auth,
        clear_login_fail,
        record_login_fail,
    )
    from agentplatform.config import settings

    ip = _client_ip(request)
    if not settings.e2e_no_ratelimit and not allow_ip_auth(ip):
        raise HTTPException(
            status_code=429, detail={"code": "rate_limited", "message": "尝试过于频繁,请 1 分钟后再试"}
        )
    if account_locked(payload.email):
        raise HTTPException(
            status_code=429, detail={"code": "account_locked", "message": "连续失败过多,账号锁定 15 分钟"}
        )
    user = await authenticate(session, payload.email, payload.password)
    if user is None:
        record_login_fail(payload.email)
        raise HTTPException(
            status_code=401,
            detail={"code": "unauthorized", "message": "邮箱或密码错误"},
        )
    clear_login_fail(payload.email)
    if settings.email_verification_required and user.email_verified_at is None:
        _try_resend_verification(str(user.id), user.email, web_base=payload.web_base)
        raise HTTPException(
            status_code=403,
            detail={
                "code": "email_unverified",
                "message": "邮箱尚未验证——我们刚给你发了一封验证邮件,请查收(含垃圾箱)后点击链接,再回来登录",
            },
        )
    return await issue_session(session, user, request, response)


# ── 双令牌会话(M24 P2/设计 018 §6)──────────────────────────


@router.post("/refresh", response_model=TokenOut)
async def refresh(
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> TokenOut:
    """cookie 轮换 refresh → 新 access + 新 refresh;重放已轮换令牌吊销全族。"""
    raw = read_refresh_cookie(request)
    if raw is None:
        raise HTTPException(
            status_code=401, detail={"code": "unauthorized", "message": "缺少登录凭据"}
        )
    try:
        new_raw, user_id, _family = await rotate_refresh(session, raw)
        user = await user_for_refresh(session, user_id)
        await session.commit()
    except AuthError as exc:
        clear_refresh_cookie(response)
        raise HTTPException(
            status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}
        ) from exc
    set_refresh_cookie(response, new_raw)
    return TokenOut(
        token=create_access_token(str(user.id), user.role.value),
        user=UserOut.model_validate(user),
    )


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """吊销 refresh 令牌族 + 清 cookie;前端另清 localStorage。"""
    raw = read_refresh_cookie(request)
    if raw is not None:
        await revoke_family(session, raw)
        await session.commit()
    clear_refresh_cookie(response)
    return {"ok": True}


# ── 邮箱验证(M24 P2/设计 018 §9)────────────────────────────


class VerifyEmailIn(BaseModel):
    token: str


class WebBaseIn(BaseModel):
    """前端 origin(验证邮件链接跟随访问环境;M33)"""

    web_base: str = ""


def _send_verification_email_bg(user_id: str, email: str, web_base: str = "") -> None:
    """线程投递验证邮件;SMTP 未配置跳过,失败仅日志。

    web_base(20261010 交互修复):前端传入 location.origin——localhost 注册收
    localhost 链接、公网注册收公网链接,点开即回当前环境。HTML 模板带大按钮,
    邮件客户端/手机直接点按,不再让用户复制。
    """
    import logging
    import threading

    from agentplatform.config import settings
    from agentplatform.core.notify.service import send_email

    if not settings.notify_smtp_host:
        return
    token = create_email_verify_token(user_id)
    base = (web_base or settings.public_web_base or "http://localhost:3000").rstrip("/")
    link = f"{base}/auth?verify_token={token}"
    body = (
        "欢迎使用 AgentPlatform!\n\n"
        "请点击以下链接完成邮箱验证(24 小时内有效):\n"
        f"{link}\n\n"
        "如果这不是你的操作,请忽略本邮件。"
    )
    html = (
        '<div style="max-width:480px;margin:0 auto;font-family:-apple-system,BlinkMacSystemFont,'
        "'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif\">"
        '<div style="padding:36px 28px;text-align:center;background:#ffffff">'
        '<div style="font-size:28px;margin-bottom:8px">🤖</div>'
        '<h1 style="font-size:20px;color:#0f172a;margin:0 0 12px">验证你的邮箱</h1>'
        '<p style="font-size:14px;color:#475569;line-height:1.7;margin:0 0 24px">'
        "欢迎使用 AgentPlatform!<br/>点击下方按钮完成邮箱验证,完成后即可登录。</p>"
        f'<a href="{link}" style="display:inline-block;background:#4f46e5;color:#ffffff;'
        "padding:13px 40px;border-radius:8px;text-decoration:none;font-size:15px;"
        'font-weight:600;margin:0 auto 20px">确认验证</a>'
        '<p style="font-size:12px;color:#94a3b8;line-height:1.6;margin:24px 0 0;'
        'border-top:1px solid #e2e8f0;padding-top:16px">'
        "按钮无法点击?将此链接复制到浏览器打开:<br/>"
        f'<span style="color:#64748b;word-break:break-all">{link}</span><br/><br/>'
        "链接 24 小时内有效 · 如果这不是你的操作,请忽略本邮件</p>"
        "</div></div>"
    )

    def _deliver() -> None:
        try:
            send_email(email, "AgentPlatform 邮箱验证", body, html=html)
        except Exception:
            logging.getLogger(__name__).warning("验证邮件投递失败 to=%s", email, exc_info=True)

    threading.Thread(target=_deliver, daemon=True).start()


@router.post("/verify-email")
async def verify_email(
    payload: VerifyEmailIn,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """验证令牌落库;重复验证幂等成功。"""
    try:
        user_id = decode_email_verify_token(payload.token)
    except AuthError as exc:
        raise HTTPException(
            status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}
        ) from exc
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=400, detail={"code": "invalid_token", "message": "验证链接无效"})
    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(UTC)
        await session.commit()
    return {"ok": True, "email": user.email}


@router.post("/resend-verification")
async def resend_verification(
    payload: WebBaseIn | None = None,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """重发验证邮件;限频 1 次/分钟、3 次/天(进程内,与限频同策略)。"""
    from agentplatform.core.auth.ratelimit import allow_resend

    if user.email_verified_at is not None:
        return {"ok": True, "message": "邮箱已验证"}
    if not allow_resend(str(user.id)):
        raise HTTPException(
            status_code=429, detail={"code": "rate_limited", "message": "发送过于频繁,请稍后再试"}
        )
    _send_verification_email_bg(
        str(user.id), user.email, web_base=(payload.web_base if payload else "")
    )
    return {"ok": True}


@router.get("/me", response_model=UserOut)
async def me(user: User = Depends(get_current_user)) -> User:
    """当前用户信息(需 Bearer 令牌)。"""
    return user

# ── 登录设备管理(M24 P3/需求 013 C1)────────────────────────


@router.get("/sessions")
async def login_sessions(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> list[dict]:
    """登录设备列表(活跃族 + 最近失效历史);仅本人。"""
    from agentplatform.core.auth.tokens import list_login_sessions

    return await list_login_sessions(session, str(user.id))


@router.delete("/sessions/{family_id}")
async def kick_login(
    family_id: str,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """踢出一个登录(吊销其令牌族);不存在/越权 404。"""
    from agentplatform.core.auth.tokens import revoke_family_by_id

    ok = await revoke_family_by_id(session, str(user.id), family_id)
    if not ok:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "登录不存在"})
    return {"ok": True}


# ── 角色画像(M37:工作台卡片显隐,多选并集)──────────────────


class PersonasIn(BaseModel):
    """角色画像更新(多选;空数组 = general)。"""

    personas: list[str] = Field(default_factory=list, max_length=5)


VALID_PERSONAS = {"student", "parent", "developer", "general"}


@router.patch("/me/personas")
async def update_personas(
    payload: PersonasIn,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """自助修改角色画像(控制工作台卡片;不影响权限 role)。"""
    invalid = [p for p in payload.personas if p not in VALID_PERSONAS]
    if invalid:
        raise HTTPException(
            status_code=422,
            detail={"code": "validation_error", "message": f"不支持的角色: {invalid}(可选: {sorted(VALID_PERSONAS)})"},
        )
    user.personas = [p for p in payload.personas if p != "general"]  # general = 空数组
    await session.commit()
    return {"ok": True, "personas": user.personas}


class WorkbenchCardPref(BaseModel):
    id: str = Field(max_length=64)
    source: str = "builtin"  # builtin | plugin
    visible: bool = True
    order: int = 0


class QuickPrompt(BaseModel):
    id: str = Field(max_length=40)
    label: str = Field(max_length=30)
    text: str = Field(max_length=500)
    assistant: str | None = None  # 空=通用助手


class WorkbenchPrefs(BaseModel):
    """工作台定制载荷(设计 039/M50)。"""

    cards: list[WorkbenchCardPref] = Field(default_factory=list, max_length=30)
    quick_assistants: list[str] = Field(default_factory=list, max_length=12)
    quick_prompts: list[QuickPrompt] = Field(default_factory=list, max_length=12)


@router.get("/me/workbench")
async def get_workbench_prefs(
    user: User = Depends(get_current_user),
) -> dict:
    """读取工作台定制(缺省回空,前端用默认布局)。"""
    wb = (user.preferences or {}).get("workbench") or {}
    return {
        "cards": wb.get("cards") or [],
        "quick_assistants": wb.get("quick_assistants") or [],
        "quick_prompts": wb.get("quick_prompts") or [],
    }


@router.put("/me/workbench")
async def put_workbench_prefs(
    payload: WorkbenchPrefs,
    db: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """保存工作台定制(整段覆盖;cards 按传入顺序即 order)。"""
    prefs = dict(user.preferences or {})
    prefs["workbench"] = payload.model_dump()
    user.preferences = prefs
    db.add(user)
    await db.commit()
    return {"ok": True}


class KbMountsIn(BaseModel):
    kb_ids: list[str] = Field(default_factory=list, max_length=20)


@router.get("/me/kb-mounts")
async def get_kb_mounts(
    user: User = Depends(get_current_user),
) -> dict:
    """用户级默认挂载(设计 040):挂一次,此后新会话自动带上。"""
    ids = (user.preferences or {}).get("kb_mounts") or []
    return {"kb_ids": ids}


@router.put("/me/kb-mounts")
async def put_kb_mounts(
    payload: KbMountsIn,
    db: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """保存默认挂载;权限规则与会话挂载一致(普通用户仅自己的库,设计 040)。"""
    import uuid as _uuid

    from fastapi import HTTPException

    from agentplatform.api.chat import _validate_mounted_kbs

    try:
        ids = [str(_uuid.UUID(k)) for k in payload.kb_ids]
    except ValueError:
        raise HTTPException(status_code=400, detail={"message": "kb_ids 含非法 id"})
    await _validate_mounted_kbs(db, [_uuid.UUID(k) for k in ids], user)
    prefs = dict(user.preferences or {})
    prefs["kb_mounts"] = ids
    user.preferences = prefs
    db.add(user)
    await db.commit()
    return {"ok": True, "kb_ids": ids}


# ── 账号名 + 密码认证(统一账号中心 SSO 扩展,复用 UserIdentity) ──

_USERNAME_PROVIDER = "username"
_USERNAME_EMAIL_DOMAIN = "local.ailearning.top"


def _normalize_username(raw: str) -> str:
    """规范化并校验账号名:小写,仅允许字母/数字/_/-/.,3~64位。"""
    import re

    name = raw.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{2,63}", name):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_username",
                "message": "账号名需为 3~64 位,以字母或数字开头,仅支持字母、数字、_、-、.",
            },
        )
    return name


@router.post("/username/register", response_model=UserOut, status_code=201)
async def register_username(
    payload: UsernameRegisterRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> User:
    """账号名 + 密码注册;复用 UserIdentity(provider='username') 绑定主账号。

    内部写入占位邮箱 <username>@local.ailearning.top,跳过邮箱域名白名单与
    验证邮件闸门;role 固定为 user,不开放提权。
    """
    from sqlalchemy import select

    from agentplatform.api.auth_ext import _client_ip, allow_ip_auth, allow_ip_register
    from agentplatform.config import settings
    from agentplatform.core.auth.oauth_model import UserIdentity

    ip = _client_ip(request)
    if not settings.username_register_enabled:
        raise HTTPException(
            status_code=403,
            detail={"code": "registration_disabled", "message": "账号名开放注册已关闭"},
        )
    if not settings.e2e_no_ratelimit and (not allow_ip_auth(ip) or not allow_ip_register(ip)):
        raise HTTPException(
            status_code=429, detail={"code": "rate_limited", "message": "操作过于频繁,请稍后再试"}
        )

    username = _normalize_username(payload.username)
    existing = await session.scalar(
        select(UserIdentity).where(
            UserIdentity.provider == _USERNAME_PROVIDER,
            UserIdentity.provider_uid == username,
        )
    )
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail={"code": "username_exists", "message": "该账号名已注册"},
        )

    placeholder_email = f"{username}@{_USERNAME_EMAIL_DOMAIN}"
    try:
        user = await create_user(session, placeholder_email, payload.password, UserRole.user)
    except AuthError as exc:
        if exc.code == "email_exists":
            raise HTTPException(
                status_code=409,
                detail={"code": "username_exists", "message": "该账号名已注册"},
            ) from exc
        raise _auth_error_to_http(exc) from exc

    user.email_verified_at = datetime.now(UTC)
    if payload.nickname and payload.nickname.strip():
        user.nickname = payload.nickname.strip()
    session.add(
        UserIdentity(
            user_id=user.id,
            provider=_USERNAME_PROVIDER,
            provider_uid=username,
        )
    )

    from agentplatform.core.onboarding import seed_onboarding

    await seed_onboarding(session, str(user.id))
    await session.commit()
    return user


@router.post("/username/login", response_model=TokenOut)
async def login_username(
    payload: UsernameLoginRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> TokenOut:
    """账号名 + 密码登录;签发与邮箱登录同一套 JWT + Refresh Cookie。"""
    from sqlalchemy import select

    from agentplatform.api.auth_ext import (
        _client_ip,
        account_locked,
        allow_ip_auth,
        clear_login_fail,
        record_login_fail,
    )
    from agentplatform.config import settings
    from agentplatform.core.auth.oauth_model import UserIdentity
    from agentplatform.core.auth.service import verify_password

    ip = _client_ip(request)
    if not settings.e2e_no_ratelimit and not allow_ip_auth(ip):
        raise HTTPException(
            status_code=429, detail={"code": "rate_limited", "message": "尝试过于频繁,请 1 分钟后再试"}
        )

    username = payload.username.strip().lower()
    lock_key = f"{_USERNAME_PROVIDER}:{username}"
    if account_locked(lock_key):
        raise HTTPException(
            status_code=429, detail={"code": "account_locked", "message": "连续失败过多,账号锁定 15 分钟"}
        )

    identity = await session.scalar(
        select(UserIdentity).where(
            UserIdentity.provider == _USERNAME_PROVIDER,
            UserIdentity.provider_uid == username,
        )
    )
    user = await session.get(User, identity.user_id) if identity is not None else None
    if (
        user is None
        or user.disabled_at is not None
        or not verify_password(payload.password, user.password_hash)
    ):
        record_login_fail(lock_key)
        raise HTTPException(
            status_code=401,
            detail={"code": "unauthorized", "message": "账号名或密码错误"},
        )
    clear_login_fail(lock_key)
    return await issue_session(session, user, request, response)
