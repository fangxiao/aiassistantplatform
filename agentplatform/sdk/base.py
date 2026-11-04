"""SDK 基类与上下文(设计 006 §3-5)。

Skill:能力/知识单元,含 prompt 模板与 render(填充 {{var}});
Tool:确定性编程接口(函数或类)。Context 承载运行时上下文(会话/注入)。
"""

from __future__ import annotations

import contextvars
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

# H2-3(设计 042):工具内实时进度回调——loop 在执行工具前注入,把
# report_progress(msg) 转成 SSE tool_call 进度帧;dev/独立运行时为 None 静默
_ctx_progress_cb: contextvars.ContextVar[Callable[[str], Any] | None] = contextvars.ContextVar(
    "tool_progress_cb", default=None
)


def set_progress_callback(cb: Callable[[str], Any] | None):
    return _ctx_progress_cb.set(cb)


def reset_progress_callback(token: contextvars.Token) -> None:
    _ctx_progress_cb.reset(token)


async def report_progress(message: str) -> None:
    """模块级进度上报(工具函数内使用);未注入回调时静默(no-op)。"""
    cb = _ctx_progress_cb.get()
    if cb is not None:
        r = cb(message)
        if hasattr(r, "__await__"):
            await r


def get_plugin_data_dir(plugin_name: str | None = None) -> Path:
    """获取当前插件专属持久化数据目录。

    解析顺序：
    1. 环境变量 AGENTPLATFORM_PLUGIN_DATA_DIR；
    2. 若未注入，则回退到 ~/.agentplatform/plugins/<plugin_name>/data/ (默认 plugin_name 为 'default')；
    3. 自动递归创建该目录并返回 Path 对象。
    """
    env_dir = os.environ.get("AGENTPLATFORM_PLUGIN_DATA_DIR")
    if env_dir:
        path = Path(env_dir)
    else:
        name = plugin_name or "default"
        path = Path.home() / ".agentplatform" / "plugins" / name / "data"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_base_url() -> str:
    """获取平台服务 Base URL。

    解析顺序：
    1. 环境变量 AGENTPLATFORM_BASE_URL；
    2. 环境变量 AGENTPLATFORM_TARGET；
    3. 默认 http://localhost:8000。
    """
    return (
        os.environ.get("AGENTPLATFORM_BASE_URL")
        or os.environ.get("AGENTPLATFORM_TARGET")
        or "http://localhost:8000"
    ).rstrip("/")


@dataclass
class Context:
    """运行时上下文(会话 id、附加信息;dev/平台共用)。"""

    session_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    # M34:执行者身份(平台注入;插件工具经 ctx 拿到"是谁在问",用于按用户隔离数据)
    user_id: str | None = None
    plugin_name: str | None = None
    # 20261014:本轮用户消息携带的图片 URL 列表(平台注入,与 build_messages 同生命周期;
    # 错题带图录入等场景——工具可把题图 URL 存进业务数据供后续对比)
    images: list[str] = field(default_factory=list)
    # H2-3(设计 042):实时进度回调(平台执行器注入;插件工具内
    # `await ctx.report_progress("正在解析第 3 页…")` 即可向前端推进度帧)
    on_progress: Callable[[str], Awaitable[None] | None] | None = None

    async def report_progress(self, message: str) -> None:
        """插件工具内上报实时进度(如: await ctx.report_progress("正在解析第 3 页…"))。"""
        if self.on_progress is not None:
            r = self.on_progress(message)
            if hasattr(r, "__await__"):
                await r
        else:
            # 未注入实例回调时回落模块级 ContextVar 通道(dev/独立运行为静默 no-op)
            await report_progress(message)

    @property
    def data_dir(self) -> Path:
        """插件专属数据持久化目录。"""
        return get_plugin_data_dir()

    @property
    def base_url(self) -> str:
        """平台基础服务地址。"""
        return get_base_url()


_TEMPLATE_RE = re.compile(r"\{\{\s*(\w+)\s*\}\}")


class Skill:
    """skill 基类:描述 + schema + prompt 模板 + 执行入口。"""

    description: str = ""
    schema: dict = {"type": "object", "properties": {}}  # noqa: RUF012
    prompt: str = ""

    def __init__(self, ctx: Context | None = None) -> None:
        self.ctx = ctx or Context()

    def render(self, args: dict[str, Any]) -> str:
        """填充 prompt 模板:{{var}} -> args[var](缺失留空)。"""
        def _fill(m: re.Match[str]) -> str:
            return str(args.get(m.group(1), ""))
        return _TEMPLATE_RE.sub(_fill, self.prompt)

    def execute(self, ctx: Context, args: dict[str, Any]) -> str:
        """简单 skill:渲染 prompt 交由 agent 执行(006 §3);子类可覆写。"""
        return self.render(args)


class Tool:
    """tool 基类:确定性接口,子类实现 run(args)。"""

    description: str = ""
    schema: dict = {"type": "object", "properties": {}}  # noqa: RUF012

    def run(self, args: dict[str, Any]) -> str:
        raise NotImplementedError
