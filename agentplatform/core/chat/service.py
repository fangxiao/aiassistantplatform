"""对话编排(设计 005 §4 / 003 v2.0 §3)。

把「插件 -> LLM 端点/客户端 -> agent 流式循环」串起来;历史组装。
"""

import uuid
from collections.abc import AsyncIterator

from agentplatform.core.agent.loop import AgentEvent, stream_agent
from agentplatform.core.kb.search_tool import KB_SEARCH_TOOL_ID, resolve_allowed_kb_ids
from agentplatform.core.llm.client import OpenAIClient
from agentplatform.core.llm.router import resolve_endpoint
from agentplatform.core.message.service import build_history, save_user_message
from agentplatform.core.plugin.loader import get_plugin
from agentplatform.core.plugin.model import Plugin
from agentplatform.core.registry.service import split_dependency
from agentplatform.core.session.service import get_session
from sqlalchemy.ext.asyncio import AsyncSession


class ChatError(Exception):
    """对话错误。"""


def resource_ids_from_plugin(plugin: Plugin) -> list[str]:
    """插件可调用的资源 id:depends_on(取 id 部分)+ 自有 skills/tools。

    去重保序:可选依赖(T11.10,dep 以 '?' 结尾)与插件本地同名回退实现
    指向同一 id,resolve() 按"公共优先、私有回退"选出实际执行版本。
    """
    m = plugin.manifest or {}
    ids = [split_dependency(d)[0] for d in m.get("depends_on", [])]
    for section in ("skills", "tools"):
        for r in m.get(section, []):
            ids.append(r["id"])
    return list(dict.fromkeys(ids))


async def make_llm_client(
    session: AsyncSession, model: str | None, user_id: str | None = None
) -> OpenAIClient:
    """按模型解析端点并构造客户端(用户自定义端点优先);无可用端点回退到 .env,均无抛 ChatError。"""
    fallbacks: list[LlmEndpoint] = []
    from agentplatform.config import settings
    from agentplatform.core.llm import crypto
    from agentplatform.core.llm.model import LlmEndpoint

    endpoint = None
    # 指定了模型:DB 精确匹配优先(用户自定义 > 平台共享);
    # 若回退到默认网关端点且调用方显式指定了非 auto 模型,保留目标模型名而非静默覆盖为 auto
    if model:
        endpoint = await resolve_endpoint(session, model, user_id=user_id)
        if (
            endpoint is not None
            and model.lower() not in ("auto", "default")
            and endpoint.model.lower() != model.lower()
        ):
            endpoint = LlmEndpoint(
                name=f"{endpoint.name}:{model}",
                base_url=endpoint.base_url,
                model=model,
                api_key_enc=endpoint.api_key_enc,
                is_default=endpoint.is_default,
            )
    if endpoint is None and settings.openai_base_url and settings.openai_api_key:
        endpoint = LlmEndpoint(
            name="default_env",
            base_url=settings.openai_base_url,
            model=model or settings.default_model,
            api_key_enc=crypto.encrypt(settings.openai_api_key),
            is_default=True,
        )
    if endpoint is None:
        endpoint = await resolve_endpoint(session, model or "", user_id=user_id)
        if endpoint is None:
            if settings.fallback_openai_base_url and settings.fallback_openai_api_key:
                endpoint = LlmEndpoint(
                    name="fallback_env_primary",
                    base_url=settings.fallback_openai_base_url,
                    model=settings.fallback_default_model,
                    api_key_enc=crypto.encrypt(settings.fallback_openai_api_key),
                    is_default=True,
                )
            else:
                raise ChatError(f"未配置可用 LLM 端点(模型: {model or '默认'})")

    if settings.fallback_openai_base_url and settings.fallback_openai_api_key:
        same_base = endpoint.base_url.rstrip("/") == settings.fallback_openai_base_url.rstrip("/")
        # 兜底条件:不同网关,或同网关但模型不同——后者覆盖"单模型上游故障"
        # (2026-09-26 glm-5.3-flash 上游 502 反复出现,同网关换模型即可续跑)
        if not same_base or endpoint.model != settings.fallback_default_model:
            fallbacks.append(
                LlmEndpoint(
                    name="fallback_env",
                    base_url=settings.fallback_openai_base_url,
                    model=settings.fallback_default_model,
                    api_key_enc=crypto.encrypt(settings.fallback_openai_api_key),
                    is_default=False,
                )
            )

    client = OpenAIClient(endpoint, fallback_endpoints=fallbacks)
    # H5(需求 011):端点能力标记——native 工具调用端点跳过文本兜底解析
    client.supports_native_tools = getattr(endpoint, "supports_native_tools", True)
    return client



