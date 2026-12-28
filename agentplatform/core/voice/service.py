"""统一语音服务层实现(反哺清单 P0-1)。

- 多级容灾 ASR (默认极速优先, 可通过 VOICE_ASR_PRIORITY=mimo 切回 MiMo 优先):
               中文: 硅基流动 FunAudioLLM/SenseVoiceSmall -> Groq whisper-large-v3-turbo -> 小米 mimo-v2.5-asr
               英文: Groq whisper-large-v3-turbo -> 硅基流动 FunAudioLLM/SenseVoiceSmall -> 小米 mimo-v2.5-asr
- 多引擎 TTS:   小米 mimo-v2.5-tts (9 款拟人音色 + 多 Key 轮询)
               -> 硅基流动 CosyVoice2
               -> 免费 edge-tts (方言与特色音色兜底)
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

from agentplatform.config import settings

logger = logging.getLogger(__name__)

_MIMO_KEY_IDX = 0
_HTTP_CLIENTS: dict[str, httpx.AsyncClient] = {}
_INFLIGHT_TTS: dict[str, asyncio.Future[tuple[bytes, str, Path]]] = {}


def _get_http_client(proxy_url: str | None = None) -> httpx.AsyncClient:
    """复用全局连接池，避免每次 ASR / TTS 重复 DNS + TCP + TLS 握手。"""
    key = proxy_url or ""
    client = _HTTP_CLIENTS.get(key)
    if client is None or client.is_closed:
        kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(25.0, connect=6.0),
            "limits": httpx.Limits(max_connections=40, max_keepalive_connections=20),
            "trust_env": False,
        }
        if proxy_url:
            kwargs["proxy"] = proxy_url
        client = httpx.AsyncClient(**kwargs)
        _HTTP_CLIENTS[key] = client
    return client

VOICES: list[dict[str, str]] = [
    {"id": "mimo:冰糖", "label": "🌟 甜酷聊天·冰糖", "desc": "小米 MiMo 2.5 语音大模型，自然松弛、中文地名极稳", "sample": "哎你看，前面这边都挺好逛的，吃的特别多！", "lang": "zh", "provider": "mimo"},
    {"id": "mimo:茉莉", "label": "🌟 温柔知性·茉莉", "desc": "小米 MiMo 2.5 语音大模型，柔和治愈适合沉浸听故事", "sample": "穿过这道门，几百年的故事仿佛一下子活了过来。", "lang": "zh", "provider": "mimo"},
    {"id": "mimo:苏打", "label": "🌟 阳光清爽·苏打", "desc": "小米 MiMo 2.5 语音大模型，轻快有活力的伴游搭子", "sample": "走吧，顺着这条路往前走，前面有个宝藏看点！", "lang": "zh", "provider": "mimo"},
    {"id": "mimo:白桦", "label": "🌟 沉稳故事·白桦", "desc": "小米 MiMo 2.5 语音大模型，磁性低沉讲历史超有代入感", "sample": "话说当年，就在你脚下这片土地，曾上演过不少传奇故事。", "lang": "zh", "provider": "mimo"},
    {"id": "mimo:mimo_default", "label": "🌟 经典伴游·MiMo", "desc": "小米 MiMo 2.5 语音大模型，标准自然聊天感", "sample": "这里真的很有味道，我们慢慢逛，我边走边讲给你听。", "lang": "zh", "provider": "mimo"},
    {"id": "zh-TW-HsiaoChenNeural", "label": "温柔台湾腔", "desc": "松弛治愈，完全没有广播味", "sample": "这里真的很有味道耶，我们慢慢逛，我讲给你听。", "lang": "zh", "provider": "edge-tts"},
    {"id": "zh-HK-HiuMaanNeural", "label": "地道粤语女声", "desc": "自然港粤口语，氛围拉满", "sample": "喂你睇下前面呢度，真系好靓呀，我同你讲下佢背后嘅故事啦！", "lang": "zh", "provider": "edge-tts"},
    {"id": "zh-HK-WanLungNeural", "label": "地道粤语男声", "desc": "沉稳粤语男声，讲故事超有味", "sample": "行过嚟睇睇呢边啦，呢度以前发生过好多有趣嘅故事㗎！", "lang": "zh", "provider": "edge-tts"},
    {"id": "zh-CN-liaoning-XiaobeiNeural", "label": "幽默东北风", "desc": "自带段子手喜感，唠嗑超接地气", "sample": "哎呀妈呀，这地方历史可带劲了，听我给你唠唠！", "lang": "zh", "provider": "edge-tts"},
    {"id": "zh-CN-shaanxi-XiaoniNeural", "label": "爽朗陕西腔", "desc": "逛古迹名胜氛围感直接拉满", "sample": "额给你说，这老早以前可是个了不得的好地方！", "lang": "zh", "provider": "edge-tts"},
    {"id": "zh-CN-YunxiaNeural", "label": "萌趣亲子声", "desc": "俏皮可爱，亲子互动神器", "sample": "小朋友快看呀，屋顶上躲着一排神奇的小神兽呢！", "lang": "zh", "provider": "edge-tts"},
    {"id": "zh-CN-XiaoyiNeural", "label": "活泼闺蜜风 (免费)", "desc": "微软神经语音，轻快爱聊天", "sample": "哎你看前面那块儿，我给你讲个特好玩的事儿！", "lang": "zh", "provider": "edge-tts"},
    {"id": "mimo:Chloe", "label": "🌟 Casual Local · Chloe", "desc": "Xiaomi MiMo 2.5 TTS, natural American friend", "sample": "Hey, look right up there! Here is a fun story about this spot.", "lang": "en", "provider": "mimo"},
    {"id": "mimo:Mia", "label": "🌟 Warm Guide · Mia", "desc": "Xiaomi MiMo 2.5 TTS, warm & expressive", "sample": "Step a little closer—this place hides a fascinating secret.", "lang": "en", "provider": "mimo"},
    {"id": "mimo:Milo", "label": "🌟 Friendly Buddy · Milo", "desc": "Xiaomi MiMo 2.5 TTS, relaxed male companion", "sample": "Let's stroll over here—this place has a wild backstory.", "lang": "en", "provider": "mimo"},
    {"id": "mimo:Dean", "label": "🌟 Storyteller · Dean", "desc": "Xiaomi MiMo 2.5 TTS, rich narrative voice", "sample": "What a spot! Ready to hear the local legend behind it?", "lang": "en", "provider": "mimo"},
]


class VoiceError(Exception):
    """语音服务错误。"""


def _mimo_keys() -> list[str]:
    return [k.strip() for k in (settings.voice_mimo_api_keys or "").split(",") if k.strip()]


def _next_mimo_keys() -> list[str]:
    global _MIMO_KEY_IDX
    keys = _mimo_keys()
    if not keys:
        return []
    start = _MIMO_KEY_IDX % len(keys)
    _MIMO_KEY_IDX += 1
    return keys[start:] + keys[:start]


def list_voices(lang: str | None = None) -> list[dict[str, str]]:
    """返回统一音色目录(可按语言筛选)。"""
    if not lang:
        return list(VOICES)
    target = lang.strip().lower()
    return [v for v in VOICES if v["lang"].lower() == target]


def clean_for_speech(text: str) -> str:
    """清理 Markdown 符号与代码块，让 TTS 朗读自然无噪音。"""
    cleaned = re.sub(r"```[\s\S]*?```", "", text or "")
    cleaned = re.sub(r"[#*`_~>\[\]]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def convert_to_wav_sync(audio_bytes: bytes, suffix: str) -> bytes | None:
    """用 ffmpeg 将手机录音 (webm/m4a/mp4/ogg) 转为 16kHz 单声道 WAV。"""
    if suffix.lower() in (".wav", ".mp3"):
        return audio_bytes
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as src, tempfile.NamedTemporaryFile(
            suffix=".wav", delete=True
        ) as dst:
            src.write(audio_bytes)
            src.flush()
            res = subprocess.run(
                ["ffmpeg", "-y", "-i", src.name, "-ar", "16000", "-ac", "1", "-f", "wav", dst.name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
            )
            if res.returncode == 0:
                return Path(dst.name).read_bytes()
    except Exception as exc:  # noqa: BLE001
        logger.warning("ffmpeg wav convert failed: %s", exc)
    return None


async def _try_mimo_asr(
    audio_bytes: bytes,
    *,
    suffix: str,
    t0: float,
) -> dict[str, Any] | None:
    """小米 mimo-v2.5-asr (多 Key 轮询 + ffmpeg 16kHz WAV 转码)。"""
    mimo_keys = _next_mimo_keys()
    if not mimo_keys:
        return None
    mimo_fmt = "mp3" if suffix.lower() == ".mp3" else "wav"
    mimo_bytes = (
        audio_bytes
        if suffix.lower() in (".mp3", ".wav")
        else await asyncio.to_thread(convert_to_wav_sync, audio_bytes, suffix)
    )
    if not mimo_bytes:
        return None
    b64_audio = base64.b64encode(mimo_bytes).decode("ascii")
    base = settings.voice_mimo_base_url.rstrip("/")
    client = _get_http_client()
    for api_key in mimo_keys:
        try:
            resp = await client.post(
                f"{base}/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0",
                },
                json={
                    "model": settings.voice_mimo_asr_model,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_audio",
                                    "input_audio": {"data": b64_audio, "format": mimo_fmt},
                                }
                            ],
                        }
                    ],
                },
                timeout=18.0,
            )
            if resp.status_code < 400:
                asr_text = (
                    resp.json().get("choices", [{}])[0].get("message", {}).get("content") or ""
                ).strip()
                if asr_text:
                    return {
                        "text": asr_text,
                        "provider": "mimo",
                        "latency_ms": int((time.monotonic() - t0) * 1000),
                    }
            logger.warning("ASR (mimo) HTTP %s: %s", resp.status_code, resp.text[:160])
        except Exception as exc:  # noqa: BLE001
            logger.warning("ASR (mimo) error: %s", exc)
    return None


async def _try_fast_asr_providers(
    audio_bytes: bytes,
    *,
    filename: str,
    content_type: str,
    language: str,
    prompt_text: str,
    t0: float,
) -> dict[str, Any] | None:
    """极速专用 ASR 通道: 硅基流动 SenseVoiceSmall + Groq whisper-large-v3-turbo (直传原始音频，免转码)。"""
    providers: list[tuple[str, str, str, str, str | None]] = []
    sf_item = (
        (
            "siliconflow",
            settings.voice_siliconflow_base_url.rstrip("/"),
            settings.voice_siliconflow_api_key,
            settings.voice_siliconflow_asr_model,
            None,
        )
        if settings.voice_siliconflow_base_url and settings.voice_siliconflow_api_key
        else None
    )
    groq_item = (
        (
            "groq",
            settings.voice_groq_base_url.rstrip("/"),
            settings.voice_groq_api_key,
            settings.voice_groq_asr_model,
            settings.voice_groq_proxy or None,
        )
        if settings.voice_groq_base_url and settings.voice_groq_api_key
        else None
    )
    # Groq whisper-large-v3-turbo 在 LPU 上仅 ~150-300ms 且支持热词 prompt，中英文均优先；
    # 硅基流动 SenseVoiceSmall 作为第二极速通道。
    for item in (groq_item, sf_item):
        if item:
            providers.append(item)

    for pname, base_url, api_key, model_name, proxy_url in providers:
        try:
            client = _get_http_client(proxy_url)
            form_data: dict[str, str] = {"model": model_name}
            if pname == "groq":
                form_data["language"] = language
                if prompt_text:
                    form_data["prompt"] = prompt_text
            resp = await client.post(
                f"{base_url}/audio/transcriptions",
                headers={"Authorization": f"Bearer {api_key}", "User-Agent": "Mozilla/5.0"},
                data=form_data,
                files={"file": (filename, audio_bytes, content_type)},
                timeout=12.0,
            )
            if resp.status_code < 400:
                asr_text = (resp.json().get("text") or "").strip()
                asr_text = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]+$", "", asr_text).strip()
                if asr_text:
                    return {
                        "text": asr_text,
                        "provider": pname,
                        "latency_ms": int((time.monotonic() - t0) * 1000),
                    }
            logger.warning("ASR (%s) HTTP %s: %s", pname, resp.status_code, resp.text[:160])
        except Exception as exc:  # noqa: BLE001
            logger.warning("ASR (%s) error: %s", pname, exc)
    return None


async def transcribe_audio(
    audio_bytes: bytes,
    *,
    filename: str = "recording.webm",
    content_type: str = "audio/webm",
    lang: str = "zh",
    context: str = "",
) -> dict[str, Any]:
    """多级容灾语音转文字: 默认 SenseVoiceSmall/Groq 极速直传优先，MiMo 兜底。"""
    if not audio_bytes:
        raise VoiceError("录音文件为空")

    t0 = time.monotonic()
    suffix = Path(filename or "recording.webm").suffix or ".webm"
    language = "en" if (lang or "").lower().startswith("en") else "zh"
    hint = (context or "").strip()
    if language == "zh":
        # Whisper-v3-turbo 不能传指令型长句（否则容易吐空串），只传语体+纯热词
        prompt_text = f"简体中文。{hint}" if hint else "简体中文。"
    else:
        prompt_text = hint

    mimo_first = (settings.voice_asr_priority or "fast").strip().lower() == "mimo"

    if mimo_first:
        result = await _try_mimo_asr(audio_bytes, suffix=suffix, t0=t0)
        if result:
            return result
        result = await _try_fast_asr_providers(
            audio_bytes,
            filename=filename,
            content_type=content_type,
            language=language,
            prompt_text=prompt_text,
            t0=t0,
        )
        if result:
            return result
    else:
        result = await _try_fast_asr_providers(
            audio_bytes,
            filename=filename,
            content_type=content_type,
            language=language,
            prompt_text=prompt_text,
            t0=t0,
        )
        if result:
            return result
        result = await _try_mimo_asr(audio_bytes, suffix=suffix, t0=t0)
        if result:
            return result

    raise VoiceError("未配置可用的 ASR 通道或所有语音识别通道均不可用")


_LANG_DEFAULT_VOICES: dict[str, str] = {
    "en-gb": "en-GB-SoniaNeural",
    "en_gb": "en-GB-SoniaNeural",
    "en-us": "en-US-JennyNeural",
    "en_us": "en-US-JennyNeural",
    "en": "en-US-JennyNeural",
    "zh-cn": "zh-CN-XiaoyiNeural",
    "zh_cn": "zh-CN-XiaoyiNeural",
    "zh": "zh-CN-XiaoyiNeural",
}


def speed_to_rate(speed: float | None, fallback_rate: str = "+7%") -> str:
    """将浮点倍速(0.5~2.0)转为 edge-tts rate 字符串(如 0.85 -> '-15%', 1.2 -> '+20%')。"""
    if speed is None:
        return fallback_rate
    pct = int(round((float(speed) - 1.0) * 100))
    pct = max(-50, min(100, pct))
    return f"+{pct}%" if pct >= 0 else f"{pct}%"


def _split_tts_chunks(text: str, max_len: int = 800) -> list[str]:
    """按中英文句末标点将长文切分为不超过 max_len 的片段,支持文章全文语音听读。"""
    if len(text) <= max_len:
        return [text]
    sentences = [s.strip() for s in re.split(r"(?<=[。！？.!?\n])\s*", text) if s.strip()]
    chunks: list[str] = []
    buf = ""
    for sent in sentences:
        if len(sent) > max_len:
            if buf:
                chunks.append(buf)
                buf = ""
            for i in range(0, len(sent), max_len):
                chunks.append(sent[i : i + max_len])
            continue
        if buf and len(buf) + len(sent) + 1 > max_len:
            chunks.append(buf)
            buf = sent
        else:
            buf = f"{buf} {sent}".strip() if buf else sent
    if buf:
        chunks.append(buf)
    return chunks or [text[:max_len]]


def _tts_cache_path(
    cleaned: str,
    voice: str,
    rate: str,
    *,
    style: str | None = None,
    ref_audio_hash: str | None = None,
) -> Path:
    import hashlib

    cache_dir = Path.home() / ".agentplatform" / "tts_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    parts = [cleaned, voice, rate]
    if style or ref_audio_hash:
        parts.extend([style or "", ref_audio_hash or ""])
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()
    return cache_dir / f"{digest}.mp3"


_MAX_REF_AUDIO_BYTES = 10 * 1024 * 1024


def _resolve_reference_audio_data_url(ref: str) -> tuple[str, str]:
    """将参考音频（data URL 或平台 /api/files/raw URL）解析为 (data_url, sha256_hex)。

    安全边界：不主动外拉任意 http(s) URL（防 SSRF）；本地路径仅允许 ~/.agentplatform 白名单根内。
    """
    import hashlib
    from urllib.parse import parse_qs, unquote, urlparse

    raw = (ref or "").strip()
    if not raw:
        raise VoiceError("参考音频为空")

    if raw.startswith("data:"):
        if ";base64," not in raw:
            raise VoiceError("参考音频 data URL 必须为 base64 编码")
        header, b64_part = raw.split(",", 1)
        mime = header[5:].split(";", 1)[0].strip().lower()
        if not mime.startswith("audio/"):
            raise VoiceError("参考音频 MIME 类型必须为 audio/*")
        try:
            audio_bytes = base64.b64decode(b64_part, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise VoiceError("参考音频 base64 解码失败") from exc
        if not audio_bytes:
            raise VoiceError("参考音频内容为空")
        if len(audio_bytes) > _MAX_REF_AUDIO_BYTES:
            raise VoiceError("参考音频超过 10MB 上限")
        if mime in ("audio/mpeg", "audio/mp3"):
            norm_mime = "audio/mp3"
        elif mime in ("audio/wav", "audio/x-wav", "audio/wave"):
            norm_mime = "audio/wav"
        else:
            suffix = ".webm" if "webm" in mime else ".m4a" if "mp4" in mime or "m4a" in mime else ".ogg"
            wav_bytes = _transcode_to_wav_16k(audio_bytes, suffix)
            if not wav_bytes:
                raise VoiceError("参考音频格式转换失败，请上传 mp3 或 wav 格式")
            audio_bytes = wav_bytes
            norm_mime = "audio/wav"
        digest = hashlib.sha256(audio_bytes).hexdigest()
        return f"data:{norm_mime};base64,{base64.b64encode(audio_bytes).decode('ascii')}", digest

    # 平台签名/相对 /api/files/raw?path=... URL（仅限 ~/.agentplatform 白名单根内）
    parsed = urlparse(raw)
    if "/api/files/raw" not in parsed.path:
        raise VoiceError("参考音频仅支持 data:audio/*;base64,... 或本平台 /api/files/raw URL")
    rel = unquote((parse_qs(parsed.query).get("path") or [""])[0]).strip()
    if not rel or ".." in Path(rel).parts:
        raise VoiceError("参考音频路径非法")
    data_root = (Path.home() / ".agentplatform").resolve()
    target = (data_root / rel).resolve()
    if data_root not in target.parents or not target.is_file():
        raise VoiceError("参考音频文件不存在或不可访问")
    audio_bytes = target.read_bytes()
    if not audio_bytes:
        raise VoiceError("参考音频内容为空")
    if len(audio_bytes) > _MAX_REF_AUDIO_BYTES:
        raise VoiceError("参考音频超过 10MB 上限")
    ext = target.suffix.lower()
    if ext == ".mp3":
        norm_mime = "audio/mp3"
    elif ext == ".wav":
        norm_mime = "audio/wav"
    else:
        wav_bytes = _transcode_to_wav_16k(audio_bytes, ext or ".webm")
        if not wav_bytes:
            raise VoiceError("参考音频格式转换失败，请上传 mp3 或 wav 格式")
        audio_bytes = wav_bytes
        norm_mime = "audio/wav"
    digest = hashlib.sha256(audio_bytes).hexdigest()
    return f"data:{norm_mime};base64,{base64.b64encode(audio_bytes).decode('ascii')}", digest


def _tts_timeout() -> float:
    return max(1.0, float(getattr(settings, "voice_tts_timeout_s", 5.0) or 5.0))


def _tts_httpx_timeout(timeout_s: float) -> httpx.Timeout:
    conn = min(timeout_s, max(0.5, float(getattr(settings, "voice_tts_connect_timeout_s", 3.0) or 3.0)))
    return httpx.Timeout(timeout_s, connect=conn)


def _is_english_voice(voice_name: str) -> bool:
    v = (voice_name or "").lower()
    return v.startswith("en-") or v in ("mimo:chloe", "mimo:mia", "mimo:milo", "mimo:dean")


async def _call_mimo_tts(
    cleaned: str,
    mimo_voice: str,
    timeout_s: float,
    *,
    style: str | None = None,
    reference_audio_data_url: str | None = None,
) -> bytes | None:
    """调用小米 MiMo 2.5 TTS / VoiceClone（带单次快速超时与最多 2 把 Key 容错）。"""
    mimo_keys = _next_mimo_keys()
    if not mimo_keys:
        return None
    is_en = mimo_voice in ("Chloe", "Mia", "Milo", "Dean")
    default_hint = (
        "Speak like a warm, relaxed local friend strolling together. Natural pacing, crisp pronunciation."
        if is_en
        else "像老朋友并肩散步聊天一样自然松弛，语速适中略轻快，中文地名与专有名词连贯清晰不断字。"
    )
    style_hint = (style or "").strip() or default_hint
    model = (
        settings.voice_mimo_tts_voiceclone_model
        if reference_audio_data_url
        else settings.voice_mimo_tts_model
    )
    voice_param = reference_audio_data_url or mimo_voice
    base = settings.voice_mimo_base_url.rstrip("/")
    client = _get_http_client()
    req_timeout = _tts_httpx_timeout(timeout_s)
    for api_key in mimo_keys[:2]:
        try:
            resp = await client.post(
                f"{base}/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0",
                },
                json={
                    "model": model,
                    "messages": [
                        {"role": "user", "content": style_hint},
                        {"role": "assistant", "content": cleaned},
                    ],
                    "audio": {"format": "mp3", "voice": voice_param},
                },
                timeout=req_timeout,
            )
            if resp.status_code < 400:
                aud = resp.json().get("choices", [{}])[0].get("message", {}).get("audio") or {}
                b64 = aud.get("data") or ""
                if b64:
                    return base64.b64decode(b64)
            logger.warning("MiMo TTS (%s) HTTP %s: %s", model, resp.status_code, resp.text[:160])
        except Exception as exc:  # noqa: BLE001
            logger.warning("MiMo TTS (%s) error (timeout=%.1fs): %s", model, timeout_s, exc)
    return None


async def _call_cosyvoice_tts(cleaned: str, cosy_voice: str, timeout_s: float) -> bytes | None:
    """调用硅基流动 CosyVoice2 TTS（带单次快速超时）。"""
    if not (settings.voice_siliconflow_base_url and settings.voice_siliconflow_api_key):
        return None
    try:
        model_id = cosy_voice.split(":", 1)[0]
        base = settings.voice_siliconflow_base_url.rstrip("/")
        client = _get_http_client()
        resp = await client.post(
            f"{base}/audio/speech",
            headers={
                "Authorization": f"Bearer {settings.voice_siliconflow_api_key}",
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0",
            },
            json={
                "model": model_id,
                "voice": cosy_voice,
                "input": cleaned,
                "response_format": "mp3",
            },
            timeout=_tts_httpx_timeout(timeout_s),
        )
        if resp.status_code < 400 and resp.content:
            return resp.content
        logger.warning("CosyVoice2 TTS HTTP %s: %s", resp.status_code, resp.text[:160])
    except Exception as exc:  # noqa: BLE001
        logger.warning("CosyVoice2 TTS error (timeout=%.1fs): %s", timeout_s, exc)
    return None


async def _call_edge_tts(cleaned: str, edge_voice: str, rate: str, timeout_s: float) -> bytes | None:
    """调用免费 edge-tts，严格限制单次流式超时，防止微软 WebSocket 偶发挂起 15s+。"""
    try:
        import edge_tts  # type: ignore[import-untyped]
    except ImportError:
        return None

    async def _collect() -> bytes:
        comm = edge_tts.Communicate(text=cleaned, voice=edge_voice, rate=rate)
        buf = io.BytesIO()
        async for chunk in comm.stream():
            if chunk.get("type") == "audio":
                buf.write(chunk["data"])
        return buf.getvalue()

    try:
        audio_bytes = await asyncio.wait_for(_collect(), timeout=timeout_s)
        if audio_bytes:
            return audio_bytes
        logger.warning("edge-tts returned empty audio for voice=%s", edge_voice)
    except TimeoutError:
        logger.warning("edge-tts timed out after %.1fs (voice=%s)", timeout_s, edge_voice)
    except Exception as exc:  # noqa: BLE001
        logger.warning("edge-tts error (voice=%s): %s", edge_voice, exc)
    return None


async def _synthesize_single_chunk(
    cleaned: str,
    target_voice: str,
    rate: str,
    *,
    style: str | None = None,
    reference_audio_data_url: str | None = None,
) -> tuple[bytes, str]:
    """多引擎双向快速容灾 TTS：单引擎超时立即切换下一引擎；声音克隆失败不静默降级为预设音色。"""
    timeout_s = _tts_timeout()

    # 0. 声音克隆模式（MiMo mimo-v2.5-tts-voiceclone）
    if reference_audio_data_url:
        audio = await _call_mimo_tts(
            cleaned,
            "",
            max(timeout_s, 15.0),
            style=style,
            reference_audio_data_url=reference_audio_data_url,
        )
        if audio:
            return audio, "audio/mpeg"
        raise VoiceError("声音克隆合成失败: MiMo VoiceClone 不可用或未开通")

    is_en = _is_english_voice(target_voice)
    fallback_edge_voice = "en-US-JennyNeural" if is_en else settings.voice_default_tts_voice
    fallback_mimo_voice = "Chloe" if is_en else "冰糖"

    # 1. 指定小米 MiMo 2.5 TTS -> 失败快速降级 edge-tts -> CosyVoice2
    if target_voice.startswith("mimo:"):
        mimo_voice = target_voice.split(":", 1)[1] or "mimo_default"
        audio = await _call_mimo_tts(cleaned, mimo_voice, timeout_s, style=style)
        if audio:
            return audio, "audio/mpeg"
        audio = await _call_edge_tts(cleaned, fallback_edge_voice, rate, timeout_s)
        if audio:
            return audio, "audio/mpeg"
        audio = await _call_cosyvoice_tts(cleaned, "FunAudioLLM/CosyVoice2-0.5B:alex", timeout_s)
        if audio:
            return audio, "audio/mpeg"
        raise VoiceError("语音合成失败: MiMo 与备用引擎均不可用")

    # 2. 指定硅基流动 CosyVoice2 -> 失败快速降级 edge-tts -> MiMo
    if target_voice.startswith("FunAudioLLM/"):
        audio = await _call_cosyvoice_tts(cleaned, target_voice, timeout_s)
        if audio:
            return audio, "audio/mpeg"
        audio = await _call_edge_tts(cleaned, fallback_edge_voice, rate, timeout_s)
        if audio:
            return audio, "audio/mpeg"
        audio = await _call_mimo_tts(cleaned, fallback_mimo_voice, timeout_s)
        if audio:
            return audio, "audio/mpeg"
        raise VoiceError("语音合成失败: CosyVoice2 与备用引擎均不可用")

    # 3. 默认 / 按 lang 映射的 edge-tts 音色 -> 超时或异常时反向容灾到 MiMo / CosyVoice2
    audio = await _call_edge_tts(cleaned, target_voice, rate, timeout_s)
    if audio:
        return audio, "audio/mpeg"
    audio = await _call_mimo_tts(cleaned, fallback_mimo_voice, timeout_s)
    if audio:
        return audio, "audio/mpeg"
    audio = await _call_cosyvoice_tts(cleaned, "FunAudioLLM/CosyVoice2-0.5B:alex", timeout_s)
    if audio:
        return audio, "audio/mpeg"
    raise VoiceError("语音合成失败: 所有 TTS 引擎均超时或不可用")


async def synthesize_speech_cached(
    text: str,
    *,
    voice: str | None = None,
    lang: str | None = None,
    rate: str = "+7%",
    speed: float | None = None,
    style: str | None = None,
    reference_audio: str | None = None,
    use_cache: bool = True,
) -> tuple[bytes, str, bool, Path]:
    """带内容哈希缓存、并发去重(singleflight)、口音映射、声音克隆与长文分段拼接的统一 TTS。

    返回 (audio_bytes, media_type, cache_hit, cache_path)。
    """
    cleaned = clean_for_speech(text)
    if not cleaned:
        raise VoiceError("待合成文本为空")
    if len(cleaned) > 10000:
        cleaned = cleaned[:10000]

    ref_data_url: str | None = None
    ref_hash: str | None = None
    if reference_audio and reference_audio.strip():
        ref_data_url, ref_hash = _resolve_reference_audio_data_url(reference_audio)

    lang_key = (lang or "").strip().lower()
    if ref_data_url:
        target_voice = "mimo:voiceclone"
    elif voice and voice.strip():
        target_voice = voice.strip()
    elif lang_key in _LANG_DEFAULT_VOICES:
        target_voice = _LANG_DEFAULT_VOICES[lang_key]
    else:
        target_voice = settings.voice_default_tts_voice

    effective_style = (style or "").strip() or None
    effective_rate = speed_to_rate(speed, fallback_rate=rate)
    cache_path = _tts_cache_path(
        cleaned,
        target_voice,
        effective_rate,
        style=effective_style,
        ref_audio_hash=ref_hash,
    )
    if use_cache and cache_path.exists() and cache_path.stat().st_size > 0:
        return cache_path.read_bytes(), "audio/mpeg", True, cache_path

    # 同文本并发去重(singleflight): 防止用户连点两次击穿缓存、重复打上游 TTS
    cache_key = str(cache_path)
    if use_cache:
        existing = _INFLIGHT_TTS.get(cache_key)
        if existing is not None:
            audio_bytes, media_type, path = await asyncio.shield(existing)
            return audio_bytes, media_type, True, path

    loop = asyncio.get_running_loop()
    fut: asyncio.Future[tuple[bytes, str, Path]] | None = None
    if use_cache:
        fut = loop.create_future()
        _INFLIGHT_TTS[cache_key] = fut

    try:
        chunks = _split_tts_chunks(cleaned, max_len=800)
        parts: list[bytes] = []
        media_type = "audio/mpeg"
        for part_text in chunks:
            audio_bytes, media_type = await _synthesize_single_chunk(
                part_text,
                target_voice,
                effective_rate,
                style=effective_style,
                reference_audio_data_url=ref_data_url,
            )
            parts.append(audio_bytes)
        merged = b"".join(parts)
        if use_cache and merged:
            try:
                cache_path.write_bytes(merged)
            except Exception as exc:  # noqa: BLE001
                logger.warning("写入 TTS 缓存失败: %s", exc)
        if fut is not None and not fut.done():
            fut.set_result((merged, media_type, cache_path))
        return merged, media_type, False, cache_path
    except Exception as exc:
        if fut is not None and not fut.done():
            fut.set_exception(exc)
            # 防止无等待者时 asyncio 打印 "Future exception was never retrieved"
            fut.exception()
        raise
    finally:
        if use_cache and _INFLIGHT_TTS.get(cache_key) is fut:
            _INFLIGHT_TTS.pop(cache_key, None)


async def synthesize_speech(
    text: str,
    *,
    voice: str | None = None,
    lang: str | None = None,
    rate: str = "+7%",
    speed: float | None = None,
    use_cache: bool = True,
) -> tuple[bytes, str]:
    """多引擎文字转语音(兼容旧签名): 返回 (audio_bytes, media_type)。"""
    audio_bytes, media_type, _, _ = await synthesize_speech_cached(
        text, voice=voice, lang=lang, rate=rate, speed=speed, use_cache=use_cache
    )
    return audio_bytes, media_type
