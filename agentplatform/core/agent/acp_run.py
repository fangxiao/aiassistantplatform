"""tool:acp_run —— 委派外部编码 agent(M49/设计 038-13,ACP 出站 v1)。

助手把编码/复杂计算任务委派给本机 coding agent(Claude Code `claude -p`
单发模式);v1 为 CLI 单发,stdio JSON-RPC 会话与权限弹窗透传留 v2。

三道闸门:插件 manifest 声明 `acp_runners: [claude]`(随审批被审)→
运行时白名单校验 → settings 次数 cap 与超时护栏。输出限额截断。
"""

import asyncio
import json
import shlex
from contextvars import ContextVar

from agentplatform.config import settings

ACP_RUN_TOOL_ID = "tool:acp_run"

SUPPORTED_RUNNERS = {"claude": ["claude", "-p"]}  # runner → 命令前缀(v2 扩 codex 等)

_ctx_allowed: ContextVar[tuple] = ContextVar("acp_allowed", default=())
_ctx_calls: ContextVar[int] = ContextVar("acp_calls", default=0)


def set_allowed_runners(names: list[str] | None) -> None:
    _ctx_allowed.set(tuple(n.strip() for n in (names or []) if n.strip()))


RESOURCE: dict = {
    "id": ACP_RUN_TOOL_ID,
    "kind": "tool",
    "name": "acp_run",
    "version": "1.0.0",
    "description": (
        "把编码或复杂工程任务委派给外部编码智能体(Claude Code)在本机执行,"
        "返回其完整输出。适用于:生成/修改代码工件、多步文件处理、"
        "需要真实工具链(构建/解析)的任务。任务说明须自包含;输出可能较长。"
    ),
    "schema": {
        "parameters": {
            "type": "object",
            "properties": {
                "runner": {"type": "string", "enum": ["claude"], "description": "编码智能体"},
                "task": {"type": "string", "description": "完整任务说明(自包含,对方看不到我们的对话)"},
            },
            "required": ["task"],
        },
        "returns": {"type": "string", "description": "JSON:ok/runner/output(截断)"},
    },
}


async def run(args: dict) -> str:
    runner = str(args.get("runner") or "claude").strip()
    task = str(args.get("task") or "").strip()
    if not task:
        return json.dumps({"ok": False, "error": "task 不能为空"}, ensure_ascii=False)
    if runner not in SUPPORTED_RUNNERS:
        return json.dumps({"ok": False, "error": f"不支持的 runner: {runner}"}, ensure_ascii=False)
    allowed = _ctx_allowed.get()
    if runner not in allowed:
        return json.dumps(
            {"ok": False, "error": f"本助手未声明 acp_runners 含 {runner}(plugin.yaml 声明,随审批生效)"},
            ensure_ascii=False,
        )
    if _ctx_calls.get() >= settings.acp_run_max_per_session:
        return json.dumps(
            {"ok": False, "error": f"本会话委派次数已达上限({settings.acp_run_max_per_session})"},
            ensure_ascii=False,
        )
    _ctx_calls.set(_ctx_calls.get() + 1)

    import tempfile
    from pathlib import Path

    workdir = Path(tempfile.mkdtemp(prefix=f"acp-{runner}-"))
    cmd = [*SUPPORTED_RUNNERS[runner], task]
    # H2-3(设计 042):启动与逐行输出上报进度;无 stdout 的测试桩平滑回退 communicate
    from agentplatform.sdk.base import report_progress

    await report_progress(f"正在启动 {runner} 执行任务…")
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(workdir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out_lines: list[str] = []
            stdout = getattr(proc, "stdout", None)
            if stdout is not None and hasattr(stdout, "readline"):

                async def _drain() -> None:
                    while True:
                        line = await stdout.readline()
                        if not line:
                            break
                        s = line.decode("utf-8", errors="replace").rstrip()
                        out_lines.append(s)
                        if s.strip():
                            await report_progress(f"[{runner} #{len(out_lines)}] {s[:80]}")

                drain_task = asyncio.create_task(_drain())
                await asyncio.wait_for(drain_task, timeout=settings.acp_run_timeout_s)
                await proc.wait()
                out = ("\n".join(out_lines)).encode()
            else:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=settings.acp_run_timeout_s)
        except asyncio.TimeoutError:
            proc.kill()
            return json.dumps(
                {"ok": False, "error": f"委派超时({settings.acp_run_timeout_s}s)已终止", "runner": runner},
                ensure_ascii=False,
            )
    except FileNotFoundError:
        return json.dumps(
            {"ok": False, "error": f"本机未安装 {runner} CLI", "runner": runner}, ensure_ascii=False
        )

    text = out.decode("utf-8", errors="replace").strip()
    limit = settings.acp_run_output_max_chars
    truncated = len(text) > limit
    return json.dumps(
        {
            "ok": proc.returncode == 0,
            "runner": runner,
            "exit_code": proc.returncode,
            "workdir": str(workdir),
            "output": text[:limit] + (f"\n…(超长截断,完整 {len(text)} 字符)" if truncated else ""),
        },
        ensure_ascii=False,
    )
