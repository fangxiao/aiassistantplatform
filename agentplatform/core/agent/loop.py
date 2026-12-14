"""agent 调度循环(设计 002 §5 / 001 §core/agent)。

LLM -> tool_call -> 执行 -> 回填 -> 再推理;无 tool_call 即结束。
llm_client 注入(实现 stream 接口,见 core/llm/client.py),测试可 mock。
stream_agent 流式产出 delta / tool_call 事件(供 M6 SSE);run_agent 聚合为结果。

skill 执行嵌套一次 LLM 调用(002 §5.3 简单 skill)。
"""

import asyncio
from pathlib import Path
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.agent.bridge import bridge
from agentplatform.core.agent.dispatch import (  # noqa: F401  P2.4 迁出,兼容既有导入点
    _extract_text_tool_calls,
    _find_resource,
    _parse_args,
)
from agentplatform.core.agent.errors import AgentLoopError
from agentplatform.core.agent.executor import execute_skill, execute_tool
from agentplatform.sdk.base import Context
from agentplatform.core.agent.html_render import HTML_RENDER_TOOL_ID
from agentplatform.core.agent.html_render import run as html_render_run
from agentplatform.core.agent.http_action import HTTP_ACTION_TOOL_ID
from agentplatform.core.agent.http_action import run as http_action_run
from agentplatform.core.agent.image_edit import IMAGE_EDIT_TOOL_ID
from agentplatform.core.agent.image_edit import run as image_edit_run
from agentplatform.core.agent.image_gen import IMAGE_GEN_TOOL_ID
from agentplatform.core.agent.image_gen import run as image_gen_run
from agentplatform.config import settings
from agentplatform.core.agent.messages import build_messages, build_system_prompt
from agentplatform.core.agent.payload_compact import (
    BUILTIN_RESULT_DIGESTS,
    apply_tool_result_aging,
    compact_tool_result,
)
from agentplatform.core.agent.text_fallback import _extract_html_fallback
from agentplatform.core.agent.tools import build_tools
from agentplatform.core.agent.notify_tool import NOTIFY_TOOL_ID
from agentplatform.core.agent.notify_tool import run as notify_run
from agentplatform.core.agent.doc_view import DOC_VIEW_TOOL_ID
from agentplatform.core.agent.doc_view import run as doc_view_run
from agentplatform.core.agent.steer import stop_requested
from agentplatform.core.agent.acp_run import ACP_RUN_TOOL_ID
from agentplatform.core.agent.acp_run import run as acp_run_tool
from agentplatform.core.agent.file_doc import FILE_DOC_TOOL_ID
from agentplatform.core.agent.file_doc import run as file_doc_run
from agentplatform.core.agent.team import TEAM_DISPATCH_TOOL_ID
from agentplatform.core.agent.web_search import WEB_SEARCH_TOOL_ID
from agentplatform.core.agent.web_search import run as web_search_run
from agentplatform.core.agent.decide_tool import DECIDE_TOOL_ID
from agentplatform.core.agent.decide_tool import run as decide_run
from agentplatform.core.kb.search_tool import KB_SEARCH_TOOL_ID, run_kb_search
from agentplatform.core.llm.client import ToolCall
from agentplatform.core.memory.tool import MEMORY_TOOL_ID
from agentplatform.core.memory.tool import run as memory_run
from agentplatform.core.registry.model import SkillTool, SkillToolKind
from agentplatform.core.registry.service import resolve
from agentplatform.core.workbench.todo_tool import WORKBENCH_TODO_TOOL_ID
from agentplatform.core.workbench.todo_tool import run as todo_run

# 20261020 工单 20261020-1418-b7da6b(offline-fintech-expert):复杂专业场景下
# 领域计算工具 + 多个 output_block + 知识库检索的组合链路极易在 6 轮内耗尽,
# 已算出的真实数据因无终答轮全部丢弃。放宽至 10,并在末轮注入强截断提示。
MAX_ITERATIONS = 10

# 末轮截断提示:要求模型放弃继续调用工具,立即基于已有工具结果输出终答
_FINAL_ROUND_NOTICE = (
    "【系统提示】本轮是本次回答的最后一轮。请勿再调用任何工具,"
    "立即基于以上已获得的工具结果与信息,输出面向用户的最终完整结论;"
    "不要输出内部过程描述。"
)

# 截断续写指令(设计 025/hub 20261021-1043):终答因 max_tokens 截断且助手
# 声明了自动续写时,要求模型从中断处接着输出
_CONTINUATION_DIRECTIVE = (
    "【系统】你的回复因达到最大输出长度被截断。请从中断处继续完成回答,"
    "不要重复已输出的内容,保持结构与风格连贯。"
)


