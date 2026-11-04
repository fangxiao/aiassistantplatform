"""通用工具守卫(M46/设计 031/Octop 吸收③):规则=数据 + HITL 审批泛化。

- 规则文件 ~/.agentplatform/security/tool_guard.yaml(首访播种默认;可改可校验
  可恢复出厂,变更为数据不须发版);
- evaluate(tool_id, args) → pass/block/warn/approval:glob 匹配工具、正则匹配
  参数序列化文本;
- approval 与 http_action 写确认闸门同形态:loop 返回 pending JSON → 前端
  input.confirm(action=guard:<id>) → interact 确认 → confirm_and_run 以
  __guard_skip__ 跳过闸门真实执行。
"""

import fnmatch
import json
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import yaml

RULES_PATH = Path.home() / ".agentplatform" "security" / "tool_guard.yaml"
SEVERITIES = ("block", "warn", "approval")
_PENDING_TTL_S = 600

DEFAULT_RULES = """\
# 工具守卫规则(设计 031/M46):规则=数据,改文件即时生效(按 mtime 缓存)
# severity: block=拦截 | warn=放行但记审计 | approval=挂起等用户确认(input.confirm)
# tools 支持 glob(* 匹配);patterns 对参数 JSON 序列化文本做正则搜索;
# params 留空匹配全部参数,指定则仅匹配那些参数值。
rules:
  - id: block-destructive-patterns
    tools: ["tool:*"]
    severity: block
    patterns: ["rm -rf /", "DROP TABLE+", "shutdown /s"]
    description: 拦截毁灭性命令/SQL 模式
  - id: http-write-approval
    tools: ["tool:http_request"]
    params: ["method"]
    severity: approval
    patterns: ["^(POST|PUT|PATCH|DELETE)$"]
    description: http_request 写方法需用户确认(与内置写闸门叠加,双保险)
"""


@dataclass(frozen=True)
class GuardDecision:
    action: str  # pass | block | warn | approval
    rule_id: str | None = None
    reason: str | None = None


_rules_cache: tuple[float, list[dict]] | None = None


def _load_rules() -> list[dict]:
    global _rules_cache
    if not RULES_PATH.exists():
        RULES_PATH.parent.mkdir(parents=True, exist_ok=True)
        RULES_PATH.write_text(DEFAULT_RULES, encoding="utf-8")
    mtime = RULES_PATH.stat().st_mtime
    if _rules_cache and _rules_cache[0] == mtime:
        return _rules_cache[1]
    try:
        data = yaml.safe_load(RULES_PATH.read_text(encoding="utf-8")) or {}
        rules = data.get("rules") or []
    except Exception:  # noqa: BLE001 损坏文件退回空规则(不阻塞工具链路)
        rules = []
    _rules_cache = (mtime, rules)
    return rules


def validate_rules_yaml(text: str) -> list[str]:
    """校验规则 YAML;返回错误列表(空=合法)。"""
    try:
        data = yaml.safe_load(text) or {}
    except Exception as exc:  # noqa: BLE001
        return [f"YAML 解析失败: {exc}"]
    errors: list[str] = []
    rules = data.get("rules")
    if not isinstance(rules, list):
        return ["rules 必须是列表"]
    for i, r in enumerate(rules):
        if not isinstance(r, dict):
            errors.append(f"rules[{i}] 必须是对象")
            continue
        if not r.get("id"):
            errors.append(f"rules[{i}].id 缺失")
        if r.get("severity") not in SEVERITIES:
            errors.append(f"rules[{i}].severity 必须是 {SEVERITIES} 之一")
        for field in ("tools", "patterns"):
            v = r.get(field)
            if not isinstance(v, list) or not v:
                errors.append(f"rules[{i}].{field} 必须是非空列表")
            else:
                for p in v:
                    try:
                        re.compile(p)
                    except re.error as exc:
                        errors.append(f"rules[{i}].{field} 正则非法: {p!r}({exc})")
    return errors


def save_rules(text: str) -> list[str]:
    """保存规则(校验失败不落盘);返回错误列表。"""
    errors = validate_rules_yaml(text)
    if errors:
        return errors
    RULES_PATH.parent.mkdir(parents=True, exist_ok=True)
    RULES_PATH.write_text(text, encoding="utf-8")
    return []


def reset_rules() -> None:
    RULES_PATH.write_text(DEFAULT_RULES, encoding="utf-8")


def evaluate(tool_id: str, args: dict) -> GuardDecision:
    """按规则评估一次工具调用;命中多条取最高严重级(block>approval>warn)。"""
    rank = {"pass": 0, "warn": 1, "approval": 2, "block": 3}
    best = GuardDecision("pass")
    for r in _load_rules():
        tools = r.get("tools") or []
        if not any(fnmatch.fnmatch(tool_id, t) for t in tools):
            continue
        params = r.get("params") or None
        try:
            target = (
                {k: args.get(k) for k in params if k in args} if params else args
            )
            text = json.dumps(target, ensure_ascii=False, default=str)
        except Exception:  # noqa: BLE001
            text = str(target)
        for p in r.get("patterns") or []:
            try:
                if re.search(p, text):
                    d = GuardDecision(r.get("severity"), r.get("id"), r.get("description"))
                    if rank[d.action] > rank[best.action]:
                        best = d
                    break
            except re.error:
                continue
    return best


