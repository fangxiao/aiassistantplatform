"""跨应用统一积分账本 CRUD、幂等、余额与每日限额测试（真实 PG）。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.config import settings
from agentplatform.core.auth.dependencies import get_current_user
from agentplatform.core.db.session import get_session
from agentplatform.main import app


@pytest.mark.asyncio
async def test_points_earn_idempotency_redeem_and_limits(
    session: AsyncSession,
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "points_welcome_bonus", 0)
    monkeypatch.setattr(settings, "points_daily_checkin_bonus", 100)
    monkeypatch.setattr(settings, "points_daily_earn_limit", 100)
    monkeypatch.setattr(settings, "points_daily_redeem_limit", 2)

    user = SimpleNamespace(id=uuid.uuid4(), role="user")

    async def _override_db():
        yield session

    async def _override_user():
        return user

    app.dependency_overrides[get_session] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    h = {"X-App-Id": "student"}

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            # 1. 初始余额为 0
            r0 = await ac.get("/api/points/balance", headers=h)
            assert r0.status_code == 200, r0.text
            assert r0.json()["balance"] == 0
            assert r0.json()["today_earn_limit"] == 100
            assert r0.json()["today_redeem_limit"] == 2

            # 2. 发放 60 分
            r1 = await ac.post(
                "/api/points/earn",
                headers=h,
                json={"event_type": "arcade_clear", "amount": 60, "idempotency_key": "run_1"},
            )
            assert r1.status_code == 200, r1.text
            assert r1.json()["balance"] == 60
            assert r1.json()["idempotent"] is False

            # 3. 同一 idempotency_key 重复请求 -> 幂等返回不重复加分
            r1_dup = await ac.post(
                "/api/points/earn",
                headers=h,
                json={"event_type": "arcade_clear", "amount": 60, "idempotency_key": "run_1"},
            )
            assert r1_dup.status_code == 200
            assert r1_dup.json()["idempotent"] is True
            assert r1_dup.json()["balance"] == 60

            # 4. 超过每日赚取上限 -> 429
            r_over = await ac.post(
                "/api/points/earn",
                headers=h,
                json={"event_type": "arcade_clear", "amount": 50, "idempotency_key": "run_2"},
            )
            assert r_over.status_code == 429
            assert r_over.json()["error"]["code"] == "points_daily_limit_exceeded"

            # 5. 正常兑换 50 分 -> 剩 10 分，且支持幂等
            r_red = await ac.post(
                "/api/points/redeem",
                headers=h,
                json={"reward_type": "extra_ai_quota", "cost": 50, "quantity": 1, "idempotency_key": "red_1"},
            )
            assert r_red.status_code == 200, r_red.text
            assert r_red.json()["balance"] == 10
            assert r_red.json()["today_redeemed"] == 1

            r_red_dup = await ac.post(
                "/api/points/redeem",
                headers=h,
                json={"reward_type": "extra_ai_quota", "cost": 50, "quantity": 1, "idempotency_key": "red_1"},
            )
            assert r_red_dup.status_code == 200
            assert r_red_dup.json()["idempotent"] is True
            assert r_red_dup.json()["balance"] == 10

            # 6. 余额不足 -> 400
            r_low = await ac.post(
                "/api/points/redeem",
                headers=h,
                json={"reward_type": "extra_ai_quota", "cost": 50, "quantity": 1, "idempotency_key": "red_2"},
            )
            assert r_low.status_code == 400
            assert r_low.json()["error"]["code"] == "points_insufficient"

            # 7. 流水查询
            r_led = await ac.get("/api/points/ledger?limit=10", headers=h)
            assert r_led.status_code == 200
            assert len(r_led.json()) == 2
            assert {x["direction"] for x in r_led.json()} == {"earn", "redeem"}
    finally:
        app.dependency_overrides.pop(get_session, None)
        app.dependency_overrides.pop(get_current_user, None)
