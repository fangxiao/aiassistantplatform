# 任务拆解 · 工具载荷卸载(M42 · Tool Payload Offload)

- 文档版本:v0.1
- 日期:2026-10-21
- 流程阶段:阶段 3 · 任务拆解
- 依据:[设计 024](../design/024-tool-payload-offload.md) / [ADR 0012](../adr/0012-tool-payload-offload.md)
- 里程碑命名:M42 · 工具载荷卸载

---

## 1. 概述

设计 024 三项机制(L1 单条压缩 / L1.5 轮次老化 / L2 历史瘦身)落地,含 result_digest
声明式摘要链路与三个可关闭配置。原则:压缩只作用于模型副本,数据面(前端事件/DB blocks/
交付物)不变。

优先级:全部 P0(生产工单 20261020-1418-b7da6b 驱动);T7 为 P1 打磨。

## 2. 任务表

| ID | 任务 | 依赖 | 优先级 |
|---|---|---|---|
| T1 | 新模块 `core/agent/payload_compact.py`:compact_tool_result / age_tool_result / compact_history_text / apply_tool_result_aging / BUILTIN_RESULT_DIGESTS + 常量 | — | P0 |
| T2 | `config.py` 三配置项(agent_tool_result_max_chars=6000 / agent_tool_aging_start_round=5 / history_message_max_chars=8000) | — | P0 |
| T3 | loop 接入:append 前 L1 压缩(digest_hint=resource.result_digest ∪ 内置映射);轮开始 L1.5 老化(tool_msg_rounds 簿记,幂等) | T1,T2 | P0 |
| T4 | result_digest 链路:SkillTool 列 + register() 透传 + ResourceDef 字段 + loader 透传 + 迁移(仅加列,down_revision=a1b2c3d4e5f6) | T1 | P0 |
| T5 | build_history L2 投影:超长 assistant 文本换摘录,artifact ±120s 邻近引用 | T1,T2 | P0 |
| T6 | 测试:`test_payload_compact.py` 单元 + loop 消息序列集成断言 + build_history 投影(PG fixture) | T1–T5 | P0 |
| T7 | E2E 冒烟:工单 1418 复现场景(≥6 轮组合链路)跑通,人工核对终答引用关键数字;writewx 长文次轮请求体瘦身验证 | T6 | P1 |

## 3. 依赖关系

```
T1 ─┬─> T3 ─┐
T2 ─┘   │   ├─> T6 ─> T7
T4 ────>│   │
T5 ─────┴───┘
```

## 4. 验收对照

见设计 024 §10 六条验收标准;T6 覆盖 2/3/4/5,T7 覆盖 1/6。
