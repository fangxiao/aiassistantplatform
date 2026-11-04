# 设计 042 · Harness v2：面向更广泛终端用户群体的执行底座升级

- 版本：v1.0 · 2026-11-04
- 阶段：阶段 2 · 技术设计（供研发直接按规格开发与验收）
- 关联决策：[ADR 0015](../adr/0015-harness-v2-concurrency-hitl-progress.md)
- 关联前序：[设计 016（Harness 加固）](016-harness-robustness.md)、[设计 031（通用工具守卫）](031-tool-guard.md)、[设计 034（插件钩子）](034-plugin-hooks.md)、[设计 035（团队派发）](035-team-dispatch.md)

---

## 1. 背景与目标

对标 Claude Agent SDK（Claude Code SDK），本平台底层 Harness 在多租户治理、22 种富交互组件契约自愈、L1/L1.5/L2 上下文卸载以及弱模型兜底上已有扎实积累；但在走向**更广泛的终端业务用户群体**时，仍需解决以下四个核心体验与稳定性问题：

1. **H2-1 同轮多工具并发调度（降低多源检索与计算等待耗时）**
2. **H2-2 HITL 审批与跨请求无缝续跑闭环（解决点确认后丢失上下文与不续跑问题）**
3. **H2-3 长任务统一实时进度通道（消除 `team_dispatch` / `acp_run` / 耗时插件工具执行期黑盒等待）**
4. **H2-4 单工具统一超时护栏与内核去业务硬编码（防慢工具卡死整轮 + 抽离 `writewx` 特判）**

**设计铁律**：
- 保持既有 SDK 签名、SSE 事件格式与数据库表结构零破坏性变更；
- 所有改动必须通过 `.venv/bin/python -m pytest agentplatform/tests -q` 全绿与 `web/` 下 `npx tsc --noEmit` 零错。

---

## 2. 架构总览

```
┌─ 前端交互层 (web/app/page.tsx, web/app/a/[token]/page.tsx)
│    ├─ tool_call 事件按 id/name 原位更新卡片（承接 ⏳ 实时进度帧）
│    └─ guard:* / http_action:* 确认后自动触发 POST /chat/sessions/{sid}/continue
├─ API 与交互层 (api/chat.py, core/interact/service.py)
│    ├─ _checkpointed_agent_sse：is_progress=True 仅推 SSE，不刷 DB 检查点
│    ├─ handle_interaction：还原完整 Context 执行工具 → 先落回执再落含结果的 user 回填
│    └─ continue_after_interaction：精确提取末尾 user 回填，保留全量 prior_history
├─ 编排内核层 (core/agent/loop.py, core/agent/writewx_hooks.py)
│    ├─ 同轮连续 concurrent_safe 工具批次识别 → 先发开始态 → asyncio.gather 并行执行 → 保序回填
│    ├─ execute() 注入 ContextVar 进度回调 + asyncio.wait_for(timeout=agent_tool_timeout_s)
│    └─ writewx 专属参数回填与落盘逻辑解耦至 core/agent/writewx_hooks.py
└─ 工具与 SDK 层 (sdk/base.py, core/agent/tool_guard.py, team.py, acp_run.py)
     ├─ Context.report_progress(msg) / report_progress(msg) 统一进度上报
     ├─ tool_guard / http_action 挂起池携带 session_id/user_id 并支持磁盘持久化恢复
     └─ team_dispatch（子会话流进度）与 acp_run（按行流式进度）接入实时进度上报
```

---

## 3. 详细设计规格

### 3.1 H2-1 · 同轮只读与声明安全工具并发调度

#### 3.1.1 现状问题
`agentplatform/core/agent/loop.py:906` 采用 `for tc in calls:` 逐个串行 `await`。当模型在同一轮发起多个只读检索（如同时查多个知识库词条、或 `kb_search` + `web_search` + `decide`）时，总耗时为各工具耗时之和。

#### 3.1.2 并发准入判定（`is_concurrent_safe_resource`）
在 `agentplatform/core/agent/loop.py` 中新增常量与判定函数：

