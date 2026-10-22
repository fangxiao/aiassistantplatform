"""插件清单模型(设计 006 §2 plugin.yaml / 002 §4)。

M4 以结构化 JSON 接收清单(YAML 解析在 M9 CLI 引入 PyYAML 后负责);
字段与 006 plugin.yaml 对齐。
"""

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ResourceDef(BaseModel):
    """插件自有 skill/tool 定义。

    disabled(M51-3/Octop 三级开关·L2):作者声明该工具对本助手停用——
    注册表仍登记(依赖解析不受影响),运行时不下发给模型。
    """

    model_config = ConfigDict(populate_by_name=True)

    id: str
    file: str
    code: str | None = None  # 源码内容 (支持跨机器/分布式部署时服务端持久化存储与加载)
    description: str | None = None
    guidance: list[str] = []  # M39:白牌页引导语(插件方提供,空=平台通用引导)
    schema_: dict | None = Field(default=None, alias="schema")  # JSON 键为 schema
    # 结果语义说明(设计 024 §7):可选,中文一行——说明结果结构与补救方式,
    # 工具结果被压缩时进信封头行;不声明则走通用头行
    result_digest: str | None = None
    # T18.3 编排保障:skill 的"交付必经步骤"声明(如 [tool:image_gen]);
    # 声明后平台在终答前校验 tool trace,缺失自动注入提示补调一次(有界)
    required_tools: list[str] = []



class RecommendedSchedule(BaseModel):
    """插件推荐的定时订阅(20261015 方案 A 轻量版)。

    纯展示元数据:前端据此渲染「订阅」按钮,点击**物化为用户自己的定时任务**
    (调度所有权不变,不改声明式调度架构)。"""
    label: str  # 按钮与任务名,如「每日 token 情报」
    prompt: str  # 物化任务的执行指令
    schedule_type: str = "daily"  # daily / interval / weekly
    daily_at: str | None = None  # "09:00"(schedule_type=daily)
    weekly_day: int | None = None  # 1=周一(schedule_type=weekly)
    interval_minutes: int | None = None  # schedule_type=interval


class PluginUI(BaseModel):
    """插件 UI 声明(设计 028/Octop 吸收②):自定义渲染器入口与绑定清单。"""

    model_config = ConfigDict(populate_by_name=True)

    entry: str  # ESM 入口,如 ui/dist/index.js
    manifest: str = "ui/dist/manifest.json"  # renderer↔block 绑定清单


class UiFile(BaseModel):
    """随包 UI 文件(path 相对插件根,禁越界)。"""

    path: str
    content: str


class PluginManifest(BaseModel):
    """插件清单(对应 plugin.yaml)。"""

    name: str
    display_name: str | None = None  # 中文展示名称（如：微信公众号写作助手）
    title: str | None = None  # display_name 同义别名
    version: str
    description: str | None = None
    guidance: list[str] = []  # M39:白牌页引导语(插件方提供,空=平台通用引导)
    author: str | None = None
    model: str | None = None
    # 截断自动续写轮数(设计 025):None=继承平台默认(默认关);受全局 cap 钳制
    auto_continue_max_rounds: int | None = None
    # 助手自定义渲染器(设计 028/Octop 吸收②):插件可自带前端 ESM 渲染
    # output_block type="plugin.<renderer_id>" 的块;v1 为 vanilla ESM 契约
    # (mount/unmount),React 注入留 v2
    ui: PluginUI | None = None
    # 部署随包的 UI 产物(相对插件根路径 + 文本内容;v1 不收二进制)
    ui_files: list[UiFile] = []
    # 插件钩子(M48/设计 034,Octop 吸收·hook kind):hooks/<name>.py,可选实现
    # async before_llm(messages, ctx) / after_tool(tool_id, result, ctx);仅本插件会话生效
    hooks: list[UiFile] = []
    # 团队编制(M48/设计 035):协调者可派发的成员助手 name 列表;
    # 随发布审批被审;运行时校验成员过审+激活
    team: list[str] = []
    # ACP 出站委派白名单(M49/设计 038-13):可委派的编码 agent;随审批被审
    acp_runners: list[str] = []
    # 工作台指令卡(设计 039/C):一键带 prompt 开聊;活内容卡(渲染器)留 v2
    workbench_cards: list[dict] = []
    # 插件级 http_request 域名白名单(设计 029/hub 1834):精确 host,禁通配符
    # 与 IP;与全局 allowlist 并集生效,SSRF 防御不变;随发布审批一并被审
    http_allowlist: list[str] = []
    depends_on: list[str] = []
    # 20261015 方案 A 轻量版:推荐订阅(前端渲染订阅按钮 → 物化用户级任务)
    recommended_schedule: RecommendedSchedule | None = None
    # T18.3 插件级必经步骤:该插件任一 skill/tool 被执行即纳入终答校验
    # (覆盖"模型不经 skill 直接产出"的形态——writewx 二轮验收发现)
    required_tools: list[str] = []
    skills: list[ResourceDef] = []
    tools: list[ResourceDef] = []

    @field_validator("skills", "tools")
    @classmethod
    def _no_duplicate_ids(cls, v: list[ResourceDef]) -> list[ResourceDef]:
        ids = [r.id for r in v]
        if len(ids) != len(set(ids)):
            raise ValueError("skill/tool id 重复")
        return v


