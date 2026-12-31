# 墨枢（AgentPlatform）开放平台接入指南

> **生产 Base URL**：`https://ai-api.ailearning.top`
> **适用对象**：接入墨枢底座的 Web / H5 / 小程序 / 后端服务开发者。
> **核心原则**：上层应用一律通过墨枢统一接口调用身份、模型、语音、图像、文件与运营能力，**不在业务代码中直连任何第三方模型或语音/图像供应商 Key**。
> **部署边界**：墨枢仅提供标准 API 能力底座，**不托管任何外部应用的 H5、Web、小程序或业务后端**。请将你的应用部署在自有服务器、Cloudflare Pages、Vercel 等独立环境，通过 HTTPS 调用墨枢 API（推荐由你方后端持 `PAT` 代调）。

---

## 一、快速开始（3 分钟接入）

### 1. 申请应用凭据
向平台管理员申请两项信息：
- **`X-App-Id`**：你的应用唯一标识（例如 `picturebook`）
- **`PAT`**：服务端代调专用的 Personal Access Token（Bearer Token）

### 2. 必传请求头
```http
Authorization: Bearer <PAT_OR_USER_JWT>
X-App-Id: <你的应用标识>
X-End-User-Id: <终端用户ID 或 匿名ID>
X-Request-Id: <可选，链路追踪ID，缺失时平台自动生成并回传>
```

### 3. 最小连通性测试
```bash
curl -sS https://ai-api.ailearning.top/api/specs/revision
```

---

## 二、统一账号中心（一次注册，多应用通用）

平台同时支持 **邮箱 + 密码** 与 **账号名 + 密码** 两套注册/登录入口，底层统一映射到同一个 `users` 主账号（`user.id` 即 `platform_user_id`）。

### 1. 账号名 + 密码（推荐给 H5 / 校园 / C 端轻量应用）
无需邮箱验证，适合家长、学生或园方批量导入账号。

- **注册 / 批量导入**：`POST /api/auth/username/register`
  ```json
  {
    "username": "stu_001",
    "password": "your-password-min-6",
    "nickname": "小明"
  }
  ```
  - `username` 规则：3~64 位，以字母或数字开头，仅支持字母、数字、`_`、`-`、`.`；服务端自动转小写。
  - 成功返回 `201` 与 `{ "id", "email", "role", "created_at", "email_verified" }`；重名返回 `409 username_exists`；格式不符返回 `422 invalid_username`。
- **登录**：`POST /api/auth/username/login`
  ```json
  {
    "username": "stu_001",
    "password": "your-password"
  }
  ```
  - 成功返回 `200` 与 `{ "token": "<JWT 2h>", "user": { "id": "<platform_user_id>", ... } }` 及 Refresh Cookie。
  - 账号不存在、密码错误或账号被禁用时统一返回 `401 unauthorized`（不枚举账号）。

### 2. 邮箱 + 密码
- 注册：`POST /api/auth/register`（`{ "email", "password" }`）
- 登录：`POST /api/auth/login`（`{ "email", "password" }`）
- 校验当前身份：`GET /api/auth/me`（携带 `Authorization: Bearer <token>`）

### 3. 多应用接入最佳实践
- **身份与业务分离**：平台只负责「你是谁」（`platform_user_id`）；各应用在自己的业务表（如 `memberships`）中维护校区、班级、角色、会员与权益。
- **不要跨子域共享 `refresh_token` Cookie**：平台启用了严格的 refresh 单家族轮换与重放检测，建议各应用维护自己的会话，仅在登录/注册时调用墨枢。
- **服务端代调 AI 能力用 PAT**：`access` JWT 有效期为 `2h`，应用后端调用 LLM / TTS / ASR / 图像接口时建议使用应用专用 PAT + `X-End-User-Id`。

---

## 三、核心能力 API 速查

### 1. 轻量大模型直通
- **端点**：`POST /api/llm/complete`
- **场景**：结构化 JSON 抽取、故事/分镜生成、出题判题、实时流式讲解、看图分析。
- **入参**：
  ```json
  {
    "system": "可选系统提示词",
    "prompt": "用户输入",
    "images": ["data:image/jpeg;base64,... 或 /api/files/raw?..."],
    "audios": ["data:audio/webm;base64,... 或 /api/files/raw?..."],
    "response_format": "text | json_object",
    "temperature": 0.3,
    "max_tokens": 1024,
    "model_tier": "fast | default | strong",
    "stream": false
  }
  ```
- **出参**：
  - `stream=false`：`{ "content", "parsed_json", "model", "usage", "latency_ms" }`
  - `stream=true`：SSE 事件流（`delta` / `done` / `error`）