async def agent_stream_for_session(
    session: AsyncSession,
    session_id: uuid.UUID,
    user_message: str,
    images: list[str] | None = None,
    save_input: bool = True,
    docs: list[str] | None = None,
    prior_history: list[dict] | None = None,
    audios: list[str] | None = None,
) -> AsyncIterator[AgentEvent]:
    """为一次发消息构建 agent 流(供 API SSE 消费)。

    流程:保存用户消息 -> 解析插件资源 -> 解析 LLM 端点 -> stream_agent。
    prior_history:外部提供的前文历史(resume 续跑用,ADR 0009)——提供时
    user_message 原样作为当前轮输入,不从 build_history 拆尾。
    """
    sess = await get_session(session, session_id)
    if sess is None:
        raise ChatError("会话不存在")
    # 打磨⑥:单文档即问——拉取文档正文(pdf 解析/md·txt 直读),注入 prompt
    # hub 20261021-1736:会话级附件常驻(当轮 + 历史轮 file 块回溯)
    doc_context, _session_doc_urls = await _load_session_doc_context(session, session_id, docs)
    # P0-2: 将用户上传的 data:image/* 同步落盘至 uploads 并转为签名 URL,
    # 便于后续 tool:image_edit 直接读取原图而无需 LLM 复述 base64
    persisted_images = [_persist_data_url_image(u) for u in (images or [])]
    persisted_audios = [_persist_data_url_audio(u) for u in (audios or [])]
    if save_input:
        await save_user_message(
            session,
            session_id,
            user_message,
            images=persisted_images or images,
            docs=docs,
            audios=persisted_audios or audios,
        )

    plugin = await get_plugin(session, sess.plugin_id) if sess.plugin_id else None
    manifest = (plugin.manifest or {}) if plugin else None
    # 模型优先级(20261022 用户裁决:助手不再单独设置 model):会话覆盖 > 平台默认(auto)
    # manifest.model 字段保留兼容但运行时忽略——所有助手与平台同模型
    model = sess.model_override
    # 截断自动续写轮数(设计 025):助手声明 > 平台默认,统一受 cap 钳制
    from agentplatform.config import settings as _ac_settings

    _declared = (manifest or {}).get("auto_continue_max_rounds")
    auto_continue_rounds = min(
        _declared
        if isinstance(_declared, int) and _declared >= 0
        else _ac_settings.agent_auto_continue_max_rounds,
        _ac_settings.agent_auto_continue_rounds_cap,
    )
    # 多模态路由(设计 012):含图/含音频消息切换到多模态模型——不支持多模态的模型传媒体直接报错
    if images or audios:
        from agentplatform.config import settings as _settings

        if _settings.multimodal_model:
            model = _settings.multimodal_model
    elif any("pdf" in str(u).lower() for u in _session_doc_urls):
        # M44/设计 027(hub 2013 修正):会话级 PDF 判定——追问轮 docs 为空但
        # 历史附件仍在,模型同样需要多模态端点与 doc_view 工具,否则幻觉托词
        from agentplatform.config import settings as _settings

        if _settings.multimodal_model:
            model = _settings.multimodal_model
    resource_ids = resource_ids_from_plugin(plugin) if plugin else []
    client = await make_llm_client(session, model, user_id=sess.user_id)
    # 知识库检索允许范围(设计 008 §3.3/§4.3):会话挂载 ∪ 插件静态依赖 ∪ 助手挂载,唯一授权来源
    plugin_mounted = [
        uuid.UUID(k) for k in (getattr(plugin, "mounted_kb_ids", None) or [])
    ] if plugin else []
    # 设计 040:用户级默认挂载并入(挂一次,新会话自动带上);防御过滤同会话挂载语义
    _user_pref_mounts = []
    if sess.user_id:
        from sqlalchemy import select as _sel

        from agentplatform.core.auth.model import User as _U

        try:
            _urow = await session.scalar(_sel(_U).where(_U.id == uuid.UUID(str(sess.user_id))))
        except (ValueError, TypeError):
            _urow = None
        _user_pref_mounts = ((_urow.preferences or {}) if _urow else {}).get("kb_mounts") or []
    allowed_kb_ids = await resolve_allowed_kb_ids(
        session,
        mounted_kb_ids=[
            uuid.UUID(k)
            for k in dict.fromkeys([*(sess.mounted_kb_ids or []), *_user_pref_mounts])
        ],
        plugin_manifest=manifest,
        plugin_mounted_kb_ids=plugin_mounted,
        session_user_id=str(sess.user_id) if sess.user_id else None,
        plugin_name=plugin.name if plugin else None,  # 设计 026:助手专属库归属即挂载
    )
    # 挂载了知识库则下发显式检索工具(builtin tool:kb_search,设计 008 §4.1)
    if allowed_kb_ids and KB_SEARCH_TOOL_ID not in resource_ids:
        resource_ids = [*resource_ids, KB_SEARCH_TOOL_ID]
    # 个人待办工具无条件注入(M14 AI 联动):平台级个人能力,不要求助手声明依赖
    from agentplatform.core.agent.http_action import HTTP_ACTION_TOOL_ID
    from agentplatform.core.agent.notify_tool import NOTIFY_TOOL_ID
    from agentplatform.core.agent.web_search import WEB_SEARCH_TOOL_ID
    from agentplatform.core.memory.tool import MEMORY_TOOL_ID
    from agentplatform.core.workbench.todo_tool import WORKBENCH_TODO_TOOL_ID

    if WORKBENCH_TODO_TOOL_ID not in resource_ids:
        resource_ids = [*resource_ids, WORKBENCH_TODO_TOOL_ID]
    if MEMORY_TOOL_ID not in resource_ids:
        resource_ids = [*resource_ids, MEMORY_TOOL_ID]
    if WEB_SEARCH_TOOL_ID not in resource_ids:
        resource_ids = [*resource_ids, WEB_SEARCH_TOOL_ID]
    # 主动触达(20261015 方案 B):无条件注入,插件/用户均可调用推送通知
    if NOTIFY_TOOL_ID not in resource_ids:
        resource_ids = [*resource_ids, NOTIFY_TOOL_ID]
    if HTTP_ACTION_TOOL_ID not in resource_ids:
        resource_ids = [*resource_ids, HTTP_ACTION_TOOL_ID]
    # M48/设计 035:团队编制——协调者声明 team 时注入派发工具并下发编制;
    # 子运行(depth>0)不再注入,深度恒为 1 防递归
    from agentplatform.core.agent import team as _team_mod
    from agentplatform.core.agent.acp_run import ACP_RUN_TOOL_ID, set_allowed_runners

    _team_mod.set_team_roster((manifest or {}).get("team") or [])
    # M49/设计 038-13:ACP 委派白名单(声明制;未声明不下发工具)
    set_allowed_runners((manifest or {}).get("acp_runners") or [])
    if (manifest or {}).get("acp_runners") and ACP_RUN_TOOL_ID not in resource_ids:
        resource_ids = [*resource_ids, ACP_RUN_TOOL_ID]
    if (manifest or {}).get("team") and _team_mod.dispatch_depth() == 0:
        if _team_mod.TEAM_DISPATCH_TOOL_ID not in resource_ids:
            resource_ids = [*resource_ids, _team_mod.TEAM_DISPATCH_TOOL_ID]
    # M51-3 三级开关:L2 作者级(manifest disabled)+ L3 会话级(preferences)
    _tool_excludes: set[str] = set()
    for _res in (manifest or {}).get("tools") or []:
        if isinstance(_res, dict) and _res.get("disabled"):
            _tid = _res.get("id")
            if _tid:
                _tool_excludes.add(_tid)
    if sess.user_id:
        from sqlalchemy import select as _sel2

        from agentplatform.core.auth.model import User as _U2

        try:
            _u2 = await session.scalar(_sel2(_U2).where(_U2.id == uuid.UUID(str(sess.user_id))))
        except (ValueError, TypeError):
            _u2 = None  # 非法 user_id(如测试占位)不阻断
        for _tid, _on in ((_u2.preferences or {}) if _u2 else {}).get("tool_toggles", {}).items():
            if _on is False:
                _tool_excludes.add(_tid)
    # M44/设计 027(hub 2013 修正):会话级 PDF 判定——只要会话历史里出现过 PDF
    # 附件(当轮或历史轮),后续追问轮同样下发 doc_view;无 PDF 会话不下发
    if any("pdf" in str(u).lower() for u in _session_doc_urls):
        from agentplatform.core.agent.doc_view import DOC_VIEW_TOOL_ID

        if DOC_VIEW_TOOL_ID not in resource_ids:
            resource_ids = [*resource_ids, DOC_VIEW_TOOL_ID]

    # 用户长期记忆注入(M15 P1):有记忆才传,助手"记得"用户
    from agentplatform.core.memory import service as memory_service

    memories = await memory_service.memories_for_prompt(session, str(sess.user_id)) if sess.user_id else []
    history = await build_history(session, session_id) if prior_history is None else prior_history
    # history 末尾是刚保存的用户消息,拆出作为 user_message,其余作为前文
    if history and prior_history is None:
        prior = history[:-1]
    elif prior_history is not None:
        prior = prior_history
    else:
        prior = []
    # M21 P3:超阈值触发滚动摘要(ADR 0011;频率闸内/失败均原样返回)
    if prior:
        from agentplatform.core.agent.context import maybe_compact_history

        prior = await maybe_compact_history(session, session_id, prior, client)
    effective_message = (
        f"{doc_context}\n\n---\n\n用户问题: {user_message}" if doc_context else user_message
    )
    # P0-2: 当轮有上传图时在送给 LLM 的提示中附轻量图片引用元信息(不写 DB 原文)
    if persisted_images:
        refs = ", ".join(f"image_{i}={u}" for i, u in enumerate(persisted_images))
        effective_message = f"{effective_message}\n\n[已上传图片: {refs}]"
    # 会话级图片上下文:当轮优先,无当轮图时回溯历史用户图片供 tool:image_edit latest_user_image 使用
    session_images = persisted_images or await _collect_recent_user_images(session, session_id)
    # LLM 载荷内联图片/音频(网关零外拉);ctx/落库仍用签名 URL
    llm_images = [_inline_image(u) for u in persisted_images]
    llm_audios = [a for u in persisted_audios if (a := _inline_audio(u)) is not None]
    async for ev in stream_agent(
        session,
        client,
        resource_ids=resource_ids,
        user_message=effective_message,
        history=prior,
        auto_continue_rounds=auto_continue_rounds,
        http_allowlist=(manifest or {}).get("http_allowlist"),  # 设计 029:插件级并集
        # M48/设计 034:插件钩子文件路径(loader 部署时写入插件根)
        tool_excludes=_tool_excludes,
        plugin_hooks=(
            [str(_Path_home() / "installed_plugins" / plugin.name / h["path"])
             for h in ((manifest or {}).get("hooks") or []) if isinstance(h, dict) and h.get("path")]
            if plugin else None
        ),
        owner_id=str(sess.user_id) if sess.user_id else None,
        plugin_desc=(plugin.manifest or {}).get("description") if plugin else None,
        display_name=(plugin.manifest or {}).get("display_name") if plugin else None,
        allowed_kb_ids=allowed_kb_ids,
        memories=memories,
        images=session_images or None,
        inline_images=llm_images,
        inline_audios=llm_audios or None,
        chat_session_id=str(session_id),
    ):
        yield ev


