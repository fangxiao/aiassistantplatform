# 设计 041 · tool:decide 内置工具(决策模型开放给插件,T2)

- 版本:v1.0 · 2026-11-02
- 上游:设计 040(预路由试点)+ 场景梳理(2026-11-02 用户裁决 T2 先做)
- 定位:注册表第 23 项内置资源,插件 `depends_on tool:decide@^1.0` 声明即用

## 1. 目标

把 u2-decision 决策模型封装为平台内置工具,插件 skill 在对话中途可做
高频小决策(选择/是否),不必为"是非题"烧一次 chat 大模型。
Kev/Jev 协议由平台封装(插件环境无网关 key,Client-Server 解耦红线)。

## 2. 工具接口

```json
POST(经 agent loop 调用)tool:decide
{
  "state": "string 或 object(任务上下文)",
  "question": "题目指令,如 Select handling category.",
  "criteria": {"refund": "退款流程", "resend": "补发"}   // 可选
}
```

- **有 criteria → choice 题**(标签开放集,≤26 个,必须显式传——协议防 A/B 退化)
- **无 criteria → yes_no 题**(noul,返回 P(true),≥0.5 判真)
- score 题型留 v2(语气分级等可用有序 choice 近似)

## 3. 返回与兜底铁律

- 成功:`{"ok": true, "type": "choice", "answer": "investigate", "confidence": 0.82, "probabilities": {...}}`
  或 `{"ok": true, "type": "yes_no", "answer": true, "probability": 0.87}`
- **网关不可用(未配置/超时/限流/协议错):`{"ok": false, "fallback": true, "answer": null}`**——
  工具永不抛错,skill 按 fallback 自行回退(如走 LLM 路径或规则),与 040 兜底铁律同宗
- 结果附 probabilities 全分布,skill 可自定阈值

## 4. 治理

- 限频:60 次/分钟/用户(复用进程内滑窗;防 skill 循环里失控调用)
- 计费:输入侧 token 记 loop 工具轨迹(tool_trace 既有链路),owner 归插件
- 下发条件:depends_on 声明才挂载;未配置网关时工具仍下发(fallback 返回
  明确提示,LLM 可告知用户——与 web_search 未配置降级同款语义)

## 5. 实现挂点

- `agentplatform/core/agent/decide_tool.py`:RESOURCE + run(args, user_id)
- `decision.py` 重构:KevJevClient 增底层 `ask(state, questions)`,
  预路由 request() 与 decide_tool 共用(连接池/超时/错误归一不重复)
- `loop.py` 特判分发(与 web_search 同款);`registry/builtin/__init__.py` 登记 ALL
- 测试:choice/yes_no 映射、参数校验、兜底形态、限频、种子计数自适应