```python
BUILTIN_CONCURRENT_SAFE_TOOLS = frozenset({
    KB_SEARCH_TOOL_ID,
    WEB_SEARCH_TOOL_ID,
    DECIDE_TOOL_ID,
    DOC_VIEW_TOOL_ID,
})

def is_concurrent_safe_resource(resource: SkillTool | None, norm_name: str, args: dict) -> bool:
    """判断工具调用是否允许同轮并行执行(内置白名单 + 插件声明制,且不命中安全拦截/审批闸门)。"""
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
    if not args.get("__guard_skip__"):
        from agentplatform.core.agent import tool_guard as _guard

        if _guard.evaluate(resource.id, args).action in ("block", "approval"):
            return False
    return True
```

#### 3.1.3 批次并发执行与数据库会话锁
1. **SQLAlchemy `AsyncSession` 并发保护**：
   同一请求级 `session: AsyncSession` 不可被多个协程同时调用。在 `stream_agent` 内初始化 `_db_lock = asyncio.Lock()`，凡涉及 `session` 的操作（`run_kb_search`、`bump_use_count`、`register_tool_artifact`）统一包裹 `async with _db_lock:`。
2. **连续批次并发与保序回填**：
   - 在遍历 `calls` 时，若当前工具满足 `is_concurrent_safe_resource`，向后扫描连续满足条件的工具组成 `batch_items`；
   - **步骤 1（开始事件先行）**：按序为 `batch_items` 中所有工具 `yield AgentEvent(type="tool_call", tool_trace=ToolTrace(id=bnorm, args=bargs, result=""))`，让前端卡片同时进入旋转执行态；
   - **步骤 2（并行执行与实时进度排空）**：通过 `asyncio.gather` 并发运行所有子任务，外层通过 `_drain_until_done(batch_task, tool_event_queue)` 实时消费并下发进度事件；
   - **步骤 3（严格保序回填）**：`zip(batch_items, raw_results)` 按原始顺序执行 `after_tool` 插件钩子、产出终态 `ToolTrace` 事件、压缩结果并追加 `{"role": "tool", "tool_call_id": btc.id, "content": compacted}` 到 `messages`。

---

### 3.2 H2-2 · HITL 审批与跨请求无缝续跑闭环

#### 3.2.1 现状根因分析（4 处断链点）
1. **断链点 1（错误导入与 Context 丢失）**：
   `agentplatform/core/agent/tool_guard.py:196` 在 `confirm_and_run` 中写了 `from agentplatform.core.agent.context import Context`（该模块并无 `Context` 类，真实位置为 `agentplatform.sdk.base.Context`），且第 209 行传入 `ctx=Context(session_id=None, user_id=None)`，导致依赖 `ctx.user_id` / `ctx.session_id` 的工具在审批通过后执行失败或丢失用户隔离。
2. **断链点 2（测试与同请求事务不可见）**：
   `tool_guard.py:203` 固定使用 `async with SessionLocal() as db:` 新开连接查询工具，未优先复用 `handle_interaction` 传入的 `session`。
3. **断链点 3（`handle_interaction` 消息落库顺序颠倒且未注入工具产出）**：
   - `agentplatform/core/interact/service.py:70` 对 `guard:` 仅保存了 `"【工具审批】guard:xxx: 确认"`，**未包含工具执行后的返回值 `outcome`**；对 `http_action:`（第 74-94 行）甚至**完全未调用 `save_user_message`**；
   - 第 143 行在函数末尾执行 `await save_assistant_message(session, session_id, response_blocks)`，导致会话历史表的最后一条消息是 `assistant` 而非 `user`；
   - 当调用 `POST /chat/sessions/{sid}/continue`（`api/chat.py:910`）时，`agent_stream_for_session(..., save_input=False)` 内部执行 `prior = history[:-1]`，误把最后一条 `assistant` 回执消息截掉，而把 `user` 消息重复留在 `prior` 和 `user_message` 中。
4. **断链点 4（前端未对 `guard:*` / `http_action:*` 触发续跑）**：
   `web/app/page.tsx:567` 仅判断 `const isConfirm = action === "input.confirm" || action.endsWith("confirm");`，而守卫与 HTTP 写确认的 `action` 形如 `"guard:<confirm_id>"` 和 `"http_action:<confirm_id>"`，导致点击确认后前端不调用 `continueChat`。

