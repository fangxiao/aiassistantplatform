"""统一语音 API (/api/voice/voices, /api/voice/asr, /api/voice/tts)。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from agentplatform.core.auth.dependencies import get_current_user
from agentplatform.core.auth.model import User
from agentplatform.core.voice import service as voice_service

router = APIRouter(prefix="/voice", tags=["voice"])


class TTSRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)
    voice: str | None = None
    rate: str = "+7%"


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
    _user: User = Depends(get_current_user),
) -> dict:
    """多级容灾语音转文字(支持 PAT / JWT 鉴权)。"""
    audio_bytes = await file.read()
    if not audio_bytes:
        raise HTTPException(
            status_code=400, detail={"code": "empty_audio", "message": "录音文件为空"}
        )
    try:
        return await voice_service.transcribe_audio(
            audio_bytes,
            filename=file.filename or "recording.webm",
            content_type=file.content_type or "audio/webm",
            lang=lang,
            context=context,
        )
    except voice_service.VoiceError as exc:
        raise HTTPException(
            status_code=502, detail={"code": "voice_asr_error", "message": str(exc)}
        ) from exc


@router.post("/tts")
async def voice_tts(
    payload: TTSRequest,
    _user: User = Depends(get_current_user),
) -> Response:
    """多引擎文字转语音(支持 MiMo / CosyVoice2 / edge-tts)。"""
    try:
        audio_bytes, media_type = await voice_service.synthesize_speech(
            payload.text,
            voice=payload.voice,
            rate=payload.rate,
        )
        return Response(content=audio_bytes, media_type=media_type)
    except voice_service.VoiceError as exc:
        code = 400 if "为空" in str(exc) else 502
        raise HTTPException(
            status_code=code, detail={"code": "voice_tts_error", "message": str(exc)}
        ) from exc
