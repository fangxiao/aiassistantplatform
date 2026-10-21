# 024 · 工具载荷卸载设计(Tool Payload Offload)

- 文档版本:v0.2
- 日期:2026-10-21(v0.2 同日确认:L1/L2、会话内老化、声明式摘要三项均进本期)
- 流程阶段:阶段 2 · 设计(已确认)→ 阶段 3 任务拆解见 [tasks/020](../tasks/020-tool-payload-offload.md)
- 来源:[Octop 分析报告](../research/octop-analysis.md) P0 #1(UI payload 卸载)
- 关联:003-ui-components(消息信封)、016-harness-robustness、ADR 0011(上下文压缩)、ADR 0012(本设计决策)

## 1. 背景与问题

Octop 的 UI payload 卸载解决「一个 tool result 四类消费者(LLM/UI/历史/导出)」:大结果剥到
`ToolMessage.artifact`,不进模型请求。对照核查我们现状(2026-10-21,以代码为准):

| 路径 | 现状 | 结论 |
|---|---|---|
| 富交互 blocks 跨轮回灌 | `blocks_to_text` 仅提取 markdown block(`core/message/service.py:13`),table/card 等组件数据**不回灌** LLM | 已天然卸载,无需处理 |
| **会话内工具结果** | loop 每轮 `messages.append({"role":"tool",...,"content":result})`(`core/agent/loop.py`),一次 run 最多 10 轮,全部整段滞留模型上下文 | **痛点 1** |
| **巨幅 markdown 产物跨轮回灌** | HTML 文章等终答正文进 markdown block,`build_history` 原文回灌,直到 30 条截断或 0.7 窗口触发 ADR 0011 摘要 | **痛点 2** |
| 可打开成果的数据面 | artifacts 域(M25/设计 019)已登记 html/image/报告文件 | 已有,复用 |

痛点 1 有生产证据:工单 20261020-1418-b7da6b(offline-fintech-expert)——领域计算工具 +
多个 output_block + 知识库检索组合链路 6 轮内耗尽上下文,已算出的真实数据因无终答轮全部丢弃
(先期对策:放宽 MAX_ITERATIONS 至 10 + 末轮截断提示,治标;本设计治本)。

痛点 2 证据:writewx 长文流,正文 HTML 常超 3 万字符,次轮起每轮整段回灌。

## 2. 目标 / 非目标

**目标**
1. **L1**:单次 run 的模型上下文中,过大的工具结果以压缩信封替代,数据不丢(前端/落库不受影响);
2. **L1.5 老化**:多轮长链路中,较早轮次的工具结果归档为短摘要,近期轮次保持完整;
3. **L2**:跨轮历史中,巨幅 assistant 产物以「摘录 + 交付物引用」回灌,原文仍在 DB blocks;
4. **声明式摘要**:工具可声明 `result_digest` 结果语义说明,让压缩信封对模型更友好;
5. 前端契约零变更、存量插件零改动(result_digest 为可选字段)。