_MAX_DOC_CONTEXT_CHARS = 30000  # 即问文档截断;更大请引导用户入知识库


def _collect_session_doc_urls(messages, current_docs: list[str] | None) -> list[str]:
    """会话文档 URL 汇总(hub 20261021-1736 附件失忆修复):当轮优先 + 历史轮 file 块回溯。

    纯函数便于单测;去重保序(最近优先)——_load_doc_context 内部取前 2 份,
    当轮 docs 置前意味着新上传优先占位。
    """
    urls: list[str] = [u for u in (current_docs or []) if u]
    for m in reversed(messages):
        if getattr(m, "role", None) is None or m.role.value != "user":
            continue
        for b in m.blocks or []:
            if isinstance(b, dict) and b.get("type") == "file":
                data = b.get("data") or {}
                if str(data.get("mime") or "").lower().startswith("audio/"):
                    continue
                u = data.get("url")
                if isinstance(u, str) and u and u not in urls:
                    urls.append(u)
    return urls


async def _load_session_doc_context(
    db, session_id, current_docs: list[str] | None
) -> str:
    """会话级文档上下文(hub 20261021-1736 + 当晚修正):附件不失忆,但只注入一次全文。

    - 当轮 docs:全文注入(既有 _load_doc_context 行为,含截断);
    - 历史轮附件:仅注入「文档头 + 500 字摘要 + doc_view 提示」——上传轮的完整
      分析已随 assistant 消息进入历史,后续轮重复注入全文只会把 prompt 撑到
      25K+ token,网关 TTFT 分钟级甚至挂起(20261021 晚实测)。
    """
    from agentplatform.core.message.service import list_messages

    try:
        msgs = await list_messages(db, session_id)
    except Exception:  # noqa: BLE001 历史回溯失败退回仅当轮(不阻塞对话)
        msgs = []
    current = [u for u in (current_docs or []) if u]
    parts: list[str] = []
    if current:
        full = await _load_doc_context(current)
        if full:
            parts.append(full)
        # 当轮 PDF 无论能否提出文本,都注入带 URL 的 doc_view 调用提示——
        # 纯图 PDF 无文本时模型仍需知道附件存在且可看图(E2E ②实证缺此即盲)
        for u in current:
            if "pdf" in u.lower():
                hint = _doc_view_hint_with_url(u)
                if hint:
                    parts.append(hint)
    prior = [u for u in _collect_session_doc_urls(msgs, None) if u not in current]
    for url in prior:
        digest = _load_doc_digest(url)
        if digest:
            parts.append(digest)
    # 会话级文档全集(当轮 ∪ 历史;调用方据此判定 doc_view 下发与多模态路由)
    return "\n\n".join(parts), [*current, *prior]