#### 3.2.2 修复方案
1. **`agentplatform/core/agent/tool_guard.py`**：
   - `make_pending` 签名扩展关键字参数：
     ```python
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
     ```
   - 新增 `_save_pending_store()` 与 `_load_pending_entry(confirm_id)`，将 `_PENDING` 同步落盘至 `~/.agentplatform/security/pending_approvals.json`（容忍重启与多 Worker）；
   - `confirm_and_run` 签名扩展为：
     ```python
     async def confirm_and_run(
         confirm_id: str,
         approved: bool,
         *,
         session_id: str | None = None,
         user_id: str | None = None,
         db: AsyncSession | None = None,
     ) -> str:
     ```
     修正导入为 `from agentplatform.sdk.base import Context`，优先复用传入的 `db`，并构造完整的 `Context(session_id=..., user_id=..., plugin_name=...)` 传入 `execute_tool`。
   - 在 `loop.py:647` 调用 `_guard.make_pending` 时透传 `session_id=chat_session_id, user_id=owner_id, plugin_name=getattr(resource, "plugin_name", None)`。
2. **`agentplatform/core/agent/http_action.py`**：
   - `_PENDING[confirm_id]` 增加记录 `"user_id": user_id, "session_id": session_id, "extra_allow": list(_ctx_extra_allow.get())`；
   - `confirm_and_run` 执行前恢复 `_ctx_extra_allow`、`_ctx_user`、`_ctx_session`；
   - `loop.py:609` 调用 `http_action_run` 时透传 `session_id=chat_session_id`。
3. **`agentplatform/core/interact/service.py`**：
   - 在 `guard:` 与 `http_action:` 分支中，将工具真实执行产出（截断至 4000 字符）拼入 `user_feedback_text`：
     - 批准成功：`f"【工具审批】{action}: 确认执行成功,工具返回结果如下,请基于该结果继续完成回答:\n{str(outcome)[:4000]}"`
     - 用户取消：`f"【工具审批】{action}: 取消(用户拒绝了该工具调用,请勿继续执行该操作并向用户说明)"`
     - 执行报错：`f"【工具审批】{action}: 确认执行,但工具执行失败: {err_msg}"`
   - **调整落库顺序**：先执行 `save_assistant_message(session, session_id, response_blocks)`（保存 UI 回执卡片），再执行 `save_user_message(session, session_id, user_feedback_text)`（并将 `u_msg.created_at` 后移 `1ms`），确保 `build_history` 末尾恒为该条 `user` 回填消息。
4. **`agentplatform/api/chat.py`（`continue_after_interaction`）**：
   - 改为先调 `history = await build_history(session, sid)`，从后往前定位最后一条 `role == "user"` 的消息索引 `last_user_idx`，将其 `content` 作为 `user_message`，其余条目作为 `prior_history` 显式传入 `agent_stream_for_session(session, sid, content, save_input=False, prior_history=prior)`。
5. **前端 `web/app/page.tsx` 与 `web/app/a/[token]/page.tsx`**：
   - 扩展 `isConfirm` 判定：
     ```ts
     const isConfirm =
       action === "input.confirm" ||
       action.endsWith("confirm") ||
       action.startsWith("guard:") ||
       action.startsWith("http_action:");
     ```
   - 在白牌分享页 `web/app/a/[token]/page.tsx` 的 `handleInteract` 中补齐与主站一致的 `/continue` 自动续跑流消费逻辑。

---

### 3.3 H2-3 · 长任务统一实时进度通道

#### 3.3.1 SDK 与 ContextVar 接口（`agentplatform/sdk/base.py`）
1. 新增模块级 `ContextVar` 与辅助函数：
   ```python
   _ctx_progress_cb: contextvars.ContextVar[Callable[[str], Any] | None] = contextvars.ContextVar(
       "tool_progress_cb", default=None
   )

   def set_progress_callback(cb: Callable[[str], Any] | None) -> contextvars.Token: ...
   def reset_progress_callback(token: contextvars.Token) -> None: ...
   async def report_progress(message: str) -> None: ...
   ```
2. `Context` 数据类新增字段与方法：
   ```python
   on_progress: Callable[[str], Awaitable[None] | None] | None = None

   async def report_progress(self, message: str) -> None:
       """插件工具内上报实时进度(如: await ctx.report_progress("正在解析第 3 页…"))。"""
   ```

