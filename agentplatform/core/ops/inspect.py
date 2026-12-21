"""每日自动异常巡检、媒体存储生命周期清理与飞书经营早报。"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import socket
import ssl
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.config import settings

logger = logging.getLogger(__name__)


def _read_memory_info() -> dict[str, Any] | None:
    """读取宿主机/容器内存水位(/proc/meminfo);非 Linux 返回 None。"""
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        return None
    try:
        kv: dict[str, int] = {}
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0].endswith(":"):
                kv[parts[0][:-1]] = int(parts[1])  # kB
        total_kb = kv.get("MemTotal", 0)
        avail_kb = kv.get("MemAvailable", kv.get("MemFree", 0))
        if total_kb <= 0:
            return None
        used_kb = max(0, total_kb - avail_kb)
        used_pct = round(used_kb / total_kb * 100, 1)
        return {
            "used_percent": used_pct,
            "used_mb": round(used_kb / 1024),
            "avail_mb": round(avail_kb / 1024),
            "total_mb": round(total_kb / 1024),
            "warn": used_pct >= settings.ops_mem_warn_percent,
        }
    except Exception:  # noqa: BLE001
        return None


def _inspect_report_dir(base_dir: Path | None = None) -> Path:
    root = base_dir or (Path.home() / ".agentplatform")
    d = root / "inspect_reports"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _save_inspection_report(report: dict[str, Any], base_dir: Path | None = None) -> None:
    """将每日巡检报告落盘为 YYYY-MM-DD.json 与 latest.json，并清理超期旧报告。"""
    try:
        d = _inspect_report_dir(base_dir)
        payload = json.dumps(report, ensure_ascii=False, indent=2)
        (d / f"{report['date']}.json").write_text(payload, encoding="utf-8")
        (d / "latest.json").write_text(payload, encoding="utf-8")

        cutoff = datetime.now(UTC) - timedelta(days=max(1, int(settings.ops_inspect_retention_days)))
        cutoff_str = cutoff.strftime("%Y-%m-%d")
        for p in d.glob("????-??-??.json"):
            if p.stem < cutoff_str:
                p.unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("保存巡检报告失败: %s", exc)


def load_latest_inspection(base_dir: Path | None = None) -> dict[str, Any] | None:
    p = _inspect_report_dir(base_dir) / "latest.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def list_inspection_history(limit: int = 14, base_dir: Path | None = None) -> list[dict[str, Any]]:
    d = _inspect_report_dir(base_dir)
    files = sorted(d.glob("????-??-??.json"), reverse=True)[: max(1, min(limit, 90))]
    items: list[dict[str, Any]] = []
    for f in files:
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
            items.append(
                {
                    "date": r.get("date", f.stem),
                    "overall_status": r.get("overall_status"),
                    "disk_used_percent": (r.get("infra") or {}).get("disk", {}).get("used_percent"),
                    "mem_used_percent": ((r.get("infra") or {}).get("memory") or {}).get("used_percent"),
                    "sites_total": len(r.get("sites") or []),
                    "sites_bad": sum(1 for s in (r.get("sites") or []) if s.get("status") != "ok"),
                    "bad_cases_24h": (r.get("anomalies_24h") or {}).get("bad_feedback_count", 0),
                    "failed_tasks_24h": (r.get("anomalies_24h") or {}).get("failed_task_runs", 0),
                }
            )
        except Exception:  # noqa: BLE001
            continue
    return items


async def _query_24h_anomalies(db: AsyncSession) -> dict[str, Any]:
    """统计近 24h 全应用用户点踩数(Bad Case)与后台定时任务失败数。"""
    bad_fb = 0
    bad_fb_by_app: dict[str, int] = {}
    failed_tasks = 0
    try:
        res = await db.execute(
            text(
                "SELECT app_id, count(*) FROM feedback_entries "
                "WHERE rating < 0 AND created_at >= now() - interval '24 hours' "
                "GROUP BY app_id"
            )
        )
        for app_id, cnt in res.fetchall():
            bad_fb_by_app[str(app_id)] = int(cnt)
            bad_fb += int(cnt)
    except Exception:  # noqa: BLE001
        pass

    try:
        res2 = await db.execute(
            text(
                "SELECT count(*) FROM task_runs "
                "WHERE status != 'success' AND started_at >= now() - interval '24 hours'"
            )
        )
        row = res2.fetchone()
        if row:
            failed_tasks = int(row[0] or 0)
    except Exception:  # noqa: BLE001
        pass

    return {
        "bad_feedback_count": bad_fb,
        "bad_feedback_by_app": bad_fb_by_app,
        "failed_task_runs": failed_tasks,
    }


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
    title = f"全平台与上层应用早报 ({report['date']}) · {status_emoji}"
    disk = report["infra"]["disk"]
    mem = report["infra"].get("memory")
    mem_txt = f" | 内存 {mem['used_percent']}% (剩 {mem['avail_mb']}MB)" if mem else ""
    lines = [
        f"1) 基础设施: PG={'OK' if report['infra']['pg_ok'] else 'FAIL'} | 磁盘 {disk['used_percent']}% (剩 {disk['free_gb']}GB){mem_txt}",
    ]
    bad_sites = [s for s in report["sites"] if s["status"] != "ok"]
    if bad_sites:
        lines.append(
            f"2) 平台与应用探活: {len(report['sites']) - len(bad_sites)}/{len(report['sites'])} 正常，以下异常:"
        )
        for s in bad_sites:
            lines.append(
                f"   - {s['url']}: HTTP {s.get('http_code', 0)} / {s.get('latency_ms', 0)}ms / SSL剩{s.get('ssl_days_left')}天 {s.get('error') or ''}".strip()
            )
    else:
        min_ssl = min((s["ssl_days_left"] for s in report["sites"] if s.get("ssl_days_left") is not None), default=None)
        max_lat = max((s.get("latency_ms", 0) for s in report["sites"]), default=0)
        lines.append(
            f"2) 平台与应用探活: 全部 {len(report['sites'])} 个端点正常 (最慢 {max_lat}ms"
            + (f", 最近SSL到期 {min_ssl} 天)" if min_ssl is not None else ")")
        )

    biz = report["yesterday_analytics"]
    lines.append(
        f"3) 近24h业务: UV {biz['unique_users']} | 已激活 {biz['activated_users']} ({round(biz['activation_rate']*100,1)}%) | Token {biz['total_tokens']:,}"
    )
    for app in biz.get("by_app", [])[:6]:
        lines.append(
            f"   - {app['app_id']}: UV {app['uv']} / 激活 {app['activated_uv']} / Token {app['total_tokens']:,}"
        )

    llm = report["llm_24h"]
    anom = report.get("anomalies_24h") or {}
    lines.append(
        f"4) 近24h异常与模型: 调用 {llm['total_calls']} | P95 {llm['p95_ms']}ms | 429/5xx {llm['count_429']}/{llm['count_5xx']} | 容灾 {llm['failover_count']} | 点踩 {anom.get('bad_feedback_count', 0)} | 定时任务失败 {anom.get('failed_task_runs', 0)}"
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
    """执行一次全链路健康体检 + 全应用业务/异常汇总 + 媒体存储清理 + 落盘与飞书早报推送。"""
    from agentplatform.core.analytics import service as analytics_service
    from agentplatform.core.llm import metrics as llm_metrics

    # 1. PG 探活
    pg_ok = True
    try:
        await db.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001
        pg_ok = False

    # 2. 磁盘与内存水位
    du = shutil.disk_usage("/")
    used_pct = round(du.used / du.total * 100, 1) if du.total else 0.0
    disk_info = {
        "used_percent": used_pct,
        "free_gb": round(du.free / (1024**3), 2),
        "total_gb": round(du.total / (1024**3), 2),
        "warn": used_pct >= settings.ops_disk_warn_percent,
    }
    mem_info = _read_memory_info()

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

    # 5. 近 24h LLM 指标与业务异常(点踩 / 定时任务失败)
    llm_24h = llm_metrics.query_llm_metrics(window_minutes=1440)["summary"]
    anomalies_24h = await _query_24h_anomalies(db)

    # 6. 存储生命周期自动清理
    cleanup_res = cleanup_media_storage() if run_cleanup else None

    overall = "ok"
    if not pg_ok or any(s["status"] == "error" for s in sites):
        overall = "error"
    elif (
        disk_info["warn"]
        or bool(mem_info and mem_info["warn"])
        or any(s["status"] == "warn" for s in sites)
        or llm_24h["error_rate"] >= 0.1
        or anomalies_24h["failed_task_runs"] > 0
    ):
        overall = "warn"

    report: dict[str, Any] = {
        "date": datetime.now(UTC).strftime("%Y-%m-%d"),
        "checked_at": datetime.now(UTC).isoformat(),
        "overall_status": overall,
        "infra": {"pg_ok": pg_ok, "disk": disk_info, "memory": mem_info},
        "sites": list(sites),
        "yesterday_analytics": biz,
        "llm_24h": llm_24h,
        "anomalies_24h": anomalies_24h,
        "storage_cleanup": cleanup_res,
    }

    title, lines = format_inspection_report(report)
    report["summary_text"] = title + "\n" + "\n".join(lines)

    if push_feishu:
        pushed = await llm_metrics._send_feishu_alert(title, lines, prefix="【墨枢每日巡检】")
        report["feishu_pushed"] = pushed

    _save_inspection_report(report)
    return report
