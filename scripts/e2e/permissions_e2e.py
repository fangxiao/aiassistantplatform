"""三角色权限矩阵 E2E(真实运行服务器 + 真实 PG;M 全权限面的 HTTP 级验证)。

用法:.venv/bin/python scripts/e2e/permissions_e2e.py  (服务器须在 localhost:8000 运行)
产出:逐用例 PASS/FAIL + 汇总;失败退出码 1。
"""
import asyncio
import sys
import uuid

import httpx

sys.path.insert(0, ".")
BASE = "http://localhost:8000/api"

OK: list[str] = []
FAIL: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    (OK if cond else FAIL).append(f"{name}{(' — ' + detail) if detail and not cond else ''}")


async def mk_user_and_token(email: str, role: str):
    from agentplatform.core.auth.model import UserRole
    from agentplatform.core.auth.service import create_user
    from agentplatform.core.auth.tokens import create_access_token
    from agentplatform.core.db.engine import SessionLocal

    async with SessionLocal() as db:
        u = await create_user(db, email, "Perm-E2E-123!", getattr(UserRole, role))
        await db.commit()
        await db.refresh(u)
    return str(u.id), create_access_token(str(u.id), u.role.value if hasattr(u.role, "value") else str(u.role))


async def mk_session(user_id: str, plugin_id=None):
    from agentplatform.core.db.engine import SessionLocal
    from agentplatform.core.session.model import Session

    async with SessionLocal() as db:
        s = Session(user_id=user_id, plugin_id=plugin_id, title="perm-e2e")
        db.add(s)
        await db.commit()
        await db.refresh(s)
        return s.id


