"""用户个人音色库服务层（CRUD + 本地持久化存储 + 归属校验）。

音频本体落盘：~/.agentplatform/voice_clones/<user_id>/<profile_id>.wav
（可通过 _voice_clones_root() 统一收口，便于未来切换对象存储或测试隔离）。
"""

from __future__ import annotations

import base64
import hashlib
import uuid
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.config import settings
from agentplatform.core.voice import service as voice_service
from agentplatform.core.voice.model import UserVoiceProfile


class VoiceProfileError(Exception):
    """音色库业务异常基类。"""

    status_code: int = 400
    code: str = "voice_profile_error"


class VoiceProfileNotFoundError(VoiceProfileError):
    status_code = 404
    code = "voice_profile_not_found"


class VoiceProfileLimitError(VoiceProfileError):
    status_code = 400
    code = "voice_profile_limit_exceeded"


class VoiceProfileTooLargeError(VoiceProfileError):
    status_code = 413
    code = "voice_profile_too_large"


def _voice_clones_root() -> Path:
    root = (Path.home() / ".agentplatform" / "voice_clones").resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _resolve_profile_path(rel_path: str) -> Path:
    """安全解析 DB 中的相对路径，确保严格位于 voice_clones 根内。"""
    base_dir = (Path.home() / ".agentplatform").resolve()
    target = (base_dir / rel_path).resolve()
    clones_root = _voice_clones_root()
    if clones_root not in target.parents:
        raise VoiceProfileError("音色文件路径非法")
    return target


def _guess_suffix(filename: str, content_type: str) -> str:
    ext = Path(filename or "").suffix.lower()
    if ext in (".wav", ".mp3", ".webm", ".m4a", ".mp4", ".ogg", ".opus", ".flac"):
        return ext
    ct = (content_type or "").lower()
    if "mp3" in ct or "mpeg" in ct:
        return ".mp3"
    if "wav" in ct:
        return ".wav"
    if "webm" in ct:
        return ".webm"
    if "mp4" in ct or "m4a" in ct:
        return ".m4a"
    if "ogg" in ct:
        return ".ogg"
    return ".wav"


async def create_voice_profile(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    audio_bytes: bytes,
    filename: str = "voice.wav",
    content_type: str = "audio/wav",
    label: str,
    default_style: str | None = None,
    is_default: bool = False,
    consent: bool = False,
) -> UserVoiceProfile:
    if not consent:
        raise VoiceProfileError("创建个人音色前必须确认本人已获得声音授权（consent=true）")
    clean_label = (label or "").strip()
    if not clean_label:
        raise VoiceProfileError("音色名称不能为空")
    if len(clean_label) > 64:
        clean_label = clean_label[:64]

    if not audio_bytes:
        raise VoiceProfileError("参考音频内容为空")
    max_bytes = max(1024, int(settings.voice_profile_max_bytes))
    if len(audio_bytes) > max_bytes:
        raise VoiceProfileTooLargeError(f"参考音频超过上限（{max_bytes // (1024 * 1024)}MB）")

    count_stmt = select(func.count()).select_from(UserVoiceProfile).where(UserVoiceProfile.user_id == user_id)
    current_count = int((await session.execute(count_stmt)).scalar_one() or 0)
    max_per_user = max(1, int(settings.voice_profile_max_per_user))
    if current_count >= max_per_user:
        raise VoiceProfileLimitError(f"每个用户最多保存 {max_per_user} 个个人音色，请先删除旧音色")

    suffix = _guess_suffix(filename, content_type)
    wav_bytes = voice_service._transcode_to_wav_16k(audio_bytes, suffix)
    if not wav_bytes:
        raise VoiceProfileError("参考音频转码失败，请上传有效的 wav/mp3/m4a/webm 音频")
    if len(wav_bytes) > max_bytes:
        raise VoiceProfileTooLargeError(f"转码后音频超过上限（{max_bytes // (1024 * 1024)}MB）")

    profile_id = uuid.uuid4()
    rel_path = f"voice_clones/{user_id}/{profile_id}.wav"
    dest = _resolve_profile_path(rel_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(wav_bytes)

    make_default = bool(is_default or current_count == 0)
    if make_default:
        await session.execute(
            update(UserVoiceProfile)
            .where(UserVoiceProfile.user_id == user_id, UserVoiceProfile.is_default.is_(True))
            .values(is_default=False)
        )

    now = datetime.now(UTC)
    row = UserVoiceProfile(
        id=profile_id,
        user_id=user_id,
        label=clean_label,
        file_path=rel_path,
        mime_type="audio/wav",
        size_bytes=len(wav_bytes),
        sha256=hashlib.sha256(wav_bytes).hexdigest(),
        default_style=(default_style or "").strip()[:500] or None,
        is_default=make_default,
        consent_at=now,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    try:
        await session.flush()
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return row


async def list_voice_profiles(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
) -> list[UserVoiceProfile]:
    stmt = (
        select(UserVoiceProfile)
        .where(UserVoiceProfile.user_id == user_id)
        .order_by(UserVoiceProfile.is_default.desc(), UserVoiceProfile.created_at.desc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def get_user_voice_profile(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    profile_id: uuid.UUID,
) -> UserVoiceProfile:
    stmt = select(UserVoiceProfile).where(
        UserVoiceProfile.id == profile_id,
        UserVoiceProfile.user_id == user_id,
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise VoiceProfileNotFoundError("音色档案不存在")
    return row


async def update_voice_profile(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    profile_id: uuid.UUID,
    label: str | None = None,
    default_style: str | None = None,
    clear_default_style: bool = False,
    is_default: bool | None = None,
) -> UserVoiceProfile:
    row = await get_user_voice_profile(session, user_id=user_id, profile_id=profile_id)
    if label is not None:
        clean_label = label.strip()
        if not clean_label:
            raise VoiceProfileError("音色名称不能为空")
        row.label = clean_label[:64]
    if clear_default_style:
        row.default_style = None
    elif default_style is not None:
        row.default_style = default_style.strip()[:500] or None
    if is_default is True:
        await session.execute(
            update(UserVoiceProfile)
            .where(
                UserVoiceProfile.user_id == user_id,
                UserVoiceProfile.id != profile_id,
                UserVoiceProfile.is_default.is_(True),
            )
            .values(is_default=False)
        )
        row.is_default = True
    elif is_default is False:
        row.is_default = False
    row.updated_at = datetime.now(UTC)
    await session.flush()
    return row


async def delete_voice_profile(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    profile_id: uuid.UUID,
) -> None:
    row = await get_user_voice_profile(session, user_id=user_id, profile_id=profile_id)
    file_path = row.file_path
    await session.delete(row)
    await session.flush()
    try:
        dest = _resolve_profile_path(file_path)
        dest.unlink(missing_ok=True)
    except VoiceProfileError:
        pass


def load_profile_reference_data_url(row: UserVoiceProfile) -> str:
    """读取用户音色本地 wav 文件并编码为 data URL（供 MiMo VoiceClone 使用）。"""
    dest = _resolve_profile_path(row.file_path)
    if not dest.is_file():
        raise VoiceProfileNotFoundError("音色音频文件已丢失，请重新上传")
    raw = dest.read_bytes()
    if not raw:
        raise VoiceProfileNotFoundError("音色音频文件为空，请重新上传")
    return f"data:{row.mime_type or 'audio/wav'};base64,{base64.b64encode(raw).decode('ascii')}"