_DOC_TEXT_CACHE: dict[str, tuple[float, str]] = {}  # path → (mtime_ns, 解析文本)
_DOC_DIGEST_CHARS = 500


def _parse_doc_text_cached(local) -> str:
    """文档解析缓存(path+mtime 键):同文件跨轮不重复解析(pypdf/pipeline 均不便宜)。"""
    from agentplatform.core.kb.pipeline import parse_document

    key = str(local)
    mtime = local.stat().st_mtime_ns
    hit = _DOC_TEXT_CACHE.get(key)
    if hit and hit[0] == mtime:
        return hit[1]
    suffix = local.suffix.lower()
    mime = (
        "application/pdf" if suffix == ".pdf"
        else "application/vnd.openxmlformats-officedocument.wordprocessingml.document" if suffix == ".docx"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if suffix == ".xlsx"
        else "text/markdown" if suffix in (".md", ".markdown")
        else "text/plain"
    )
    try:
        text = (parse_document(mime, local) or "").strip()
    except Exception:  # noqa: BLE001 解析失败按空文本缓存(命中语义:不再反复试)
        text = ""
    if len(_DOC_TEXT_CACHE) > 16:  # 粗 LRU:超量清空(会话文档数有限,足够)
        _DOC_TEXT_CACHE.clear()
    _DOC_TEXT_CACHE[key] = (mtime, text)
    return text


