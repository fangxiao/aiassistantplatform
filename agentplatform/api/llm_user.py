"""用户自定义 LLM 端点与模型目录(用户自定义大模型,OpenAI 格式)。

- /api/llm/endpoints:当前用户的个人端点 CRUD(密钥仅本人加密存储)
- /api/llm/models:统一模型目录 = 个人端点模型 + 平台共享端点模型 +
  环境默认模型,供助手/会话选模型
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.config import settings
from agentplatform.core.auth.dependencies import get_current_user
from agentplatform.core.auth.model import User
from agentplatform.core.db.session import get_session
from agentplatform.core.llm.model import LlmEndpoint
from agentplatform.core.llm.schemas import (
    LlmEndpointCreate,
    LlmEndpointOut,
    LlmEndpointUpdate,
)
from agentplatform.core.llm.service import (
    create_endpoint,
    list_endpoints,
    update_endpoint,
)

router = APIRouter(prefix="/llm", tags=["llm"])


class ModelOut(dict):
    pass


@router.get("/endpoints", response_model=list[LlmEndpointOut])
async def my_endpoints(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> list[LlmEndpoint]:
    """我的自定义端点(OpenAI 兼容;密钥不回显)。"""
    return await list_endpoints(session, owner_id=str(user.id))


@router.post("/endpoints", response_model=LlmEndpointOut, status_code=201)
async def add_my_endpoint(
    payload: LlmEndpointCreate,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> LlmEndpoint:
    """添加我的端点;设默认时仅抢占我自己的默认(不影响平台共享默认)。"""
    endpoint = await create_endpoint(session, **payload.model_dump(), owner_id=str(user.id))
    await session.commit()
    return endpoint


@router.patch("/endpoints/{endpoint_id}", response_model=LlmEndpointOut)
async def patch_my_endpoint(
    endpoint_id: uuid.UUID,
    payload: LlmEndpointUpdate,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> LlmEndpoint:
    ep = await session.get(LlmEndpoint, endpoint_id)
    if ep is None or ep.owner_id != str(user.id):
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "端点不存在"})
    endpoint = await update_endpoint(session, endpoint_id, **payload.model_dump(exclude_unset=True))
    if endpoint is None:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "端点不存在"})
    await session.commit()
    return endpoint


@router.delete("/endpoints/{endpoint_id}", status_code=204)
async def delete_my_endpoint(
    endpoint_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
):
    ep = await session.get(LlmEndpoint, endpoint_id)
    if ep is None or ep.owner_id != str(user.id):
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "端点不存在"})
    await session.delete(ep)
    await session.commit()


@router.get("/models")
async def model_catalog(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """统一模型目录:个人(含供应商分组)+ 平台共享 + 环境默认,去重。"""
    from sqlalchemy import select

    from agentplatform.core.llm.provider_model import LlmProvider

    mine = await list_endpoints(session, owner_id=str(user.id))
    shared = await list_endpoints(session)
    provider_names = {
        str(p.id): p.name
        for p in (
            await session.scalars(
                select(LlmProvider).where(LlmProvider.user_id == str(user.id))
            )
        ).all()
    }
    seen: set[str] = set()
    models: list[dict] = []

    def add(model: str, source: str, endpoint_id=None, is_default: bool = False, provider: str | None = None):
        if model and model not in seen:
            seen.add(model)
            models.append({
                "model": model, "source": source, "endpoint_id": endpoint_id,
                "is_default": is_default, "provider": provider,
            })

    for ep in mine:
        add(
            ep.model, "personal", str(ep.id), ep.is_default,
            provider=provider_names.get(str(ep.provider_id)) if ep.provider_id else None,
        )
    for ep in shared:
        add(ep.model, "platform", str(ep.id), ep.is_default)
    if settings.default_model:
        add(settings.default_model, "env_default", None, True)
    return {"models": models}


@router.get("/auto-pool")
async def auto_pool_models(user: User = Depends(get_current_user)) -> dict:
    """网关 auto 池主力模型列表(会话模型选择器数据源,T18.19)。

    代理网关 GET /v1/models?auto_pool=true(黑名单后的真实调度池),
    平台不自维护池清单(会漂移);网关不可达返回明确错误。
    """
    from agentplatform.core.llm.http_client import make_http_client

    base = settings.openai_base_url.rstrip("/")
    key = settings.openai_api_key
    if not base or not key:
        raise HTTPException(status_code=503, detail="未配置网关端点")
    async with make_http_client(timeout=15) as c:
        resp = await c.get(
            f"{base}/models?auto_pool=true",
            headers={"Authorization": f"Bearer {key}"},
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=502, detail=f"网关返回 {resp.status_code}")
    ids = [m.get("id") for m in resp.json().get("data", []) if m.get("id")]
    return {"models": ids}


# ── 模型供应商(M29/需求 018/设计 023 §4)───────────────────

from pydantic import BaseModel, Field

from agentplatform.core.llm import provider_service


class ProviderCreate(BaseModel):
    name: str = ""
    preset: str = "custom"
    base_url: str = Field(min_length=1, max_length=300)
    api_key: str = Field(min_length=1, max_length=500)
    models: list[str] = Field(default_factory=list, max_length=100)


class ProviderKeyIn(BaseModel):
    api_key: str = Field(min_length=1, max_length=500)


class ProviderModelsIn(BaseModel):
    models: list[str] = Field(default_factory=list, max_length=100)


class ProviderRenameIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)


@router.get("/providers")
async def my_providers(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """我的供应商列表(含模型分组;Key 不回显)+ 预设目录。"""
    return {
        "providers": await provider_service.list_providers(session, str(user.id)),
        "presets": provider_service.PROVIDER_PRESETS,
    }


@router.post("/providers", status_code=201)
async def add_provider(
    payload: ProviderCreate,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """添加供应商:保存即验证并发现模型(失败可保存,响应带探测详情)。"""
    try:
        provider, probe = await provider_service.create_provider(
            session,
            user_id=str(user.id), name=payload.name, preset=payload.preset,
            base_url=payload.base_url, api_key=payload.api_key, models=payload.models,
        )
    except provider_service.ProviderError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await session.commit()
    return {"id": str(provider.id), "name": provider.name, "status": provider.status, **probe}


@router.patch("/providers/{provider_id}")
async def patch_provider(
    provider_id: uuid.UUID,
    payload: ProviderRenameIn | ProviderKeyIn,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """改名 或 换 Key(重验证,既有模型保留)。"""
    try:
        if isinstance(payload, ProviderKeyIn):
            provider, probe = await provider_service.rotate_key(
                session, str(user.id), provider_id, payload.api_key
            )
            await session.commit()
            return {"id": str(provider.id), "status": provider.status, **probe}
        provider = await provider_service.rename_provider(
            session, str(user.id), provider_id, payload.name
        )
        await session.commit()
        return {"id": str(provider.id), "name": provider.name}
    except provider_service.ProviderError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/providers/{provider_id}", status_code=204)
async def remove_provider(
    provider_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> None:
    ok = await provider_service.delete_provider(session, str(user.id), provider_id)
    if not ok:
        raise HTTPException(status_code=404, detail="供应商不存在")
    await session.commit()


@router.post("/providers/{provider_id}/models")
async def set_provider_models(
    provider_id: uuid.UUID,
    payload: ProviderModelsIn,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """勾选落库(全量覆盖该供应商模型集)。"""
    try:
        await provider_service.set_models(session, str(user.id), provider_id, payload.models)
    except provider_service.ProviderError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await session.commit()
    return {"ok": True, "count": len(payload.models)}


@router.get("/providers/{provider_id}/models")
async def rediscover(
    provider_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """重拉上游模型列表(候选,不落库;同时刷新验证状态)。"""
    try:
        result = await provider_service.rediscover_models(session, str(user.id), provider_id)
    except provider_service.ProviderError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await session.commit()
    return result


# ── 轻量大模型直通接口(无会话、不走 Agent Loop、不落消息表) ─────────────

import binascii
import json
import logging
import re
import time
from typing import Any, Literal
from urllib.parse import urlparse

_complete_logger = logging.getLogger(__name__)


class LlmCompleteRequest(BaseModel):
    system: str | None = None
    prompt: str = ""
    images: list[str] = Field(default_factory=list, max_length=4)
    audios: list[str] = Field(default_factory=list, max_length=2)
    response_format: Literal["text", "json_object"] = "text"
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1, le=32768)
    model_tier: Literal["fast", "default", "strong"] = "default"
    stream: bool = Field(default=False, description="True 时返回 SSE 流(delta/done/error)")


class LlmCompleteResponse(BaseModel):
    content: str
    parsed_json: Any | None = None
    model: str
    routed_provider: str | None = None
    usage: dict[str, int]
    latency_ms: int


def _is_server_file_url(u: str) -> bool:
    try:
        return urlparse(u).path.startswith("/api/files/raw")
    except ValueError:
        return False


def _validate_complete_media(payload: LlmCompleteRequest) -> None:
    if not (payload.prompt or "").strip() and not payload.images and not payload.audios:
        raise HTTPException(
            status_code=422,
            detail={"code": "validation_error", "message": "prompt、images、audios 不能同时为空"},
        )
    for img in payload.images:
        if _is_server_file_url(img):
            continue
        if not img.startswith("data:image/"):
            raise HTTPException(
                status_code=422,
                detail={"code": "validation_error", "message": "仅支持图片(data:image/* 或服务端图片 URL)"},
            )
        try:
            size = len(binascii.a2b_base64(img.split(",", 1)[1]))
        except (binascii.Error, IndexError, ValueError) as exc:
            raise HTTPException(
                status_code=422, detail={"code": "validation_error", "message": "图片编码无效"}
            ) from exc
        if size > 5 * 1024 * 1024:
            raise HTTPException(
                status_code=422, detail={"code": "validation_error", "message": "单张图片不能超过 5MB"}
            )
    for aud in payload.audios:
        if _is_server_file_url(aud):
            continue
        if not aud.startswith("data:audio/"):
            raise HTTPException(
                status_code=422,
                detail={"code": "validation_error", "message": "仅支持音频(data:audio/* 或服务端音频 URL)"},
            )
        try:
            size = len(binascii.a2b_base64(aud.split(",", 1)[1]))
        except (binascii.Error, IndexError, ValueError) as exc:
            raise HTTPException(
                status_code=422, detail={"code": "validation_error", "message": "音频编码无效"}
            ) from exc
        if size > 10 * 1024 * 1024:
            raise HTTPException(
                status_code=422, detail={"code": "validation_error", "message": "单段音频不能超过 10MB"}
            )


def _resolve_tier_model(tier: str, *, has_media: bool) -> str | None:
    """多模态优先切 multimodal_model;否则按 fast/default/strong 档位路由。"""
    if has_media and settings.multimodal_model:
        return settings.multimodal_model
    if tier == "fast":
        return settings.llm_fast_model or settings.default_model
    if tier == "strong":
        return settings.llm_strong_model or settings.default_model
    return settings.default_model


def _try_parse_json(content: str) -> Any | None:
    text = (content or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.IGNORECASE)
    if m:
        try:
            return json.loads(m.group(1).strip())
        except json.JSONDecodeError:
            pass
    return None


def _normalize_usage(usage: dict | None) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    pt = int(usage.get("prompt_tokens") or 0)
    ct = int(usage.get("completion_tokens") or 0)
    tt = int(usage.get("total_tokens") or (pt + ct))
    return {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": tt}


@router.post("/complete")
async def llm_complete(
    payload: LlmCompleteRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """无会话、不走 Agent Loop、不落消息表的轻量大模型直通接口。

    复用 Bearer JWT/PAT 鉴权、多模态 16kHz WAV 转码、multimodal_model 路由与端点容灾。
    """
    _validate_complete_media(payload)

    from agentplatform.core.agent.messages import build_messages
    from agentplatform.core.analytics.context import get_app_id
    from agentplatform.core.chat.service import (
        ChatError,
        _inline_audio,
        _inline_image,
        make_llm_client,
    )
    from agentplatform.core.llm.client import LLMError
    from agentplatform.core.ops.guard import enforce_app_guard, record_app_tokens
    from agentplatform.core.ops.service import get_app_config, resolve_hot_model_override

    app_id = get_app_id()
    await enforce_app_guard(session, app_id)

    has_media = bool(payload.images or payload.audios)
    hot_model = await resolve_hot_model_override(
        session, app_id=app_id, tier=payload.model_tier, has_media=has_media
    )
    target_model = hot_model or _resolve_tier_model(payload.model_tier, has_media=has_media)
    try:
        app_cfg = await get_app_config(session, app_id)
        daily_budget = int(app_cfg.get("daily_token_budget") or 0)
    except Exception:  # noqa: BLE001
        daily_budget = 0
    try:
        client = await make_llm_client(session, target_model, user_id=str(user.id))
    except ChatError as exc:
        raise HTTPException(
            status_code=503, detail={"code": "llm_unavailable", "message": str(exc)}
        ) from exc
    # 解析端点后立即释放事务,避免上游推理期间占住空闲数据库连接
    await session.commit()

    llm_images = [_inline_image(u) for u in payload.images]
    llm_audios = [a for u in payload.audios if (a := _inline_audio(u)) is not None]
    messages = build_messages(
        payload.system,
        None,
        payload.prompt,
        images=llm_images or None,
        audios=llm_audios or None,
    )

    if payload.stream:
        from fastapi.responses import StreamingResponse
        from agentplatform.core.analytics.service import record_server_event_bg
        from agentplatform.core.llm.metrics import get_request_id

        req_id = get_request_id() or "-"

        async def _sse_gen():
            t0_s = time.monotonic()
            usage_raw = None
            try:
                async for ev in client.stream(
                    messages,
                    temperature=payload.temperature,
                    max_tokens=payload.max_tokens,
                ):
                    if ev.type == "delta" and ev.text:
                        yield f"event: delta\ndata: {json.dumps({'text': ev.text}, ensure_ascii=False)}\n\n"
                    elif ev.type == "error":
                        yield f"event: error\ndata: {json.dumps({'message': ev.error or '生成失败'}, ensure_ascii=False)}\n\n"
                        return
                    elif ev.type == "done":
                        usage_raw = ev.usage
                usage_s = _normalize_usage(usage_raw)
                lat_s = int((time.monotonic() - t0_s) * 1000)
                record_app_tokens(app_id, usage_s["total_tokens"], daily_budget=daily_budget)
                record_server_event_bg(
                    event_name="llm_complete",
                    user_id=str(user.id),
                    app_id=app_id,
                    props={
                        "model": client.model,
                        "tier": payload.model_tier,
                        "tokens": usage_s["total_tokens"],
                        "latency_ms": lat_s,
                        "stream": True,
                    },
                )
                _complete_logger.info(
                    "llm.complete.stream req_id=%s app=%s user=%s tier=%s model=%s tokens=%s latency_ms=%d",
                    req_id,
                    app_id,
                    user.id,
                    payload.model_tier,
                    client.model,
                    usage_s["total_tokens"],
                    lat_s,
                )
                yield f"event: done\ndata: {json.dumps({'model': client.model, 'usage': usage_s, 'latency_ms': lat_s}, ensure_ascii=False)}\n\n"
            except Exception as exc:  # noqa: BLE001
                yield f"event: error\ndata: {json.dumps({'message': str(exc)}, ensure_ascii=False)}\n\n"

        return StreamingResponse(_sse_gen(), media_type="text/event-stream")

    rf = {"type": "json_object"} if payload.response_format == "json_object" else None

    t0 = time.monotonic()
    try:
        res = await client.complete(
            messages,
            temperature=payload.temperature,
            max_tokens=payload.max_tokens,
            response_format=rf,
        )
    except LLMError as exc:
        raise HTTPException(
            status_code=502, detail={"code": "llm_error", "message": str(exc)}
        ) from exc
    latency_ms = int((time.monotonic() - t0) * 1000)

    usage = _normalize_usage(res.usage)
    record_app_tokens(app_id, usage["total_tokens"], daily_budget=daily_budget)
    parsed = _try_parse_json(res.content) if payload.response_format == "json_object" else None

    from agentplatform.core.analytics.service import record_server_event_bg
    from agentplatform.core.llm.metrics import get_request_id

    record_server_event_bg(
        event_name="llm_complete",
        user_id=str(user.id),
        props={
            "model": res.model,
            "tier": payload.model_tier,
            "tokens": usage["total_tokens"],
            "latency_ms": latency_ms,
            "has_media": has_media,
        },
    )
    _complete_logger.info(
        "llm.complete req_id=%s user=%s tier=%s media=%s format=%s model=%s tokens=%s latency_ms=%d",
        get_request_id() or "-",
        user.id,
        payload.model_tier,
        has_media,
        payload.response_format,
        res.model,
        usage["total_tokens"],
        latency_ms,
    )
    return LlmCompleteResponse(
        content=res.content,
        parsed_json=parsed,
        model=res.model,
        routed_provider=res.routed_provider,
        usage=usage,
        latency_ms=latency_ms,
    )
