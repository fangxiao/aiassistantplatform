"""应用配置。

从环境变量 / .env 加载(见 .env.example)。LLM 端点等后续里程碑在此扩展。
"""

from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _find_env_files() -> tuple[str, ...]:
    files = [
        str(Path.home() / ".agentplatform" / ".env"),
        str(Path.home() / ".config" / "agentplatform" / ".env"),
    ]
    cur = Path.cwd().resolve()
    for parent in [cur, *cur.parents]:
        env_p = parent / ".env"
        if env_p.exists():
            files.append(str(env_p))
    return tuple(files)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_find_env_files(), env_file_encoding="utf-8", extra="ignore"
    )

    database_url: str = (
        "postgresql+asyncpg://agentplatform:agentplatform@localhost:5432/agentplatform"
    )
    redis_url: str = "redis://localhost:6379/0"
    # JWT 签名/文件 URL 签名密钥;生产必须经根目录 .env 注入(compose environment
    # 段插值,写 .deploy.env 无效——20261006 轮换时踩坑)。轮换程序见
    # docs/deployment.md「SECRET_KEY 轮换」;llm_endpoints/feishu_bots 密文
    # 需随轮换重加密(core/llm/crypto)
    secret_key: str = "dev-secret-change-me"
    # 默认主 LLM 端点 (个人智能网关 / 直连统一模型网关)
    openai_base_url: str = "https://api.ailearning.top/v1"
    openai_api_key: str = ""
    default_model: str = "auto"  # 全平台统一 auto(20261014 用户决策:网关保 auto 速度与能力)
    # 单次补全输出预算(含推理模型的 reasoning token——GLM-5 系 thinking 计入同账,
    # 多步编排下 8192 曾致最终答复被截断;20260928-1027 起可配,默认 16384)
    llm_max_tokens: int = 16384
    # 工具载荷卸载(设计 024/ADR 0012):0 = 关闭对应压缩
    agent_tool_result_max_chars: int = 6000  # L1 单条工具结果压缩阈值
    agent_tool_aging_start_round: int = 5  # L1.5 轮次老化起始轮(保留最近 2 轮)
    history_message_max_chars: int = 8000  # L2 跨轮历史单条瘦身阈值
    # 截断自动续写(设计 025/hub 20261021-1043):全局默认 0=关;
    # plugin.yaml 声明 auto_continue_max_rounds 覆盖默认,并受 cap 钳制
    agent_auto_continue_max_rounds: int = 0
    agent_auto_continue_rounds_cap: int = 3
    # 启动自动迁移(hub 20261021-1131 事故根治):lifespan 内 alembic upgrade head,
    # 失败即中止启动(schema 错配的服务比不服务更糟);极端情况可 env 关闭
    db_migrate_on_startup: bool = True
    # 助手专属库文档配额(设计 026 §2-1:运行时可自写,配额防膨胀)
    kb_plugin_max_docs: int = 1000
    # doc_view 单次渲染页数上限(设计 027:懒加载,只为被追问的页付费)
    doc_view_max_pages: int = 3
    # 个人工作空间配额(M48.5/设计 037:上传+助手产出合计)
    storage_quota_mb: int = 200
    # 备份保留份数(M51-5)
    backup_retention: int = 5
    # 20261022 用户裁决:远程部署插件初期关闭——开发者须经资质审核后开放;
    # 官方插件仍由服务端 plugins/ 目录随启动播种(全量标记官方出品)
    plugin_remote_deploy_enabled: bool = False
    # 意图预路由试点(设计 040):决策模型先行分类,chat 类裁掉工具。
    # 兜底铁律:开关开但决策不可用时行为与关闭完全一致(现有 LLM loop)。
    decision_enabled: bool = False
    decision_endpoint: str = ""  # AI 网关 /v1/systemone
    decision_api_key: str = ""
    # 网关实测:模型侧 P99 225ms;大陆公网端到端 P50≈1.2s(跨境抖动),
    # 近 CF 节点(生产 EC2)可达 300ms——默认 800ms 平衡,生产可调低
    decision_timeout_ms: int = 800
    # 预路由裁剪的置信门槛:20261102 study-math 实证,数学解题类消息曾被误判
    # chat 而裁掉画图工具——收紧判据描述并提高门槛(0.8),宁可不裁不误裁
    decision_confidence_min: float = 0.8
    # ACP 出站委派(M49/设计 038-13):护栏——超时/单会话次数/输出截断
    acp_run_timeout_s: int = 300
    # 单工具执行超时护栏(H2-4/设计 042;秒,0=不限时):防慢工具/死锁卡死整轮
    agent_tool_timeout_s: int = 120
    acp_run_max_per_session: int = 3
    acp_run_output_max_chars: int = 8000
    # 20261017:调度器开关——本地开发机必须关闭,否则与云端生产调度器
    # 双执行同一批用户任务(重复运行/重复推送/竞态写状态,20261017 凌晨实证)
    scheduler_enabled: bool = True
    available_models: str = '["auto"]'
    multimodal_model: str = "auto"
    # 轻量直通接口(/api/llm/complete)档位模型:为空时回退 default_model
    llm_fast_model: str = ""
    llm_strong_model: str = ""

    # 可选备用容灾 LLM 端点 (由 .env 决定是否启用)
    fallback_openai_base_url: str = ""
    fallback_openai_api_key: str = ""
    fallback_default_model: str = "auto"
    fallback_available_models: str = '["auto"]'

    @property
    def model_list(self) -> list[str]:
        import json
        v = (self.available_models or "").strip()
        if v.startswith("[") and v.endswith("]"):
            try:
                parsed = json.loads(v)
                if isinstance(parsed, list):
                    return [str(m).strip() for m in parsed if str(m).strip()]
            except Exception:
                pass
        return [m.strip() for m in v.split(",") if m.strip()] or [self.default_model]
    # 前端跨域来源(MVP dev:Next.js 3000;生产按环境注入)
    cors_origins: list[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]

    # 浏览器隧道(Browser Tunnel / T11.11)
    browser_tunnel_heartbeat: int = 30  # 服务端心跳探测间隔(秒)
    browser_tunnel_timeout: int = 15  # 心跳探测超时(秒),超时断开
    browser_route_timeout: int = 120  # 端侧动作最长等待(秒)
    # 本地联调用:允许任意登录用户的端侧动作路由到 dev token 注册的浏览器连接。
    # 生产环境必须保持 False——旧逻辑以 secret_key 是否为默认值推断,生产漏配密钥时
    # 会静默跨用户路由,属安全隐患,故改为显式开关。
    browser_dev_route_any: bool = False

    # 远程调试会话(Remote Dev / 设计 007)
    dev_session_ttl: int = 1800  # 调试会话 TTL(秒),默认 30 分钟
    dev_session_max_interactions: int = 100  # 每会话最大消息交互次数

    # 沙箱安全配置 (基于 @anthropic-ai/sandbox-runtime / srt)
    # 当前阶段默认关闭 (旁路模式)，待未来对外开放或托管不可信插件时一键开启
    sandbox_enabled: bool = False
    sandbox_runner_cmd: str = "srt"
    sandbox_high_risk_only: bool = True
    sandbox_timeout_seconds: int = 30

    # 插件发布审批(ADR 0008)。试用阶段默认免审:部署即 approved,跳过 pending_review;
    # 对外开放前置 True 恢复审批制(部署回退待审,防"过审后偷换内容")
    plugin_review_required: bool = False

    # 飞书通道(M22,需求 012):配置 app_id+app_secret 后启动,缺省不启动
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    # 上游大模型异常飞书告警(配置 Webhook 或群 chat_id 任一即生效)
    feishu_alert_webhook: str = ""
    feishu_alert_chat_id: str = ""
    llm_alert_error_threshold: int = 3
    llm_alert_p95_ms: int = 30000
    llm_alert_cooldown_s: int = 600
    # 每日自动巡检 + 飞书经营早报 + 媒体存储自动清理(默认每日 UTC 01:00 = 北京时间 09:00)
    ops_daily_inspect_enabled: bool = True
    ops_daily_inspect_hour_utc: int = 1
    ops_inspect_urls: str = (
        "https://api.ailearning.top/health,"
        "https://ai-api.ailearning.top/api/specs/revision,"
        "https://agent.ailearning.top/,"
        "https://ailearning.top/,"
        "https://student.ailearning.top/,"
        "https://student.ailearning.top/api/health,"
        "https://hairstyle.ailearning.top/,"
        "https://guide.ailearning.top/"
    )
    ops_disk_warn_percent: int = 85
    ops_mem_warn_percent: int = 85
    ops_ssl_warn_days: int = 15
    ops_inspect_retention_days: int = 30
    ops_tts_cache_ttl_days: int = 30
    ops_upload_ttl_days: int = 30
    # 通道会话默认绑定的助手插件名(空=平台默认助手)
    feishu_default_plugin: str = ""
    # 语音转写(P3-10,可选):OpenAI 兼容 /audio/transcriptions 端点;空=语音不转写
    feishu_asr_url: str = ""
    feishu_asr_key: str = ""
    feishu_asr_model: str = "whisper-1"

    # 邀请码制(M24/需求 013):生产公网开启;本地开发/测试可关
    invite_required: bool = True

    # GitHub OAuth 联登(M24/需求 013):缺失时 /auth/github 返回 503
    github_client_id: str = ""
    github_client_secret: str = ""

    # 上下文压缩(M21 P3/ADR 0011):历史估算超阈值触发滚动摘要
    context_compact_max_tokens: int = 24000
    context_compact_keep_recent: int = 12  # 保留最近 N 条消息原文

    # 知识库(M12,设计 008)
    kb_embedding_dim: int = 1024  # 与迁移中 vector 维度一致,变更需全量重算
    kb_embedding_model: str = ""  # 兜底 embedding 模型名;空则仅用端点表中 embedding 类型端点
    kb_max_document_mb: int = 20  # 单文档大小上限
    kb_max_documents_per_kb: int = 500  # 单库文档数上限
    kb_chunk_tokens: int = 512  # 切分目标长度
    kb_chunk_overlap_tokens: int = 50  # 切分重叠
    kb_search_top_k: int = 5  # kb_search 默认返回条数
    kb_query_rewrite: bool = True  # 检索前结合对话改写 query(指代消解,多一次轻量 LLM 调用)
    # 内容型连接器(M13,设计 009):网页抓取边界与调度节奏
    connector_fetch_timeout_s: int = 15  # 单页请求超时
    connector_max_page_bytes: int = 5 * 1024 * 1024  # 单页正文上限
    connector_max_pages: int = 200  # 单次同步页数上限(配置可调小,不可超此硬顶)
    connector_concurrency: int = 4  # 单源同步并发抓取数
    connector_user_agent: str = "AgentPlatformConnector/0.1 (+https://ailearning.top/bot)"
    connector_scheduler_tick_seconds: int = 60  # 调度器扫描间隔
    # 定时唤醒 agent(M15,设计 011)
    scheduler_tick_seconds: int = 60  # 任务调度扫描间隔
    scheduler_max_tasks_per_user: int = 10  # 每用户任务数上限
    scheduler_max_concurrent: int = 3  # 全局并发运行上限,超出顺延下个 tick
    scheduler_run_timeout_s: int = 300  # 单次运行超时(20261010:600s 太长,LLM 单请求 300s 上限)
    # M33:重试策略可配(M32 固定一次/20s)——delay 按第几次线性退避(delay×attempt)
    scheduler_retry_attempts: int = 1  # 失败后额外重试次数
    scheduler_retry_delay_s: int = 20  # 首次重试等待秒数
    # M33:运行历史保留天数(task_runs 及其会话/消息/交付物;0=永久保留)。
    # 每次运行建一个会话,多用户长期不清理会无限增长(20261011 功能盘点)
    scheduler_run_retention_days: int = 90
    # 安全收敛(2026-09-17)
    file_serve_roots: list[str] = []  # /api/files 允许访问的额外根目录(绝对路径);默认仅 cwd 与 ~/.agentplatform
    allow_self_promote_developer: bool = False  # 注册接口是否允许自选 developer 角色(仅本地开发开)
    # 用户体系 bootstrap(T20.2,设计 015 §6):首个 admin 幂等引导
    initial_admin_email: str = ""  # 空=跳过 bootstrap
    initial_admin_password: str = ""  # 空=创建时随机生成并日志提示
    # 联网搜索(M15 P1):provider=tavily(需 WEB_SEARCH_API_KEY)/searxng(自托管,免费无限)
    web_search_api_key: str = ""
    web_search_provider: str = "tavily"
    searxng_base_url: str = "http://localhost:8888"
    # 生图(M18):OpenAI 兼容 /images/generations;凭据缺省复用主 LLM 端点(同网关零配置)
    image_gen_model: str = ""  # 空=网关默认生图模型
    image_gen_base_url: str = ""  # 空=复用 openai_base_url
    image_gen_api_key: str = ""  # 空=复用 openai_api_key
    image_gen_size: str = "1024x1024"
    # html_render 渲染 sidecar(T18.17):内网服务地址,独立容器承载 Playwright+Chromium
    render_service_url: str = "http://render:8001"
    # 平台 API 公网/浏览器可达基址(空=返回相对 /api 路径):签名文件 URL 由此拼绝对地址,
    # 供 HTML 产物 <img>、blob 预览页等无法携带 Bearer 的消费方直接访问
    public_api_base: str = ""
    # Web 公网基址(M24 P2):邮箱验证等外发链接的跳转目标
    public_web_base: str = "http://localhost:3000"
    memory_max_per_user: int = 50
    # agent-hub CLI 路径(空=init 不接入总线;开发态便利,见 cli/main._wire_hub)
    hub_cli: str = ""  # 每用户长期记忆条数上限(超出淘汰最旧)
    # 通用动作(M17):允许 agent 调用的域名白名单;空=工具禁用(安全默认)
    action_http_allowlist: list[str] = []
    action_require_confirm: bool = True  # 写操作(POST/PUT/PATCH/DELETE)须用户在确认框确认
    # 通知出口(成熟度④):SMTP 发件(空=禁用邮件);webhook 无需配置按任务传入
    notify_smtp_host: str = ""
    notify_smtp_port: int = 465
    notify_smtp_user: str = ""
    notify_smtp_pass: str = ""
    notify_from: str = ""
    # E2E 测试旁路(20261009):本地/测试环境关闭注册登录限频;生产保持 False
    e2e_no_ratelimit: bool = False
    # M38(RFC-01):启用内置数据脱敏拦截器(身份证/手机号/银行卡)
    interceptor_data_masking: bool = False
    # 邮箱强制验证(20261010 家庭场景):登录须已验证;SMTP 未配时注册 fail-fast
    email_verification_required: bool = True
    # 账号名免邀请码开放注册开关:防恶意批量注册
    username_register_enabled: bool = True
    # 注册邮箱域名白名单(逗号分隔可覆盖):保证验证邮件可靠送达
    # 仅保留国内域+自有域:个人发信通道(QQ SMTP)对海外域送达不可靠,静默丢弃
    # (20261010 实测 gmail 收不到);阿里云邮件推送上线后恢复 gmail/outlook 等
    supported_email_domains: str = "163.com,126.com,qq.com,foxmail.com,ailearning.top,139.com,189.cn,sina.com,sohu.com,aliyun.com,vip.163.com,yeah.net,139.com"
    # 20261022 用户裁决:停用跨项目默认共享挂载——与「公共库须由助手带入」的收紧
    # 精神一致(旧共享工作区为空库,自动挂载只产生噪音);存量会话不受影响
    kb_shared_workspace_slug: str = ""

    # 统一语音服务层(core/voice,反哺清单 P0-1)
    voice_mimo_base_url: str = "https://api.xiaomimimo.com/v1"
    voice_mimo_api_keys: str = ""  # 逗号分隔多 Key 轮询
    voice_mimo_asr_model: str = "mimo-v2.5-asr"
    voice_mimo_tts_model: str = "mimo-v2.5-tts"
    voice_mimo_tts_voiceclone_model: str = "mimo-v2.5-tts-voiceclone"
    voice_profile_max_per_user: int = 5
    voice_profile_max_bytes: int = 5 * 1024 * 1024
    # M56:跨应用统一积分账本默认策略（可在 app_configs.config 按应用热覆盖）
    points_welcome_bonus: int = 2000
    points_daily_checkin_bonus: int = 100
    points_daily_earn_limit: int = 200
    points_daily_redeem_limit: int = 3
    voice_siliconflow_base_url: str = "https://api.siliconflow.cn/v1"
    voice_siliconflow_api_key: str = ""
    voice_siliconflow_asr_model: str = "FunAudioLLM/SenseVoiceSmall"
    voice_groq_base_url: str = "https://api.groq.com/openai/v1"
    voice_groq_api_key: str = ""
    voice_groq_asr_model: str = "whisper-large-v3-turbo"
    voice_groq_proxy: str = ""
    voice_asr_priority: str = "fast"  # fast (SenseVoice/Groq 优先, MiMo 兜底) | mimo (MiMo 优先)
    voice_default_tts_voice: str = "zh-CN-XiaoyiNeural"
    voice_tts_timeout_s: float = 5.0  # 单引擎 TTS 超时(秒): 压低以快速 failover, 避免朗读卡顿 15s+
    voice_tts_connect_timeout_s: float = 3.0

    # 公开免登录应用发布模式限流(assistant_access,反哺清单 P0-2)
    public_app_rate_limit_per_min: int = 20
    public_app_daily_limit: int = 200

    # 高德 LBS 公共工具包(tool:geo_*,反哺清单 P1-1)
    amap_key: str = ""

    # 图生图 / 图像编辑工具(tool:image_edit,主备通道 + 熔断保护)
    image_edit_base_url: str = ""  # 空则回落 image_gen_base_url / openai_base_url
    image_edit_api_key: str = ""  # 空则回落 image_gen_api_key / openai_api_key
    image_edit_model: str = ""
    image_edit_protocol: str = "openai_edits"  # openai_edits | json_generations
    fallback_image_edit_base_url: str = ""
    fallback_image_edit_api_key: str = ""
    fallback_image_edit_model: str = ""
    fallback_image_edit_protocol: str = "openai_edits"
    image_edit_cb_threshold: int = 3
    image_edit_cb_cooldown_s: int = 60


settings = Settings()