def _doc_view_hint_with_url(url: str) -> str:
    """带 URL 的 doc_view 调用提示(模型需原样回传 url 参数,必须显式给出)。"""
    from agentplatform.core.agent.doc_view import tool_hint

    n = tool_hint(url)
    if not n:
        return ""
    return f"【当前附件提示】{n.replace('传入本文件 URL 与页码', f'url 填 {url} ,pages 填页码')}"


def _load_doc_digest(url: str) -> str:
    """历史附件摘要:文档头 + 前 500 字 + doc_view 提示(全文在上传轮已提供)。"""
    from pathlib import Path
    from urllib.parse import parse_qs, urlparse

    from agentplatform.core.agent.doc_view import tool_hint

    try:
        q = parse_qs(urlparse(url).query).get("path", [""])
        local = Path(q[0]) if q and q[0] else None
        if local is None or not local.exists() or not local.is_file():
            return ""
        text = _parse_doc_text_cached(local)
        head = text[:_DOC_DIGEST_CHARS] + ("…" if len(text) > _DOC_DIGEST_CHARS else "")
        hint = _doc_view_hint_with_url(url)  # hub 20261021-2022:摘要必须带显式 URL,否则追问轮模型无法回传
        return (
            f"【文档 {local.name}(历史附件,全文已于上传轮提供,上文助手分析可引用)】\n"
            f"{head}{chr(10) + hint if hint else ''}"
        )
    except Exception:  # noqa: BLE001 摘要失败静默(不阻塞对话)
        return ""