# ── HITL 审批挂起(与 http_action 写闸门同形态) ────────────────────────────

_PENDING: dict[str, dict] = {}


def _pending_store_path() -> Path:
    return Path.home() / ".agentplatform" / "security" / "pending_approvals.json"


def _save_pending_store() -> None:
    """_PENDING 落盘(H2-2/设计 042):容忍重启与多 Worker 丢失。"""
    try:
        p = _pending_store_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        live = {k: v for k, v in _PENDING.items() if now - v["created_at"] <= _PENDING_TTL_S}
        p.write_text(json.dumps(live, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass  # 落盘失败不阻断挂起流程(内存态仍可用)


def _load_pending_entry(confirm_id: str) -> dict | None:
    """取挂起项:内存优先,miss 时回落盘(跨进程/重启后)。"""
    if confirm_id in _PENDING:
        return _PENDING[confirm_id]
    try:
        p = _pending_store_path()
        if not p.exists():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        entry = data.get(confirm_id)
        if isinstance(entry, dict):
            _PENDING[confirm_id] = entry
            return entry
    except (OSError, ValueError):
        pass
    return None


def make_pending(
    tool_id: str,
    args: dict,
    rule_id: str,
    reason: str,
    *,
    session_id: str | None = None,
    user_id: str | None = None,
    plugin_name: str | None = None,
) -> str:
    """登记挂起并返回 pending JSON(loop 原样回填,前端渲染确认框)。

    H2-2:session_id/user_id/plugin_name 完整记录——确认后执行需还原用户
    隔离与插件上下文(此前 Context(session_id=None, user_id=None) 丢失)。
    """
    confirm_id = uuid.uuid4().hex[:12]
    _PENDING[confirm_id] = {
        "tool_id": tool_id,
        "args": args,
        "rule_id": rule_id,
        "created_at": time.time(),
        "session_id": session_id,
        "user_id": user_id,
        "plugin_name": plugin_name,
    }
    # 过期清理
    now = time.time()
    for k in [k for k, v in _PENDING.items() if now - v["created_at"] > _PENDING_TTL_S]:
        _PENDING.pop(k, None)
    _save_pending_store()
    return json.dumps(
        {
            "pending": True,
            "guard": True,
            "confirm_id": confirm_id,
            "rule": rule_id,
            "digest": f"{tool_id} {json.dumps(args, ensure_ascii=False)[:120]}",
            "reason": reason,
        },
        ensure_ascii=False,
    )


def parse_pending(result: str) -> dict | None:
    """loop 侧识别 pending 结果(通用守卫形态);非 pending 返回 None。"""
    try:
        data = json.loads(result)
        if isinstance(data, dict) and data.get("pending") and data.get("guard"):
            return data
    except Exception:  # noqa: BLE001
        pass
    return None


async def confirm_and_run(
    confirm_id: str,
    approved: bool,
    *,
    session_id: str | None = None,
    user_id: str | None = None,
    db: "AsyncSession | None" = None,
) -> str:
    """用户裁决后执行/取消(interact 侧调用)。

    H2-2:优先复用调用方会话(同请求事务可见);Context 从挂起记录还原
    会话/用户/插件上下文(修复 20261104 前错误导入+空上下文断链)。
    """
    entry = _load_pending_entry(confirm_id)
    if entry is None:
        return json.dumps({"ok": False, "cancelled": False, "error": "确认已过期(10 分钟)"}, ensure_ascii=False)
    _PENDING.pop(confirm_id, None)
    _save_pending_store()
    if not approved:
        return json.dumps({"ok": False, "cancelled": True, "error": "用户取消", "rule": entry["rule_id"]}, ensure_ascii=False)
    # 延迟导入避免环;与 loop._execute_inner 的通用执行同构
    from agentplatform.sdk.base import Context

    from agentplatform.core.agent.executor import execute_tool
    from agentplatform.core.registry.service import resolve

    from agentplatform.core.db.engine import SessionLocal

    async def _execute(db2) -> str:
        resource = await resolve(db2, entry["tool_id"])
        if resource is None:
            return json.dumps({"ok": False, "error": f"工具不存在: {entry['tool_id']}"}, ensure_ascii=False)
        args = dict(entry["args"])  # 守卫仅在 loop 闸门,确认路径直接执行不过闸
        try:
            out = await execute_tool(
                resource,
                args,
                ctx=Context(
                    session_id=session_id or entry.get("session_id"),
                    user_id=user_id or entry.get("user_id"),
                    plugin_name=entry.get("plugin_name"),
                ),
            )
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"ok": False, "error": f"执行失败: {exc}"}, ensure_ascii=False)
        return out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)

    if db is not None:
        return await _execute(db)
    async with SessionLocal() as db2:
        return await _execute(db2)
