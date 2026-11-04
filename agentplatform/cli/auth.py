"""CLI 浏览器授权(019/设计 039):无有效令牌时跳平台授权页换发 30 天 JWT。

流程:探测 /auth/me → 失败则起 127.0.0.1 临时回环端口,打开
{web_url}/auth/cli?state=..&port=.. 等用户在浏览器确认;回调拿一次性
授权码 → POST /auth/cli/token 换 JWT → 写回 ~/.agentplatform/config.json。
回环超时降级为手动粘贴授权码;非 TTY 直接报错(CI 场景不适用)。
"""

import json
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

CALLBACK_TIMEOUT_S = 300  # 浏览器确认窗口:5 分钟


def derive_web_url(target: str, explicit: str | None = None) -> str:
    """Web 授权页地址:--web-url > 环境变量 > 启发式(设计 039 §5)。"""
    import os

    if explicit:
        return explicit.rstrip("/")
    env = os.environ.get("AGENTPLATFORM_WEB_URL")
    if env:
        return env.rstrip("/")
    # 启发式:本地 API 8000 配本地 Web 3000;生产 api→web 子域互换
    if ":8000" in target:
        return target.replace(":8000", ":3000").rstrip("/")
    if "//ai-api." in target:
        return target.replace("//ai-api.", "//ai-web.").rstrip("/")
    return target.rstrip("/")


def _token_valid(target: str, token: str | None) -> bool:
    """GET /auth/me 探测令牌是否仍有效(401/403 视为无效)。"""
    if not token:
        return False
    import httpx

    try:
        resp = httpx.get(f"{target}/api/auth/me", headers={"Authorization": f"Bearer {token}"}, timeout=10)
        return resp.status_code == 200
    except Exception:  # noqa: BLE001  网络异常按无效处理,触发授权流程
        return False


def _exchange(target: str, code: str, state: str) -> str | None:
    """授权码换 30 天 JWT;失败返回 None(错误信息由调用方打印)。"""
    import httpx

    try:
        resp = httpx.post(
            f"{target}/api/auth/cli/token", json={"code": code, "state": state}, timeout=15
        )
    except Exception:  # noqa: BLE001
        return None
    if resp.status_code != 200:
        return None
    return resp.json().get("token")


def _save_token(token: str) -> None:
    """写回 ~/.agentplatform/config.json(沿用单 token 字段结构)。"""
    cfg_path = Path.home() / ".agentplatform" / "config.json"
    cfg: dict = {}
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
    cfg["token"] = token
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def _load_config_token() -> str | None:
    cfg_path = Path.home() / ".agentplatform" / "config.json"
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                return cfg.get("token")
        except (OSError, ValueError):
            pass
    return None


class _CallbackHandler(BaseHTTPRequestHandler):
    """回环回调:收 code&state → 换令牌 → 回 200 页面。仅绑定 127.0.0.1。"""

    result: dict = {"token": None, "error": None}

    def do_GET(self):  # noqa: N802  http.server 约定
        parsed = urlparse(self.path)
        if parsed.path != "/callback":
            self.send_error(404)
            return
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        code, state = qs.get("code", ""), qs.get("state", "")
        self.server.state_match = getattr(self.server, "expected_state", "") == state  # type: ignore[attr-defined]
        if not self.server.state_match:  # type: ignore[attr-defined]
            _CallbackHandler.result = {"token": None, "error": "state_mismatch"}
        else:
            token = _exchange(self.server.target, code, state)  # type: ignore[attr-defined]
            if token:
                _CallbackHandler.result = {"token": token, "error": None}
            else:
                _CallbackHandler.result = {"token": None, "error": "exchange_failed"}
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        ok = _CallbackHandler.result["token"] is not None
        msg = "授权成功 ✓ 可回到终端继续" if ok else "授权失败,请回终端查看提示并重试"
        self.wfile.write(f"<html><body style='font-family:sans-serif;text-align:center;padding-top:80px'><h2>{msg}</h2></body></html>".encode())
        threading.Thread(target=self.server.shutdown, daemon=True).start()  # type: ignore[attr-defined]

    def log_message(self, *args):  # 静默访问日志
        pass


def ensure_authorized(target: str, web_url: str | None = None, candidate: str | None = None) -> str | None:
    """deploy 等需登录命令的前置闸:有效令牌直通,否则走浏览器授权。

    candidate:环境变量等来源的候选令牌,优先于 config.json 探测。
    返回可用 Bearer token;用户放弃/失败返回 None(调用方中止并提示)。
    """
    import sys

    if _token_valid(target, candidate):
        return candidate
    token = _load_config_token()
    if _token_valid(target, token):
        return token

    web = derive_web_url(target, web_url)
    if not sys.stdin.isatty():
        print("✗ 无有效令牌且当前非交互终端,无法发起浏览器授权。")
        print("  CI/脚本场景请先在交互环境完成一次授权,或使用 PAT 写入 config.json。")
        return None

    state = secrets.token_urlsafe(24)
    print("⟳ 本地令牌缺失或已失效,发起平台浏览器授权…")
    print(f"  授权页: {web}/auth/cli")

    srv: HTTPServer | None = None
    try:
        srv = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
        srv.expected_state = state  # type: ignore[attr-defined]
        srv.target = target  # type: ignore[attr-defined]
        port = srv.server_address[1]
        authorize_url = f"{web}/auth/cli?state={state}&port={port}"
        print(f"  若浏览器未自动打开,请手动访问:\n  {authorize_url}")
        try:
            webbrowser.open(authorize_url)
        except Exception:  # noqa: BLE001  无图形环境时忽略,靠手动访问
            pass
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        t.join(timeout=CALLBACK_TIMEOUT_S)
        result = _CallbackHandler.result
    except OSError:
        srv = None
        result = {"token": None, "error": "loopback_unavailable"}
    finally:
        if srv is not None:
            srv.server_close()

    # 回环没等到 → 手动粘贴兜底(设计 039 D2)
    if not result.get("token"):
        print("⟳ 回环通道未接通,降级手动模式:请在浏览器完成授权后把授权码粘贴到这里")
        print(f"  授权页(手动模式): {web}/auth/cli?state={state}")
        try:
            code = input("授权码> ").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if not code:
            return None
        token = _exchange(target, code, state)
        result = {"token": token, "error": None if token else "exchange_failed"}

    if not result.get("token"):
        err = result.get("error")
        hint = {
            "state_mismatch": "授权状态不匹配(可能页面过期),请重新发起",
            "exchange_failed": "授权码无效或已过期,请重新发起",
        }.get(err, "授权未完成,请重试")
        print(f"✗ {hint}")
        return None

    _save_token(result["token"])
    print("✓ 授权成功,令牌已写入 ~/.agentplatform/config.json(30 天有效)")
    return result["token"]