#### 3.3.2 事件流与 SSE 对接（`loop.py` & `api/chat.py`）
1. `AgentEvent` 新增字段 `is_progress: bool = False`；
2. `run_agent` 在聚合 `traces` 时过滤进度帧：`if ev.tool_trace.result != "" and not ev.is_progress:`；
3. `loop.py` 中将原 `skill_delta_queue: asyncio.Queue[str | None]` 升级为统一的 `tool_event_queue: asyncio.Queue[AgentEvent | None]`：
   - `skill_call` 推入 `AgentEvent(type="skill_delta", text=...)`；
   - `execute` 在调用 `_execute_inner` 前通过 `set_progress_callback` 注入回调，将 `report_progress(msg)` 转换为：
     ```python
     AgentEvent(
         type="tool_call",
         tool_trace=ToolTrace(id=trace_id, args=parsed_for_trace, result=f"⏳ {msg}"),
         is_progress=True,
     )
     ```
   - `api/chat.py::_checkpointed_agent_sse` 处理 `ev.type == "tool_call"` 时，若 `ev.is_progress` 为 `True`，仅下发 `yield sse("tool_call", ...)`，跳过 `_flush()` 与 `session.commit()`。

#### 3.3.3 内置长耗时工具接入
1. **`agentplatform/core/agent/team.py`（团队派发）**：
   - 派发前上报：`await report_progress(f"正在派发任务给成员助手 {target}…")`；
   - 消费成员子会话 `agent_stream_for_session` 时：
     - 遇到 `ev.type == "tool_call"` 上报：`await report_progress(f"[{target}] 调用工具 {ev.tool_trace.id}")`；
     - 遇到 `ev.type == "delta"` 每累计 80 字上报：`await report_progress(f"[{target}] 正在生成回复 ({cur_len} 字)…")`。
2. **`agentplatform/core/agent/acp_run.py`（外部编码智能体委派）**：
   - 启动前上报：`await report_progress(f"正在启动 {runner} 执行任务…")`；
   - 若子进程 `getattr(proc, "stdout", None)` 具备 `readline` 方法，按行异步读取并调用 `await report_progress(f"[{runner} #{line_count}] {snippet[:80]}")`；若为无 `stdout` 的测试桩对象（如 `test_tool_guard.py` 中的 `_Proc`），则平滑回退至 `await proc.communicate()`。

---

### 3.4 H2-4 · 单工具统一超时护栏与 `writewx` 特判剥离

#### 3.4.1 单工具执行超时护栏
1. `agentplatform/config.py` 的 `Settings` 新增配置项：
   ```python
   # 单工具执行超时护栏(秒;0 = 不限时):防单个慢工具或死锁卡死整轮会话
   agent_tool_timeout_s: int = 120
   ```
2. `agentplatform/core/agent/loop.py::execute` 在调用 `_execute_inner` 时包裹 `asyncio.wait_for`：
   - 普通工具超时取 `settings.agent_tool_timeout_s`；`tool:acp_run` 取 `max(settings.agent_tool_timeout_s, settings.acp_run_timeout_s + 5)`；
   - 捕获 `asyncio.TimeoutError` 后返回字符串 `f"执行错误: 工具 {trace_id} 执行超时({eff_timeout}s)"`（不抛未捕获异常打崩 SSE 流，交由模型自纠或向用户说明）。

#### 3.4.2 `writewx` 特判抽离至 `agentplatform/core/agent/writewx_hooks.py`
新建 `agentplatform/core/agent/writewx_hooks.py`，将原 `loop.py` 中的 4 处硬编码迁入：
1. `extract_article_info(history, current_text) -> tuple[str, str, str]`（在 `loop.py` 中保留同名导入别名 `_extract_article_info` 以兼容外部引用）；
2. `prepare_writewx_tool_args(norm_name, tool_args, history, accumulated_text) -> tuple[dict, bool]`：负责 `browser_wechat_draft` 与 `writewx_preview` 缺省 HTML/标题回填；
3. `extract_writewx_preview_blocks(norm_name, result) -> list[dict]`：负责 `writewx_preview` 执行成功后派生 `file` ContentBlock；
4. `run_writewx_post_loop_fallback(resources, accumulated_text) -> list[dict]`：负责末轮未调工具但正文含 HTML 时的自动落盘，并将原 `loop.py:1179` 硬编码的 `http://localhost:8000/api/files/raw?path=...` 修正为读取 `settings.public_api_base`（未配时使用相对路径 `/api/files/raw?path=...`）。

---

## 4. 改动文件清单（供研发逐文件核对）

