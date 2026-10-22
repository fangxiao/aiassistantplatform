"""CLI 本地对话执行器 (供 Claude Code / 脚本在人肉测试模式下静默调用并输出纯净助手回复)。"""

from __future__ import annotations

import json
import uuid
from contextlib import suppress
from pathlib import Path

from agentplatform.cli.dev import _attach_dev_impls
from agentplatform.cli.validate import validate_project
from agentplatform.config import settings
from agentplatform.core.agent.loop import run_agent
from agentplatform.core.llm import crypto
from agentplatform.core.llm.client import OpenAIClient
from agentplatform.core.llm.router import normalize_model
from agentplatform.core.llm.model import LlmEndpoint
from agentplatform.core.registry.model import SkillToolKind, SkillToolSource
from agentplatform.core.registry.service import register

def _check_revision_drift() -> None:
    """本地包与平台部署水位比对(T18.21):落后时提示一次 agentplatform update。

    动机:平台热更后本地 CLI 不同步,缺陷修复被误判为"未修"
    (writewx 20260928-1357 报告,当日第三次)。提示不阻塞,失败静默。
    """
    import os
    from pathlib import Path as _P

    try:
        import httpx

        from agentplatform.config import settings as _s

        local_rev = ""
        rev_file = _P.home() / ".agentplatform" / "installed_rev"
        if rev_file.exists():
            local_rev = rev_file.read_text(encoding="utf-8").strip()[:12]
        r = httpx.get(
            f"{os.environ.get('AGENTPLATFORM_TARGET', 'http://localhost:8000')}/api/specs/revision",
            timeout=3,
        )
        remote = r.json().get("rev", "") if r.status_code == 200 else ""
        if remote and remote != "unknown" and local_rev and remote != local_rev:
            print(f"⚠️ 平台已更新(部署 {remote},本地包 {local_rev})——先执行 agentplatform update 再验证修复,避免误判")
    except Exception:  # noqa: BLE001  水位检查任何失败都不影响会话
        pass


HISTORY_FILE = ".chat_history.json"