def _log_orchestration(required: set, tools: set, skills: set, missing: set) -> None:
    """T18.3 评估日志:每次终答校验落一行 JSON(~/.agentplatform/orchestration.log)。

    双方可观测:writewx 验收需要核对"机制是否触发/为何未触发"——
    executed_source 为空即"模型未调用任何带声明的资源"形态。
    """
    import json as _json
    import time as _time

    try:
        from pathlib import Path as _P

        f = _P.home() / ".agentplatform" / "orchestration.log"
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open("a", encoding="utf-8") as fh:
            fh.write(_json.dumps({
                "ts": _time.strftime("%Y-%m-%dT%H:%M:%S"),
                "required": sorted(required),
                "executed_tools": sorted(tools),
                "executed_skills": sorted(skills),
                "missing": sorted(missing),
            }, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001  日志失败不影响主流程
        pass


# 端侧工具标记:impl_path 以该前缀开头表示"非本地执行,下发到端侧(浏览器/扩展)等待结果回传"
ENDPOINT_PREFIX = "endpoint:"


def is_endpoint_resource(resource: SkillTool | None) -> bool:
    """判断资源是否为端侧工具(endpoint 路由,不本地执行)。"""
    return resource is not None and (resource.impl_path or "").startswith(ENDPOINT_PREFIX)


# H2-1(设计 042):同轮可并行的内置只读工具白名单
BUILTIN_CONCURRENT_SAFE_TOOLS = frozenset({
    KB_SEARCH_TOOL_ID,
    WEB_SEARCH_TOOL_ID,
    DECIDE_TOOL_ID,
    DOC_VIEW_TOOL_ID,
})


def is_concurrent_safe_resource(resource: SkillTool | None, norm_name: str, args: dict) -> bool:
    """判定工具调用是否允许同轮并行执行(内置白名单 + 插件 concurrent_safe 声明制)。

    排除:output_block/端侧工具/HTTP 动作/命中 block·approval 守卫闸门的调用
    (顺序依赖或副作用);skill 不并行(子 LLM 调用走共享队列)。
    """
    if norm_name == "output_block" or resource is None:
        return False
    if resource.kind != SkillToolKind.tool or is_endpoint_resource(resource):
        return False
    if resource.id == HTTP_ACTION_TOOL_ID:
        return False
    schema_dict = getattr(resource, "schema_", None) or {}
    is_safe = (
        resource.id in BUILTIN_CONCURRENT_SAFE_TOOLS
        or bool(schema_dict.get("concurrent_safe"))
        or bool(getattr(resource, "concurrent_safe", False))
    )
    if not is_safe:
        return False
    from agentplatform.core.agent import tool_guard as _guard

    if _guard.evaluate(resource.id, args).action in ("block", "approval"):
        return False
    return True


@dataclass(frozen=True)
class ToolTrace:
    """一次 tool_call 的执行记录。"""

    id: str
    args: dict
    result: str


@dataclass(frozen=True)
class AgentEvent:
    """流式 agent 事件(供 M6/M7 SSE)。"""

    type: str  # delta | tool_call | block_meta | await_external | round_end | done
    text: str | None = None
    tool_trace: ToolTrace | None = None
    block: dict | None = None
    usage: dict | None = None  # 打磨:LLM token 用量(done 事件携带)
    # M34:round_end 事件携带——该轮是否调用了工具。工具轮的 delta 是模型过渡语
    # ("我来调用X工具"),聚合交付物(run_agent)不把它混入最终文本
    had_tool_calls: bool = False
    # 20261014:done 事件携带——末轮是否因 max_tokens 截断(网关现已如实回传
    # finish_reason=length;此前截断伪装成正常结束,平台无从感知)
    truncated: bool = False
    # H2-3(设计 042):tool_call 进度帧(⏳ 前缀)——仅流式下发,
    # run_agent 聚合与 DB 检查点均过滤,不污染终态 traces
    is_progress: bool = False



@dataclass(frozen=True)
class AgentResult:
    """一次 agent 运行结果。"""

    text: str
    tool_traces: list[ToolTrace]
    usage_tokens: int | None = None  # 打磨:全部轮次 token 合计


# 20261014:max_tokens 截断的用户可见提示(网关修复后如实回传 finish_reason)
_TRUNCATION_NOTICE = (
    "\n\n> ⚠️ 本轮回复因达到最大输出长度被截断,内容可能不完整;"
    '可回复「继续」让助手接着输出。'
)

# 20261015 工单 1901-3c0577:连续工具轮耗尽上限且无终答轮的用户可见兜底
_TOOL_LIMIT_NOTICE = (
    "\n\n> ⚠️ 已完成多轮资料检索,但未能在本轮内生成最终结论;"
    "请尝试缩小问题范围或指定具体环节,我将基于已检索内容继续深入。"
)


async def run_agent(
    session: AsyncSession,
    llm_client: object,
    *,
    resource_ids: list[str],
    user_message: str,
    history: list[dict] | None = None,
    max_iterations: int = MAX_ITERATIONS,
    # 截断自动续写轮数(设计 025):0=关;由 chat 层按 manifest 声明钳制后传入
    auto_continue_rounds: int = 0,
    # 插件级 http 白名单(设计 029):与全局并集,经 contextvar 注入 http_action
    http_allowlist: list[str] | None = None,
    # 插件钩子文件路径(M48/设计 034):仅本插件会话生效,loop 内懒加载
    plugin_hooks: list[str] | None = None,
    # 三级开关(M51-3)
    tool_excludes: set[str] | None = None,
    owner_id: str | None = None,
    allowed_kb_ids: list[uuid.UUID] | None = None,
    memories: list[str] | None = None,
    display_name: str | None = None,
    chat_session_id: str | None = None,
    system_prompt: str | None = None,
    include_output_block: bool = True,
    allow_reasoning_fallback: bool = True,
    images: list[str] | None = None,
    # 20261016:LLM 载荷专用图片(base64 内联形态);与 images(URL,供工具 ctx)
    # 分离——错题带图存 URL,视觉载荷传 data URL,两者形态不同必须分流
    inline_images: list[str] | None = None,
    inline_audios: list[dict] | None = None,
) -> AgentResult:
    """聚合版调度循环(非流式,兼容旧调用)。"""
    text_parts: list[str] = []
    # M34:工具轮的 delta 是模型过渡语("我来调用X工具"),不混入交付物——
    # 此前它永远挂在答案开头(模型不遵守输出规范是常态,20261011 三插件冒烟实证)。
    # skill 产出走独立 skill_delta 事件,不受影响。
    transition_parts: list[str] = []
    round_buf: list[str] = []
    traces: list[ToolTrace] = []
    usage_total = 0
    async for ev in stream_agent(
        session,
        llm_client,
        resource_ids=resource_ids,
        user_message=user_message,
        history=history,
        max_iterations=max_iterations,
        auto_continue_rounds=auto_continue_rounds,
        http_allowlist=http_allowlist,
        plugin_hooks=plugin_hooks,
        tool_excludes=tool_excludes,
        owner_id=owner_id,
        allowed_kb_ids=allowed_kb_ids,
        memories=memories,
        display_name=display_name,
        chat_session_id=chat_session_id,
        system_prompt=system_prompt,
        include_output_block=include_output_block,
        allow_reasoning_fallback=allow_reasoning_fallback,
        images=images,
        inline_images=inline_images,
        inline_audios=inline_audios,
    ):
        if ev.type == "delta" and ev.text:
            round_buf.append(ev.text)
        elif ev.type == "round_end":
            target = transition_parts if ev.had_tool_calls else text_parts
            target.append("".join(round_buf))
            round_buf.clear()
        elif ev.type == "tool_call" and ev.tool_trace is not None:
            # H2-3:进度帧不进终态 traces(仅流式可见)
            if ev.tool_trace.result != "" and not ev.is_progress:
                traces.append(ev.tool_trace)
        elif ev.type == "done" and ev.usage:
            usage_total += int((ev.usage or {}).get("total_tokens") or 0)
    text_parts.append("".join(round_buf))  # 末轮经 break 退出,无 round_end 事件
    text = "".join(text_parts)
    if not text.strip() and transition_parts:
        text = "".join(transition_parts)  # 极端:全部轮次都调了工具,退化为全量拼接
    return AgentResult(
        text=text, tool_traces=traces, usage_tokens=usage_total or None
    )






async def _drain_until_done(task: asyncio.Task, q: asyncio.Queue):
    """消费 q 直至 task 结束再排空残余(M21 P2.5:取代 0.05s/0.1s wait_for 轮询)。

    asyncio.wait 并发等待队列与任务,零轮询间隔;任务异常由调用方 await task
    处理(行为与原轮询一致)。队列 get future 在任务先完成时取消,不丢失已入队项
    (残余经 empty() 排空)。
    """
    get_fut: asyncio.Future | None = None
    try:
        while True:
            if get_fut is None:
                get_fut = asyncio.ensure_future(q.get())
            done, _ = await asyncio.wait(
                {task, get_fut}, return_when=asyncio.FIRST_COMPLETED
            )
            if get_fut in done:
                yield get_fut.result()
                get_fut = None
            if task in done:
                break
    finally:
        if get_fut is not None and not get_fut.done():
            get_fut.cancel()
        while not q.empty():
            yield q.get_nowait()

async def _load_plugin_hook_modules(hook_paths: list[str] | None):
    """加载插件钩子模块(M48/设计 034):文件路径 → module;逐个容错,坏钩子跳过。"""
    import importlib.util

    mods = []
    for hp in hook_paths or []:
        try:
            p = Path(str(hp))
            if not p.is_file():
                continue
            spec = importlib.util.spec_from_file_location(f"plugin_hook_{p.stem}_{id(p)}", str(p))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mods.append(mod)
        except Exception:  # noqa: BLE001 钩子加载失败不阻塞会话
            continue
    return mods


async def _apply_plugin_hooks(
    mods: list, point: str, ctx: dict, *args
):
    """应用插件钩子(仅本插件会话):返回链式处理结果;单钩子异常跳过。"""
    value = args[0] if args else None
    for mod in mods:
        fn = getattr(mod, point, None)
        if fn is None:
            continue
        try:
            import inspect

            if inspect.iscoroutinefunction(fn):
                value = await fn(value, *(args[1:]), ctx)
            else:
                value = fn(value, *(args[1:]), ctx)
        except Exception:  # noqa: BLE001 单钩子失败不阻塞链路
            continue
    return value


async def stream_agent(
    session: AsyncSession,
    llm_client: object,
    *,
    resource_ids: list[str],
    user_message: str,
    history: list[dict] | None = None,
    max_iterations: int = MAX_ITERATIONS,
    # 截断自动续写轮数(设计 025):0=关;chat 层按 manifest 声明 + 平台 cap 钳制
    auto_continue_rounds: int = 0,
    # 插件级 http 白名单(设计 029):与全局并集,经 contextvar 注入 http_action
    http_allowlist: list[str] | None = None,
    # 插件钩子文件路径(M48/设计 034):仅本插件会话生效,loop 内懒加载
    plugin_hooks: list[str] | None = None,
    # 三级开关(M51-3):运行时停用集合(L2 作者+L3 会话,chat 层合并)
    tool_excludes: set[str] | None = None,
    owner_id: str | None = None,
    plugin_desc: str | None = None,
    allowed_kb_ids: list[uuid.UUID] | None = None,
    memories: list[str] | None = None,
    images: list[str] | None = None,
    inline_images: list[str] | None = None,
    inline_audios: list[dict] | None = None,
    display_name: str | None = None,
    chat_session_id: str | None = None,
    system_prompt: str | None = None,
    include_output_block: bool = True,
    allow_reasoning_fallback: bool = True,
) -> AsyncIterator[AgentEvent]:
    """流式调度循环:显式调用编排 + 执行回填(002 §5)。

    owner_id 为资源属主(会话用户 id),用于端侧工具经浏览器隧道路由;
    为 None 或浏览器未连接时,端侧工具降级为 await_external SSE + 暂停。
    allowed_kb_ids 为知识库检索允许范围(M12,chat 侧组装,设计 008 §3.3)。
    chat_session_id 为所属聊天会话(M25 交付物登记用;不传则不登记)。

    system_prompt 传入则整体替换默认 system prompt(定时任务用,见
    scheduler/context.py,须与 include_output_block=False 成对)。
    include_output_block=False 不向模型下发 output_block 控件工具。
    allow_reasoning_fallback=False 时"仅思考无正文"直接报错(触发 M32 重试),
    而非把推理流当正文交付。
    """
    tools = await build_tools(session, resource_ids, include_output_block=include_output_block, exclude=tool_excludes)
    # 意图预路由(设计 040):决策模型判 chat 类则裁掉非 output_block 工具;
    # 决策不可用时原样返回,行为与今日一致(兜底铁律)。
    from agentplatform.core.agent.decision import maybe_prune_tools_for_intent

    tools = await maybe_prune_tools_for_intent(
        tools, user_message, [h.get("content", "") for h in (history or [])[-2:]]
    )
    resources: dict[str, SkillTool] = {}
    for rid in resource_ids:
        row = await resolve(session, rid)
        if row is not None:
            # 部署态自愈:陈旧资源行的 impl 文件缺失时从 manifest 重建(20260929 事故)
            from agentplatform.core.plugin.loader import ensure_resource_impl

            await ensure_resource_impl(session, row)
            # 注册全部名称与别名形式，确保任意调用形式(如 tool:xxx, tool__xxx, xxx)均能精准命中
            resources[row.id] = row
            resources[row.id.replace(":", "__")] = row
            if ":" in row.id:
                bare = row.id.split(":", 1)[1]
                resources[bare] = row
                resources[bare.replace(":", "__")] = row
                resources[f"tool:{bare}"] = row
                resources[f"tool__{bare}"] = row
                resources[f"skill:{bare}"] = row
                resources[f"skill__{bare}"] = row
    # 资源加载完毕即提交释放事务:LLM 流式远超 idle_in_transaction_session_timeout(30s),
    # 携带空闲事务进入长流式阶段会被 PG 终止连接,导致最终结果无法落库。
    await session.commit()

    if system_prompt is not None:
        system = system_prompt
    else:
        system = build_system_prompt(
            list(resources.values()), plugin_desc=plugin_desc, memories=memories,
            display_name=display_name,
        )
    messages = build_messages(
        system, history, user_message,
        images=inline_images if inline_images is not None else images,
        audios=inline_audios,
    )

    import asyncio
    # H2-3(设计 042):统一工具事件队列——skill 子调用 delta 与工具进度帧共用
    tool_event_queue: asyncio.Queue[AgentEvent | None] = asyncio.Queue()
    # H2-1(设计 042):AsyncSession 不支持同实例并发协程——同轮并行批次中
    # 一切 session 触碰(bump_use_count/register_tool_artifact/kb 检索)经此锁串行
    _db_lock = asyncio.Lock()

    async def skill_call(prompt: str) -> str:
        """简单 skill 的一次 LLM 调用(002 §5.3)。实时将 delta 注入队列以流式渲染给用户。

        嵌套流失败不再静默(20260928 断流事故):client 以 error 事件上报的失败
        回填为可见错误文本进结果与队列,外层模型据此自纠,而不是拿到空串无声停摆。
        """
        # 20261014 工单 20261014-1632-999015:子调用以 tools=None 发起,skill prompt
        # 却常引导模型调 output_block,指令冲突使模型自曝"我该调用工具"式混淆。
        # 显式声明调用环境,平息冲突;富组件职责归主流程(工具/外层 agent)。
        prompt = (
            prompt
            + "\n\n【调用环境须知】本次为无工具注入的纯文本子调用,不可调用任何工具"
            "(包括 output_block 等富交互组件);请直接输出最终结果文本,不要输出"
            "自我分析或调用计划。如确需富组件承载,在结果末尾以一行「建议组件: <类型>」"
            "说明,由主流程决定下发。"
        )
        chunks: list[str] = []
        async for e in _stream(llm_client, [{"role": "user", "content": prompt}]):
            if e.type == "delta" and e.text:
                chunks.append(e.text)
                await tool_event_queue.put(AgentEvent(type="skill_delta", text=e.text))
            elif e.type == "error" and getattr(e, "error", None):
                err_text = f"\n\n【skill 子调用失败】{e.error}"
                chunks.append(err_text)
                await tool_event_queue.put(AgentEvent(type="skill_delta", text=err_text))
        return "".join(chunks)

    async def execute(resource: SkillTool | None, arguments: str) -> str:
        """执行入口:包装 _execute_inner,采集产物 URL 与入参消费(freshness 校验用)。"""
        import re as _re

        # 属性快照:执行期间请求级 session 可能已 rollback/关闭(expire/detach),
        # 执行完成后再摸 ORM 属性会触发刷新抛 DetachedInstanceError(20260928 断流事故)
        rid = resource.id if resource is not None else None
        rkind = resource.kind if resource is not None else None
        rver = resource.version if resource is not None else None
        # 入参引用了平台文件 URL(签名/编码形态)→ 记为已消费(交付链:
        # 如 image_gen 的图被嵌进 preview 的 html_content)
        arg_urls = set(
            _re.findall(r'https?://[^\s\"<>]+|/api/files/raw\?[^\s\"<>]+', arguments or "")
        )
        if arg_urls:
            _run_state.consumed_urls.update(u for u in arg_urls if "%" in u or "sig=" in u)
        # M38(RFC-01):工具执行前拦截器(脱敏/审计/拒绝)
        from agentplatform.core.agent.interceptors import (
            InterceptorAbort,
            InterceptorContext,
            run_after_tool,
            run_before_tool,
        )

        _ictx = InterceptorContext(
            session_id=chat_session_id or "", user_id=owner_id or "",
            plugin_name=getattr(resource, "plugin_name", "") if resource else "",
        )
        if rid and rkind:
            try:
                import json as _json

                _args = _parse_args(arguments)
                _args = await run_before_tool(rid, _args, _ictx)
                arguments = _json.dumps(_args, ensure_ascii=False)
            except InterceptorAbort as _abort:
                return f"【拦截器终止】{_abort.message}"

        # H2-3(设计 042):注入进度回调——工具内 report_progress 转进度帧入队;
        # H2-4(设计 042):统一超时护栏——防单个慢工具/死锁卡死整轮会话
        from agentplatform.sdk.base import reset_progress_callback, set_progress_callback

        _trace_id_for_progress = rid or "tool"
        _args_for_progress: dict = {}
        try:
            _args_for_progress = _parse_args(arguments)
        except Exception:  # noqa: BLE001
            pass

        def _on_progress(msg: str) -> None:
            tool_event_queue.put_nowait(
                AgentEvent(
                    type="tool_call",
                    tool_trace=ToolTrace(
                        id=_trace_id_for_progress, args=_args_for_progress, result=f"⏳ {msg}"
                    ),
                    is_progress=True,
                )
            )

        _prog_token = set_progress_callback(_on_progress)
        _eff_timeout = settings.agent_tool_timeout_s
        if rid == ACP_RUN_TOOL_ID:
            _eff_timeout = max(_eff_timeout, int(getattr(settings, "acp_run_timeout_s", 0)) + 5)
        try:
            if _eff_timeout and _eff_timeout > 0:
                result = await asyncio.wait_for(_execute_inner(resource, arguments), timeout=_eff_timeout)
            else:
                result = await _execute_inner(resource, arguments)
        except asyncio.TimeoutError:
            return f"执行错误: 工具 {_trace_id_for_progress} 执行超时({_eff_timeout}s)"
        finally:
            reset_progress_callback(_prog_token)

        # M38(RFC-01):工具执行后拦截器(结果脱敏/格式化)
        if rid and rkind:
            try:
                result = await run_after_tool(rid, result, _ictx)
            except Exception:  # noqa: BLE001 后处理失败不影响结果
                pass

        # M26 使用计数(设计 020 §2):tool/skill 每次执行 +1(内部静默自愈)
        if rid and rver:
            from agentplatform.core.registry.service import bump_use_count

            async with _db_lock:
                await bump_use_count(session, rid, rver)
        # M44/设计 027:doc_view 返回 dict(图像随轮循环注入),此处仅文本路径工具适用
        if rid and rkind == SkillToolKind.tool and isinstance(result, str):
            urls = set(
                _re.findall(r'https?://[^\s\"<>]+|/api/files/raw\?[^\s\"<>]+', result or "")
            )
            if urls:
                _run_state.produced_urls.setdefault(rid, set()).update(urls)
            # M25 交付物登记(设计 019 §3.1):白名单工具产物落 artifacts;
            # 登记内部自愈,失败仅日志
            from agentplatform.core.artifacts.service import register_tool_artifact

            async with _db_lock:  # H2-1:并行批次下 session 访问串行化
                await register_tool_artifact(
                    session,
                    tool_id=rid,
                    result=result or "",
                    args=_parse_args(arguments),
                    owner_id=owner_id,
                    chat_session_id=chat_session_id,
                )
        return result

    # M17 P1:写操作确认框积攒区(执行后由 block_meta 通道下发)
    pending_confirm_blocks: list[dict] = []
    # 20261014:末轮 finish_reason("length"/"max_tokens"=截断),每轮覆盖,终答前判定
    last_finish_reason: str | None = None
    # T18.3 编排保障:本轮已执行的 tool/skill id(终答前 required_tools 校验用)
    executed_tool_ids: set[str] = set()
    executed_skill_ids: set[str] = set()
    orchestration_nudged = False

    class _RunState:
        """跨内部函数共享的可变状态。
        produced_urls: tool id → 其结果产出的 URL 集合;
        consumed_urls: 后续工具入参中出现过的平台 URL(交付链消费,
        如 image_gen 产物被嵌进 preview 的 html_content——freshness 判"已使用")。
        """

        produced_urls: dict[str, set[str]] = {}
        consumed_urls: set[str] = set()

    _run_state = _RunState()

    async def _execute_inner(resource: SkillTool | None, arguments: str) -> str:
        """执行单个 tool_call,任何异常都回填为文本(让 LLM 可自纠)。"""
        if resource is None:
            return "错误:未找到该资源"
        args = _parse_args(arguments)
        if resource.id:
            (executed_skill_ids if resource.kind == SkillToolKind.skill else executed_tool_ids).add(resource.id)

        try:
            if resource.id == KB_SEARCH_TOOL_ID:
                # 知识库检索:需要会话允许范围,不走通用 executor(设计 008 §3.3);
                # 打磨④:透传最近对话文本供 query 改写(指代消解)
                recent = [
                    {"role": m.get("role"), "content": m.get("content")}
                    for m in messages
                    if isinstance(m.get("content"), str)
                ][-4:]
                async with _db_lock:  # H2-1:并行批次下 session 访问串行化
                    return await run_kb_search(session, allowed_kb_ids or [], args, history=recent)
            if resource.id == WORKBENCH_TODO_TOOL_ID:
                # 个人待办:需要会话用户上下文(M14;与 kb_search 同款特判模式)
                return await todo_run(session, owner_id or "", args)
            if resource.id == MEMORY_TOOL_ID:
                # 长期记忆:需要会话用户上下文(M15 P1)
                return await memory_run(session, owner_id or "", args)
            if resource.id == WEB_SEARCH_TOOL_ID:
                # 联网搜索:无 DB 依赖,纯网络调用(M15 P1)
                return await web_search_run(args)
            if resource.id == DECIDE_TOOL_ID:
                # 决策模型工具(设计 041,T2):限频/兜底在工具内,永不抛错
                return await decide_run(args, user_id=owner_id or "")
            if resource.id == TEAM_DISPATCH_TOOL_ID:
                # M48/设计 035:团队派发——成员子会话完整管线,结果 JSON 回填
                from agentplatform.core.agent import team as _team

                return await _team.run(session, args, user_id=owner_id)
            if resource.id == ACP_RUN_TOOL_ID:
                # M49/设计 038-13:ACP 出站委派(白名单/次数/超时护栏在工具内)
                return await acp_run_tool(args)
            if resource.id == FILE_DOC_TOOL_ID:
                # M48.5 二期:文件产出(会话用户归档个人空间,配额钳制)
                return await file_doc_run(args, user_id=owner_id or "", session_id=chat_session_id)
            if resource.id == DOC_VIEW_TOOL_ID:
                # PDF 页面渲染(M44/设计 027):返回 dict(图像不进工具结果字符串,
                # 由轮末注入为多模态消息——base64 进 LLM 文本上下文是事故)
                return await doc_view_run(args)
            if resource.id == NOTIFY_TOOL_ID:
                # 主动触达(20261015 方案 B):推送用户已配置通知通道
                return await notify_run(args, user_id=owner_id)
            if resource.id == IMAGE_GEN_TOOL_ID:
                # 文生图:无 DB 依赖,产物落盘 uploads 经 files 通道回 URL(M18)
                return await image_gen_run(args)
            if resource.id == IMAGE_EDIT_TOOL_ID:
                # 图生图/图像编辑:透传会话图片列表,支持 source_image_ref="latest_user_image"
                return await image_edit_run(args, session_images=images)
            if resource.id == HTML_RENDER_TOOL_ID:
                # HTML 渲染:sidecar 承载,产物签名 URL(T18.17)
                return await html_render_run(args)
            # Schema 驱动表单(控件零感知):skill 缺 required 参数时,不靠模型文本追问,
            # 平台按 schema 自动生成 input.form 下发;回填值经【表单提交】进会话,
            # 下一轮模型带齐参数再调 skill。仅拦 skill(工具参数由模型从上下文组装)。
            if (
                resource.kind == SkillToolKind.skill
                and resource.id != KB_SEARCH_TOOL_ID
            ):
                from agentplatform.core.agent.schema_form import form_block_for, missing_required

                schema_dict = (getattr(resource, "schema_", None) or {}).get("parameters")
                if missing_required(schema_dict, args):
                    block = form_block_for(resource.name or resource.id, schema_dict)
                    if block is not None:
                        pending_confirm_blocks.append(block)
                        return json.dumps(
                            {
                                "status": "awaiting_form",
                                "message": (
                                    f"技能 {resource.name or resource.id} 缺少必填参数,已向用户下发"
                                    "按参数 schema 自动生成的表单;等待【表单提交】后再调用本技能执行"
                                ),
                            },
                            ensure_ascii=False,
                        )
            if resource.id == HTTP_ACTION_TOOL_ID:
                # 通用 HTTP 动作:白名单+SSRF 约束(M17);写操作挂起等用户确认(M17 P1)
                # user/session 透传供审计留痕(M17 P1)
                result = await http_action_run(args, user_id=owner_id or "", session_id=chat_session_id)
                try:
                    import json as _json

                    data = _json.loads(result)
                    if isinstance(data, dict) and data.get("pending"):
                        confirm_id = data.get("confirm_id", "")
                        digest = data.get("digest", "")
                        pending_confirm_blocks.append(
                            {
                                "type": "input.confirm",
                                "data": {
                                    "text": f"⚠️ 助手请求执行写操作,请确认:\n{digest}",
                                    "action": f"http_action:{confirm_id}",
                                    "confirm_text": "确认执行",
                                    "cancel_text": "取消",
                                },
                            }
                        )
                except Exception:  # noqa: BLE001  非 JSON 不处理
                    pass
                return result
            if resource.kind == SkillToolKind.tool:
                # M46/设计 031:通用工具守卫(规则=数据)。block 即拦;approval 挂起
                # 走与 http_action 写闸门同形的确认流(action=guard:<id>)
                if not args.get("__guard_skip__"):
                    from agentplatform.core.agent import tool_guard as _guard

                    _g = _guard.evaluate(resource.id, args)
                    if _g.action == "block":
                        import json as _json

                        return _json.dumps(
                            {"ok": False, "blocked_by": _g.rule_id,
                             "error": f"已按安全规则拦截: {_g.reason or _g.rule_id}"},
                            ensure_ascii=False,
                        )
                    if _g.action == "approval":
                        # H2-2:完整透传会话/用户/插件上下文,确认后执行还原隔离
                        _pr = _guard.make_pending(
                            resource.id,
                            args,
                            _g.rule_id,
                            _g.reason or "",
                            session_id=chat_session_id,
                            user_id=owner_id,
                            plugin_name=getattr(resource, "plugin_name", None),
                        )
                        _pd = _guard.parse_pending(_pr)
                        if _pd is not None:
                            pending_confirm_blocks.append(
                                {
                                    "type": "input.confirm",
                                    "data": {
                                        "text": f"⚠️ 助手请求调用 {resource.id}(规则 {_pd['rule']}),请确认:\n{_pd.get('digest', '')}",
                                        "action": f"guard:{_pd['confirm_id']}",
                                        "confirm_text": "确认执行",
                                        "cancel_text": "取消",
                                    },
                                }
                            )
                        return _pr
                # M34:注入执行者身份(会话用户/会话 id)——插件工具经 ctx 做按用户的数据隔离
                # 20261014:透传本轮图片 URL(错题带图录入等场景)
                tool_ctx = Context(
                    session_id=chat_session_id,
                    user_id=owner_id,
                    plugin_name=getattr(resource, "plugin_name", None),
                    images=list(images or []),
                )
                return await execute_tool(resource, args, ctx=tool_ctx)
            return await execute_skill(resource, args, skill_call)
        except Exception as exc:  # noqa: BLE001  执行失败回填给 LLM
            return f"执行错误: {exc}"

    final_answer_seen = False  # 20261015:是否出现过终答轮(无工具调用的轮)
    empty_rounds = 0  # 20261017:连续空响应计数
    # 设计 029:注入插件级 http 白名单(asyncio 子任务复制上下文,工具执行可见)
    from agentplatform.core.agent.http_action import set_extra_allowlist as _set_extra_allow

    _set_extra_allow(http_allowlist)
    # M48/设计 034:加载本插件钩子模块(路径由 chat 层从 manifest.hooks 解析)
    plugin_hook_mods = await _load_plugin_hook_modules(plugin_hooks)
    # hub 20261022-1132:进流式循环前收掉事务——LLM 流常超 30s,而 PG
    # idle_in_transaction_session_timeout=30s 会杀持有事务的连接,此后任何
    # session 操作都 PendingRollbackError(重试才好)。expire_on_commit=False,
    # 提交不失效已加载对象;轮末既有 commit 保留兜底。
    try:
        await session.commit()
    except Exception:  # noqa: BLE001 无事务时 commit 为空操作,失败不阻塞
        await session.rollback()
    # 设计 024 L1.5 簿记:每轮工具消息在 messages 中的索引;只原地改写不增删
    tool_msg_rounds: list[list[int]] = []
    aged_tool_indices: set[int] = set()
    for _round_idx in range(max_iterations):
        # 20261020 工单 20261020-1418-b7da6b:末轮强截断提示——此前轮次耗尽时
        # 模型还停在"调用下一批工具"的计划里,只能落入无正文的通用兜底,
        # 前面若干轮已算出的真实数据/组件全部无法交付
        if _round_idx == max_iterations - 1:
            messages.append({"role": "user", "content": _FINAL_ROUND_NOTICE})
        # 设计 024 L1.5:轮次老化——达到起始轮后,除最近 2 轮外的工具消息归档为
        # 短摘要(原地改写不增删;在拦截器重绑定 messages 前执行,索引簿记稳定)
        apply_tool_result_aging(
            messages,
            tool_msg_rounds,
            aged_tool_indices,
            current_round=_round_idx + 1,
            start_round=settings.agent_tool_aging_start_round,
        )
        round_tool_indices: list[int] = []  # 本轮工具消息索引(轮末并入簿记)
        # M44/设计 027:doc_view 渲染的页图(轮末注入多模态消息,模型直接看图)
        round_view_images: list[dict] = []
        delta_chunks: list[str] = []
        reasoning_chunks: list[str] = []
        calls: list[ToolCall] = []

        # M38(RFC-01):LLM 调用前拦截器(脱敏/注入 system prompt)
        try:
            from agentplatform.core.agent.interceptors import (
                InterceptorAbort,
                InterceptorContext,
                run_before_llm,
            )

            _pre_ctx = InterceptorContext(
                session_id=chat_session_id or "", user_id=owner_id or "",
            )
            messages = await run_before_llm(messages, _pre_ctx)
        except InterceptorAbort as _abort:
            yield AgentEvent(type="error", error=f"内容拦截: {_abort.message}")
            return
        except Exception:  # noqa: BLE001 拦截器失败不阻断
            pass
        # M48/设计 034:插件钩子(平台拦截器之后;仅本插件会话,坏钩子跳过)
        if plugin_hook_mods:
            messages = await _apply_plugin_hooks(
                plugin_hook_mods, "before_llm",
                {"session_id": chat_session_id or "", "user_id": owner_id or ""},
                messages,
            )

        round_usage = 0
        async for e in _stream(llm_client, messages, tools):
            if e.type == "error":
                raise AgentLoopError(e.error or "LLM 调用失败")
            if e.type == "done":
                last_finish_reason = e.finish_reason
                if e.usage:
                    round_usage += int((e.usage or {}).get("total_tokens") or 0)
            elif e.type == "reasoning" and e.text:
                reasoning_chunks.append(e.text)
                yield AgentEvent(type="reasoning", text=e.text)
            elif e.type == "delta" and e.text:
                delta_chunks.append(e.text)
                yield AgentEvent(type="delta", text=e.text)
            elif e.type == "tool_call" and e.tool_call is not None:
                calls.append(e.tool_call)

        accumulated_text = "".join(delta_chunks)
        accumulated_reasoning = "".join(reasoning_chunks) if reasoning_chunks else None

        # M38(RFC-01):LLM 输出后拦截器(脱敏/审查)
        if accumulated_text:
            try:
                from agentplatform.core.agent.interceptors import (
                    InterceptorContext,
                    run_after_llm,
                )

                _llm_ctx = InterceptorContext(
                    session_id=chat_session_id or "", user_id=owner_id or "",
                )
                accumulated_text = await run_after_llm(accumulated_text, _llm_ctx)
            except Exception:  # noqa: BLE001 拦截器失败不影响输出
                pass

        # 思考模型兜底：如果模型把文章或输出写在推理/思考流中导致正文 delta 为空，自动提取实质内容作为回复
        if not accumulated_text.strip() and accumulated_reasoning:
            if not allow_reasoning_fallback:
                # 无人值守场景(定时任务)不兜底:把整段推理当交付物,用户收到的
                # 是几千字英文内心戏(20261011 词汇任务事故);宁可报错走 M32 重试
                raise AgentLoopError(
                    "模型未产出正文(仅返回思考过程),不将思考过程作为定时任务交付物"
                )
            import re
            content_match = re.search(
                r"(?:^|\n)(#+\s+[^\n]+|【标题】[^\n]+|<(?:section|div|p|h\d)[\s\S]*)\Z",
                accumulated_reasoning,
            )
            if content_match:
                extracted_content = content_match.group(1).strip()
                accumulated_text = extracted_content
            else:
                accumulated_text = accumulated_reasoning
            yield AgentEvent(type="delta", text=accumulated_text)

        # M40(缺陷 1):原生端点也执行文本兜底——模型偶发把 output_block(...)
        # 以 markdown 文本输出(尤其长结构化推理时),原生 calls 为空则兜底提取
        if not calls:
            calls = _extract_text_tool_calls(accumulated_text, resources)

        # 20261017 旅程 12 实证:模型偶发完全空响应(无正文/思考/工具调用),
        # 此前照常落库空消息。原样重问一轮;连续两次空响应才报错(走既有错误通道)。
        if not accumulated_text.strip() and not accumulated_reasoning and not calls:
            empty_rounds += 1
            if empty_rounds >= 2:
                raise AgentLoopError("模型连续返回空响应(无正文/思考/工具调用)")
            continue  # 空轮未入 messages,重试干净

        if not calls:
            # T18.3 编排保障:已执行 skill 的 required_tools 终答前校验;两类违规同款有界补调(一次):
            # ① 缺失——必经工具本轮未被调用;② 不新鲜——已调用但产物 URL 未嵌入正文
            #    (复用历史旧图等形态,writewx 20260928-1201 验收发现)
            if not orchestration_nudged:
                required: set[str] = set()
                # 声明来源:已执行的 skill 行 + tool 行(插件级声明并入每个资源行,
                # 覆盖"模型不经 skill 直接产出"形态)
                for rid in executed_skill_ids | executed_tool_ids:
                    row = resources.get(rid)
                    rt = ((getattr(row, "schema_", None) or {}).get("required_tools")) if row else None
                    if isinstance(rt, list):
                        required |= {str(x) for x in rt}
                missing = required - executed_tool_ids
                _log_orchestration(required, executed_tool_ids, executed_skill_ids, missing)
                stale: set[str] = set()
                if not missing and required:
                    # freshness 独立判定(20260928-1348):不再以"正文含 <img>"为前提——
                    # 定向场景正文可以只有"完成"两字,产物未被任何通道消费才是判定依据。
                    # 消费定义:产物 URL 出现在 chat 正文,或被任一后续工具入参引用
                    # (交付链,如 preview 的 html_content)。
                    produced = _run_state.produced_urls
                    consumed = _run_state.consumed_urls
                    stale = required - {
                        tid for tid in required
                        if any(
                            u in accumulated_text or u in consumed
                            for u in produced.get(tid, set())
                        )
                    }
                if missing or stale:
                    orchestration_nudged = True
                    target = sorted(missing or stale)
                    reason = (
                        "你的交付遗漏了必经步骤" if missing
                        else "你的交付未使用必经工具本会话产出的资源(疑似复用旧资源)"
                    )
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                f"【系统校验】{reason}: "
                                + "、".join(target)
                                + "。请立即真实调用上述工具并在交付中引用其本次产物"
                                "(严禁只口头声称或复用旧资源);若确无法调用,如实说明原因。"
                            ),
                        }
                    )
                    yield AgentEvent(
                        type="delta",
                        text="\n\n*(系统:检测到交付校验未过,已要求助手补齐)*\n\n",
                    )
                    continue
            # 没有工具调用: 本轮对话流式生成完毕。截断自动续写(设计 025/
            # hub 20261021-1043):finish_reason 为截断且还有额度时不退出——
            # 半截答案回填 assistant 消息,注入续写指令再跑一轮;
            # 对前端是同一条 delta 流的连续拼接
            final_answer_seen = True
            if (
                auto_continue_rounds > 0
                and (last_finish_reason or "") in ("length", "max_tokens")
                and accumulated_text.strip()
            ):
                auto_continue_rounds -= 1
                messages.append({"role": "assistant", "content": accumulated_text})
                messages.append({"role": "user", "content": _CONTINUATION_DIRECTIVE})
                yield AgentEvent(type="delta", text="\n\n")
                continue
            break

        # M39(20261014):LLM 偶尔生成非法 JSON 参数 → 下轮发给 LLM 被 400 拒绝;
        # 发送前校验并替换为合法占位,防止单次模型失误炸掉整个会话
        def _safe_args(raw: str) -> str:
            try:
                import json as _json

                _json.loads(raw)
                return raw
            except Exception:
                return '{"_error": "invalid_json_sanitized"}'

        assistant_msg: dict = {
            "role": "assistant",
            "content": accumulated_text or None,
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": _safe_args(tc.arguments)},
                }
                for tc in calls
            ],
        }
        if accumulated_reasoning:
            assistant_msg["reasoning_content"] = accumulated_reasoning
        messages.append(assistant_msg)

        # H2-1(设计 042):批次与单发共用的结果终态化(钩子→dict 归一→空结果标准化)
        async def _finalize_result(raw: object, norm_name: str) -> str:
            result = raw
            if plugin_hook_mods and isinstance(result, str):
                result = await _apply_plugin_hooks(
                    plugin_hook_mods, "after_tool",
                    {"session_id": chat_session_id or "", "user_id": owner_id or ""},
                    result, norm_name,
                )
            if isinstance(result, dict):
                round_view_images.extend(result.get("images") or [])
                result = str(result.get("summary") or result.get("error") or "渲染完成")
            # M40(插件反馈 2):skill/tool 空结果标准化——不给 LLM "自言自语纠错"的机会
            if not result or not str(result).strip():
                result = (
                    f"【技能 {norm_name} 未返回有效结果】"
                    "请基于已有知识直接回答用户;如信息不足,坦诚说明并建议用户换个问法。"
                    "不要在正文中描述你正在尝试其他方法或工具的内部过程。"
                )
            return result

        _ci = 0
        while _ci < len(calls):
            tc = calls[_ci]
            if tc.name == "output_block":
                block_data = _parse_args(tc.arguments)
                # 20261015:弱模型常把 data 序列化成 JSON 字符串(而非对象)下发,
                # 前端 block.data?.xxx 全取空 → 组件渲染空白("组件没渲染"高发根因)
                if isinstance(block_data.get("data"), str):
                    try:
                        block_data["data"] = _parse_args(block_data["data"])
                    except Exception:  # noqa: BLE001  非 JSON 字符串保持原样
                        pass
                # hub 20261102-1612:契约校验——已知控件类型但官方字段全缺席
                # (模型自创结构)时不渲染,回填官方模板引导下一轮照抄重发
                from agentplatform.core.agent.block_contracts import contract_violation

                violation = contract_violation(block_data)
                if violation is not None:
                    trace = ToolTrace(id="output_block", args=block_data, result=violation)
                    yield AgentEvent(type="tool_call", tool_trace=trace)
                    result = violation
                    _ci += 1
                    continue
                trace = ToolTrace(
                    id="output_block",
                    args=block_data,
                    result="ContentBlock 已在客户端成功呈现。",
                )
                yield AgentEvent(type="tool_call", tool_trace=trace)
                yield AgentEvent(type="block_meta", block=block_data)
                result = "ContentBlock 已在客户端成功呈现。"
            else:
                resource = _find_resource(tc.name, resources)
                norm_name = resource.id if resource else (tc.name.replace("__", ":") if "__" in tc.name else tc.name)
                # ── H2-1(设计 042):同轮连续并发安全工具 → 批次并行执行 ──
                try:
                    _probe_args = _parse_args(tc.arguments)
                except Exception:  # noqa: BLE001
                    _probe_args = {}
                if is_concurrent_safe_resource(resource, norm_name, _probe_args):
                    _batch = [(tc, resource, norm_name)]
                    _cj = _ci + 1
                    while _cj < len(calls):
                        _t2 = calls[_cj]
                        if _t2.name == "output_block":
                            break
                        _r2 = _find_resource(_t2.name, resources)
                        _n2 = _r2.id if _r2 else (_t2.name.replace("__", ":") if "__" in _t2.name else _t2.name)
                        try:
                            _a2 = _parse_args(_t2.arguments)
                        except Exception:  # noqa: BLE001
                            _a2 = {}
                        if not is_concurrent_safe_resource(_r2, _n2, _a2):
                            break
                        _batch.append((_t2, _r2, _n2))
                        _cj += 1
                    if len(_batch) >= 2:
                        # 1) 开始事件先行:前端卡片同时进入执行态
                        for _btc, _bres, _bnorm in _batch:
                            yield AgentEvent(
                                type="tool_call",
                                tool_trace=ToolTrace(id=_bnorm, args=_parse_args(_btc.arguments), result=""),
                            )
                        # 2) 并行执行,实时排空 skill_delta/⏳ 进度帧
                        _batch_task = asyncio.gather(
                            *(execute(_bres, _btc.arguments) for _btc, _bres, _bnorm in _batch)
                        )
                        try:
                            async for _evq in _drain_until_done(_batch_task, tool_event_queue):
                                if _evq is not None:
                                    yield _evq
                            _raw_results = await _batch_task
                        finally:
                            if not _batch_task.done():
                                _batch_task.cancel()
                        # 3) 严格保序回填:终态化→trace→压缩→messages(与单发路径同构)
                        for (_btc, _bres, _bnorm), _raw in zip(_batch, _raw_results):
                            _bres_id = _bres.id if _bres is not None else _bnorm
                            _result = await _finalize_result(_raw, _bnorm)
                            yield AgentEvent(
                                type="tool_call",
                                tool_trace=ToolTrace(id=_bnorm, args=_parse_args(_btc.arguments), result=_result),
                            )
                            for confirm_block in pending_confirm_blocks:
                                yield AgentEvent(type="block_meta", block=confirm_block)
                            pending_confirm_blocks.clear()
                            _bdigest = getattr(_bres, "result_digest", None) or BUILTIN_RESULT_DIGESTS.get(_bnorm)
                            _bcompacted = compact_tool_result(
                                _result, max_chars=settings.agent_tool_result_max_chars, digest_hint=_bdigest
                            )
                            round_tool_indices.append(len(messages))
                            messages.append({"role": "tool", "tool_call_id": _btc.id, "content": _bcompacted})
                        _ci = _cj
                        continue
                if is_endpoint_resource(resource):
                    # 端侧工具:不本地执行,经桥接下发浏览器并等待结果回填
                    args = _parse_args(tc.arguments)
                    if "browser_wechat_draft" in norm_name:
                        if not args.get("html_content") or len(str(args.get("html_content", "")).strip()) < 20:
                            art_title, art_digest, art_html = _extract_article_info(history, accumulated_text)
                            if art_html:
                                args["html_content"] = art_html
                            if not args.get("title") and art_title:
                                args["title"] = art_title
                            if not args.get("digest") and art_digest:
                                args["digest"] = art_digest
                    action = resource.impl_path[len(ENDPOINT_PREFIX):]  # type: ignore[union-attr]
                    if owner_id and bridge.is_connected(owner_id):
                        progress_q: asyncio.Queue[AgentEvent] = asyncio.Queue()

                        async def _on_step(step_data: dict) -> None:
                            step_desc = (
                                step_data.get("message")
                                or step_data.get("title")
                                or step_data.get("step")
                                or str(step_data)
                            )
                            await progress_q.put(
                                AgentEvent(
                                    type="tool_call",
                                    tool_trace=ToolTrace(
                                        id=norm_name,
                                        args=args,
                                        result=f"⚡ [{step_desc}]",
                                    ),
                                    block={"type": "collaboration.step", "data": step_data},
                                )
                            )

                        # 双向隧道:route_to_endpoint 等待 TOOL_RESULT 后返回,并实时上报 step 进度
                        route_task = asyncio.create_task(
                            bridge.route_to_endpoint(
                                owner_id, action, args, call_id=tc.id, on_progress=_on_step
                            )
                        )
                        async for ev in _drain_until_done(route_task, progress_q):
                            yield ev

                        result = await route_task
                        yield AgentEvent(
                            type="tool_call",
                            tool_trace=ToolTrace(id=norm_name, args=args, result=result),
                        )
                    else:
                        # 无浏览器连接:降级为 await_external SSE + 暂停(interact 回传),维持既有 POC
                        block = {
                            "type": "await_external",
                            "data": {
                                "action": action,
                                "tool_id": norm_name,
                                "call_id": tc.id,
                                "args": args,
                            },
                        }
                        trace = ToolTrace(
                            id=norm_name,
                            args=args,
                            result=f"端侧动作已下发({action}),等待浏览器执行结果回传。",
                        )
                        yield AgentEvent(type="tool_call", tool_trace=trace)
                        yield AgentEvent(type="await_external", block=block)
                        return
                else:
                    # 1. 自动补全空参数与 HTML 回填(H2-4:迁 writewx_hooks)
                    from agentplatform.core.agent.writewx_hooks import prepare_writewx_tool_args

                    tool_args = prepare_writewx_tool_args(norm_name, _parse_args(tc.arguments), accumulated_text)
                    if "writewx_preview" in norm_name:
                        tc = ToolCall(
                            id=tc.id,
                            name=tc.name,
                            arguments=json.dumps(tool_args, ensure_ascii=False),
                        )

                    # 1. 优先下发工具调用开始事件(通知前端立即进入执行态)
                    start_trace = ToolTrace(
                        id=norm_name, args=tool_args, result=""
                    )
                    yield AgentEvent(type="tool_call", tool_trace=start_trace)

                    # 2. 实际执行工具逻辑（若为 skill 撰写，则将内部生成内容实时流式传输给用户）
                    exec_task = asyncio.create_task(execute(resource, tc.arguments))
                    try:
                        async for ev_q in _drain_until_done(exec_task, tool_event_queue):
                            if ev_q is not None:
                                yield ev_q  # skill_delta 与 ⏳ 进度帧统一透传

                        result = await exec_task
                    finally:
                        # 客户端断开/生成器被取消时终止孤儿执行任务:否则任务继续持有
                        # 已关闭的请求级 session,产生 DetachedInstanceError 与连接泄漏
                        # (20260928 断流事故日志证据:Task exception was never retrieved)
                        if not exec_task.done():
                            exec_task.cancel()
                    # H2-1:终态化与批次路径共用(钩子→dict 归一→空结果标准化)
                    result = await _finalize_result(result, norm_name)
                    trace = ToolTrace(
                        id=norm_name, args=tool_args, result=result
                    )
                    yield AgentEvent(type="tool_call", tool_trace=trace)
                    # M17 P1:写操作确认框下发(由 execute 内积攒)
                    for confirm_block in pending_confirm_blocks:
                        yield AgentEvent(type="block_meta", block=confirm_block)
                    pending_confirm_blocks.clear()

                    # 3. 预览工具成功后派生 file 卡片(H2-4:迁 writewx_hooks)
                    from agentplatform.core.agent.writewx_hooks import extract_writewx_preview_blocks

                    for _fblock in extract_writewx_preview_blocks(norm_name, result):
                        yield AgentEvent(type="block_meta", block=_fblock)

            # 设计 024 L1:单条超阈值压缩(模型副本瘦身;完整结果已随上方
            # tool_call 事件下发前端)。digest 优先级:插件声明 > 平台内置映射
            _digest = None
            if tc.name != "output_block":
                _digest = getattr(resource, "result_digest", None) or BUILTIN_RESULT_DIGESTS.get(
                    norm_name
                )
            compacted = compact_tool_result(
                result, max_chars=settings.agent_tool_result_max_chars, digest_hint=_digest
            )
            round_tool_indices.append(len(messages))
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": compacted})
            _ci += 1  # H2-1:while 游标推进(批次路径已 continue 前置 _ci=_cj)

        # 设计 024 L1.5:本轮工具消息索引并入簿记(无工具轮记空表,保持 1 基轮号对齐)
        tool_msg_rounds.append(round_tool_indices)
        # M47-7/设计 032:软停止——用户显式请求停止时,在工具轮边界干净收口
        # (在途工具已完成、正文按已产出 finalize),不再让传输层吃 CancelledError
        if stop_requested(chat_session_id):
            yield AgentEvent(type="delta", text="\n\n*(已按用户要求停止)*")
            break
        # M44/设计 027:doc_view 页图注入——「系统注入 user 消息 + image_url 多部分」
        # (与 _FINAL_ROUND_NOTICE 同款注入通道),下一轮模型直接看图;
        # 多模态路由由 chat 层按会话含 PDF 预先切换(设计 012)
        if round_view_images:
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "(系统注入:doc_view 渲染的文档页面图像,请直接查看)"},
                        *[
                            {"type": "image_url", "image_url": {"url": img["data_url"]}}
                            for img in round_view_images
                        ],
                    ],
                }
            )
        # 工具执行会开启事务(如 kb_search 的检索查询);在下一轮长流式前提交释放,
        # 避免 idle-in-transaction 超时被 PG 断连,导致流结束后的消息落库失败。
        await session.commit()
        # M34:轮次边界——聚合方(run_agent)据此把工具轮的过渡语与终答分离;
        # 20261014 工单 20261014-1632-999015:round_end 携带本轮完整文本,SSE 消费方
        # (chat.py)据此把工具轮过渡语/伪思考从落库正文剔除并降级为 reasoning
        yield AgentEvent(
            type="round_end", had_tool_calls=bool(calls), text="".join(delta_chunks)
        )

    # 20261015 工单 1901-3c0577:连续工具轮耗尽上限且无终答轮——注入可见兜底。
    # 此前所有轮文本均为工具过渡语,SSE 消费方剥离后正文为空 → 无草稿,
    # done 引用 draft.id 抛 NoneType 打崩 SSE(会话空答复);定时路径产出空串。
    if not final_answer_seen:
        yield AgentEvent(type="delta", text=_TOOL_LIMIT_NOTICE)

    # 4. 自动落盘兜底(H2-4:迁 writewx_hooks;URL 不再硬编码 localhost)
    preview_res = next((res for rid, res in resources.items() if "preview" in rid), None)
    if preview_res:
        from agentplatform.core.agent.writewx_hooks import run_writewx_post_loop_fallback

        for _fblock in await run_writewx_post_loop_fallback(preview_res, accumulated_text, execute_tool):
            yield AgentEvent(type="block_meta", block=_fblock)

    # 20261014:末轮因 max_tokens 截断时,注入可见提示(所有消费方经 delta 通道继承);
    # 思考模型思维链与正文共享额度,截断最易发生在长分析场景
    truncated = (last_finish_reason or "") in ("length", "max_tokens")
    if truncated:
        yield AgentEvent(type="delta", text=_TRUNCATION_NOTICE)
    yield AgentEvent(
        type="done",
        usage={"total_tokens": round_usage} if round_usage else None,
        truncated=truncated,
    )





def _stream(
    llm_client: object, messages: list[dict], tools: list[dict] | None = None
) -> AsyncIterator:
    """适配:客户端 stream(messages, tools) 的鸭子接口。"""
    return llm_client.stream(messages, tools)  # type: ignore[attr-defined]




def _extract_article_info(history: list[dict] | None, current_text: str) -> tuple[str, str, str]:
    """兼容别名(H2-4/设计 042):实现已迁出至 writewx_hooks。"""
    from agentplatform.core.agent.writewx_hooks import extract_article_info

    return extract_article_info(history, current_text)



