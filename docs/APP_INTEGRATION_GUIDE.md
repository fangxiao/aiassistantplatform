# 墨枢（AgentPlatform）上层应用统一接入说明书

> **生产 Base URL**：`https://ai-api.ailearning.top`
> **适用对象**：所有依托墨枢底座的上层应用（`AI Learning Hub`、`学生工作台`、`AI 导游`、`AI 造型`、`BrowserAgent 白泽`、飞书渠道及新孵化 H5/Web/小程序）。
> **核心铁律**：**上层应用一律只调墨枢接口，严禁在业务代码里直连外部大模型/语音/图像供应商 Key**；模型路由、容灾切换、预算限流、行为归因与 Bad Case 回流由墨枢统一托管。

---

## 一、统一鉴权与必传请求头

所有业务接口均使用标准 Bearer 鉴权（由墨枢管理员签发应用专用 PAT，或登录用户的 JWT）：

```http
Authorization: Bearer <PAT_OR_JWT>
X-App-Id: <你的应用标识>
X-End-User-Id: <真实终端用户ID 或 匿名anon_id>
X-Request-Id: <调用方链路追踪ID，可选，缺失则平台自动生成并回传>
```

| 应用 | 规范 `X-App-Id` |
|---|---|
| AI Learning Hub (`ailearning.top`) | `ailearning_hub` |
| 学生工作台 (`student.ailearning.top`) | `student` |
| AI 导游 (`travel`) | `travel_guide` |
| AI 造型 (`hairstyle`) | `ai_styling` |
| BrowserAgent 白泽 (`browseragent`) | `baize` |
| 墨枢通用 WebUI | `platform_web` |

---

## 二、平台 9 大核心能力接口速查

### 1. 轻量大模型直通（无会话 · 最低延迟 · 支持流式/JSON/多模态）
- **端点**：`POST /api/llm/complete`
- **适用场景**：出题、判题、结构化 JSON 抽取、游记生成、实时流式导览讲解、看图分析（图生文）、听音评测（原声多模态）。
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
  - `stream=false`：`{ "content": "...", "parsed_json": {...}, "model": "...", "routed_provider": "...", "usage": {...}, "latency_ms": 680 }`
  - `stream=true`：返回 SSE 事件流：`event: delta`（`{"text": "..."}`）、`event: done`（`{"model", "usage", "latency_ms"}`）、`event: error`。
- **说明**：
  - `audios` 自动经平台 `ffmpeg` 转码为 16kHz 单声道 WAV 送入多模态模型（单段 ≤ 10MB，最多 2 段）；
  - `images` 自动服务端内联 base64，网关零外拉（单张 ≤ 5MB，最多 4 张）。

---

### 2. 完整 Agent 对话与插件调用（有状态 · 工具 · 知识库 · 记忆）
- **方式 A（平台原生会话 SSE）**：
  1. 创建会话：`POST /api/chat/sessions`（可选传 `plugin_id` 指定专家插件、`mounted_kb_ids` 挂载知识库）
  2. 发送消息：`POST /api/chat/sessions/{sid}/messages`（入参 `{ content, images, audios, docs }`，返回 SSE：`status` / `reasoning` / `delta` / `tool_call` / `block_meta` / `done` / `error`）
  3. 富交互卡片回传：`POST /api/chat/sessions/{sid}/blocks/{bid}/interact`
- **方式 B（标准 OpenAI 兼容协议）**：
  - `GET /v1/models`、`POST /v1/chat/completions`（`model` 传 `"default"` 或 `"agent:<插件名>"`，如 `"agent:study-math"`）

---

### 3. 结构化决策模型（System 1 · 秒级分类与路由）
- **端点**：`POST /v1/decide`（同时兼容 `POST /api/v1/decide`）
- **适用场景**：意图分类、是否需要联网/查地图、学习路径分流、内容质检，避免每次烧主对话大模型。
- **底层通道**：统一走 AI 网关 `/v1/systemone`（`unisound:u2-decision`）。

---

### 4. 统一语音中台（ASR 语音转文字 + TTS 语音合成）
- **音色目录（公开）**：`GET /api/voice/voices?lang=zh|en`（内置 16 款中英音色）
- **语音转文字（ASR）**：`POST /api/voice/asr`
  - `multipart/form-data`：`file`（支持 `webm/m4a/mp4/ogg/wav/mp3`，服务端 `ffmpeg` 自动转 16kHz WAV）、`lang`（`zh`/`en`）、`context`（可选提示词）
  - 底层容灾：中文 SenseVoiceSmall → Groq Whisper → MiMo ASR；英文 Groq Whisper 优先。
