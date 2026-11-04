# ADR 0015 · Harness v2：同轮只读工具并发、HITL 跨请求续跑闭环与统一实时进度通道

- 状态：已采纳（2026-11-04）
- 关联设计：`docs/design/042-harness-v2-user-experience.md`
- 关联前序：ADR 0002（Agent Loop）、ADR 0009（断线检查点与续跑）、设计 016（Harness 加固）、设计 031（通用工具守卫）

---

## 1. 背景与问题

随着平台面向更广泛的终端业务用户群体开放，当前底层 Harness（`core/agent/loop.py` 及周边交互链路）在对标 Claude Agent SDK 时暴露出四项直接影响终端用户体验与内核可维护性的短板：

1. **同轮多工具纯串行耗时长**：`loop.py:906` 对模型单轮并发生成的多个 `tool_calls` 逐个 `await` 串行执行。当模型同轮发起多个 `kb_search`、`web_search` 或无副作用计算工具时，端到端耗时呈线性累加。
2. **HITL 审批确认后断链且丢失上下文**：
   - `tool_guard.py:196` 在 `confirm_and_run` 中导入了不存在的 `from agentplatform.core.agent.context import Context`（实际位于 `agentplatform.sdk.base`），且传入 `Context(session_id=None, user_id=None)` 丢失了会话与用户身份；
   - `core/interact/service.py:49-94` 处理 `guard:` 与 `http_action:` 审批后，先写 `save_user_message`（且未附带工具真实执行结果）再写 `save_assistant_message`（回执卡片），导致会话历史末尾变成 `assistant` 消息；
   - `api/chat.py:910` 的 `/continue` 端点调用 `agent_stream_for_session(..., save_input=False)` 时，`chat/service.py:248` 执行 `prior = history[:-1]` 误将末尾的 `assistant` 回执截掉，且前端 `web/app/page.tsx:567` 的 `isConfirm` 未匹配 `guard:*` / `http_action:*`，导致用户点击确认后既未携带工具真实产出、也未自动触发模型续跑。
3. **长耗时工具执行期黑盒静默**：`team_dispatch`（成员子会话）、`acp_run`（外部 Claude Code 委派）及耗时插件工具在执行期间无统一进度上报机制，前端工具卡片长时间停留在空白等待态。
4. **单工具缺乏统一超时护栏 & 领域特判污染内核**：`loop.py` 未对普通工具执行施加统一 `asyncio.wait_for` 超时保护；且 `loop.py:940-1255` 内嵌了大量 `writewx_preview` / `browser_wechat_draft` 的正则回填与硬编码 `http://localhost:8000` 逻辑。

## 2. 决策

### 2.1 同轮工具并发策略：内置只读白名单 + 插件 `concurrent_safe` 声明制
- **不采用无差别全量并发**（写工具、端侧 `endpoint:` 工具、需 HITL 审批工具存在顺序依赖或副作用）。
- **采用「内置白名单 + 插件声明制」**：
  - 内置默认并发安全集合：`tool:kb_search`、`tool:web_search`、`tool:decide`、`tool:doc_view`；
  - 插件工具可通过 `schema.concurrent_safe: true` 显式声明；
  - 凡命中 `tool_guard` 的 `block` / `approval` 规则、或属于 `output_block` / `endpoint:` / `tool:http_request` 的调用一律不进入并发批次；
  - 同一轮内连续的并发安全工具组成批次，先统一发出开始态 `ToolTrace(result="")`，再经 `asyncio.gather` 并行执行，最后严格按原始 `calls` 顺序回填 `messages`。
  - **数据库会话并发保护**：SQLAlchemy `AsyncSession` 不支持同实例并发协程操作，loop 内对共享 `session` 的操作（`run_kb_search`、`bump_use_count`、`register_tool_artifact`）统一加会话级 `asyncio.Lock` 串行化访问，网络 I/O 与计算完全并行。

### 2.2 HITL 续跑架构：跨请求持久化挂起 + `/continue` 自动续跑闭环
- **不采用同连接 SSE 协程长阻塞（Claude SDK 本地 CLI `canUseTool` 模式）**：Web 多租户场景下用户可能在审批前刷新页面、跨标签页或耗时数分钟思考，保持 HTTP 流悬挂易被网关掐断。
- **修补并闭环「跨请求 `interact` + `/continue`」管线**：
  1. `tool_guard.make_pending` 与 `http_action` 挂起时完整记录 `session_id`、`user_id`、`plugin_name`（并落盘 `~/.agentplatform/security/pending_approvals.json` 防重启/多进程丢失）；
  2. `confirm_and_run` 接收 `db` 会话并完整还原 `Context(session_id, user_id, plugin_name)`；
  3. `handle_interaction` 先落 `assistant` 回执卡片，再落包含**工具真实执行结果**的 `user` 回填消息（时间戳后移 1ms 确保位居历史最末）；
  4. `api/chat.py::continue_after_interaction` 精确提取历史中最后一条 `user` 消息作为当前轮输入，其余消息全量作为 `prior_history` 传入，不丢弃任何消息；
  5. 前端 `web/app/page.tsx` 与 `web/app/a/[token]/page.tsx` 对 `guard:*` 和 `http_action:*` 自动触发 `/continue` 流式续跑。

### 2.3 长任务实时进度通道：`Context.report_progress` + `AgentEvent(is_progress=True)`
- 在 `agentplatform/sdk/base.py` 提供 `Context.report_progress(msg)` 与基于 `ContextVar` 的 `report_progress(msg)` 函数；
- `loop.py` 将进度事件统一封装为 `AgentEvent(type="tool_call", tool_trace=ToolTrace(id, args, result=f"⏳ {msg}"), is_progress=True)` 推入 `tool_event_queue`，由 `_drain_until_done` 零轮询间隔实时下发 SSE；
- `api/chat.py` 对 `is_progress=True` 的事件仅推 SSE、跳过 DB 检查点 flush（避免高频刷库）；`run_agent` 聚合时过滤 `is_progress=True`，保持 `AgentResult.tool_traces` 仅含终态记录。

### 2.4 单工具超时护栏与 `writewx` 特判剥离
- `Settings` 新增 `agent_tool_timeout_s: int = 120`（`0` 为关闭），在 `loop.py::execute` 入口统一包裹 `asyncio.wait_for`，超时转文本错误回填给模型自纠；
- 将 `loop.py` 内所有 `writewx_preview` / `browser_wechat_draft` 特判抽离至 `core/agent/writewx_hooks.py`，并修复硬编码 `http://localhost:8000`。

## 3. 后果与影响

- **正面**：多源检索轮耗时缩短约 40%~60%；HITL 审批从「点完确认无下文」变为「确认→执行→模型基于结果自动答完」的完整闭环；长任务（团队派发/Claude 委派）具备实时步骤可见性；`loop.py` 净室化减少约 120 行领域硬编码。
- **约束与兼容**：完全向后兼容既有插件 SDK 与前端 SSE 协议；单测无需改动存量断言。