### 2. 完整 Agent 对话（OpenAI 兼容 & 原生 SSE）
- **OpenAI 兼容**：`GET /v1/models`、`POST /v1/chat/completions`（`model` 可传 `"default"` 或 `"agent:<插件名>"`）
- **原生会话 SSE**：
  1. `POST /api/chat/sessions`（可选 `plugin_id`、`mounted_kb_ids`）
  2. `POST /api/chat/sessions/{sid}/messages`（返回 SSE 流）

### 3. 结构化决策（System 1）
- **端点**：`POST /v1/decide`（兼容 `/api/v1/decide`）
- **场景**：意图分类、路由分流、快速质检，降低主模型调用成本。

### 4. 统一语音中台（ASR + TTS）
- **音色列表（公开）**：`GET /api/voice/voices?lang=zh|en`
- **语音合成（TTS）**：`POST /api/voice/tts`
  ```json
  {
    "text": "待朗读文本（最长 10,000 字）",
    "voice": "可选音色ID",
    "lang": "zh-CN | en-US | en-GB",
    "speed": 1.0,
    "return_url": true
  }
  ```
  - 特性：内置内容哈希缓存（重复命中零上游计费、响应头 `X-TTS-Cache: HIT`），支持长文本自动分段与多引擎容灾。
- **语音识别（ASR）**：`POST /api/voice/asr`（`multipart/form-data`，支持 `webm/m4a/mp4/ogg/wav/mp3`，服务端自动转 16kHz WAV）

### 5. 统一图像生成与编辑
- **文生图**：`POST /api/images/generations`（`{ "prompt", "size": "1024x1024", "n": 1 }`）
- **图生图 / 风格编辑**：`POST /api/images/edits`（`{ "source_image", "prompt", "prompts": [], "size": "1024x1024" }`）
- **说明**：返回可直接展示的签名 `/api/files/raw?...` URL；多页角色一致性场景建议先生成定妆照，再用 `edits` 衍生后续页面。

### 6. 文件上传与签名访问
- **上传**：`POST /api/files/upload`（`multipart/form-data`，单文件上限 **10MB**），支持常见图片、音频及文档格式。
- **访问**：返回 HMAC 签名 `/api/files/raw?...` URL，可直接放入 `<img>` / `<audio>` 免 Bearer 播放。

### 7. 知识库与文档幂等同步
- **查看可写库**：`GET /v1/knowledge-bases`
- **入库 / 幂等更新**：`POST /v1/knowledge-bases/{kb_id}/documents`（`replace_existing: true` 按标题软删旧文档后重新切片向量化）

### 8. 地理 LBS 服务
- **周边检索**：`POST /api/geo/nearby`（自动 `WGS84 -> GCJ02` 纠偏）
- **中文口语地点检索**：`POST /api/geo/search`（支持谐音纠偏与会话锚点记忆）
- **轻量 IP 省市预猜**：`GET /api/geo/ip`（免登录、静默返回）

### 9. 埋点 SDK、反馈回流与热配置
- **前端埋点 SDK（零依赖）**：
  ```html
  <script src="https://ai-api.ailearning.top/api/analytics/sdk.js" data-app="你的app_id"></script>
  ```
  - 自定义事件：`window.apTrack.track("event_name", { key: "value" })`
  - 身份绑定：`window.apTrack.identify(platformUserId)`
- **反馈 / Bad Case 上报**：`POST /api/ops/feedback`（`{ "rating": 1|-1, "category", "comment", "input_excerpt", "output_excerpt" }`）
- **应用热配置**：`GET /api/ops/config/{app_id}`

---

## 四、统一错误格式与常见状态码

所有错误统一返回信封：
```json
{
  "error": {
    "code": "unauthorized",
    "message": "错误说明"
  }
}
```

| HTTP | 常见 `error.code` | 说明与处理 |
|---|---|---|
| `401` | `unauthorized` | 缺少/失效令牌或凭据错误 |
| `403` | `email_unverified` / `forbidden` | 邮箱未验证或无权访问 |
| `409` | `username_exists` / `email_exists` | 账号名或邮箱已存在 |
| `422` | `validation_error` / `invalid_username` | 入参格式不合规 |
| `429` | `rate_limited` / `account_locked` | 触发限频或连续失败锁定 |

---

## 五、文档获取方式

- **浏览器阅读（免登录）**：`https://ai-api.ailearning.top/api/specs/integration-guide`
- **纯 Markdown（适合喂给 AI 助手）**：`https://ai-api.ailearning.top/api/specs/integration-guide?format=md`
- **OpenAPI 交互文档**：`https://ai-api.ailearning.top/docs`
