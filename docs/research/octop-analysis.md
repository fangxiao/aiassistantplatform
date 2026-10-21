# Octop（workbuddy 开源版）分析报告

- 文档版本：v1.0
- 日期：2026-10-21
- 分析对象：`/Users/admin/Octop`（GitHub: TencentCloud/Octop @ 1.0.2，MIT）
- 方法：5 个并行子代理分头深挖（插件系统 / 专家与多智能体 / 安全多用户 / 工程实践 / 渠道·连接器·知识·记忆），关键文件人工复核。部分子代理经 GitHub 上游同源仓库取证，路径与本地检出一一对应。
- 用途：为 AgentPlatform 吸收其优势提供依据；行动项见 §5。

---

## TL;DR

Octop 是腾讯云开源的**自托管、单进程、多用户多智能体 AI 助手**（家庭/小团队定位）。它的强项**不在我们的优势区**（skill/tool 注册表复用、AI-native CLI 闭环、消息信封富交互），而在四块：**插件前端生态、运行时安全治理、渠道归一化、工程纪律**——恰好都是 AgentPlatform 可补强的方向。最值得优先吸收：UI payload 卸载（工具结果控制面/数据面分离）、插件自定义渲染器 + React 外部注入、HITL 工具审批 + YAML 命令守卫、AGENTS.md 式可执行架构契约。

## 1. 一页纸速览

- **形态**：Python 3.12 + FastAPI 单进程，`pip install` 级部署；粘合四个独立 PyPI 包：`octop-harness`（LangGraph 运行时）、`octop-gateway`（IM 渠道管线）、`octop-memory`（分层记忆）、`octop-browser`（CDP 浏览器）。
- **存储**：控制面 SQLite WAL（可选 PostgreSQL）；无外部队列/Redis；**重启后整棵运行时树从 DB 重建**（ADR 001）。
- **Surface**：React Dashboard（Web）+ CLI + 飞书/钉钉/QQ/微信/企微/Discord/Telegram + HTTP/SSE/WS API + cron + ACP 双向 + 远程桌面/浏览器/终端。
- **节奏**：约两天一版（0.9.1→0.9.35 十周 35 版），1.0.0 GA 后转 beta 通道；CHANGELOG 用用户语言写。
- **规模**：23 个内置专家、27 个 bundled 插件、490 个双语子代理定义、28 个 connector、10 条 CI workflow。

## 2. 架构总览

五层分层（`docs/architecture.md`）：

```
Surface:   Dashboard(React) / CLI(click) / HTTP API
API 层:    FastAPI routers + WS/SSE/JSON
领域层:    AgentManager / Gateway / GlobalProcessor / CronManager / UserManager / SharedServices
可复用库:  octop-harness / octop-gateway
存储:      SQLite 或 PostgreSQL 控制面 + 文件工作区
```

- 组合根 `src/octop/infra/server.py`；`src/octop/launch.py` 是唯一允许同时 import `infra/server` 与 `api/app` 的模块。
- **ADR 001 单进程模型**：LLM-bound 负载用 asyncio 扇出足够；重启语义极简（从 SQLite 重建，无需对账外部状态）；代价与扩展缝显式记录。
- **ADR 002 三层存储不混淆**：控制面 / harness checkpoints / agent memory 三层，各归其主；迁移成对 `NNN_*.sql`/`NNN_*.pg.sql`；控制面 pg.sql 禁 `CREATE EXTENSION`；备份 manifest 携带引擎标识、拒绝跨引擎恢复。
- **多包拆分的配套**：`.venv-online` 双环境（主仓 editable + 库强制从 PyPI 拉）专门验证「主仓源码 + 已发布库版本」集成——做多包拆分的团队值得注意的实践。

## 3. 分模块深析

### 3.1 插件系统

**三层设计**：发现与安装层（`infra/agents/plugins/manager.py`）→ 加载注册层（`octop-harness` 的 `PluginRegistry`/`PluginContext`）→ 运行时集成层（工具链/技能同步/中间件/通道）。

插件 = 自包含目录：`plugin.yaml` + 定义 `setup(ctx)` 的入口文件。**无装饰器语法，全部显式注册**。

清单字段：`id/version/name/description/kind/entry` 必填；`icon/group/requires/ui.entry/ui.manifest` 可选。四种 kind：

