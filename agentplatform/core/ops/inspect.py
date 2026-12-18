"""每日自动异常巡检、媒体存储生命周期清理与飞书经营早报。"""

from __future__ import annotations

import asyncio
import logging
import shutil
import socket
import ssl
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.config import settings

logger = logging.getLogger(__name__)


def _check_ssl_days_sync(host: str, port: int = 443, timeout: float = 5.0) -> int | None:
    """探测目标 HTTPS 域名的 SSL 证书剩余有效天数;失败返回 None。"""
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as ssock:
                cert = ssock.getpeercert()
        not_after = cert.get("notAfter") if cert else None
        if not not_after:
            return None
        exp_dt = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=UTC)
        return int((exp_dt - datetime.now(UTC)).total_seconds() // 86400)
    except Exception:  # noqa: BLE001
        return None


async def _probe_url(url: str) -> dict[str, Any]:
    parsed = urlparse(url)
    t0 = time.monotonic()
    status_code = 0
    error = ""
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True, trust_env=False) as c:
            resp = await c.get(url)
            status_code = resp.status_code
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"[:140]
    latency_ms = int((time.monotonic() - t0) * 1000)

    ssl_days: int | None = None
    if parsed.scheme == "https" and parsed.hostname:
        ssl_days = await asyncio.to_thread(_check_ssl_days_sync, parsed.hostname, parsed.port or 443)

    level = "ok"
    if status_code == 0 or status_code >= 500:
        level = "error"
    elif status_code >= 400 or (ssl_days is not None and ssl_days < settings.ops_ssl_warn_days):
        level = "warn"

    return {
        "url": url,
        "status": level,
        "http_code": status_code,
        "latency_ms": latency_ms,
        "ssl_days_left": ssl_days,
        "error": error or None,
    }