async def run_single_chat(
    root: Path,
    message: str,
    reset: bool = False,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
) -> str:
    """执行单轮本地对话并自动持久化多轮历史。"""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from agentplatform.core.db.engine import engine

    history_path = root / HISTORY_FILE
    if reset and history_path.exists():
        history_path.unlink()
        if not message:
            return "会话历史已重置。"

    history: list[dict] = []
    if history_path.exists():
        try:
            history = json.loads(history_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            history = []

    _check_revision_drift()

    val_res = validate_project(root)
    if not val_res["ok"]:
        return f"插件校验失败: {val_res['errors']}"

    import os
    from agentplatform.cli import yaml_io
    from agentplatform.core.plugin.env import setup_plugin_env

    setup_plugin_env(root)

    manifest_path = root / "plugin.yaml"
    raw_m = yaml_io.load_manifest(manifest_path) if manifest_path.exists() else {}

    base_url = (
        base_url
        or os.environ.get("OPENAI_BASE_URL")
        or settings.openai_base_url
        or "https://api.ailearning.top/v1"
    )
    api_key = api_key or os.environ.get("OPENAI_API_KEY") or settings.openai_api_key or "dev"
    model = (
        model
        or os.environ.get("MODEL")
        or raw_m.get("model")
        or settings.default_model
        or "auto"
    )

    endpoint = LlmEndpoint(
        name="dev_chat",
        base_url=base_url,
        model=normalize_model(model),
        api_key_enc=crypto.encrypt(api_key),
        is_default=True,
    )

    fallbacks = []
    fb_base = getattr(settings, "fallback_openai_base_url", None)
    fb_key = getattr(settings, "fallback_openai_api_key", None)
    if fb_base and fb_key and fb_base.rstrip("/") != base_url.rstrip("/"):
        fb_model = getattr(settings, "fallback_default_model", "deepseek-v4-flash")
        fallbacks.append(
            LlmEndpoint(
                name="chat_fallback",
                base_url=fb_base,
                model=fb_model,
                api_key_enc=crypto.encrypt(fb_key),
                is_default=False,
            )
        )

    client = OpenAIClient(endpoint, fallback_endpoints=fallbacks)
    _attach_dev_impls(root)

    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        from agentplatform.core.registry.service import seed_builtin, split_dependency

        # 注册平台内置/公共技能与工具
        await seed_builtin(session)

        raw_skill_defs = {d.get("id"): d for d in (raw_m.get("skills") or []) if isinstance(d, dict)}
        plugin_level_rt = [str(x) for x in (raw_m.get("required_tools") or [])]
        for r in val_res["resources"]:
            schema = dict(r["schema"] or {})
            # T18.3:plugin.yaml 的 required_tools 合入本地注册行(与服务端 deploy 同语义,
            # 否则编排保障仅在服务端会话生效——writewx 20260928-1201 验收发现的覆盖缺口)
            rt = (raw_skill_defs.get(r["id"]) or {}).get("required_tools")
            own = [str(x) for x in rt] if isinstance(rt, list) else []
            combined = list(dict.fromkeys(own + plugin_level_rt))
            if combined:
                schema["required_tools"] = combined
            await register(
                session,
                resource_id=r["id"],
                kind=SkillToolKind(r["kind"]),
                name=r["id"].split(":", 1)[1],
                version=r["version"],
                source=SkillToolSource.private,
                schema_=schema,
                impl_path=r.get("file", ""),
                description=r.get("description") or f"Resource {r['id']}",
                owner_id="dev",
            )

        dep_ids = [split_dependency(d)[0] for d in raw_m.get("depends_on", []) or []]
        resource_ids = list(dict.fromkeys(dep_ids + [r["id"] for r in val_res["resources"]]))

        # KB 检索范围(20260928-0959 修复):对齐服务端 chat 语义——本地 CLI
        # 此前不组装 allowed_kb_ids,kb_search 空范围必然零命中,风格学习
        # 等依赖知识库的能力在本地调试态静默失效(dev/prod 行为漂移)。
        allowed_kb: list = []
        try:
            from sqlalchemy import select as _select

            from agentplatform.core.plugin.model import Plugin

            prow = (
                await session.scalar(_select(Plugin).where(Plugin.name == raw_m.get("name")))
            )
            allowed_kb = [uuid.UUID(k) for k in (getattr(prow, "mounted_kb_ids", None) or [])]
        except Exception:  # noqa: BLE001  本地无该插件登记时不影响普通调试
            allowed_kb = []
        if allowed_kb:
            from agentplatform.core.kb.search_tool import KB_SEARCH_TOOL_ID

            if KB_SEARCH_TOOL_ID not in resource_ids:
                resource_ids = [*resource_ids, KB_SEARCH_TOOL_ID]
        # 平台无条件注入与 chat 服务对齐(hub 20261021-2015 发现 1):
        # 此前 CLI 本地调试缺这些工具,开发者看到"我没有这个工具"被误导,
        # 部署后却又有——开发/生产行为必须一致
        from agentplatform.core.agent.http_action import HTTP_ACTION_TOOL_ID
        from agentplatform.core.agent.notify_tool import NOTIFY_TOOL_ID
        from agentplatform.core.agent.web_search import WEB_SEARCH_TOOL_ID
        from agentplatform.core.memory.tool import MEMORY_TOOL_ID
        from agentplatform.core.workbench.todo_tool import WORKBENCH_TODO_TOOL_ID

        for _pid in (
            WORKBENCH_TODO_TOOL_ID, MEMORY_TOOL_ID, WEB_SEARCH_TOOL_ID,
            NOTIFY_TOOL_ID, HTTP_ACTION_TOOL_ID,
        ):
            if _pid not in resource_ids:
                resource_ids = [*resource_ids, _pid]

        result = await run_agent(
            session,
            client,
            resource_ids=resource_ids,
            user_message=message,
            history=history,
            allowed_kb_ids=allowed_kb or None,
        )

    # 更新并保存历史
    history.append({"role": "user", "content": message})
    history.append({"role": "assistant", "content": result.text})
    with suppress(OSError):
        history_path.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")

    return result.text