| kind | 写法 | 示例 |
|---|---|---|
| `tool` | `ctx.tool(name, fn, description, config_fields=...)`；函数签名自动成 LLM schema；`get_tool_config()` 读管理员配置（不暴露给 LLM） | `plugins/demo-toolkit/` |
| `skill` | `ctx.skills("skills")`；SKILL.md 带 frontmatter，与 Claude Code 格式同构，启动时同步进工作区 | `plugins/demo-greeting-skill/` |
| `hook` | `ctx.middleware(MyMiddleware(), priority=N)`；继承 LangGraph 风格 `AgentMiddleware`，`before_model/after_model` 观察或修改 state | `plugins/demo-turn-logger/` |
| `channel` | `ctx.channel(kind, ChannelClass, ...)`；插件可注册新 IM 通道 kind，插件 ID 拥有 kind | `docs/plugin-channels.md` |

**富交互（对我们最相关）**：
- 工具返回 `{"octop_ui": {"renderer": ..., "version": 1}, "data": {...}, "text": "纯文本回退"}`——Dashboard 渲染富卡片，IM/CLI 渠道自动降级用 `text`，**单工具多端零适配**。
- 插件自带前端：`ui/dist/index.js`（ESM）+ `manifest.json`（renderer↔tool 绑定），Dashboard **按需懒加载**，`setup(host)` 注册，`host.patchResult(callId, data)` 不重跑 LLM 刷新气泡。
- **React 外部注入**：Dashboard 经 `window.__OCTOP_REACT__`/`__OCTOP_JSX__` 注入，插件禁止打包 React——消除宿主/插件双 React hooks 崩溃，插件体积最小化。服务器不执行 npm install，UI 必须预构建自包含 ESM。
- **UI payload 卸载**（`agents/middleware/octop_ui_offload.md`，docs/octop-ui-payload-offload.md）：工具结果 ≥4000 字符时，在工具执行后、ToolMessage 进 state 前把 `data` 剥到 `ToolMessage.artifact`——**artifact 不进模型请求，但进 WS 帧与历史持久化**；存量插件零改动。解决「一个 tool result 四类消费者（LLM/UI/历史/导出）」。

**治理细节**：
- 三级开关：全局（config.json）→ 按 agent → 按工具，default-on；按工具禁用走「下一轮生效」轻量路径。
- Seed 语义：**只升级不新装、保留用户 enabled 开关、卸载不复活**；config 损坏宁可不启动也不清空（issue #730）；原子写入。
- 通道插件差分重启：`(plugin_id, 实现类)` 签名比对，无关操作绝不重启通道；坏插件隔离并透出 `registration_error`。
- 安装安全：ZIP 魔术字节 + zip-slip 逐成员检测；GitHub `blob`→`raw` URL 自动重写；UI 资产路径遍历复核（resolve 后 `relative_to`）。
- 中文工具名拼音化（`天气查询`→`tianqichaxun`，原名保留在描述，冲突加后缀，截断 64 字符）。
- **没有进程级隔离**（同进程 import），也无依赖声明/SemVer/测试钩子——见 §6。

### 3.2 专家（Expert）与多智能体

- **专家即文件包**：一个磁盘目录 = `manifest.json` + `SOUL.md`（人格）+ `IDENTITY.md`（专长）+ `USER.md`（用户侧简介）+ `HEARTBEAT.md`（心跳巡检）+ `BOOTSTRAP.md`（首用引导）+ `skills/*/SKILL.md` + `agents/*.md`（子代理）。创建时种子拷贝进 agent 自己的 BackendWorkspace，模板与运行态彻底解耦，可 git/diff/fork/发布。
- **团队 = `kind=team` 的特殊专家**：编制只存在主持人工作区 `.octop/manifest.json` 的 members 数组，无成员表；主持人工具被收窄到白名单（agent_list/ask_agent/memory_*/current_time），隐藏 prompt 模板强制「先消化 → 改写任务说明书 → 异步派工」纪律（禁止转发用户原话、禁止自己干活）；成员 token 逐帧经房间 WS 转播带 `speaker_agent_id`；跑完平台回叫主持人收口。
- **互调状态最小化**：inbox 只存路由/状态字段不存结果文本，回复合成落在 source_thread，LangGraph checkpoint 天然并入父对话——多智能体协作几乎零新增持久化状态。
- **会话命名系统**：`session_key = agent:channel:subject:dm|group`，团队房间 `team:{room}`、专家互调 `peer:{room}`、成员 checkpoint `主thread~成员id`——一套命名同时解决群聊上墙/成员侧栏/DM 不污染/checkpoint 隔离四个问题。
- **复用漏斗**：内置库（23）→ `is_shared` 部署内共享 → 工作区发布快照（白名单收集 + 运行时数据脱敏）→ SkillHub 云市场（异构 skillset **归一化为同构磁盘形态**）→ Bridge 跨实例（执行留在专家归属侧，入站隧道有正则白名单策略）。
- MBTI 16 型人格是结构化数据（dataclass 四轴+六类行为映射），boot 时渲染进 SOUL.md；无管理员端点防跨用户人格漂移。
- 子代理库 490 个双语定义，`divisions.json` 与目录由 CI `check-divisions.sh` 强制一致，文件名 stem 派生 slug 保证翻译配对。