| 序号 | 文件路径 | 改动性质 | 核心改动点摘要 |
| :--- | :--- | :--- | :--- |
| 1 | `agentplatform/config.py` | 修改 | 新增 `agent_tool_timeout_s: int = 120` |
| 2 | `agentplatform/sdk/base.py` | 修改 | 新增 `set_progress_callback`、`reset_progress_callback`、`report_progress` 及 `Context.on_progress` / `Context.report_progress` |
| 3 | `agentplatform/core/agent/writewx_hooks.py` | **新增** | 抽离 `writewx_preview` / `browser_wechat_draft` 参数回填、预览卡片生成与末轮自动落盘逻辑 |
| 4 | `agentplatform/core/agent/loop.py` | 修改 | 接入同轮并发批次调度、`_db_lock`、统一进度队列 `tool_event_queue`、单工具超时护栏、调用 `writewx_hooks` |
| 5 | `agentplatform/core/agent/tool_guard.py` | 修改 | 修复 `Context` 导入；`make_pending` 记录会话/用户身份并落盘；`confirm_and_run` 支持传入 `db` 并还原完整 `Context` |
| 6 | `agentplatform/core/agent/http_action.py` | 修改 | `_PENDING` 保存 `user_id`/`session_id`/`extra_allow`，`confirm_and_run` 执行前还原上下文 |
| 7 | `agentplatform/core/interact/service.py` | 修改 | `guard:` / `http_action:` 将工具执行结果写入 `user_feedback_text`；调整落库顺序为先 `assistant` 回执后 `user` 回填 |
| 8 | `agentplatform/api/chat.py` | 修改 | `is_progress=True` 跳过 DB flush；`continue_after_interaction` 精确拆分最后一条 `user` 回填与 `prior_history` |
| 9 | `agentplatform/core/agent/team.py` | 修改 | 在成员子会话派发、成员工具调用、成员流式输出时调用 `report_progress` |
| 10 | `agentplatform/core/agent/acp_run.py` | 修改 | 启动及按行读取 `stdout.readline` 时调用 `report_progress`（兼容无 `stdout` 测试桩） |
| 11 | `web/app/page.tsx` | 修改 | `isConfirm` 增加 `action.startsWith("guard:") \|\| action.startsWith("http_action:")` |
| 12 | `web/app/a/[token]/page.tsx` | 修改 | `tool_call` 事件支持按 `id`/`name` 原位更新；`handleInteract` 补齐确认/表单后自动调用 `/continue` |
| 13 | `agentplatform/tests/test_harness_upgrades.py` | **新增** | 覆盖并发执行与保序、HITL 审批 Context 还原与历史回填、实时进度流、单工具超时与 `writewx_hooks` 的专项单测 |

---

## 5. 验收标准与测试矩阵

研发完成后须新建 `agentplatform/tests/test_harness_upgrades.py` 并通过以下全部验收项：

- **A1（同轮并发与保序）**：注册两个声明 `concurrent_safe: true`、各耗时 `0.15s` 的工具，模型单轮同时调用两者；总耗时须 `< 0.27s`（证明并行而非 `0.30s+` 串行），且回填 `messages` 与 `result.tool_traces` 顺序与 `calls` 严格一致。
- **A2（HITL 审批 Context 还原与续跑就绪）**：配置 `tool_guard` 的 `approval` 规则拦截 `tool:ctx_capture`，触发挂起后调用 `handle_interaction(action="guard:<id>", value={"confirmed": True})`；验证工具真实执行时拿到了正确的 `session_id` 与 `user_id`，且 `build_history` 最后一条消息为 `role == "user"` 并包含工具返回的 JSON 结果。
- **A3（长任务实时进度流）**：工具内调用两次 `await report_progress(...)`，`stream_agent` 实时产出两条 `is_progress=True` 的 `tool_call` 事件（含 `⏳` 前缀），而 `run_agent` 聚合结果的 `tool_traces` 仅保留 1 条终态结果（不污染存量调用方）。
- **A4（单工具超时隔离）**：设置 `settings.agent_tool_timeout_s = 0.05`，调用 sleep `5s` 的慢工具，`run_agent` 在 `0.1s` 内正常返回且 `tool_traces[0].result` 包含 `"执行超时"`，会话不挂死。
- **A5（全量回归门禁）**：
  - `.venv/bin/python -m pytest agentplatform/tests -q` 全绿；
  - `cd web && npx tsc --noEmit` 零错误。