**非目标**
- 不改 22 种 ContentBlock 信封规范(那是 P0 #2 插件渲染器的事);
- 不动 ADR 0011 跨轮摘要机制(互补:0011 管"轮次淘汰",本设计管"单条瘦身");
- 不持久化完整工具结果到服务端(ToolTrace 全文现状即不落库,维持);
- 不对用户消息瘦身(用户输入是任务语义源头;doc_context 已有 30000 字符上限)。

## 3. 方案总览

```
工具执行(result)
    │
    ├─ 完整 result ──► ToolTrace 事件(SSE 下发前端,现状不变;事件先于 append)
    │
    └─ 控制面副本 ──► L1 压缩(单条阈值) ──► messages.append(role=tool)
                        ▲
     每轮开始:L1.5 老化(≥起始轮时,归档较早轮次的工具消息,幂等)
                                          │
run 结束,assistant blocks 落库(原文不变)──► L2 瘦身(build_history 投影)──► LLM 历史
```

原则:**压缩只发生在「给模型看的副本」上;数据面(前端事件、DB blocks、artifacts)永远拿原文。**

## 4. L1 · 会话内工具结果压缩

**触发点**:`core/agent/loop.py` 工具结果 append 前(execute 返回 result 之后)。

**规则**:单条 result 字符数 > `settings.agent_tool_result_max_chars`(默认 6000,0=关闭)时,
替换为压缩信封:

```
【工具结果已压缩:完整 {N} 字符,保留首尾摘录{;result_digest}】
{头部 head_chars 字符}
……(中段 {省略数} 字符省略)……
{尾部 tail_chars 字符}
```

- 常量:`TOOL_RESULT_HEAD_CHARS = 3000`、`TOOL_RESULT_TAIL_CHARS = 1000`
  (首部承载结构化开头/字段名/结论摘要,尾部承载总计行——对 kb_search 检索块、
  领域计算输出、http_action JSON 均成立;命名常量,禁魔法数);
- 按 Unicode 字符计(与 `_MAX_DOC_CONTEXT_CHARS` 同口径),先 strip 再计;
- 恰好等于阈值不压缩(严格大于);空结果由既有标准化逻辑接管,不重复处理;
- 无显式豁免清单:短结果(output_block 确认串、preview 状态 JSON)天然低于阈值,
  阈值即豁免,少一条特判少一处漂移。

## 5. L1.5 · 会话内按轮次老化(v0.2 确认纳入)

**动机**:单条阈值管不住"多条中等结果 × 多轮累积"(工单 1418 的组合链路形态);
末两轮完整结果是终答素材,更早的则只需"知道算过什么"。

**规则**(每轮模型调用前,作用于本轮 `messages` 列表):
- 当前轮号 n ≥ `settings.agent_tool_aging_start_round`(默认 5,0=关闭)时触发;
- 已完成轮次中,保留最近 `AGING_KEEP_RECENT_ROUNDS = 2` 轮的工具消息不动,
  更早轮次的工具消息替换为归档信封:

```
【早期工具结果已归档,如需完整数据可再次调用该工具】
{当前内容首 800 字符}
……(后续省略)……
{当前内容尾 200 字符}
```

- **幂等**:已归档的索引不再处理(归档标记前缀识别/索引集合);
- 归档作用于"当前内容"——已过 L1 的信封再归档,天然保留其头部语义行;
- 归档提示明确告诉模型补救路径(重新调用),不隐瞒信息被删的事实。

**实现注记**:loop 内记录每轮工具消息的索引(`tool_msg_rounds`),只原地改写内容,
不增删条目——索引在 `run_before_llm` 拦截器重绑定 messages 前仍有效。

## 6. L2 · 跨轮历史瘦身

**触发点**:`core/message/service.py` `build_history` 的逐条投影(取 `message_text` 后)。

**规则**:单条 assistant 文本 > `settings.history_message_max_chars`(默认 8000,0=关闭)时:

1. 投影为「头部 2000 + 尾部 500 + 截断标记」(`HISTORY_HEAD_CHARS/HISTORY_TAIL_CHARS`);
2. 若该消息 created_at ±120s 内存在同会话 artifact 行(M25 登记过 html/image/报告),
   附加一行 `〔完整内容已作为交付物保存:{标题}〕`(邻近匹配,匹配不到不附,不引入强依赖);
3. **只改投影,不改 DB blocks**——前端历史渲染、导出、摘要(ADR 0011 以 DB 为源)均不受影响。

## 7. 声明式摘要 result_digest(v0.2 确认纳入)

L1 的 head/tail 是"无知识压缩"。工具作者最清楚自己的结果结构,允许声明一行语义说明:

- **plugin.yaml** 资源条目可选字段 `result_digest: str`(中文一行,说明结果结构与
  补救方式,如"分页数据,头部含总数字段;需要更多请带 page 参数重调");
- 链路:`ResourceDef.result_digest` → `register()` → `skill_tools.result_digest`
  (nullable Text 列,**无需回填**,迁移仅加列)→ loop 压缩时读取;
- 压缩信封头行追加 `;{result_digest}`,声明了就用,没声明走通用头行;
- **平台内置工具**用静态映射 `BUILTIN_RESULT_DIGESTS`(kb_search/web_search/http_action),
  不改种子数据,零迁移成本;
- 可选字段向后兼容:存量插件不写即无,validate 不强制。

## 8. 与 Octop 方案的差异(为什么照抄 artifact 字段不行/不必)

| | Octop | 本设计 |
|---|---|---|
| 病灶 | ToolMessage 全文进 LangGraph checkpointer,**每轮回灌** | 跨轮只回灌 markdown 文本(信封已隔离);病灶在会话内累积与 markdown 巨产物 |
| 手段 | 新增 `ToolMessage.artifact` 字段,数据外置 | **压缩投影**:不加消息字段,模型副本瘦身 |
| 多轮累积 | checkpointer 全量 | 本设计 L1.5 老化显式治理 |
| 数据面 | artifact 随 WS 帧/历史持久化 | 沿用既有数据面(SSE 事件 + DB blocks + artifacts 域) |

理由:我们的消息模型 blocks 即数据面,LLM 投影与存储天然分离(`build_history` 只取文本),
补上阈值压缩 + 老化即可达到同等效果;引入 artifact 字段反而要动 Message schema 与前端契约。

## 9. 配置项

| 配置 | 默认 | 说明 |
|---|---|---|
| `settings.agent_tool_result_max_chars` | 6000 | L1 单条工具结果压缩阈值,0=关闭 |
| `settings.agent_tool_aging_start_round` | 5 | L1.5 老化起始轮,0=关闭;保留最近 2 轮为常量 |
| `settings.history_message_max_chars` | 8000 | L2 单条历史消息瘦身阈值,0=关闭 |

三阈值均可关(0),出问题秒回退,不构成行为锁定。

## 10. 验收标准

1. 构造复现工单 1418 形态的链路(kb_search 大结果 + output_block 大表 + 领域计算,
   ≥6 轮),单 run 全程上下文估算 ≤ 窗口 × 0.8,且终答引用了工具输出的关键数字;
2. L1:信封含原文前 3000 与后 1000 字符及总长说明;声明 result_digest 的工具信封含其声明;
3. L1.5:第 5 轮起,第 1~(n-3) 轮工具消息为归档信封(幂等,重复轮不重复归档),
   最近 2 轮保持完整;
4. L2:writewx 长文会话,次轮 LLM 请求体中该消息 ≤ 2000+500+标记长度;
   有 artifact 登记时附交付物引用行;前端历史列表显示原文全文(不受投影影响);
5. 三个阈值分别置 0 时行为与现状逐字节一致(关闭开关回归);
6. E2E 冒烟:正常短结果工具链路、SSE 事件流、草稿 finalize 均不变。

## 11. 测试计划

- **单元**(新 `test_payload_compact.py`):压缩函数边界(阈值等于/超 1/多字节/纯空白)、
  老化函数(幂等/保留窗口/空轮)、L2 投影(超长换摘录/无 artifact 不附引用/阈值 0 直通);
- **集成**:loop 内消息序列断言——大结果工具被压缩、老化在正确轮次触发、
  ToolTrace 事件仍是全文;build_history 对 DB 行的投影正确(真实 PG fixture);
- **E2E 冒烟 + 关键路径实测**(遵循验证标准):工单 1418 复现场景跑通并人工核对终答质量。

## 12. 实现落点(供任务拆解)

| 变更 | 文件 |
|---|---|
| 压缩函数族(新模块) | `core/agent/payload_compact.py` |
| L1/L1.5 接入 | `core/agent/loop.py`(append 前压缩;每轮开始老化) |
| L2 投影瘦身 | `core/message/service.py` build_history |
| result_digest 链路 | `core/registry/model.py`(列)、`core/registry/service.py`(register 透传)、`core/plugin/manifest.py`(ResourceDef)、`core/plugin/loader.py`(透传)、新迁移 |
| 配置 | `agentplatform/config.py` |
| 测试 | `agentplatform/tests/test_payload_compact.py` + loop/历史集成断言 |

预计净新增 ~300 行(含测试与迁移),迁移仅加一列。