### 3.3 安全与多用户

- **三层安全策略正交**：全局 SecurityPolicy（settings 表）→ 每 agent override（merge）→ 每线程 HITL 会话绕过（ask/allow_all/allow_tools）。硬底线：`ask_user_question` 永不被绕过；`allowed_decisions` 不含 approve 的工具不自动放行。
- **首启防抢注三件套**：lockdown 中间件（无用户时全站 503 + `setup_required`，仅放行 /api/setup/ 与 health）→ wizard token（一次性 + TTL + 每 IP 限流）→ 0600 原子密码文件；弱密码环境变量时走向导而非静默随机 admin。
- **命令守卫即数据**：YAML 规则（工具×参数×正则×严重度，block/warn/require_approval 三模式）用户可看可改可校验可恢复出厂；保存前校验、热重载 agent、全审计。
- **五层隔离边界**：行级 user_id 所有权（代码层）→ workspace_root_dir 用户 jail（realpath 包含检查）→ 宿主路径黑名单（/proc /sys /etc /root…）→ Docker/OpenSandbox 物理沙箱（scope: agent/user/fixed）→ 容器部署时自动禁用上层 jail（容器即边界）。每层失效仍有下层兜底。
- **凭证治理**：JWT secret 32 字节随机 + CLI 一键轮换；connector 凭证 Fernet 加密；API 对 secret 字段 `********` 哨兵脱敏（保存还原旧值）；httpx 日志降级防 query 泄漏；LDAP 凭证只在「无本地密码」账号上转发目录。
- **权限体系**：约 30 个模块 key 分 nav/settings/control/admin 四类；新用户基线权限显式存储；未知 key 构造期 RuntimeError（防拼写静默放行）；只有 admin 能授予 admin。
- **ACP 权限门**：外部 coding agent 的 `[permission_required]` 弹窗透传进 Octop 聊天由用户用精确 option id 裁决；agent 处于受限沙箱时 UI 锁定 ACP runner。
- 弱点（他们自认/观察到）：JWT 无撤销（轮换即全量下线）、PII/守卫求值器在外部 harness 包不可审计、审计无保留期强制。

### 3.4 渠道 · 连接器 · 知识 · 记忆

