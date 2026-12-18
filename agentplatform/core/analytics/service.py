"""统一用户行为分析服务(入库、身份合并、激活率、D1/D3/D7 留存与转化漏斗)。"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.analytics.context import get_app_id, get_end_user_id
from agentplatform.core.analytics.model import AnalyticsEvent

logger = logging.getLogger(__name__)

# 视为「有效激活」的核心价值事件集合(触发任一即算已激活用户)
ACTIVATION_EVENTS: frozenset[str] = frozenset(
    {
        "activate",
        "chat_send",
        "llm_complete",
        "tts_play",
        "asr_use",
        "image_gen",
        "image_edit",
        "geo_nearby",
        "geo_search",
        "kb_search",
        "block_interact",
        "task_complete",
    }
)


def _actor_key(row: Any) -> str:
    """统一用户标识:已登录取 user_id,匿名访客取 distinct_id。"""
    uid = getattr(row, "user_id", None)
    if uid:
        return f"u:{uid}"
    return f"d:{getattr(row, 'distinct_id', '') or 'anon'}"


def _day_str(dt: datetime) -> str:
    if dt.tzinfo is None:
        return dt.strftime("%Y-%m-%d")
    return dt.astimezone(UTC).strftime("%Y-%m-%d")


async def ingest_events(
    db: AsyncSession,
    events: list[dict[str, Any]],
    *,
    default_app_id: str = "platform_web",
    authed_user_id: str | None = None,
    source: str = "web",
) -> int:
    """批量写入行为事件(最多 50 条/次)。"""
    accepted = 0
    now = datetime.now(UTC)
    for item in events[:50]:
        ev_name = str(item.get("event_name") or "").strip()[:64]
        distinct_id = str(item.get("distinct_id") or "").strip()[:128]
        if not ev_name or not distinct_id:
            continue
        app_id = str(item.get("app_id") or default_app_id).strip()[:64] or "platform_web"
        user_id = str(item.get("user_id") or authed_user_id or "").strip()[:128] or None
        session_id = str(item.get("session_id") or "").strip()[:128] or None
        plugin_id = str(item.get("plugin_id") or "").strip()[:128] or None
        props = item.get("props") if isinstance(item.get("props"), dict) else None
        db.add(
            AnalyticsEvent(
                app_id=app_id,
                distinct_id=distinct_id,
                user_id=user_id,
                session_id=session_id,
                event_name=ev_name,
                plugin_id=plugin_id,
                source=source,
                props=props,
                created_at=now,
            )
        )
        accepted += 1
    if accepted:
        await db.flush()
    return accepted


async def identify_user(
    db: AsyncSession,
    *,
    app_id: str,
    anon_id: str,
    user_id: str,
) -> int:
    """匿名访客登录后身份合并:回填近 30 天匿名事件 user_id,并记录 identify 事件。"""
    clean_app = app_id.strip()[:64] or "platform_web"
    clean_anon = anon_id.strip()[:128]
    clean_uid = user_id.strip()[:128]
    cutoff = datetime.now(UTC) - timedelta(days=30)

    res = await db.execute(
        update(AnalyticsEvent)
        .where(
            AnalyticsEvent.app_id == clean_app,
            AnalyticsEvent.distinct_id == clean_anon,
            AnalyticsEvent.user_id.is_(None),
            AnalyticsEvent.created_at >= cutoff,
        )
        .values(user_id=clean_uid)
    )
    db.add(
        AnalyticsEvent(
            app_id=clean_app,
            distinct_id=clean_anon,
            user_id=clean_uid,
            event_name="identify",
            source="web",
            props={"merged_rows": int(res.rowcount or 0)},
            created_at=datetime.now(UTC),
        )
    )
    await db.flush()
    return int(res.rowcount or 0)


async def _write_server_event(
    *,
    app_id: str,
    distinct_id: str,
    user_id: str | None,
    event_name: str,
    plugin_id: str | None = None,
    session_id: str | None = None,
    props: dict[str, Any] | None = None,
) -> None:
    try:
        from agentplatform.core.db.engine import SessionLocal

        async with SessionLocal() as db:
            db.add(
                AnalyticsEvent(
                    app_id=app_id,
                    distinct_id=distinct_id,
                    user_id=user_id,
                    session_id=session_id,
                    event_name=event_name,
                    plugin_id=plugin_id,
                    source="server",
                    props=props,
                    created_at=datetime.now(UTC),
                )
            )
            await db.commit()
    except Exception as exc:  # noqa: BLE001  埋点失败绝不阻塞主业务
        logger.debug("analytics server event write skipped: %s", exc)


def record_server_event_bg(
    *,
    event_name: str,
    user_id: str | None = None,
    plugin_id: str | None = None,
    session_id: str | None = None,
    props: dict[str, Any] | None = None,
    app_id: str | None = None,
    end_user_id: str | None = None,
) -> None:
    """后台非阻塞写入服务端自动补采事件(优先采用请求头 X-App-Id / X-End-User-Id)。"""
    resolved_app = (app_id or get_app_id() or "platform_web").strip()[:64]
    resolved_eu = (end_user_id or get_end_user_id() or "").strip()[:128]
    # 当上层应用通过服务端 PAT 代理调用并透传了 X-End-User-Id 时,
    # distinct_id 和 user_id 按终端用户归因,避免全算在 PAT 所属管理员头上
    if resolved_eu:
        distinct_id = resolved_eu
        effective_uid = resolved_eu if not resolved_eu.startswith("anon_") else None
    else:
        distinct_id = str(user_id or "anonymous")
        effective_uid = str(user_id) if user_id else None

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(
            _write_server_event(
                app_id=resolved_app,
                distinct_id=distinct_id,
                user_id=effective_uid,
                event_name=event_name,
                plugin_id=plugin_id,
                session_id=session_id,
                props=props,
            )
        )
    except RuntimeError:
        pass


# ── 纯函数聚合层(便于单测与 DB 共用) ─────────────────────────────────────


def compute_overview(
    rows: list[Any],
    *,
    days: int = 14,
    now: datetime | None = None,
) -> dict[str, Any]:
    """计算全局及按应用拆分的 UV、激活率、DAU/WAU、日趋势与 Token 归因。"""
    ref_now = now or datetime.now(UTC)
    today_str = _day_str(ref_now)
    wau_cutoff = ref_now - timedelta(days=7)

    all_actors: set[str] = set()
    activated_actors: set[str] = set()
    dau_actors: set[str] = set()
    wau_actors: set[str] = set()

    app_actors: dict[str, set[str]] = defaultdict(set)
    app_activated: dict[str, set[str]] = defaultdict(set)
    app_events: Counter[str] = Counter()
    app_server_calls: Counter[str] = Counter()
    app_tokens: Counter[str] = Counter()

    day_actors: dict[str, set[str]] = defaultdict(set)
    day_activated: dict[str, set[str]] = defaultdict(set)
    day_events: Counter[str] = Counter()

    event_counts: Counter[str] = Counter()
    plugin_counts: Counter[str] = Counter()

    for r in rows:
        actor = _actor_key(r)
        app = r.app_id or "platform_web"
        ev = r.event_name or ""
        ts = r.created_at
        day = _day_str(ts)
        is_act = ev in ACTIVATION_EVENTS
        props = r.props if isinstance(r.props, dict) else {}
        tokens = int(props.get("tokens") or props.get("total_tokens") or 0)

        all_actors.add(actor)
        if is_act:
            activated_actors.add(actor)
            app_activated[app].add(actor)
            day_activated[day].add(actor)
        if day == today_str:
            dau_actors.add(actor)
        if (ts if ts.tzinfo else ts.replace(tzinfo=UTC)) >= wau_cutoff:
            wau_actors.add(actor)

        app_actors[app].add(actor)
        app_events[app] += 1
        if getattr(r, "source", "web") == "server":
            app_server_calls[app] += 1
        if tokens > 0:
            app_tokens[app] += tokens

        day_actors[day].add(actor)
        day_events[day] += 1
        event_counts[ev] += 1
        if getattr(r, "plugin_id", None):
            plugin_counts[str(r.plugin_id)] += 1

    uv = len(all_actors)
    act_uv = len(activated_actors)
    by_app = []
    for app in sorted(app_actors.keys(), key=lambda a: len(app_actors[a]), reverse=True):
        a_uv = len(app_actors[app])
        a_act = len(app_activated[app])
        by_app.append(
            {
                "app_id": app,
                "uv": a_uv,
                "activated_uv": a_act,
                "activation_rate": round(a_act / a_uv, 4) if a_uv else 0.0,
                "events": app_events[app],
                "server_calls": app_server_calls[app],
                "total_tokens": app_tokens[app],
            }
        )

    by_day = [
        {
            "date": d,
            "uv": len(day_actors[d]),
            "activated_uv": len(day_activated[d]),
            "events": day_events[d],
        }
        for d in sorted(day_actors.keys())
    ]

    return {
        "days": days,
        "summary": {
            "total_events": len(rows),
            "unique_users": uv,
            "activated_users": act_uv,
            "activation_rate": round(act_uv / uv, 4) if uv else 0.0,
            "dau_today": len(dau_actors),
            "wau_7d": len(wau_actors),
            "total_tokens": sum(app_tokens.values()),
        },
        "by_app": by_app,
        "by_day": by_day,
        "top_events": [{"event_name": k, "count": v} for k, v in event_counts.most_common(15)],
        "top_plugins": [{"plugin_id": k, "count": v} for k, v in plugin_counts.most_common(15)],
    }


def compute_retention(
    rows: list[Any],
    *,
    days: int = 14,
) -> dict[str, Any]:
    """按用户首访日(Cohort)计算 D1 / D3 / D7 留存率。"""
    actor_days: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        actor_days[_actor_key(r)].add(_day_str(r.created_at))

    cohorts: dict[str, list[set[str]]] = defaultdict(list)
    for _, active_dates in actor_days.items():
        first_day = min(active_dates)
        cohorts[first_day].append(active_dates)

    result_cohorts = []
    for cohort_day in sorted(cohorts.keys()):
        base_dt = datetime.strptime(cohort_day, "%Y-%m-%d")
        d1_day = (base_dt + timedelta(days=1)).strftime("%Y-%m-%d")
        d3_day = (base_dt + timedelta(days=3)).strftime("%Y-%m-%d")
        d7_day = (base_dt + timedelta(days=7)).strftime("%Y-%m-%d")
        members = cohorts[cohort_day]
        size = len(members)
        d1 = sum(1 for m in members if d1_day in m)
        d3 = sum(1 for m in members if d3_day in m)
        d7 = sum(1 for m in members if d7_day in m)
        result_cohorts.append(
            {
                "cohort_date": cohort_day,
                "new_users": size,
                "d1_users": d1,
                "d1_rate": round(d1 / size, 4) if size else 0.0,
                "d3_users": d3,
                "d3_rate": round(d3 / size, 4) if size else 0.0,
                "d7_users": d7,
                "d7_rate": round(d7 / size, 4) if size else 0.0,
            }
        )

    total_new = sum(c["new_users"] for c in result_cohorts)
    return {
        "days": days,
        "summary": {
            "cohort_users": total_new,
            "avg_d1_rate": round(sum(c["d1_users"] for c in result_cohorts) / total_new, 4)
            if total_new
            else 0.0,
            "avg_d3_rate": round(sum(c["d3_users"] for c in result_cohorts) / total_new, 4)
            if total_new
            else 0.0,
            "avg_d7_rate": round(sum(c["d7_users"] for c in result_cohorts) / total_new, 4)
            if total_new
            else 0.0,
        },
        "cohorts": result_cohorts,
    }


def compute_funnel(
    rows: list[Any],
    *,
    steps: list[str],
    days: int = 14,
) -> dict[str, Any]:
    """按严格时间顺序计算转化漏斗(用户依次触发 step[0] -> step[1] -> ...)。"""
    clean_steps = [s.strip() for s in steps if s and s.strip()]
    if not clean_steps:
        return {"days": days, "steps": []}

    actor_timeline: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    for r in rows:
        if r.event_name in clean_steps:
            actor_timeline[_actor_key(r)].append((r.created_at, r.event_name))

    step_counts = [0] * len(clean_steps)
    for events in actor_timeline.values():
        events.sort(key=lambda x: x[0])
        stage = 0
        for _, ev_name in events:
            if stage < len(clean_steps) and ev_name == clean_steps[stage]:
                step_counts[stage] += 1
                stage += 1
                if stage >= len(clean_steps):
                    break

    first_cnt = step_counts[0] if step_counts else 0
    out_steps = []
    for idx, name in enumerate(clean_steps):
        cnt = step_counts[idx]
        prev = step_counts[idx - 1] if idx > 0 else cnt
        out_steps.append(
            {
                "step": name,
                "users": cnt,
                "conversion_from_prev": round(cnt / prev, 4) if prev else 0.0,
                "conversion_from_first": round(cnt / first_cnt, 4) if first_cnt else 0.0,
            }
        )
    return {"days": days, "steps": out_steps}


async def _fetch_rows(
    db: AsyncSession,
    *,
    days: int,
    app_id: str | None = None,
) -> list[AnalyticsEvent]:
    since = datetime.now(UTC) - timedelta(days=max(1, days))
    stmt = select(AnalyticsEvent).where(AnalyticsEvent.created_at >= since)
    if app_id:
        stmt = stmt.where(AnalyticsEvent.app_id == app_id.strip())
    return list((await db.scalars(stmt)).all())


async def get_overview(
    db: AsyncSession, *, days: int = 14, app_id: str | None = None
) -> dict[str, Any]:
    rows = await _fetch_rows(db, days=days, app_id=app_id)
    return compute_overview(rows, days=days)


async def get_retention(
    db: AsyncSession, *, days: int = 14, app_id: str | None = None
) -> dict[str, Any]:
    rows = await _fetch_rows(db, days=days, app_id=app_id)
    return compute_retention(rows, days=days)


async def get_funnel(
    db: AsyncSession,
    *,
    steps: list[str],
    days: int = 14,
    app_id: str | None = None,
) -> dict[str, Any]:
    rows = await _fetch_rows(db, days=days, app_id=app_id)
    return compute_funnel(rows, steps=steps, days=days)