def _persist_data_url_image(url: str) -> str:
    """将用户上传的 data:image/* 落盘至 ~/.agentplatform/uploads/ 并返回签名 URL。

    已是服务端 URL 或解码失败时原样返回(不阻塞对话)。
    """
    import base64
    from pathlib import Path as _Path

    if not isinstance(url, str) or not url.startswith("data:image/"):
        return url
    try:
        header, b64 = url.split(",", 1)
        mime = header.split(";")[0].replace("data:", "").strip().lower()
        ext_map = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}
        ext = ext_map.get(mime, ".png")
        raw = base64.b64decode(b64)
        uploads = _Path.home() / ".agentplatform" / "uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        target = uploads / f"{uuid.uuid4().hex}{ext}"
        target.write_bytes(raw)
        from agentplatform.api.files import sign_file_path
        from agentplatform.config import settings as _settings

        signed = sign_file_path(str(target))
        if _settings.public_api_base:
            signed = _settings.public_api_base.rstrip("/") + signed
        return signed
    except Exception:  # noqa: BLE001
        return url


async def _collect_recent_user_images(db, session_id) -> list[str]:
    """回溯会话历史中用户最近上传的图片 URL(供多轮 tool:image_edit 复用)。"""
    from agentplatform.core.message.service import list_messages

    try:
        msgs = await list_messages(db, session_id)
    except Exception:  # noqa: BLE001
        return []
    found: list[str] = []
    for m in reversed(msgs):
        if getattr(m, "role", None) is None or m.role.value != "user":
            continue
        for b in m.blocks or []:
            if isinstance(b, dict) and b.get("type") == "image":
                u = (b.get("data") or {}).get("url")
                if isinstance(u, str) and u and u not in found:
                    found.append(u)
        if found:
            break
    return list(reversed(found))


