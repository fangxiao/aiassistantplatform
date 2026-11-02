# 设计 040 · 意图预路由试点(决策模型 + 三层兜底)

- 版本:v1.0 · 2026-11-02
- 上游:决策模型场景梳理(2026-11-02 用户裁决试点 A + 兜底要求)
- 关联:AI 网关 `POST https://api.ailearning.top/v1/systemone`(Kev/Jev,规格待网关回复)

## 1. 目标

用户消息进 LLM loop 前,先由决策模型(u2-decision)做意图分类:
「chat(直接答,无需工具)」→ 本轮不下发工具(省 tool schema tokens 与
工具调用往返);其余 → 走现有完整 loop。

## 2. 兜底链(用户硬性要求:决策挂了必须能用大模型)

```
决策模型 → 任何异常/超时/低置信 → 现有 LLM 完整 loop(与今日行为逐位一致)
```

- 兜底不是另一次调用,而是**跳过裁剪**:分类失败=不裁剪工具,行为回退到今天;
- 决策路径自带超时(默认 300ms)与总开关 `decision_enabled`(默认关);
- 协议规格未接入前,真实适配器抛 `DecisionUnavailable` → 恒走兜底,
  开关打开也无风险(规格到位后填充 KevJevClient.request)。

## 3. 模块与挂点

- 新模块 `agentplatform/core/agent/decision.py`:
  - `DecisionUnavailable` / `PreRouteResult(label, confidence, source)`
  - `DecisionClient` 协议 + `KevJevClient`(规格待填)+ `MockClient`(测试)
  - `pre_route(message, history_tail) -> PreRouteResult`:开关/超时/置信度闸
  - `maybe_prune_tools_for_intent(tools, message, history_tail) -> tools`:
    loop 唯一调用点;关闭或兜底时原样返回(引用不变,零开销)
- 挂点 `loop.py stream_agent`:`build_tools(...)` 之后调用上述函数;
  label=chat 时仅保留 `output_block`(富渲染能力,与检索无关,不裁)。
- 配置(Settings):`decision_enabled=False` / `decision_endpoint` /
  `decision_api_key` / `decision_timeout_ms=300` / `decision_confidence_min=0.6`

## 4. 标签集(一期闭集)

`chat | tools`(tools 泛指"需要工具/检索")。二期扩 `kb / web / tool`
精细路由(Kev/Jev 标签能力待网关答复后定,见梳理清单 Q4)。

## 5. 验收标准

- A1 开关关:一切行为与今日一致(函数原样返回,零额外调用)
- A2 决策说 chat:首轮 LLM 请求不含非 output_block 工具;LLM 直答
- A3 决策异常/超时/低置信:工具全量下发,行为同今日(兜底)
- A4 决策耗时受 timeout_ms 钳制,超时即兜底不阻塞对话
- A5 单测覆盖:chat 裁剪/异常兜底/低置信兜底/关闭直通/output_block 保留

## 6. 协议规格摘要(2026-11-02 网关答复)

- `POST /v1/systemone`,Bearer key;body 三要素:`state`(string/object/对话数组)
  + `questions`(题型 choice/noul/score,可批量)+ `model`(可省,自动注入 u2-decision)
- **choice 必须显式传 criteria**(不传静默退化 A/B 二选一);候选 ≤26;
  criteria 开放集——预路由直接传 {chat, tools} 定义
- 响应 `answers.<field>.choice/.confidence`(choice)/`noul` 为 P(true)≥0.5 判真
- 错误:401 invalid_api_key / 429 rate_limited / 400 invalid_decision_request;
  上游错在 `base_resp.status_code`(100001 参数/100105 无权限)
- 时效:模型侧 P99 225ms;**大陆公网端到端 P50≈1.2s**(跨境抖动),
  近 CF 节点(生产 EC2 悉尼)300ms 可达 → timeout 默认 800ms,
  生产可调低;连接池复用 TLS
- 幂等:state+questions 纯函数,重试安全(网关不自动重试;一期不重试,
  预算内重试无意义)
- 计费:仅输入侧 token,单题 56-70;参考 ¥0.5/百万输入(vs chat 路由
  500+100-300 token、1-3s——成本 1/3-1/5、延迟 1/10)
