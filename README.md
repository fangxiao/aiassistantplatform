# 墨枢 · AgentPlatform (AI Assistant Platform)

> 现代化、高可复用、全链路闭环的云原生 AI 应用底座与开放平台 (FastAPI + Next.js 14 + PostgreSQL `pgvector` + Redis)。
> 上层应用统一通过标准接口调用 **身份、模型、Agent、语音（含声音克隆与个人音色库）、图像、知识库、文件、LBS 与运营中台**，同时内置 **Skill/Tool 细粒度注册复用**、**AI-Native 插件 SDK & CLI** 与 **22 种富交互组件 (ContentBlocks)**。

## 📜 开源与商用授权说明

- **个人学习、非营利性研究与评估**：免费使用。
- **企业内部部署、商业化产品或交付给第三方**：必须购买商业商用授权许可（**个人商业版 ¥899 / 企业买断版 ¥4,999**）。
- **购买后获得**：官方商业授权协议书、私有高可用 Docker 生产镜像及后续更新。

> 购买与授权咨询：请通过本仓库主页公布的联系方式（或提 Issue）联系作者。完整授权条款见 [LICENSE](./LICENSE)。

---

## 🌟 核心能力全景

### 1. 开放平台标准 API（一底座支撑多独立应用）
- **统一账号中心**：邮箱 + 密码（含邀请码/域名白名单/邮箱验证）与轻量 **账号名 + 密码**（`/api/auth/username/{register,login}`，免邀请码与邮箱验证），底层统一映射到 `platform_user_id`；服务端代调使用专用 `PAT` + `X-App-Id` + `X-End-User-Id`。
- **轻量大模型直通**：`POST /api/llm/complete`（支持 `text` / `json_object` / SSE 流式 / 图音多模态 / `fast`·`default`·`strong` 语义档位路由）。
- **完整 Agent 对话**：原生会话 SSE（`POST /api/chat/sessions/{sid}/messages`）与 **OpenAI 兼容协议**（`GET /v1/models`、`POST /v1/chat/completions`）。
- **结构化决策 (System 1)**：`POST /v1/decide`（低延迟分类与路由，降低主模型成本）。
- **统一语音中台（ASR + TTS + 声音克隆 + 个人音色库 M55）**：
  - `GET /api/voice/voices`（公开音色目录）、`POST /api/voice/asr`（多级容灾 + ffmpeg 16kHz WAV 转码）；
  - `POST /api/voice/tts`（兼容 `/api/audio/tts`）：支持 MiMo 2.5 TTS → `edge-tts` → CosyVoice2 容灾、SHA256 内容哈希缓存、并发去重、万字分段与 `enforce_app_guard` 按 `X-App-Id` 限流；
  - 支持 **MiMo 声音克隆**（`reference_audio` + 自然语言 `style` 控制语气/音调/语速）；
  - **跨应用个人音色库**：`POST / GET / PATCH / DELETE /api/voice/profiles`（`user_voice_profiles` 表 + 16kHz 单声道 WAV 持久化、授权确认、单用户 5 个/5MB 上限、跨用户 404 隔离、删除同步物理删文件），`POST /api/voice/tts` 可直接传 `voice_profile_id`。
- **统一图像生成与编辑**：`POST /api/images/generations`（文生图 + 多通道容灾）与 `POST /api/images/edits`（图生图 / 最多 4 变体批量编辑）。
- **附件上传与签名访问**：`POST /api/files/upload`（≤ 10MB，图片/音频/文档），返回 HMAC-SHA256 签名的 `/api/files/raw?...` URL（免 Bearer，默认 7 天有效）。
- **公共知识库与幂等同步**：`GET /v1/knowledge-bases`、`POST /v1/knowledge-bases/{kb_id}/documents`（支持 `replace_existing` 幂等重跑切片向量化）。
- **统一地理 LBS**：`POST /api/geo/nearby`（WGS84→GCJ02 纠偏）、`POST /api/geo/search`（谐音纠偏 + 会话锚点记忆）、`GET /api/geo/ip`（免登录轻量省市预猜）。
- **运营与稳定性中台**：零依赖埋点 SDK（`/api/analytics/sdk.js`）、统一反馈与 Bad Case 池（`POST /api/ops/feedback`）、按 `app_id` 热配置与 RPM/每日 Token 预算熔断（`/api/admin/ops/*`）、每日巡检与冷缓存清理。

### 2. 平台核心特色（插件生态）
1. **细粒度能力复用 (Skill & Tool Registry)**：平台维护公共注册表，插件通过 `depends_on` 声明复合 SemVer 约束实现跨插件复用。
2. **AI-Native 插件 SDK & CLI**：Python `@skill` / `@tool` 装饰器 + CLI（`init` / `validate` / `dev` / `test` / `deploy` / `logs` / `update`）。
3. **消息信封与 22 种富交互组件**：`Message = {role, blocks[]}` 统一信封，内置 22 种 Renderer（Markdown、代码、表格、Card、Mermaid、Form/Confirm/Select 等交互回传）及插件自定义 `plugin.*` 渲染器。
4. **Harness 健壮性**：工具守卫（`tool_guard`）、payload 压缩卸载、自动续写、飞书渠道、端云协同 Browser Agent、定时唤醒 Agent。

---

## 🏗️ 架构概览