def infer_display_name(description: str | None, default_name: str) -> str:
    """从 description 中智能推导友好的中文展示名称；若无匹配则回退到 default_name。"""
    if not description:
        return default_name
    for sep in ("：", ":", "，", ","):
        if sep in description:
            prefix = description.split(sep, 1)[0].strip()
            if 2 <= len(prefix) <= 25 and any("\u4e00" <= char <= "\u9fff" for char in prefix):
                return prefix
    return default_name


def validate_manifest(manifest: PluginManifest) -> None:
    """结构校验;不通过抛 PluginValidationError(无 DB 依赖)。"""
    import re as _re

    from agentplatform.core.plugin.errors import PluginValidationError

    _HOST_RE = _re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
    if len(manifest.http_allowlist) > 10:
        raise PluginValidationError("http_allowlist 至多声明 10 个域名(设计 029)")
    if len(manifest.workbench_cards) > 6:
        raise PluginValidationError("workbench_cards 至多 6 张")
    for wc in manifest.workbench_cards:
        if not isinstance(wc, dict) or not wc.get("id") or not wc.get("label") or not str(wc.get("prompt") or "").strip():
            raise PluginValidationError(f"workbench_cards 条目须含 id/label/prompt: {wc!r}")
    _SUPPORTED_ACP = {"claude"}
    bad_acp = [r for r in manifest.acp_runners if r not in _SUPPORTED_ACP]
    if bad_acp or len(manifest.acp_runners) > 2:
        raise PluginValidationError(f"acp_runners 仅支持 {'/'.join(sorted(_SUPPORTED_ACP))} 且至多 2 项: {bad_acp}")
    for h in manifest.http_allowlist:
        host = h.strip().lower()
        is_ipv4 = all(p.isdigit() for p in host.split(".")) and len(host.split(".")) == 4
        if not _HOST_RE.match(host) or host != h or "*" in h or is_ipv4 or ":" in host:
            raise PluginValidationError(
                f"http_allowlist 域名非法(须精确 host、小写、禁通配符/IP): {h!r}"
            )
    from agentplatform.core.registry.version import parse

    if not manifest.name.strip():
        raise PluginValidationError("name 不能为空")
    try:
        parse(manifest.version)
    except ValueError as exc:
        raise PluginValidationError(f"version 非法: {exc}") from exc
    for r in manifest.skills:
        if not r.id.startswith("skill:"):
            raise PluginValidationError(f"skill id 必须以 'skill:' 开头: {r.id}")
    for r in manifest.tools:
        if not r.id.startswith("tool:"):
            raise PluginValidationError(f"tool id 必须以 'tool:' 开头: {r.id}")

