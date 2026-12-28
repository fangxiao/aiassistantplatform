#!/usr/bin/env python3
"""pc_huiben（绘本应用）最小接入验证脚本：上传图片 -> 看图写旁白 -> TTS 配音。

用法：
  export AP_PAT="你的应用专用PAT"
  export AP_APP_ID="pc_huiben"                     # 可选，默认 pc_huiben
  export AP_BASE_URL="https://ai-api.ailearning.top"  # 可选
  python3 scripts/verify_pc_huiben.py [可选: 本地图片路径]

说明：
  - 仅依赖标准库 + httpx（如未安装 httpx 可 `pip install httpx`）。
  - 签名 URL 有效期 7 天；生产环境请把生成的音频/图片下载转存到自己的存储。
"""

from __future__ import annotations

import base64
import mimetypes
import os
import sys
from pathlib import Path

import httpx

# 1x1 PNG 占位图（未传入本地图片时用于最小连通性测试）
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def main() -> None:
    base_url = os.environ.get("AP_BASE_URL", "https://ai-api.ailearning.top").rstrip("/")
    app_id = os.environ.get("AP_APP_ID", "pc_huiben")
    pat = os.environ.get("AP_PAT", "").strip()
    if not pat:
        print("错误：请先设置环境变量 AP_PAT=<你的应用专用 PAT>", file=sys.stderr)
        sys.exit(1)

    headers = {
        "Authorization": f"Bearer {pat}",
        "X-App-Id": app_id,
        "X-End-User-Id": "verify_user_001",
    }

    if len(sys.argv) > 1:
        img_path = Path(sys.argv[1])
        img_bytes = img_path.read_bytes()
        img_name = img_path.name
        img_ct = mimetypes.guess_type(img_name)[0] or "image/png"
    else:
        img_bytes = _TINY_PNG
        img_name = "sample.png"
        img_ct = "image/png"

    with httpx.Client(base_url=base_url, headers=headers, timeout=60.0) as client:
        # 0. 连通性探测
        rev = client.get("/api/specs/revision")
        rev.raise_for_status()
        print(f"[0/3] 平台连通 OK, rev={rev.json().get('rev')}")

        # 1. 上传图片
        r_up = client.post(
            "/api/files/upload",
            files={"file": (img_name, img_bytes, img_ct)},
        )
        r_up.raise_for_status()
        up_data = r_up.json()
        img_url = up_data.get("url") or up_data.get("file_url")
        print(f"[1/3] 上传图片 OK: {img_url}")

        # 2. 看图写一句绘本旁白
        r_llm = client.post(
            "/api/llm/complete",
            json={
                "system": "你是儿童绘本作者，请根据图片写一句温柔简短、适合朗读的中文旁白（不超过 30 字）。",
                "prompt": "请为这张绘本插图写一句旁白。",
                "images": [img_url],
                "response_format": "text",
                "model_tier": "fast",
                "max_tokens": 128,
            },
        )
        r_llm.raise_for_status()
        narration = (r_llm.json().get("content") or "").strip()
        print(f"[2/3] 生成旁白 OK: {narration}")

        # 3. 为旁白合成配音（return_url=True 返回签名 URL，有效期 7 天）
        r_tts = client.post(
            "/api/voice/tts",
            json={
                "text": narration or "从前有一只快乐的小兔子，走进了阳光森林。",
                "lang": "zh-CN",
                "speed": 1.0,
                "return_url": True,
            },
        )
        r_tts.raise_for_status()
        tts_data = r_tts.json()
        print(
            f"[3/3] TTS 配音 OK: url={tts_data['url']} "
            f"cached={tts_data['cached']} size={tts_data['size']}B"
        )


if __name__ == "__main__":
    main()