async def main() -> None:
    tag = uuid.uuid4().hex[:6]
    uid, utok = await mk_user_and_token(f"perm-u-{tag}@t.dev", "user")
    did, dtok = await mk_user_and_token(f"perm-d-{tag}@t.dev", "developer")
    aid, atok = await mk_user_and_token(f"perm-a-{tag}@t.dev", "admin")
    hu = {"Authorization": f"Bearer {utok}"}
    hd = {"Authorization": f"Bearer {dtok}"}
    ha = {"Authorization": f"Bearer {atok}"}

    async with httpx.AsyncClient(base_url=BASE, timeout=30) as c:
        # ── 1. 插件面 ─────────────────────────────────────────────
        r = await c.post("/plugins/deploy", json={"name": f"perm-p-{tag}", "version": "1.0.0",
                                                  "display_name": "权限E2E", "description": "x"}, headers=hu)
        check("1.1 普通用户部署插件 → 403", r.status_code == 403, f"{r.status_code}")
        r = await c.post("/plugins/deploy", json={"name": f"perm-p-{tag}", "version": "1.0.0",
                                                  "display_name": "权限E2E", "description": "x"}, headers=hd)
        check("1.2 developer 部署插件 → 201", r.status_code == 201, f"{r.status_code} {r.text[:60]}")
        pid = r.json().get("id") if r.status_code == 201 else None

        r = await c.post(f"/plugins/{pid}/review", json={"action": "approve"}, headers=hd)
        check("1.3 developer 审批插件 → 403(admin 专属)", r.status_code in (403, 405), f"{r.status_code}")
        if pid:
            r = await c.post(f"/plugins/{pid}/review", json={"action": "approve"}, headers=ha)
            check("1.4 admin 审批插件 → 200", r.status_code == 200, f"{r.status_code} {r.text[:60]}")

        r = await c.get("/assistants", headers=hu)
        names = [a["name"] for a in r.json()] if r.status_code == 200 else []
        check("1.5 普通用户可见过审助手", r.status_code == 200 and f"perm-p-{tag}" in names)

        # ── 2. 知识库面 ───────────────────────────────────────────
        r = await c.post("/kb/kbs", json={"name": "我的库", "slug": f"perm_mine_{tag}"}, headers=hu)
        check("2.1 普通用户建私有库 → 201", r.status_code == 201, f"{r.status_code}")
        r = await c.post("/kb/kbs", json={"name": "越权公共库", "slug": f"perm_pub_{tag}", "visibility": "public"}, headers=hu)
        check("2.2 普通用户建公共库 → 400 拒", r.status_code == 400, f"{r.status_code}")
        r = await c.post("/kb/kbs", json={"name": "开发者公共库", "slug": f"perm_dpub_{tag}", "visibility": "public"}, headers=hd)
        check("2.3 developer 建公共库 → 201", r.status_code == 201, f"{r.status_code}")
        pub_id = r.json().get("id") if r.status_code == 201 else None

        r = await c.post("/kb/kbs", json={"name": "助手库", "slug": f"perm_plug_{tag}", "owner_kind": "plugin",
                                          "plugin_name": f"perm-p-{tag}"}, headers=hu)
        check("2.4 普通用户建助手库 → 400 拒", r.status_code == 400, f"{r.status_code}")
        r = await c.post("/kb/kbs", json={"name": "助手库", "slug": f"perm_plugd_{tag}", "owner_kind": "plugin",
                                          "plugin_name": f"perm-p-{tag}"}, headers=hd)
        check("2.5 插件作者建助手库 → 201(强制 private)", r.status_code == 201 and r.json().get("visibility") == "private", f"{r.status_code}")

        if pub_id:
            r = await c.post(f"/kb/kbs/{pub_id}/official", json={"on": True}, headers=hu)
            check("2.6 普通用户官方标记 → 403", r.status_code == 403, f"{r.status_code}")
            r = await c.post(f"/kb/kbs/{pub_id}/official", json={"on": True}, headers=hd)
            check("2.7 developer 官方标记 → 403", r.status_code == 403, f"{r.status_code}")
            r = await c.post(f"/kb/kbs/{pub_id}/official", json={"on": True}, headers=ha)
            check("2.8 admin 官方标记 → 200", r.status_code == 200, f"{r.status_code}")

        mine_id = None
        r = await c.get("/kb/kbs", headers=hu)
        for k in r.json():
            if k.get("slug") == f"perm_mine_{tag}":
                mine_id = k["id"]
        # 2.9 挂载收紧:普通用户挂公共库 → 403;自己的库 → 通过校验层
        r = await c.patch("/kb/kbs/" + (mine_id or uuid.uuid4().hex), json={"mounted": [pub_id]}, headers=hu) if False else None
        # (会话挂载端点走 sessions API;此处直接调校验层等价路径:)
        from agentplatform.core.auth.model import User as U
        from agentplatform.core.db.engine import SessionLocal
        from fastapi import HTTPException

        from agentplatform.api.chat import _validate_mounted_kbs

        async with SessionLocal() as db:
            u_row = await db.get(U, uid)
            d_row = await db.get(U, did)
            if pub_id and mine_id:
                try:
                    await _validate_mounted_kbs(db, [uuid.UUID(str(pub_id))], u_row)
                    check("2.9 普通用户挂公共库 → 403", False, "未被拒")
                except HTTPException as e:
                    check("2.9 普通用户挂公共库 → 403", e.status_code == 403)
                try:
                    got = await _validate_mounted_kbs(db, [uuid.UUID(str(mine_id))], u_row)
                    check("2.10 普通用户挂自己的库 → 通过", True)
                except HTTPException as e:
                    check("2.10 普通用户挂自己的库 → 通过", False, str(e.detail))
                try:
                    await _validate_mounted_kbs(db, [uuid.UUID(str(pub_id))], d_row)
                    check("2.11 developer 挂公共库 → 通过", True)
                except HTTPException as e:
                    check("2.11 developer 挂公共库 → 通过", False, str(e.detail))

        # ── 3. 治理面 ─────────────────────────────────────────────
        r = await c.get("/tool-guard/rules", headers=hu)
        check("3.1 普通用户读守卫规则 → 403", r.status_code == 403, f"{r.status_code}")
        r = await c.get("/tool-guard/rules", headers=hd)
        check("3.2 developer 读守卫规则 → 403", r.status_code == 403, f"{r.status_code}")
        r = await c.get("/tool-guard/rules", headers=ha)
        check("3.3 admin 读守卫规则 → 200", r.status_code == 200, f"{r.status_code}")

        r = await c.get("/admin/users", headers=hu)
        check("3.4 普通用户列用户 → 403", r.status_code == 403, f"{r.status_code}")
        r = await c.get("/admin/users", headers=hd)
        check("3.5 developer 列用户 → 403", r.status_code == 403, f"{r.status_code}")
        r = await c.get("/admin/users", headers=ha)
        check("3.6 admin 列用户 → 200", r.status_code == 200, f"{r.status_code}")

        r = await c.get("/channel/feishu/bots", headers=hu)
        check("3.7 普通用户读飞书机器人 → 403", r.status_code in (401, 403), f"{r.status_code}")
        r = await c.get("/channel/feishu/bots", headers=ha)
        check("3.8 admin 读飞书机器人 → 200", r.status_code == 200, f"{r.status_code}")

        # ── 4. 会话与文件 ─────────────────────────────────────────
        s_u = await mk_session(uid)
        r = await c.post(f"/chat/sessions/{s_u}/stop", headers=hd)
        check("4.1 他人会话 stop → 403/404(统一闸门拒绝)", r.status_code in (403, 404), f"{r.status_code}")
        r = await c.get(f"/chat/sessions/{s_u}/messages", headers=hu)
        check("4.2 本人读会话消息 → 200", r.status_code == 200, f"{r.status_code}")
        r = await c.get("/files/raw?path=.env", headers=hu)
        check("4.3 任意登录用户读 .env → 404(敏感黑名单)", r.status_code == 404, f"{r.status_code}")

        # ── 5. MCP(以用户身份,检索范围=本人) ──────────────────────
        r = await c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=hu)
        names_mcp = [t["name"] for t in r.json()["result"]["tools"]] if r.status_code == 200 else []
        check("5.1 MCP tools/list(登录用户)", r.status_code == 200 and "platform_kb_search" in names_mcp)

    print("\n===== 三角色权限矩阵 E2E 报告 =====")
    for line in OK:
        print("PASS ", line)
    for line in FAIL:
        print("FAIL ", line)
    print(f"===== {len(OK)} PASS / {len(FAIL)} FAIL =====")
    raise SystemExit(1 if FAIL else 0)


asyncio.run(main())