- **一切皆通道**：Web WebSocket 与 CLI 作为**虚拟 IM 通道**注册进同一 ChannelManager，与真实 IM 走完全相同管线（会话锁、防抖合批、HITL、steer 软打断、媒体后端）；cron/主动推送/agent-mcp 用合成 InboundMessage 复用同一管道。`/stop` 经 pre-lock handler 抢在会话锁之前取消在途回合；推送失败绝不中止 harness 回合（客户端掉线不产生残缺 checkpoint）。
- **Connector 三模式 + catalog 单一事实源**：`catalog.json`（28 个）声明 kind/鉴权类型/MCP 模式，新增 OAuth 连接器≈加一行 JSON。三模式：`remote`（直连厂商 MCP URL）、`gateway`（**进程内 Python 适配器把无 MCP 的 API 桥成 MCP 工具**，16 个适配器）、`internal`（自托管 HTTP MCP）。OAuth 全套 RFC 8414/7591/PKCE/8707 + SSRF 域名守卫；凭证提前 120s 刷新、401 按实例锁轮换重放。
- **知识库**：每 KB 一个旁挂 SQLite + embedding BLOB + **进程内暴力余弦**——零向量库依赖的 KISS 取舍（每 KB ≤100 文档默认上限）；解析覆盖 PDF/DOCX(含 altChunk)/WPS/PPTX/XLSX/HTML/OCR；检索 k=8、6000 字符预算、可见性过滤、引用标记。
- **记忆**：memory.sqlite 驻留 agent 工作区系统目录，**随工作区备份/迁移**；分层召回 + 全文检索（octop-memory 库）；在线瘦身（等待空闲窗口、与 inbound 回合互斥、迁移前完整备份、回执绕开 checkpointer）。
- **cron**：四种触发器（cron/interval/date/**agently 邮件到件即触发**——"never poll mail with the LLM"）；自然语言建任务绑定当前会话 key 送回原渠道；agent 型与文本型分离；投递在 ChannelManager 会话锁内执行。
- **v2 版本化历史**：消息/轨迹双视图共享 **sha256 内容寻址正文**、1024 字符分块增量追加、**先事务提交再转发前端**（持久化优先于显示）、段式启停不迁移旧数据。
- **Agent-as-MCP**：把专家暴露为 MCP 服务器（list/call/resume 三工具），走同一 Gateway 管线，HITL 决策可跨暂停续跑；与 ACP（stdio，面向 IDE）互补。

### 3.5 工程实践

- **AGENTS.md（30KB）= 可执行架构契约**：逐层 import 矩阵 + 五条 hard bans + 豁免清单、迁移成对/折叠规则、双 ID 约定及豁免、i18n 四步 checklist、跨平台测试规则、「Where to look」问题→位置索引表、与人类文档双轨分工。**每条规则可验证、有豁免、指向具体文件**。
- **测试纵深**：`live/slow/postgresql` 三级 marker + 环境门控跳过；xdist 下 per-test HOME 隔离（绝不共享 ~/.octop）；FakeHarnessAgent 让主路径不打真 LLM；迁移计数由测试断言钉死（改表必须 bump）；集成 fixture 渐进装配链（env→provider→agent→channel），双用户 `env_boundary` 让权限越权成为一等测试对象；为 pre-commit 修复 testmon「staged 变更检测为空→静默零测试假绿」的 bug 并写进注释。
- **本地工作流**：Makefile 唯一入口（ship bar = `make all`）；.githooks/pre-commit 跑 format+lint+typecheck+受影响测试+前端 build；AGENTS.md 明令不许为过红测试跳 hook。
- **一个 tag 驱动全渠道分发**：wheel（SPA+专家库+bundled 插件全进 hatchling artifacts；PyPI readme 临时拼 CHANGELOG）→ 多架构 Docker（uv sync --frozen 分层缓存 + 装后 import 冒烟）→ 6 变体桌面端（Wails 壳内嵌便携运行时，升级前自动 SQLite 备份）→ NAS .fpk（复用同版本镜像与 wheel）→ COS 国内镜像。
- **备份是一等子系统**：版本化 manifest、跨引擎保护、retention 修剪、并发锁、审计、原子写入；自动备份实现为 CronManager 系统任务。
- **发版流程**：develop → release/x.y.z → main（必须 merge commit 保公共祖先）→ tag → Actions 自动回同步；`.cursor/skills/publish` 让 agent 执行发版。

## 4. 与 AgentPlatform 定位对比

| | Octop | AgentPlatform |
|---|---|---|
| 定位 | 个人/家庭自托管助手 | 插件生态平台，开发者用 AI 开发可分发助手 |
| 能力复用 | 无 skill/tool 注册表、无 SemVer 依赖 | **有**（第一特色） |
| 富交互 | 插件自定义卡片（octop_ui 信封） | 22 种内置 ContentBlocks（更系统） |
| 插件形态 | `setup(ctx)` 注册式，同进程 import，无依赖声明、无测试钩子 | `@skill/@tool` + schema + test_cases + validate/test/deploy 闭环 |
| 插件隔离 | 安装层校验，无进程级隔离 | sandbox + 工作区边界红线 |
| 多渠道 | 7+ IM，虚拟通道归一化 | core/channel（对照 §3.4 细节） |

**Octop 没有而我们有**：细粒度能力复用注册表（SemVer depends_on）、结构化插件校验/测试/部署工具链、22 种内置富交互组件、插件 sandbox 隔离。**吸收时不动摇这四项。**

## 5. 吸收建议（行动排序）

| # | 事项 | 对应特色/价值 | 参考实现 |
|---|---|---|---|
| 1 | **UI payload 卸载**：工具结果控制面/数据面分离，富组件大 payload 不进 LLM 上下文 | 第三特色，性能刚需 | `agents/middleware/octop_ui_offload.py` + docs/octop-ui-payload-offload.md |
| 2 | **插件自定义渲染器**：output_block 体系增加「插件渲染器块」；ESM 懒加载 + React 外部注入 + manifest 绑定；每组件定义 text 降级 | 第三特色，生态扩展 | `plugins/demo-ui-card/` + dashboard `plugins/toolRenderers/` |
| 3 | **HITL 工具审批 + YAML 命令守卫**：三层策略（全局/助手/会话）；守卫规则 YAML 化可编辑可恢复出厂 | 开放生态安全底座 | `infra/agents/security/`（policy_store/hitl_session/tool_guard_rules） |
| 4 | **AGENTS.md 式可执行契约**：重写平台协作文档（import 矩阵、hard bans、豁免清单、Where-to-look） | 第二特色样板 | `/Users/admin/Octop/AGENTS.md` |
| 5 | **Agent-as-MCP 入口**：平台助手暴露为 MCP 工具供 Claude Code/Cursor 调用 | 生态入口（与「Claude Code 是开发工具」定位互补） | `infra/agent_mcp/` |
| 6 | **安装校验 + seed 升级语义**：zip-slip/URL 规范化/资产路径复核；只升级不新装、保留开关、卸载不复活 | deploy/update 工具链质量 | `infra/agents/plugins/{manager,seed}.py` |
| 7 | 渠道归一化对照自查（会话锁互斥、stop 抢占、推送失败不中止回合、cron 回投原渠道） | 渠道代码质量 | `infra/gateway/` |
| 8 | 三级开关（全局/助手/工具）+ 下一轮生效 + 差分重载 | 插件市场治理粒度 | `plugin_tool_defaults.py` |
| 9 | 中文工具名拼音化 | 中文插件作者体验（一行式优化） | `plugin_tool_names.py` |
| 10 | 测试纵深（marker 分级、per-test HOME、迁移计数钉死、越权一等测试） | 验证标准对齐 | `tests/`、`conftest.py` |

P0 = #1–#4；P1 = #5–#8；P2 = #9–#10。每项落地时按文档驱动流程走设计（涉及 output_block 信封规范的 #1/#2 属接口契约变更，需用户确认后实施）。

## 6. 不建议照搬

1. **同进程 import 插件、无进程级隔离**——与我们架构红线（插件工作区严格隔离、Client-Server 解耦）冲突；只吸收其安装校验与策略治理，sandbox 路线不动摇。
2. **单机 KISS 取舍**（旁挂 SQLite 暴力余弦、无队列、纯内存 inbox）——匹配单实例小团队假设，与我们的部署形态不符。
3. **To C 内容工程**（490 双语子代理、MBTI、主动关怀推送）——消费级助手运营，与「开发者做垂直助手」定位不同。
4. **专家人格自举**（bootstrap 清空 system_prompt 靠读工作区文件）——优雅但依赖「专家=文件」整套前提，移植成本高于收益。

## 附录：关键路径索引（/Users/admin/Octop 下）

- 插件：`plugins/{demo-toolkit,demo-ui-card,...}/`、`src/octop/infra/agents/plugins/{manager,seed,plugin_tool_defaults,plugin_tool_names}.py`、bundled 27 插件 `src/octop/infra/agents/plugins/bundled/`
- 专家/团队：`src/octop/infra/agents/experts/{catalog,publish,skillhub_market}.py`、`teams/`、`subagents/`、docs/{expert-teams,agent-call-agent,agent-delegation,agent-interop-mailbox,personas}.md
- 安全：`src/octop/infra/{auth,users}/`、`agents/security/`、`api/middleware/{jwt_auth,setup_lockdown}.py`、`backend/`、docs/connectors.md
- 渠道/知识/记忆：`src/octop/infra/{gateway,connectors,knowledge,history,agent_mcp}/`、`agents/memory/`、docs/{octop-ui-payload-offload,versioned-history,memory-slim,bridge}.md
- 工程：`AGENTS.md`、`docs/{architecture.md,adr/}`、`Makefile`、`mise.toml`、`tests/`、`.github/workflows/`
