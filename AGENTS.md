# AGENTS.md · AI 协作者可执行契约

> 面向 agent(与人类贡献者)。每条规则**可验证、指向具体文件**;与面向人的
> `docs/design/001-architecture.md` 互为补充。冲突时本文件优先。

## 1. 协作原则

- 先读后写;改动最小化;结论先行,验证证据随后(命令+输出)。
- ship bar:`.venv/bin/python -m pytest agentplatform/tests -q` 全绿 +
  前端 `npx tsc --noEmit` 零错。不许为过红测试删测试。
- 提交信息引用设计/ADR/任务文档(如「设计 024 §4」),重大行为变化先落 ADR。

## 2. 这个项目是什么

AgentPlatform:AI 插件平台(平台侧本仓 `agentplatform/`)+ 插件生态。
三特色:skill/tool 注册表复用(SemVer depends_on)、AI-native SDK/CLI、
消息信封 + 22 种 ContentBlock(003)。**插件开发者工作区与本仓严格隔离**
(Client-Server;插件环境只装 agentplatform+pyyaml+pytest)。

## 3. 模块边界(hard bans)

| 模块 | 允许 import | 禁止 |
|---|---|---|
| `core/agent/*` | core/registry、core/llm、core/kb、config | ❌ api/*、❌ core/db.engine.SessionLocal(loop 内;确认回填路径除外,见 tool_guard) |
| `core/chat` | core/agent、core/message、core/kb、core/plugin、core/session | ❌ api/* |
| `api/*` | core/*(经 service 层优先) | ❌ 绕过 service 直接写 ORM 逻辑 |
| `core/plugin` | core/registry、core/storage | ❌ core/agent(清单与执行分离) |
| `web/*` | `lib/api/*` 封装的 API_BASE | ❌ 硬编码 localhost:8000 字符串字面量 |

- 单一授权收敛点:KB 检索范围**只在** `core/kb/search_tool.py::resolve_allowed_kb_ids`
  增加/修改来源,任何别处判定即 bug。
- 消息投影:LLM 历史文本**只经** `core/message/service.py::build_history`;
  压缩/投影改动(L1/L2,设计 024)不得写 DB 原文。

## 4. 数据库纪律

- 迁移成对落 `migrations/versions/`(revision 链**必须单头**,提交前
  `.venv/bin/alembic heads` 自查——20261021 曾双头事故);
- 新模型必须进 `agentplatform/tests/conftest.py` 的建表前集中导入块
  (否则 -k/单文件运行漏表,action_logs/plugin_data 两次踩坑);
- 枚举 ALTER TYPE ADD VALUE 不可回滚——加 scope 优先用判别列/标记
  (设计 026 owner_kind 先例),慎扩 visibility 类枚举。

## 5. 测试纪律

- 新功能配 `agentplatform/tests/test_*.py`;DB 用 `session` fixture(真实 PG);
  LLM 一律 FakeClient 脚本化(`test_agent_loop.py` 模板),**不打真网关**;
  真网关验证走 E2E 冒烟脚本(/tmp,不入仓),结果记入任务文档。
- 内置资源计数被 `test_builtin.py` 钉死——增删资源必须同步 bump。

## 6. 工具/信封规范

- 新内置工具:模块(`core/agent/<name>.py`:TOOL_ID + RESOURCE + run)+
  注册 `registry/builtin/__init__.py::ALL` + loop 特判仅当需要会话上下文
  (kb_search/todo/memory/notify/http_request 先例);纯函数工具走通用
  `execute_tool`,不要加特判。
- 新 ContentBlock:先改 `docs/design/003` 与 `web/components/renderers/`
  注册表;插件自定义块走 `plugin.*` 前缀(设计 028),不占内置命名空间。
- 工具名/参数对 LLM 的形态:`core/agent/tools.py::safe_function_name`
  (拼音化)与 dispatch 反查必须成对改。

## 7. 安全不变量

- 插件级声明制三道闸门(developer 部署→admin 审批→运行时 cap/规则钳制)
  的新能力一律走此形态(http_allowlist/auto_continue/result_digest 先例);
- 工具守卫只在 `core/agent/tool_guard.py` + loop 闸门两处,别处不得拦截;
- 文件路径类入参:resolve 后必须在预期根内(ui_files/plugin_ui_asset 先例)。

## 8. Where to look(问题 → 位置)

| 问题 | 位置 |
|---|---|
| 会话上下文怎么组装 | `core/chat/service.py::agent_stream_for_session` |
| 工具执行/守卫/审批 | `core/agent/loop.py::_execute_inner`、`core/agent/tool_guard.py` |
| 消息信封/组件 | `docs/design/003`、`web/components/renderers/` |
| KB 权限/归属 | `core/kb/search_tool.py`、`core/kb/service.py`(设计 008/026) |
| 插件清单/部署 | `core/plugin/manifest.py`、`loader.py`(006/028/029) |
| 截断/续写/压缩 | `core/agent/loop.py`(设计 024/025)、`payload_compact.py` |
| 迁移链 | `migrations/versions/`(head=d4b7e2c9f5a1 起,单头) |
| E2E 怎么跑 | 真实 PG+网关直调 chat 服务,见 `docs/tasks/022` 执行纪律 |

## 9. 不要做

- ❌ 为插件环境引入服务端依赖(sqlalchemy/fastapi/redis 等,红线见 CLAUDE.md);
- ❌ 在 loop 里硬编码工具行为而不走注册表/守卫;
- ❌ 未经 admin 审批语义就把新能力对所有助手默认开启(默认关闭+声明制)。

## 10. 沟通

中文;结论先行;`path:line` 引用;验证证据(命令+输出)必须随结论给出。
