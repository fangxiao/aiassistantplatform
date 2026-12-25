"""tool:image_edit —— 图生图 / 图像编辑工具(平台内置,含批量并发与主备熔断)。

支持:
1. 单图模式(prompt)与批量并发模式(tasks: [{id, prompt}], 上限 8 项, Semaphore(4));
2. 双协议适配:
   - openai_edits: multipart POST /images/edits
   - json_generations: JSON POST /images/generations (带 image 字段)
3. 主备通道 Circuit Breaker: 主通道连续失败达阈值后短暂冷却,自动降级备用通道;
4. 原图引用: 支持 /api/files/raw 签名 URL、data:image/*、或 source_image_ref="latest_user_image";
5. 产物落盘 ~/.agentplatform/uploads/ 并返回 sign_file_path 签名直链。
"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import time
import uuid as _uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from agentplatform.config import settings

IMAGE_EDIT_TOOL_ID = "tool:image_edit"
_MAX_BATCH_TASKS = 8
_CONCURRENCY_LIMIT = 4

RESOURCE: dict = {
    "id": IMAGE_EDIT_TOOL_ID,
    "kind": "tool",
    "name": "image_edit",
    "version": "1.0.0",
    "impl_path": "agentplatform.core.agent.image_edit",
    "description": (
        "基于参考图进行局部/风格编辑(img2img),支持单张编辑或一次批量并发编辑最多 8 张图。"
        "用户上传图片后可直接传 source_image_ref='latest_user_image' 或使用系统提示中的签名 URL,"
        "无需在参数中传递 base64。"
    ),
    "schema": {
        "parameters": {
            "type": "object",
            "properties": {
                "source_image_url": {
                    "type": "string",
                    "description": "参考图 URL(/api/files/raw 签名 URL 或 data:image/*);留空且传 source_image_ref='latest_user_image' 时自动读取用户最新上传图",
                },
                "source_image_ref": {
                    "type": "string",
                    "enum": ["latest_user_image"],
                    "description": "快捷引用当前会话中用户最新上传的图片",
                },
                "prompt": {"type": "string", "description": "单图模式下的编辑指令(与 tasks 二选一)"},
                "tasks": {
                    "type": "array",
                    "description": "批量并发模式(最多 8 项): 每项含 id 与 prompt",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "prompt": {"type": "string"},
                        },
                        "required": ["id", "prompt"],
                    },
                },
                "size": {"type": "string", "description": "可选输出尺寸 WxH,如 1024x1024"},
            },
            "required": [],
        },
        "returns": {"type": "string", "description": "JSON: results[{id, ok, url?, error?}]"},
    },
}


@dataclass
class _ChannelConfig:
    name: str
    base_url: str
    api_key: str
    model: str
    protocol: str


class _CircuitBreaker:
    """轻量主通道熔断器: 连续失败达到阈值后冷却一段时间, 期间直接走备用通道。"""

    def __init__(self) -> None:
        self.failures = 0
        self.open_until = 0.0

    def is_open(self) -> bool:
        return time.monotonic() < self.open_until

    def record_success(self) -> None:
        self.failures = 0
        self.open_until = 0.0

    def record_failure(self) -> None:
        self.failures += 1
        threshold = max(1, int(settings.image_edit_cb_threshold or 3))
        if self.failures >= threshold:
            cooldown = max(5, int(settings.image_edit_cb_cooldown_s or 60))
            self.open_until = time.monotonic() + cooldown

    def reset(self) -> None:
        self.failures = 0
        self.open_until = 0.0


_PRIMARY_CB = _CircuitBreaker()


def reset_circuit_breaker() -> None:
    """供测试重置熔断状态。"""
    _PRIMARY_CB.reset()


def _uploads_dir() -> Path:
    uploads = Path.home() / ".agentplatform" / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    return uploads


def _sign_saved_file(path: Path) -> str:
    from agentplatform.api.files import sign_file_path

    url = sign_file_path(str(path))
    if settings.public_api_base:
        return settings.public_api_base.rstrip("/") + url
    return url


def _save_image_bytes(raw: bytes, ext: str = ".png") -> str:
    path = _uploads_dir() / f"{_uuid.uuid4().hex}{ext}"
    path.write_bytes(raw)
    return _sign_saved_file(path)


def _get_channels() -> list[_ChannelConfig]:
    channels: list[_ChannelConfig] = []
    p_base = (settings.image_edit_base_url or settings.image_gen_base_url or settings.openai_base_url).rstrip("/")
    p_key = settings.image_edit_api_key or settings.image_gen_api_key or settings.openai_api_key
    p_model = settings.image_edit_model or settings.image_gen_model or ""
    p_proto = (settings.image_edit_protocol or "openai_edits").strip().lower()
    if p_base and p_key:
        channels.append(_ChannelConfig("primary", p_base, p_key, p_model, p_proto))

    f_base = (settings.fallback_image_edit_base_url or "").rstrip("/")
    f_key = settings.fallback_image_edit_api_key or ""
    f_model = settings.fallback_image_edit_model or p_model
    f_proto = (settings.fallback_image_edit_protocol or "openai_edits").strip().lower()
    if f_base and f_key:
        channels.append(_ChannelConfig("fallback", f_base, f_key, f_model, f_proto))
    return channels


async def _load_source_image(
    source_url: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bytes, str]:
    """解析参考图为 (bytes, mime_type); 支持 data:image/*、/api/files/raw 签名路径与 HTTP URL。"""
    u = source_url.strip()
    if u.startswith("data:image/"):
        header, b64 = u.split(",", 1)
        mime = header.split(";")[0].replace("data:", "").strip() or "image/png"
        return base64.b64decode(b64), mime

    parsed = urlparse(u)
    if parsed.path.startswith("/api/files/raw"):
        raw_path = parse_qs(parsed.query).get("path", [""])[0]
        if not raw_path:
            raise ValueError("签名图片 URL 缺少 path 参数")
        cand = Path(raw_path)
        if not cand.is_absolute():
            cand = Path.home() / ".agentplatform" / cand
        target = cand.resolve()
        allowed_root = _uploads_dir().resolve()
        if target != allowed_root and allowed_root not in target.parents:
            raise ValueError("图片路径超出允许目录范围")
        if not target.exists() or not target.is_file():
            raise ValueError("参考图片文件不存在")
        mime = mimetypes.guess_type(str(target))[0] or "image/png"
        return target.read_bytes(), mime

    if u.startswith(("http://", "https://")):
        async with httpx.AsyncClient(timeout=20.0, transport=transport) as client:
            resp = await client.get(u)
            resp.raise_for_status()
            mime = (resp.headers.get("content-type") or "image/png").split(";")[0].strip()
            return resp.content, mime

    raise ValueError(f"不支持的参考图地址格式: {u[:80]}")


async def _call_channel(
    ch: _ChannelConfig,
    img_bytes: bytes,
    mime: str,
    prompt: str,
    size: str | None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """调用单个图生图通道并返回落地签名 URL(或上游直链)。"""
    ext = mimetypes.guess_extension(mime) or ".png"
    headers = {"Authorization": f"Bearer {ch.api_key}"}

    async with httpx.AsyncClient(timeout=90.0, transport=transport) as client:
        if ch.protocol == "json_generations":
            b64_data_url = f"data:{mime};base64,{base64.b64encode(img_bytes).decode('ascii')}"
            payload: dict[str, Any] = {"prompt": prompt, "image": b64_data_url, "n": 1}
            if ch.model:
                payload["model"] = ch.model
            if size:
                payload["size"] = size
            resp = await client.post(
                f"{ch.base_url}/images/generations",
                headers=headers,
                json=payload,
            )
        else:
            form_data: dict[str, str] = {"prompt": prompt, "n": "1"}
            if ch.model:
                form_data["model"] = ch.model
            if size:
                form_data["size"] = size
            resp = await client.post(
                f"{ch.base_url}/images/edits",
                headers=headers,
                data=form_data,
                files={"image": (f"source{ext}", img_bytes, mime)},
            )
        resp.raise_for_status()
        data = resp.json()

    items = data.get("data") or []
    for item in items:
        if item.get("b64_json"):
            raw = base64.b64decode(item["b64_json"])
            return _save_image_bytes(raw, ".png")
        if item.get("url"):
            return str(item["url"])
    raise RuntimeError("图生图接口未返回可用图片")


async def _edit_single(
    channels: list[_ChannelConfig],
    img_bytes: bytes,
    mime: str,
    task_id: str,
    prompt: str,
    size: str | None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    ordered = list(channels)
    if len(ordered) >= 2 and ordered[0].name == "primary" and _PRIMARY_CB.is_open():
        ordered = [ordered[1], ordered[0]]

    last_err = ""
    for ch in ordered:
        try:
            url = await _call_channel(ch, img_bytes, mime, prompt, size, transport=transport)
            if ch.name == "primary":
                _PRIMARY_CB.record_success()
            return {"id": task_id, "ok": True, "url": url, "channel": ch.name}
        except Exception as exc:  # noqa: BLE001
            last_err = f"{ch.name}: {type(exc).__name__}: {exc}"
            if ch.name == "primary":
                _PRIMARY_CB.record_failure()
            continue

    return {"id": task_id, "ok": False, "error": last_err or "图像编辑失败"}


async def run(
    args: dict[str, Any],
    *,
    session_images: list[str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """执行单图或批量并发图像编辑; 返回 JSON 字符串回填 agent loop。"""
    source_url = (args.get("source_image_url") or "").strip()
    source_ref = (args.get("source_image_ref") or "").strip()
    if (not source_url or source_ref == "latest_user_image") and session_images:
        source_url = session_images[-1]
    if not source_url:
        return json.dumps(
            {"ok": False, "error": "缺少参考图: 请提供 source_image_url 或先上传图片后传 source_image_ref='latest_user_image'"},
            ensure_ascii=False,
        )

    raw_tasks = args.get("tasks")
    single_prompt = (args.get("prompt") or "").strip()
    task_list: list[tuple[str, str]] = []
    if isinstance(raw_tasks, list) and raw_tasks:
        for idx, item in enumerate(raw_tasks[:_MAX_BATCH_TASKS]):
            if not isinstance(item, dict):
                continue
            tid = str(item.get("id") or f"item-{idx + 1}").strip()
            p = str(item.get("prompt") or "").strip()
            if p:
                task_list.append((tid, p))
    elif single_prompt:
        task_list.append(("item-1", single_prompt))

    if not task_list:
        return json.dumps({"ok": False, "error": "请提供 prompt 或非空的 tasks 列表"}, ensure_ascii=False)

    channels = _get_channels()
    if not channels:
        return json.dumps({"ok": False, "error": "未配置图生图通道(IMAGE_EDIT_* 或 OPENAI_*)"}, ensure_ascii=False)

    try:
        img_bytes, mime = await _load_source_image(source_url, transport=transport)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"ok": False, "error": f"加载参考图失败: {exc}"}, ensure_ascii=False)

    size = (args.get("size") or settings.image_gen_size or "").strip() or None
    sem = asyncio.Semaphore(_CONCURRENCY_LIMIT)

    async def _bounded(tid: str, prompt: str) -> dict[str, Any]:
        async with sem:
            return await _edit_single(channels, img_bytes, mime, tid, prompt, size, transport=transport)

    results = await asyncio.gather(*(_bounded(tid, p) for tid, p in task_list))
    succeeded = [r for r in results if r.get("ok")]
    return json.dumps(
        {
            "ok": len(succeeded) > 0,
            "total": len(results),
            "succeeded": len(succeeded),
            "results": results,
            "images": [{"id": r["id"], "url": r["url"]} for r in succeeded],
            "hint": "生成的图片 URL 为平台签名直链，可直接以 Markdown ![描述](url) 或 <img> 展示。",
        },
        ensure_ascii=False,
    )