```mermaid
flowchart TB
  subgraph L6["L6 · 上层应用生态"]
    direction LR
    A1["AI Learning Hub"]
    A2["学生工作台"]
    A3["AI 导游"]
    A4["AI 造型"]
    A5["BrowserAgent 白泽"]
    A6["绘本 pc_huiben"]
    A7["平台内插件生态"]
  end

  subgraph L4["L4-L3 · 墨枢 AgentPlatform (FastAPI + Next.js 14)"]
    direction TB
    subgraph API["开放平台统一 API 层 (Bearer PAT/JWT · X-App-Id 归因 · 限流熔断)"]
      direction LR
      P1["统一账号中心<br/>/api/auth/*"]
      P2["轻量 LLM & 决策<br/>/api/llm/complete · /v1/decide"]
      P3["Agent 对话<br/>/v1/chat/completions · SSE"]
      P4["语音中台 & 音色库<br/>/api/voice/* (M55)"]
      P5["图像与附件<br/>/api/images/* · /api/files/*"]
      P6["地理 LBS & 运营<br/>/api/geo/* · /api/ops/*"]
    end

    subgraph CORE["核心运行时与中台层"]
      direction LR
      C1["Agent Loop & Tool Guard<br/>压缩卸载 · 自动续写"]
      C2["Skill/Tool 注册表<br/>SemVer depends_on 复用"]
      C3["22 种 ContentBlock<br/>& 插件自定义渲染器"]
      C4["知识库 RAG (pgvector)<br/>& 长期记忆"]
      C5["运营与稳定性中台<br/>埋点 SDK · 热配置 · Bad Case"]
    end
  end

  subgraph L2["L2 · 存储与上游基础设施"]
    direction LR
    S1["PostgreSQL 16 + pgvector"]
    S2["Redis 7"]
    S3["本地持久化存储<br/>uploads / tts_cache / voice_clones"]
    S4["统一模型网关 & 直连通道<br/>文本 / 多模态 / 图像 / 语音 / VoiceClone"]
    S5["SearXNG 搜索 & 高德 LBS"]
  end

  L6 --> API
  API --> CORE
  CORE --> L2
```

---

## 🚀 快速开始

### 1. 启动基础设施 (PostgreSQL + Redis)
```bash
docker compose up -d pg redis
```

### 2. 启动后端 API
```bash
# 同步环境并执行数据库迁移（迁移链保持单头）
uv sync
uv run alembic upgrade head

# 启动 FastAPI 服务
uv run uvicorn agentplatform.main:app --reload --port 8000
```

### 3. 启动前端 WebUI
```bash
cd web
npm install
npm run dev
```
打开浏览器访问 [http://localhost:3000](http://localhost:3000) 即可开始使用。

### 4. 在线开放平台文档
- 开放平台接入指南（浏览器阅读）：`https://ai-api.ailearning.top/api/specs/integration-guide`
- 开放平台接入指南（纯 Markdown）：`https://ai-api.ailearning.top/api/specs/integration-guide?format=md`
- OpenAPI 交互文档：`https://ai-api.ailearning.top/docs`
- 当前部署水位：`https://ai-api.ailearning.top/api/specs/revision`

---

## 🛠️ CLI 插件开发与部署

```bash
# 1. 查阅平台公共内置/共享技能 (Skill) 与工具 (Tool) 注册表
uv run python -m agentplatform.cli.main registry

# 2. 查阅平台 22 种富交互 ContentBlock 控件清单与调用样例
uv run python -m agentplatform.cli.main widgets

# 3. 初始化 / 校验 / 本地调试 / 测试插件
uv run python -m agentplatform.cli.main init my-assistant
uv run python -m agentplatform.cli.main validate ./my-assistant
uv run python -m agentplatform.cli.main dev ./my-assistant
uv run python -m agentplatform.cli.main test ./my-assistant

# 4. 部署到平台 / 同步升级 SDK 包与 AI 规范
uv run python -m agentplatform.cli.main deploy ./my-assistant --target https://ai-api.ailearning.top
uv run python -m agentplatform.cli.main update ./my-assistant --target https://ai-api.ailearning.top
```

---

## 📚 详细文档

- [开放平台接入指南（对外精简版）](docs/PUBLIC_INTEGRATION_GUIDE.md)
- [上层应用统一接入说明书](docs/APP_INTEGRATION_GUIDE.md)
- [完整能力与成本账本](docs/CAPABILITIES_AND_COST.md)
- [插件开发者开发指南](docs/plugin_development_guide.md)
- [部署与运维指南](docs/deployment.md)
- [对外私有化方案册](docs/solution-brief.md)
- [系统设计文档 (001 ~ 042)](docs/design/)
- [协作者契约 (AGENTS.md)](AGENTS.md)

---

## 📋 里程碑演进概览

| 阶段 | 状态 | 主要交付 |
| :--- | :---: | :--- |
| **M0 ~ M10 · 平台核心闭环** | ✅ 已完成 | FastAPI/Next.js 底座、认证、Skill/Tool 注册表、LLM 路由、插件加载、Agent Loop、SSE 信封、22 种富交互组件、SDK/CLI |
| **M11 ~ M15 · 生态扩展** | ✅ 已完成 | 端云协同 Browser Agent、pgvector 知识库、内容连接器、个人工作台、定时唤醒 Agent |
| **M22 ~ M45 · 渠道与 Harness 强化** | ✅ 已完成 | 飞书通道、邮箱验证、CLI 授权、意图预路由、工具守卫 (`tool_guard`)、payload 压缩卸载、自动续写、KB 所有权域、插件自定义渲染器与 HTTP 白名单 |
| **M50 ~ M55 · 开放平台与中台化** | ✅ 已完成 | 轻量 LLM 直通、OpenAI 兼容 `/v1/chat/completions`、`/v1/decide`、统一图像/语音/LBS、账号名注册登录、行为埋点 SDK (`M53`)、运营中台与预算熔断 (`M54`)、MiMo 声音克隆与跨应用个人音色库 (`M55`) |