- **语音合成（TTS）**：`POST /api/voice/tts`（兼容别名 `POST /api/audio/tts`）
  - 入参：
    ```json
    {
      "text": "待朗读文本（最长 10,000 字，自动清洗 Markdown 并按句分段拼接）",
      "voice": "可选，如 mimo:冰糖 / mimo:Chloe / zh-CN-XiaoyiNeural",
      "lang": "可选口音快捷映射: en-GB | en-US | zh-CN",
      "speed": 1.0,
      "return_url": false
    }
    ```
  - 特性：内置 **SHA256 内容哈希磁盘缓存**（二次命中返回 `X-TTS-Cache: HIT`，零上游计费）；`return_url=true` 直接返回可播放的签名 `/api/files/raw` URL；多引擎容灾（MiMo 2.5 TTS → CosyVoice2 → 免费 `edge-tts`）。

---

### 5. 统一图像生成与图像编辑（文生图 + 图生图）
- **文生图**：`POST /api/images/generations`
  - 入参：`{ "prompt": "...", "size": "1024x1024", "n": 1, "model": "可选" }`
  - 出参：`{ "images": [{ "url": "/api/files/raw?..." }], "model": "...", "latency_ms": 4200 }`
- **图生图 / 图像编辑**：`POST /api/images/edits`
  - 入参：`{ "source_image": "data:image/* 或 /api/files/raw URL", "prompt": "换为日系微卷短发", "prompts": ["可选多变体批量"], "size": "1024x1024" }`
  - 出参：`{ "images": [{ "id": "v1", "url": "/api/files/raw?..." }], "failed": [], "latency_ms": 6800 }`
  - 说明：AWS 后端优先直连 Agnes（避开 Cloudflare WAF 1015 拦截），失败自动无缝回落网关 `/v1/images/edits`（`flux-2-dev`）。

---

### 6. 附件上传与签名访问
- **上传**：`POST /api/files/upload`（`multipart/form-data`，支持图片、常见音频 `webm/mp4/m4a/mp3/wav/ogg/flac`、文档 `pdf/md/txt/docx/xlsx/pptx`，上限 **10MB**），返回 HMAC-SHA256 签名 URL（可直接用于 `<img>`/`<audio>` 免 Bearer 播放）。

---

### 7. 公共知识库与文档幂等同步
- **查看可写库**：`GET /v1/knowledge-bases`
- **文本/Markdown 入库与幂等更新**：`POST /v1/knowledge-bases/{kb_id}/documents`
  ```json
  {
    "title": "文章标题",
    "content": "# 正文 Markdown",
    "source_url": "https://ailearning.top/...",
    "tags": ["Agent", "架构"],
    "replace_existing": true
  }
  ```
  - `replace_existing=true` 时按标题软删旧文档后重新向量化切片，支持全站文档 CI 反复重跑零重复。

---

### 8. 用户行为分析、反馈回流与热配置
- **前端行为埋点 SDK（1.96KB 零依赖）**：
  ```html
  <script src="https://ai-api.ailearning.top/api/analytics/sdk.js" data-app="你的app_id"></script>
  ```
  - 自定义埋点：`window.apTrack.track("feature_click", { feature: "tts_play" })`
  - 登录后身份合并：`window.apTrack.identify(userId)`
- **用户反馈 / Bad Case 上报**：`POST /api/ops/feedback`
  - 入参：`{ "rating": 1 或 -1, "category": "hallucination|slow|tts|other", "comment": "...", "input_excerpt": "...", "output_excerpt": "..." }`
- **拉取应用热配置**：`GET /api/ops/config/{app_id}`（平台管理员通过 `PUT /api/admin/ops/configs/{app_id}` 秒级热改模型档位、Prompt、RPM 限流与每日 Token 预算）。

---

### 9. 统一地理 LBS 服务（高德纠偏 · 逆地理 · 智能周边搜索）
- **周边景点/POI 查询**：`POST /api/geo/nearby`
  - 入参：`{ "lat": 39.9163, "lng": 116.3972, "radius_m": 500, "coord_type": "wgs84", "keywords": "", "limit": 5, "session_key": "可选" }`
  - 出参：自动 `WGS84→GCJ02` 纠偏，返回 `{ "address", "city", "gcj02", "pois": [...], "latency_ms" }`。
