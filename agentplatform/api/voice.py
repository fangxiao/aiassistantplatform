"""统一语音 API (/api/voice/voices, /api/voice/asr, /api/voice/tts)。"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.analytics.context import get_app_id
from agentplatform.core.auth.dependencies import get_current_user
from agentplatform.core.auth.model import User
from agentplatform.core.db.session import get_session
from agentplatform.core.ops.guard import enforce_app_guard
from agentplatform.core.voice import profiles as voice_profiles
from agentplatform.core.voice import service as voice_service

router = APIRouter(prefix="/voice", tags=["voice"])


class TTSRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=10000)
    voice: str | None = None
    lang: str | None = Field(default=None, description="可选语言/口音: en-GB | en-US | zh-CN")
    rate: str = "+7%"
    speed: float | None = Field(default=None, ge=0.5, le=2.0, description="可选倍速(0.5~2.0,覆盖 rate)")
    style: str | None = Field(
        default=None,
        max_length=500,
        description="可选 MiMo 自然语言风格指令（控制语气、音调、语速、情绪，如“温柔舒缓、语速放慢”）",
    )
    reference_audio: str | None = Field(
        default=None,
        description="可选参考音频（data:audio/*;base64,... 或本平台 /api/files/raw URL），传入后走 MiMo 声音克隆",
    )
    voice_profile_id: uuid.UUID | None = Field(
        default=None,
        description="可选个人音色库 ID（服务端校验归属当前用户并自动读取参考音频与默认 style）",
    )
    return_url: bool = Field(default=False, description="True 时返回内容哈希缓存的 /api/files/raw 签名 URL")


class VoiceProfileUpdateRequest(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=64)
    default_style: str | None = Field(default=None, max_length=500)
    is_default: bool | None = None


def _serialize_profile(row) -> dict:
    from agentplatform.api.files import sign_file_path
    from agentplatform.config import settings

    signed = sign_file_path(row.file_path)
    if settings.public_api_base:
        signed = settings.public_api_base.rstrip("/") + signed
    return {
        "id": str(row.id),
        "label": row.label,
        "preview_url": signed,
        "mime_type": row.mime_type,
        "size_bytes": row.size_bytes,
        "default_style": row.default_style,
        "is_default": row.is_default,
        "consent_at": row.consent_at.isoformat() if row.consent_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@router.get("/voices")
async def get_voices(
    lang: str | None = Query(default=None, description="可选语言过滤: zh / en"),
) -> list[dict[str, str]]:
    """返回平台统一音色目录(公开可读)。"""
    return voice_service.list_voices(lang=lang)


@router.post("/asr")
async def voice_asr(
    file: UploadFile = File(...),
    lang: str = Form(default="zh"),
    context: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    _user: User = Depends(get_current_user),
) -> dict:
    """多级容灾语音转文字(支持 PAT / JWT 鉴权)。"""
    app_id = get_app_id()
    await enforce_app_guard(session, app_id)
    await session.commit()

    audio_bytes = await file.read()
    if not audio_bytes:
        raise HTTPException(
            status_code=400, detail={"code": "empty_audio", "message": "录音文件为空"}
        )
    try:
        res = await voice_service.transcribe_audio(
            audio_bytes,
            filename=file.filename or "recording.webm",
            content_type=file.content_type or "audio/webm",
            lang=lang,
            context=context,
        )
        from agentplatform.core.analytics.service import record_server_event_bg

        record_server_event_bg(
            event_name="asr_use",
            user_id=str(_user.id),
            app_id=app_id,
            props={"lang": lang, "size": len(audio_bytes)},
        )
        return res
    except voice_service.VoiceError as exc:
        raise HTTPException(
            status_code=502, detail={"code": "voice_asr_error", "message": str(exc)}
        ) from exc


async def _handle_tts(payload: TTSRequest, user: User, session: AsyncSession) -> Response | dict:
    from agentplatform.api.files import sign_file_path
    from agentplatform.config import settings
    from agentplatform.core.analytics.service import record_server_event_bg

    app_id = get_app_id()
    await enforce_app_guard(session, app_id)

    effective_ref = payload.reference_audio
    effective_style = payload.style
    used_voice_clone = bool(payload.reference_audio)
    if payload.voice_profile_id is not None:
        try:
            profile = await voice_profiles.get_user_voice_profile(
                session,
                user_id=user.id,
                profile_id=payload.voice_profile_id,
            )
            effective_ref = voice_profiles.load_profile_reference_data_url(profile)
            if not (effective_style or "").strip():
                effective_style = profile.default_style
            used_voice_clone = True
        except voice_profiles.VoiceProfileError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc

    await session.commit()

    try:
        audio_bytes, media_type, cache_hit, cache_path = await voice_service.synthesize_speech_cached(
            payload.text,
            voice=payload.voice,
            lang=payload.lang,
            rate=payload.rate,
            speed=payload.speed,
            style=effective_style,
            reference_audio=effective_ref,
        )
        record_server_event_bg(
            event_name="tts_play",
            user_id=str(user.id),
            app_id=app_id,
            props={
                "lang": payload.lang or "",
                "voice": "mimo:voiceclone" if used_voice_clone else (payload.voice or ""),
                "voice_clone": used_voice_clone,
                "voice_profile_id": str(payload.voice_profile_id) if payload.voice_profile_id else "",
                "cached": cache_hit,
                "chars": len(payload.text),
            },
        )
        if payload.return_url:
            signed = sign_file_path(str(cache_path))
            if settings.public_api_base:
                signed = settings.public_api_base.rstrip("/") + signed
            return {"url": signed, "cached": cache_hit, "size": len(audio_bytes), "media_type": media_type}
        return Response(
            content=audio_bytes,
            media_type=media_type,
            headers={
                "X-TTS-Cache": "HIT" if cache_hit else "MISS",
                "Cache-Control": "public, max-age=2592000",
            },
        )
    except voice_service.VoiceError as exc:
        code = 400 if "为空" in str(exc) else 502
        raise HTTPException(
            status_code=code, detail={"code": "voice_tts_error", "message": str(exc)}
        ) from exc


@router.post("/profiles", status_code=201)
async def create_profile(
    file: UploadFile = File(...),
    label: str = Form(..., min_length=1, max_length=64),
    default_style: str | None = Form(default=None),
    is_default: bool = Form(default=False),
    consent: bool = Form(default=False),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """上传参考音频并创建个人克隆音色档案（统一转码为 16kHz 单声道 WAV 持久化）。"""
    await enforce_app_guard(session, get_app_id())
    audio_bytes = await file.read()
    try:
        row = await voice_profiles.create_voice_profile(
            session,
            user_id=user.id,
            audio_bytes=audio_bytes,
            filename=file.filename or "voice.wav",
            content_type=file.content_type or "audio/wav",
            label=label,
            default_style=default_style,
            is_default=is_default,
            consent=consent,
        )
        await session.commit()
        await session.refresh(row)
        return _serialize_profile(row)
    except voice_profiles.VoiceProfileError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.get("/profiles")
async def list_profiles(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> list[dict]:
    """列出当前登录用户的全部个人音色档案。"""
    rows = await voice_profiles.list_voice_profiles(session, user_id=user.id)
    return [_serialize_profile(r) for r in rows]


@router.patch("/profiles/{profile_id}")
async def patch_profile(
    profile_id: uuid.UUID,
    payload: VoiceProfileUpdateRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """更新个人音色名称、默认风格或设为默认。"""
    fields_set = payload.model_fields_set
    try:
        row = await voice_profiles.update_voice_profile(
            session,
            user_id=user.id,
            profile_id=profile_id,
            label=payload.label if "label" in fields_set else None,
            default_style=payload.default_style if "default_style" in fields_set else None,
            clear_default_style=("default_style" in fields_set and payload.default_style is None),
            is_default=payload.is_default if "is_default" in fields_set else None,
        )
        await session.commit()
        await session.refresh(row)
        return _serialize_profile(row)
    except voice_profiles.VoiceProfileError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.delete("/profiles/{profile_id}")
async def remove_profile(
    profile_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> dict:
    """删除个人音色档案元数据并物理删除参考音频文件。"""
    try:
        await voice_profiles.delete_voice_profile(
            session,
            user_id=user.id,
            profile_id=profile_id,
        )
        await session.commit()
        return {"ok": True, "id": str(profile_id)}
    except voice_profiles.VoiceProfileError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.post("/tts")
async def voice_tts(
    payload: TTSRequest,
    session: AsyncSession = Depends(get_session),
    _user: User = Depends(get_current_user),
):
    """多引擎文字转语音(支持 MiMo / CosyVoice2 / edge-tts、内容哈希缓存与长文分段)。"""
    return await _handle_tts(payload, _user, session)


audio_router = APIRouter(prefix="/audio", tags=["voice"])


@audio_router.post("/tts")
async def audio_tts_alias(
    payload: TTSRequest,
    session: AsyncSession = Depends(get_session),
    _user: User = Depends(get_current_user),
):
    """兼容路径 POST /api/audio/tts(与 /api/voice/tts 同源,支持 en-GB/en-US/zh-CN 与内容哈希缓存)。"""
    return await _handle_tts(payload, _user, session)