def cleanup_media_storage(
    *,
    tts_ttl_days: int | None = None,
    upload_ttl_days: int | None = None,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """清理超过 TTL 天数未访问的冷门 TTS 缓存与临时上传文件,保护单机磁盘水位。"""
    root = base_dir or (Path.home() / ".agentplatform")
    tts_days = max(1, int(tts_ttl_days if tts_ttl_days is not None else settings.ops_tts_cache_ttl_days))
    up_days = max(1, int(upload_ttl_days if upload_ttl_days is not None else settings.ops_upload_ttl_days))
    now = time.time()

    removed_files = 0
    freed_bytes = 0
    for folder, ttl_days in (("tts_cache", tts_days), ("uploads", up_days)):
        target = root / folder
        if not target.exists() or not target.is_dir():
            continue
        cutoff = now - ttl_days * 86400
        for p in target.iterdir():
            if not p.is_file():
                continue
            try:
                st = p.stat()
                last_touch = max(st.st_mtime, st.st_atime)
                if last_touch < cutoff:
                    size = st.st_size
                    p.unlink(missing_ok=True)
                    removed_files += 1
                    freed_bytes += size
            except Exception:  # noqa: BLE001
                continue

    return {
        "removed_files": removed_files,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
        "tts_ttl_days": tts_days,
        "upload_ttl_days": up_days,
    }


def format_inspection_report(report: dict[str, Any]) -> tuple[str, list[str]]:
    """将巡检 JSON 报告格式化为精简清晰的飞书经营早报。"""
    status_emoji = {"ok": "✅ 正常", "warn": "⚠️ 预警", "error": "🚨 异常"}.get(
        report["overall_status"], "ℹ️"
    )
    title = f"每日巡检与经营早报 ({report['date']}) · {status_emoji}"
    disk = report["infra"]["disk"]
    lines = [
        f"1) 基础设施: PG={'OK' if report['infra']['pg_ok'] else 'FAIL'} | 磁盘 {disk['used_percent']}% ({disk['free_gb']}GB 可用)",
    ]
    bad_sites = [s for s in report["sites"] if s["status"] != "ok"]
    if bad_sites:
        for s in bad_sites:
            lines.append(
                f"   - 站点告警 {s['url']}: HTTP {s['http_code']} / SSL剩余 {s['ssl_days_left']}天 {s['error'] or ''}"
            )
    else:
        min_ssl = min((s["ssl_days_left"] for s in report["sites"] if s["ssl_days_left"] is not None), default=None)
        lines.append(
            f"2) 公网站点: 全部 {len(report['sites'])} 个正常"
            + (f" (最近SSL到期 {min_ssl} 天)" if min_ssl is not None else "")
        )

    biz = report["yesterday_analytics"]
    lines.append(
        f"3) 近24h业务: UV {biz['unique_users']} | 已激活 {biz['activated_users']} ({round(biz['activation_rate']*100,1)}%) | Token {biz['total_tokens']:,}"
    )
    for app in biz.get("by_app", [])[:5]:
        lines.append(
            f"   - {app['app_id']}: UV {app['uv']} / 激活 {app['activated_uv']} / Token {app['total_tokens']:,}"
        )

    llm = report["llm_24h"]
    lines.append(
        f"4) 近24h模型: 调用 {llm['total_calls']} | P95 {llm['p95_ms']}ms | 429/5xx {llm['count_429']}/{llm['count_5xx']} | 容灾切换 {llm['failover_count']}"
    )
    if report.get("storage_cleanup"):
        sc = report["storage_cleanup"]
        lines.append(f"5) 存储清理: 删除过期文件 {sc['removed_files']} 个，释放 {sc['freed_mb']} MB")
    return title, lines


async def run_daily_inspection(
    db: AsyncSession,
    *,
    push_feishu: bool = False,
    run_cleanup: bool = True,
    probe_urls: list[str] | None = None,
) -> dict[str, Any]:
    """执行一次全链路健康体检 + 昨日业务/模型汇总 + 媒体存储清理 + 可选飞书早报推送。"""
    from agentplatform.core.analytics import service as analytics_service
    from agentplatform.core.llm import metrics as llm_metrics

    # 1. PG 探活
    pg_ok = True
    try:
        await db.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001
        pg_ok = False

    # 2. 磁盘水位
    du = shutil.disk_usage("/")
    used_pct = round(du.used / du.total * 100, 1) if du.total else 0.0
    disk_info = {
        "used_percent": used_pct,
        "free_gb": round(du.free / (1024**3), 2),
        "total_gb": round(du.total / (1024**3), 2),
        "warn": used_pct >= settings.ops_disk_warn_percent,
    }

    # 3. 并发探活公网站点与 SSL
    urls = (
        probe_urls
        if probe_urls is not None
        else [u.strip() for u in (settings.ops_inspect_urls or "").split(",") if u.strip()]
    )
    sites = await asyncio.gather(*(_probe_url(u) for u in urls)) if urls else []

    # 4. 近 24h 业务激活与留存
    try:
        ov = await analytics_service.get_overview(db, days=1)
        biz = {**ov["summary"], "by_app": ov["by_app"]}
    except Exception:  # noqa: BLE001
        biz = {
            "unique_users": 0,
            "activated_users": 0,
            "activation_rate": 0.0,
            "total_tokens": 0,
            "by_app": [],
        }

    # 5. 近 24h LLM 指标
    llm_24h = llm_metrics.query_llm_metrics(window_minutes=1440)["summary"]

    # 6. 存储生命周期自动清理
    cleanup_res = cleanup_media_storage() if run_cleanup else None

    overall = "ok"
    if not pg_ok or any(s["status"] == "error" for s in sites):
        overall = "error"
    elif disk_info["warn"] or any(s["status"] == "warn" for s in sites) or llm_24h["error_rate"] >= 0.1:
        overall = "warn"

    report: dict[str, Any] = {
        "date": datetime.now(UTC).strftime("%Y-%m-%d"),
        "overall_status": overall,
        "infra": {"pg_ok": pg_ok, "disk": disk_info},
        "sites": list(sites),
        "yesterday_analytics": biz,
        "llm_24h": llm_24h,
        "storage_cleanup": cleanup_res,
    }

    title, lines = format_inspection_report(report)
    report["summary_text"] = title + "\n" + "\n".join(lines)

    if push_feishu:
        pushed = await llm_metrics._send_feishu_alert(title, lines)
        report["feishu_pushed"] = pushed
    return report
