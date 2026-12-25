"""tool:image_gen —— 文生图(平台内置,M18)。

调用 OpenAI 兼容的 /images/generations 接口(默认走主 LLM 网关,与 chat 同凭据,
零额外配置);产物解码后落盘 ~/.agentplatform/uploads/,经 /api/files/raw 白名单
通道回填 URL——LLM 可直接把 URL 以 <img>/Markdown 嵌入正文,插件(如 writewx
公众号草稿)零凭据复用。与 kb_search/memory/web_search 同款 loop 特判分发。
"""

import base64
import json
import uuid as _uuid
from pathlib import Path

import httpx

from agentplatform.config import settings

IMAGE_GEN_TOOL_ID = "tool:image_gen"

RESOURCE: dict = {
    "id": IMAGE_GEN_TOOL_ID,
    "kind": "tool",
    "name": "image_gen",
    "version": "1.0.0",
    # 实现在本模块(loop 特判 + 通用 executor 双路径可达);缺省会落 builtin 约定路径导致加载失败
    "impl_path": "agentplatform.core.agent.image_gen",
    "description": (
        "根据文字描述生成图片(prompt 越具体效果越好:主体/风格/构图/色调)。"
        "返回图片 URL,可直接以 Markdown 或 <img> 嵌入正文,或用于制作配图/封面。"
    ),
    "schema": {
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "图片描述(中英文均可)"},
                "size": {
                    "type": "string",
                    "description": "尺寸 WxH,默认 1024x1024;横版配图可用 1792x1024",
                },
            },
            "required": ["prompt"],
        },
        "returns": {"type": "string", "description": "图片 URL 列表(JSON)"},
    },
}


def _uploads_dir() -> Path:
    uploads = Path.home() / ".agentplatform" / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    return uploads


def _build_channels(requested_model: str = "") -> list[tuple[str, str, str, str]]:
    """构建文生图主备通道: (name, base_url, api_key, model)。

    主通道走 IMAGE_GEN_* (默认回退 OPENAI_* 统一网关);
    若配置了独立的 IMAGE_EDIT_BASE_URL/API_KEY(如 Agnes 直连),
    自动作为备通道——主网关池 502/503 时零配置无缝容灾。
    """
    channels: list[tuple[str, str, str, str]] = []
    p_base = (settings.image_gen_base_url or settings.openai_base_url).rstrip("/")
    p_key = settings.image_gen_api_key or settings.openai_api_key
    p_model = requested_model or settings.image_gen_model or ""
    if p_base and p_key:
        channels.append(("primary", p_base, p_key, p_model))

    f_base = (settings.image_edit_base_url or "").rstrip("/")
    f_key = settings.image_edit_api_key or ""
    f_model = settings.image_edit_model or ""
    if f_base and f_key and (f_base != p_base or f_model != p_model):
        channels.append(("fallback", f_base, f_key, f_model))
    return channels


async def run(args: dict) -> str:
    """执行生图;支持主备通道自动容灾,返回 JSON 字符串回填 agent loop。"""
    prompt = (args.get("prompt") or "").strip()
    if not prompt:
        return json.dumps({"ok": False, "error": "prompt 不能为空"}, ensure_ascii=False)

    requested_model = str(args.get("model") or "").strip()
    channels = _build_channels(requested_model)
    if not channels:
        return json.dumps(
            {
                "ok": False,
                "error": "生图服务未配置:设置 IMAGE_GEN_BASE_URL/IMAGE_GEN_API_KEY,"
                         "或确保主 LLM 网关 OPENAI_BASE_URL/OPENAI_API_KEY 可用",
            },
            ensure_ascii=False,
        )

    size = (args.get("size") or settings.image_gen_size or "").strip() or None
    try:
        n = max(1, min(4, int(args.get("n") or 1)))
    except (TypeError, ValueError):
        n = 1

    data: dict | None = None
    used_model = ""
    errors: list[str] = []
    async with httpx.AsyncClient(timeout=120) as client:
        for ch_name, base_url, api_key, model in channels:
            payload: dict = {"prompt": prompt, "n": n}
            if model:
                payload["model"] = model
            if size:
                payload["size"] = size
            try:
                resp = await client.post(
                    f"{base_url}/images/generations",
                    json=payload,
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                resp.raise_for_status()
                cand = resp.json()
                if cand.get("data"):
                    data = cand
                    used_model = model
                    break
                errors.append(f"{ch_name}: 生图接口未返回可用图片")
            except Exception as exc:  # noqa: BLE001  自动尝试下一通道
                errors.append(f"{ch_name}: {type(exc).__name__}: {exc}")

    if data is None:
        return json.dumps(
            {"ok": False, "error": f"生图请求失败: {'; '.join(errors)}"},
            ensure_ascii=False,
        )

    items = data.get("data") or []
    images = []
    for item in items:
        raw = None
        if item.get("b64_json"):
            try:
                raw = base64.b64decode(item["b64_json"])
            except Exception:  # noqa: BLE001  坏数据按失败项跳过
                raw = None
        elif item.get("url"):
            raw = item["url"]
        if not raw:
            continue
        if isinstance(raw, bytes):
            path = _uploads_dir() / f"{_uuid.uuid4().hex}.png"
            path.write_bytes(raw)
            # 签名 URL:HTML 产物 <img>/blob 预览页无法携带 Bearer,签名免头访问;
            # public_api_base 配置时拼绝对地址(blob 页源=WebUI 源,相对 /api 会落到前端 404)
            from agentplatform.api.files import sign_file_path

            url = sign_file_path(str(path))
            if settings.public_api_base:
                url = settings.public_api_base.rstrip("/") + url
        else:
            url = raw
        images.append({"url": url})

    if not images:
        return json.dumps(
            {"ok": False, "error": "生图接口未返回可用图片"}, ensure_ascii=False
        )
    return json.dumps(
        {
            "ok": True,
            "images": images,
            "model": used_model or None,
            "hint": (
                "在正文中以 Markdown ![描述](url) 或 <img src=\"url\"> 引用;"
                "URL 为平台 /api/files/raw 相对路径,本平台 WebUI 与端侧浏览器均可直接访问。"
            ),
        },
        ensure_ascii=False,
    )
