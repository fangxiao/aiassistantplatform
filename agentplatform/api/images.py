"""统一图像生成与图像编辑 REST API (/api/images/generations, /api/images/edits)。

供上层独立应用(如 AI 造型 hairstyle、内容配图等)通过平台统一鉴权、埋点与限流
调用文生图与图生图能力，彻底告别各应用直连外部模型网关。
"""

from __future__ import annotations

import json
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.analytics.context import get_app_id
from agentplatform.core.analytics.service import record_server_event_bg
from agentplatform.core.auth.dependencies import get_current_user
from agentplatform.core.auth.model import User
from agentplatform.core.db.session import get_session
from agentplatform.core.ops.guard import enforce_app_guard

router = APIRouter(prefix="/images", tags=["images"])


class ImageGenerateRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=2000)
    size: str = Field(default="1024x1024", max_length=32)
    n: int = Field(default=1, ge=1, le=4)
    model: str | None = None


class ImageEditRequest(BaseModel):
    source_image: str = Field(..., min_length=1, description="原图 data:image/* dataURL 或 /api/files/raw URL")
    prompt: str = Field(..., min_length=1, max_length=2000)
    prompts: list[str] | None = Field(default=None, max_length=4, description="可选多变体批量编辑提示词")
    size: str = Field(default="1024x1024", max_length=32)


@router.post("/generations")
async def generate_image(
    payload: ImageGenerateRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """统一文生图接口(复用平台 image_gen 多通道容灾与自动落盘签名 URL)。"""
    app_id = get_app_id()
    await enforce_app_guard(session, app_id)
    await session.commit()

    from agentplatform.core.agent import image_gen

    t0 = time.monotonic()
    args: dict[str, Any] = {"prompt": payload.prompt, "size": payload.size, "n": payload.n}
    if payload.model:
        args["model"] = payload.model
    raw = await image_gen.run(args)
    latency_ms = int((time.monotonic() - t0) * 1000)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=502, detail={"code": "image_gen_error", "message": raw[:200]}
        ) from exc
    if "error" in data and not data.get("images"):
        raise HTTPException(
            status_code=502, detail={"code": "image_gen_error", "message": str(data["error"])}
        )

    record_server_event_bg(
        event_name="image_gen",
        user_id=str(user.id),
        app_id=app_id,
        props={"count": len(data.get("images") or []), "latency_ms": latency_ms},
    )
    return {
        "images": data.get("images") or [],
        "model": data.get("model"),
        "latency_ms": latency_ms,
    }


@router.post("/edits")
async def edit_image(
    payload: ImageEditRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """统一图生图/图像编辑接口(AWS 直连 Agnes 避开 CF WAF 1015,失败回落网关 flux-2-dev)。"""
    app_id = get_app_id()
    await enforce_app_guard(session, app_id)
    await session.commit()

    from agentplatform.core.agent import image_edit

    t0 = time.monotonic()
    edits_list = (
        [{"id": f"v{i+1}", "prompt": p} for i, p in enumerate(payload.prompts)]
        if payload.prompts
        else [{"id": "v1", "prompt": payload.prompt}]
    )
    raw = await image_edit.run(
        {
            "source_image_url": payload.source_image,
            "edits": edits_list,
            "size": payload.size,
        }
    )
    latency_ms = int((time.monotonic() - t0) * 1000)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=502, detail={"code": "image_edit_error", "message": raw[:200]}
        ) from exc
    if "error" in data and not data.get("images"):
        raise HTTPException(
            status_code=502, detail={"code": "image_edit_error", "message": str(data["error"])}
        )

    record_server_event_bg(
        event_name="image_edit",
        user_id=str(user.id),
        app_id=app_id,
        props={"count": len(data.get("images") or []), "latency_ms": latency_ms},
    )
    return {
        "images": data.get("images") or [],
        "failed": data.get("failed") or [],
        "latency_ms": latency_ms,
    }
