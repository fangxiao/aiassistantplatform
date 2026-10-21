# 任务拆解 · 知识库归属与 scope(M43 · KB Ownership Scopes)

- 文档版本:v0.1
- 日期:2026-10-21
- 流程阶段:阶段 3 · 任务拆解
- 依据:[设计 026](../design/026-kb-ownership-scopes.md) / [ADR 0014](../adr/0014-kb-owner-kind.md)
- 里程碑命名:M43 · 知识库归属(用户已确认按推荐默认全量执行)

---

## 1. 概述

落地 owner_kind 归属判别(plugin 库挂 name)、is_official 官方标记、授权链第 5 来源、
API/前端配置面。四项默认裁决:运行时允许自写(kb_plugin_max_docs=1000)、随包分发二期、
成本一期平台兜底、检索不加权。

| ID | 任务 | 依赖 | 优先级 |
|---|---|---|---|
| T1 | 模型:KbOwnerKind 枚举 + owner_kind/is_official 列 + (owner_kind,owner_id) 索引 + 迁移(down_revision=e3a7c9f5b8d1) | — | P0 |
| T2 | 授权链:resolve_allowed_kb_ids 加 plugin_name 参数与第 5 来源;防御过滤扩展 | T1 | P0 |
| T3 | API:create_kb 支持 owner_kind=plugin(作者校验/强制 private);GET /kbs 可见性矩阵;owner 判定泛化;POST /kbs/{id}/official(仅 admin) | T1 | P0 |
| T4 | 运行时写入:收藏/auto_save 目标解析加「当前助手专属库」(优先级:显式>助手库>用户可写库);kb_plugin_max_docs 配额 | T2,T3 | P0 |
| T5 | 前端:/kb 建库弹窗「归属助手」下拉 + 列表徽标(助手库/官方);admin 页官方标记开关 | T3 | P1 |
| T6 | 测试:test_kb_scopes.py(授权链隔离/重部署认领/可见性矩阵/official 权限/配额) | T1–T4 | P0 |
| T7 | E2E 冒烟:fintech 建助手库传资料,会话命中并溯源 | T6 | P1 |

## 2. 依赖关系

```
T1 ─┬─> T2 ─┐
    ├─> T3 ─┼─> T4 ─> T6 ─> T7
    │       │
    └───────┘(T3 亦依赖 T1)
T5 依赖 T3,可与 T4/T6 并行
```
