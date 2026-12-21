"""全链路 Request-Id 上下文、LLM 调用可观测指标与上游异常飞书告警。"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import httpx

from agentplatform.config import settings

logger = logging.getLogger(__name__)

request_id_var: ContextVar[str] = ContextVar("request_id", default="")


def get_request_id() -> str:
    return request_id_var.get()


def set_request_id(rid: str):
    return request_id_var.set(rid)


def reset_request_id(token) -> None:
    request_id_var.reset(token)


@dataclass(frozen=True)
class LlmCallSample:
    ts: float
    request_id: str
    kind: str  # "chat" | "complete"
    model: str
    latency_ms: int
    status_code: int  # 200 / 429 / 502 / 503 / 500 / 0(network)
    ok: bool
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    failovers: int
    error: str | None = None


_SAMPLES: deque[LlmCallSample] = deque(maxlen=10000)
_LAST_ALERT_TS: float = 0.0
_FEISHU_TOKEN_CACHE: tuple[str, float] = ("", 0.0)


def clear_metrics() -> None:
    """清空内存指标(仅测试用)。"""
    global _LAST_ALERT_TS
    _SAMPLES.clear()
    _LAST_ALERT_TS = 0.0


def _percentile(values: list[int], pct: float) -> int:
    if not values:
        return 0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, math.ceil(len(s) * pct) - 1))
    return int(s[idx])


def _aggregate(samples: list[LlmCallSample]) -> dict[str, Any]:
    total = len(samples)
    if total == 0:
        return {
            "total_calls": 0,
            "error_count": 0,
            "error_rate": 0.0,
            "count_429": 0,
            "rate_429": 0.0,
            "count_5xx": 0,
            "rate_5xx": 0.0,
            "failover_count": 0,
            "p50_ms": 0,
            "p95_ms": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
    err_cnt = sum(1 for s in samples if not s.ok)
    cnt_429 = sum(1 for s in samples if s.status_code == 429)
    cnt_5xx = sum(1 for s in samples if s.status_code >= 500 or s.status_code == 0)
    failovers = sum(s.failovers for s in samples)
    latencies = [s.latency_ms for s in samples]
    return {
        "total_calls": total,
        "error_count": err_cnt,
        "error_rate": round(err_cnt / total, 4),
        "count_429": cnt_429,
        "rate_429": round(cnt_429 / total, 4),
        "count_5xx": cnt_5xx,
        "rate_5xx": round(cnt_5xx / total, 4),
        "failover_count": failovers,
        "p50_ms": _percentile(latencies, 0.50),
        "p95_ms": _percentile(latencies, 0.95),
        "prompt_tokens": sum(s.prompt_tokens for s in samples),
        "completion_tokens": sum(s.completion_tokens for s in samples),
        "total_tokens": sum(s.total_tokens for s in samples),
    }


def query_llm_metrics(
    *,
    window_minutes: int = 60,
    model: str | None = None,
    kind: str | None = None,
) -> dict[str, Any]:
    """按时间窗口、模型、调用类型聚合 LLM 可观测指标。"""
    cutoff = time.time() - max(1, window_minutes) * 60
    filtered = [
        s
        for s in _SAMPLES
        if s.ts >= cutoff
        and (not model or s.model == model)
        and (not kind or s.kind == kind)
    ]

    by_model_map: dict[str, list[LlmCallSample]] = {}
    by_kind_map: dict[str, list[LlmCallSample]] = {}
    for s in filtered:
        by_model_map.setdefault(s.model, []).append(s)
        by_kind_map.setdefault(s.kind, []).append(s)

    recent_errors = [
        {
            "ts": int(s.ts),
            "request_id": s.request_id,
            "kind": s.kind,
            "model": s.model,
            "status_code": s.status_code,
            "latency_ms": s.latency_ms,
            "error": (s.error or "")[:200],
        }
        for s in reversed(filtered)
        if not s.ok
    ][:20]

    return {
        "window_minutes": window_minutes,
        "summary": _aggregate(filtered),
        "by_model": {m: _aggregate(rows) for m, rows in sorted(by_model_map.items())},
        "by_kind": {k: _aggregate(rows) for k, rows in sorted(by_kind_map.items())},
        "recent_errors": recent_errors,
    }


async def _send_feishu_alert(
    title: str, lines: list[str], *, prefix: str = "【墨枢 LLM 告警】"
) -> bool:
    """推送飞书群告警:优先 Webhook,其次复用 FEISHU_APP_ID/SECRET 发指定群 chat_id。"""
    global _FEISHU_TOKEN_CACHE
    body_text = f"{prefix}{title}\n" + "\n".join(lines)

    if settings.feishu_alert_webhook:
        try:
            async with httpx.AsyncClient(timeout=8.0, trust_env=False) as c:
                r = await c.post(
                    settings.feishu_alert_webhook,
                    json={"msg_type": "text", "content": {"text": body_text}},
                )
                return r.status_code < 400
        except Exception as exc:  # noqa: BLE001
            logger.warning("飞书 Webhook 告警发送失败: %s", exc)
            return False

    if settings.feishu_alert_chat_id and settings.feishu_app_id and settings.feishu_app_secret:
        try:
            now = time.time()
            token, exp = _FEISHU_TOKEN_CACHE
            async with httpx.AsyncClient(timeout=8.0, trust_env=False) as c:
                if not token or now >= exp:
                    tr = await c.post(
                        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
                        json={
                            "app_id": settings.feishu_app_id,
                            "app_secret": settings.feishu_app_secret,
                        },
                    )
                    if tr.status_code >= 400:
                        return False
                    td = tr.json()
                    token = td.get("tenant_access_token") or ""
                    expire = int(td.get("expire") or 3600)
                    _FEISHU_TOKEN_CACHE = (token, now + max(60, expire - 120))
                if not token:
                    return False
                import json as _json

                r = await c.post(
                    "https://open.feishu.cn/open-apis/im/v1/messages",
                    params={"receive_id_type": "chat_id"},
                    headers={"Authorization": f"Bearer {token}"},
                    json={
                        "receive_id": settings.feishu_alert_chat_id,
                        "msg_type": "text",
                        "content": _json.dumps({"text": body_text}, ensure_ascii=False),
                    },
                )
                return r.status_code < 400
        except Exception as exc:  # noqa: BLE001
            logger.warning("飞书应用告警发送失败: %s", exc)
            return False
    return False


def _maybe_schedule_alert(sample: LlmCallSample) -> None:
    """检查近 5 分钟窗口是否触发告警阈值(带冷却防刷屏),异步发送不阻塞主链路。"""
    global _LAST_ALERT_TS
    if not (
        settings.feishu_alert_webhook
        or (settings.feishu_alert_chat_id and settings.feishu_app_id and settings.feishu_app_secret)
    ):
        return
    now = time.time()
    if now - _LAST_ALERT_TS < max(30, settings.llm_alert_cooldown_s):
        return

    cutoff = now - 300
    recent = [s for s in _SAMPLES if s.ts >= cutoff]
    if not recent:
        return
    err_recent = [s for s in recent if not s.ok and (s.status_code in (0, 429) or s.status_code >= 500)]
    p95 = _percentile([s.latency_ms for s in recent], 0.95)

    reason = ""
    if len(err_recent) >= max(1, settings.llm_alert_error_threshold):
        reason = f"近 5 分钟上游异常 {len(err_recent)} 次(最新 {sample.model} status={sample.status_code})"
    elif len(recent) >= 5 and settings.llm_alert_p95_ms > 0 and p95 >= settings.llm_alert_p95_ms:
        reason = f"近 5 分钟 P95 延迟飙升至 {p95}ms(阈值 {settings.llm_alert_p95_ms}ms)"

    if not reason:
        return
    _LAST_ALERT_TS = now
    lines = [
        f"- 触发原因：{reason}",
        f"- 模型：{sample.model} ({sample.kind})",
        f"- Request-Id：{sample.request_id or '-'}",
        f"- 最新错误：{(sample.error or '无')[:160]}",
    ]
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_send_feishu_alert(reason, lines))
    except RuntimeError:
        pass


def record_llm_call(
    *,
    kind: str,
    model: str,
    latency_ms: int,
    status_code: int,
    ok: bool,
    usage: dict | None = None,
    failovers: int = 0,
    error: str | None = None,
) -> LlmCallSample:
    """记录一次 LLM 上游调用并按需触发异步告警。"""
    u = usage if isinstance(usage, dict) else {}
    pt = int(u.get("prompt_tokens") or 0)
    ct = int(u.get("completion_tokens") or 0)
    tt = int(u.get("total_tokens") or (pt + ct))
    sample = LlmCallSample(
        ts=time.time(),
        request_id=get_request_id(),
        kind=kind,
        model=model or "unknown",
        latency_ms=max(0, int(latency_ms)),
        status_code=int(status_code),
        ok=ok,
        prompt_tokens=pt,
        completion_tokens=ct,
        total_tokens=tt,
        failovers=max(0, int(failovers)),
        error=error,
    )
    _SAMPLES.append(sample)
    _maybe_schedule_alert(sample)
    return sample