def _persist_data_url_audio(url: str) -> str:
    """将用户上传的 data:audio/* 落盘至 ~/.agentplatform/uploads/ 并返回签名 URL。

    已是服务端 URL 或解码失败时原样返回(不阻塞对话)。
    """
    import base64
    from pathlib import Path as _Path

    if not isinstance(url, str) or not url.startswith("data:audio/"):
        return url
    try:
        header, b64 = url.split(",", 1)
        mime = header.split(";")[0].replace("data:", "").strip().lower()
        ext_map = {
            "audio/webm": ".webm",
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
        ext = ext_map.get(mime, ".webm")
        raw = base64.b64decode(b64)
        uploads = _Path.home() / ".agentplatform" / "uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        target = uploads / f"{uuid.uuid4().hex}{ext}"
        target.write_bytes(raw)
        from agentplatform.api.files import sign_file_path
        from agentplatform.config import settings as _settings

        signed = sign_file_path(str(target))
        if _settings.public_api_base:
            signed = _settings.public_api_base.rstrip("/") + signed
        return signed
    except Exception:  # noqa: BLE001
        return url


def _inline_audio(url: str) -> dict[str, str] | None:
    """服务端音频文件或 data:audio/* → OpenAI 兼容 input_audio {data, format}。

    优先转为 16kHz 单声道 WAV(mp3/wav 原样直出),最大程度兼容各类多模态大模型网关;
    ffmpeg 不可用时优雅降级为原始字节与格式,不阻塞对话。
    """
    import base64
    from pathlib import Path as _Path
    from urllib.parse import parse_qs, urlparse

    from agentplatform.core.voice.service import convert_to_wav_sync

    try:
        raw: bytes | None = None
        suffix = ".webm"
        if isinstance(url, str) and url.startswith("data:audio/"):
            header, b64 = url.split(",", 1)
            mime = header.split(";")[0].replace("data:", "").strip().lower()
            mime_to_ext = {
                "audio/wav": ".wav",
                "audio/x-wav": ".wav",
                "audio/wave": ".wav",
                "audio/mpeg": ".mp3",
                "audio/mp3": ".mp3",
                "audio/mp4": ".m4a",
                "audio/x-m4a": ".m4a",
                "audio/m4a": ".m4a",
                "audio/ogg": ".ogg",
                "audio/flac": ".flac",
                "audio/webm": ".webm",
            }
            suffix = mime_to_ext.get(mime, ".webm")
            raw = base64.b64decode(b64)
        elif isinstance(url, str):
            parsed = urlparse(url)
            if not parsed.path.startswith("/api/files/raw"):
                return None
            local = _Path(parse_qs(parsed.query).get("path", [""])[0])
            if not local.exists() or not local.is_file():
                return None
            suffix = local.suffix.lower() or ".webm"
            raw = local.read_bytes()
        if not raw:
            return None
        if suffix in (".mp3", ".mpeg"):
            return {"data": base64.b64encode(raw).decode(), "format": "mp3"}
        if suffix == ".wav":
            return {"data": base64.b64encode(raw).decode(), "format": "wav"}
        wav_bytes = convert_to_wav_sync(raw, suffix)
        if wav_bytes:
            return {"data": base64.b64encode(wav_bytes).decode(), "format": "wav"}
        return {"data": base64.b64encode(raw).decode(), "format": suffix.lstrip(".") or "webm"}
    except Exception:  # noqa: BLE001
        return None


def _inline_image(url: str) -> str:
    """服务端文件图片 → base64 data URL(20261016 网关 401 根治)。

    此前带图对话把签名 URL 交给网关外拉:文件在哪个环境就只在哪个环境存在
    (本地测试的图云端没有),跨环境必 401。内联后网关零外拉,本地/云端对称。
    data:URL 与非平台 URL 原样透传;读不到文件时原样返回(不阻塞对话)。
    """
    import base64
    import mimetypes
    from pathlib import Path as _Path
    from urllib.parse import parse_qs, urlparse

    try:
        parsed = urlparse(url)
        if not parsed.path.startswith("/api/files/raw"):
            return url
        local = _Path(parse_qs(parsed.query).get("path", [""])[0])
        if not local.exists() or not local.is_file():
            return url
        mime = mimetypes.guess_type(str(local))[0] or "image/png"
        b64 = base64.b64encode(local.read_bytes()).decode()
        return f"data:{mime};base64,{b64}"
    except Exception:  # noqa: BLE001  任何异常原样透传,不阻塞
        return url  # 即问文档截断;更大请引导用户入知识库


async def _load_doc_context(docs: list[str] | None) -> str:
    """拉取即问文档正文:服务端 /api/files/raw URL → 本地路径解析。"""
    if not docs:
        return ""
    from pathlib import Path
    from urllib.parse import parse_qs, urlparse

    from agentplatform.core.kb.pipeline import parse_document

    parts: list[str] = []
    for url in docs[:2]:
        try:
            local = Path(parse_qs(urlparse(url).query).get("path", [""])[0])
            if not local.exists() or not local.is_file():
                continue
            suffix = local.suffix.lower()
            mime = (
                "application/pdf" if suffix == ".pdf"
                else "application/vnd.openxmlformats-officedocument.wordprocessingml.document" if suffix == ".docx"
                else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if suffix == ".xlsx"
                else "text/markdown" if suffix in (".md", ".markdown")
                else "text/plain"
            )
            text = parse_document(mime, local)
            if text and text.strip():
                name = local.name
                # M44/设计 027:PDF 附页图查看提示(仅 PDF,懒加载引导)
                hint = ""
                if suffix == ".pdf":
                    from agentplatform.core.agent.doc_view import tool_hint

                    hint = "\n" + tool_hint(url)
                parts.append(f"【文档 {name}】\n{text.strip()[:_MAX_DOC_CONTEXT_CHARS]}{hint}")
        except Exception:  # noqa: BLE001  单文档失败跳过,不阻塞对话
            continue
    return "\n\n".join(parts)