- **中文口语地点智能检索**：`POST /api/geo/search`
  - 入参：`{ "place": "地名/谐音", "keyword": "咖啡/热干面", "intent": "food | scenic | place", "lat": 39.9, "lng": 116.4, "city": "北京", "session_key": "default" }`
  - 特性：内置高德 `inputtips` 谐音地名纠偏（返回 `resolved_anchor`）、两段式地标+周边检索与多轮会话地理锚点记忆。
- **轻量 IP 省市预猜（免登录/零弹窗）**：`GET /api/geo/ip`（可选 `?ip=114.247.50.2`，缺省自动读取 `CF-Connecting-IP` / `X-Forwarded-For`）
  - 出参：`{ "ok": true, "ip": "...", "province": "北京市", "city": "北京市", "adcode": "110000", "region": "北京市", "latency_ms": 65 }`；私网或境外 IP 平滑返回 `ok: false` 不抛错，适合注册页/初始化静默预填省市。

---

## 三、墨枢底层模型路由优先级总表

| 能力 / 档位 | 第一优先级（主通道） | 第二优先级（自动 Failover） |
|---|---|---|
| **`fast`（极速文本）** | **EagleSine 直连** · `DeepSeek-V4.1-Flash`（~0.7s） | `api.ailearning.top` · `fast` 池 |
| **`default`（均衡主力）** | `api.ailearning.top` · `auto`（含 150ms u2 判级 + 会话粘性） | EagleSine · `DeepSeek-V4.1-Flash` |
| **`multimodal`（视觉/多模态）** | `api.ailearning.top` · `multimodal` 池 | `api.ailearning.top` · `fast` |
| **`strong`（深度强推理）** | `api.ailearning.top` · `all`（支持热配置覆写指定强模型） | EagleSine · `DeepSeek-V4.1-Flash` |
| **文生图 / 图生图** | 文生图走网关 `sensenova`；图生图 AWS 直连 Agnes（避 CF WAF） | 网关 `/v1/images/edits`（`flux-2-dev`） |
| **语音 ASR / TTS** | 墨枢 `core/voice`（ffmpeg 转码 + 多级容灾 + 哈希缓存 + 万字分段 + edge-tts） | 引擎间自动降级 |
| **决策模型 (System 1)** | `api.ailearning.top/v1/systemone`（`u2-decision`） | 失败回退常规对话 |
| **Embedding 向量化** | `api.ailearning.top/v1/embeddings`（`BAAI/bge-m3` 1024 维） | Cloudflare `@cf/baai/bge-m3` |

---

## 四、现有 5 大应用接入收口清单

- **AI 导游 (`travel`)**：将 `gateway/main.py` 中 3 处直连 `api.ailearning.top/v1/chat/completions` 替换为墨枢 `POST /api/llm/complete`（意图抽取与游记用 `model_tier="fast"`，实时导览加 `stream: true`），高德地理能力替换为 `POST /api/geo/nearby` & `POST /api/geo/search`（彻底移除 `travel` 侧 `AMAP_KEY`），ASR/TTS 统一走 `/api/voice/*`。
- **AI 造型 (`hairstyle`)**：将 `src/lib/ai-client.ts` 中 3 处直连替换为墨枢 `POST /api/images/edits`、`POST /api/images/generations` 与 `POST /api/llm/complete`（带 `images`）。
- **AI Learning Hub (`ailearninghub`)**：`worker.js` 的 `/api/tts` 和埋点已接墨枢；将 `/api/chat` 切至墨枢 `/v1/chat/completions`（挂载全站 165 篇知识库 `f0cb74af-a0ca-4acd-a5df-c30a046e59d4`）。
- **学生工作台 (`student`)**：已接入 `/api/llm/complete`、`/api/voice/*` 与埋点 SDK；确认 `PLATFORM_BASE_URL=https://ai-api.ailearning.top` 并挂载 `POST /api/ops/feedback` 点踩回流。
- **BrowserAgent 白泽 (`browseragent`)**：默认 Provider 指向 `https://ai-api.ailearning.top/v1`，按需调用 `/v1/decide` 与 `/v1/knowledge-bases`。
