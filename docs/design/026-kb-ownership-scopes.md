# 026 · 知识库归属与 scope 设计(助手专属库 + 官方库标记)

- 文档版本:v0.1(待确认)
- 日期:2026-10-21
- 流程阶段:阶段 2 · 设计
- 来源:用户发起的权限模型讨论(2026-10-21,两轮修正后定稿方向)
- 关联:008-knowledge-base(授权链 §3.3)、20261015-personal-kb、ADR 0007(插件 name 唯一)、ADR 0008(三档角色)、ADR 0014(本设计决策)

## 1. 背景与目标

现状三种归属:个人库(private)、多成员共享库(shared,kb_members 挂用户清单)、
公共库(public)。缺两类:

1. **助手专属库**:作者沉淀的领域语料,只在助手自己的会话里可检索——不进用户库列表、
   不污染全局命名空间、不依赖用户手动挂载;
2. **官方库**:public 之上的治理语义(平台背书),与开发者发布的普通公共库区分。

**身份模型不动**:平台只有 admin ⊃ developer ⊃ user 三档(ADR 0008),本设计不引入
任何组织/团队实体——plugin 库是「资源挂在插件上」,与 shared 库「资源挂在用户清单上」
同构,只是 owner_kind 不同。

## 2. 决策摘要(含四项默认裁决)

方向已经用户确认(4-scope 模型 + 配置入口布局);四项开放问题按推荐默认落稿,
**实现前可改**:

| # | 问题 | 默认裁决 |
|---|---|---|
| 1 | 插件运行时能否自写专属库 | **允许**(助手即 owner 语义):会话收藏/定时 auto_save 的目标列表加入当前助手的专属库;配额 `kb_plugin_max_docs`(默认 1000 文档/插件)防膨胀 |
| 2 | 语料随插件包分发 | **二期**:本期仅做开发态建库/传文档;manifest 预留 `kb_seed` 字段名不实现 |
| 3 | 成本归属 | 一期平台兜底,按插件记 embedding 用量(洞察页可见),计费挂钩留二期 |
| 4 | 检索加权 | 一期纯相似度不加权;retriever 预留 source 权重参数位 |

## 3. 数据模型(迁移 M43)

`knowledge_bases` 加两列一索引,不动 visibility 枚举:

| 字段 | 类型 | 说明 |
|---|---|---|
| `owner_kind` | enum `kb_owner_kind`(user/plugin),server_default 'user' | 归属判别;plugin 库 visibility 固定 private |
| `is_official` | bool, default false | 官方标记:仅 admin 可设,仅 public 库可标 |
| 索引 | `(owner_kind, owner_id)` | 授权链第 5 来源的查询路径 |

**owner_id 语义扩展**:user 库存 user uuid 字符串(现状);plugin 库存**插件 name**——
ADR 0007 保证 name 全局唯一且同名重部署原地覆盖,故插件重部署后专属库**自动重新认领**,
无需迁移挂钩。插件卸载不删库(orphan 保留,作者可在 /kb 页清理)。

不加新 visibility 值的理由:`shared` 那次 `ALTER TYPE ADD VALUE` 不可回滚的教训;
plugin 库的可见性完全由归属规则推导(见 §4),不需要枚举表达。

## 4. 授权链(第 5 来源)

`resolve_allowed_kb_ids`(core/kb/search_tool.py:62)增加参数 `plugin_name`,新增来源:

```
∪ owner_kind=plugin AND owner_id=plugin_name AND status=active
```

- chat/scheduler 侧传入当前会话插件的 name(已在上下文中,零额外查询前置);
- 防御性二次过滤同步扩展:`public OR owner_id==当前用户 OR (owner_kind==plugin
  AND owner_id==当前插件名)`——库被转让/下架时自动失效,与既有防御语义一致;
- **不进 mounted_set**(与助手挂载同策略):挂载校验后库状态变化对全会话自动生效。

## 5. API 面(全部复用既有端点,加分支)

| 端点 | 变更 | 权限 |
|---|---|---|
| `POST /kbs` | payload 增加 `owner_kind` + `plugin_name`(选「助手库」时必填);plugin 库强制 visibility=private、不占个人库配额 | developer 且为该插件 owner(admin 豁免);plugin_name 校验存在且属当前用户 |
| `GET /kbs` | 列表 = 自己的 user 库 ∪ public ∪ **自己的 plugin 库(带「助手库」徽标)**;plugin 库对非作者不可见 | 登录用户 |
| `PATCH/DELETE /kbs/{id}`、documents 系列 | owner 判定泛化:owner_kind=user → 本人;owner_kind=plugin → 插件作者或 admin | 现有依赖不动,`_ensure_owner` 内分支 |
| `POST /kbs/{id}/official`(新) | `{on: bool}` 切换官方标记 | **仅 admin**;目标必须 public |
| 会话收藏 / `auto_save_kb` | 可写目标解析加入「当前助手的专属库」(优先级:显式指定 > 助手库 > 用户首个可写库);plugin 库写入受 §2-1 配额 | 运行时,按会话插件判定 |

## 6. 前端

- `/kb` 页:建库弹窗对 developer(名下有插件)显示「归属助手」下拉;列表项徽标
  「助手库」(amber)/「官方」(indigo);
- 检索溯源区:来源名旁显示类型徽标,plugin 库显示「来自 XX 助手的资料」
  (复用既有溯源声明通道,防提示注入包裹不变);
- admin 页:「知识库治理」区(public 库列表 + 官方标记开关)。

## 7. 验收标准

1. 作者为插件 P 建专属库并传文档 → P 的任意会话(任何用户)kb_search 可命中,
   其他助手的会话不可命中,用户 /kb 列表(非作者)不可见;
2. 插件重部署(同名覆盖)→ 专属库自动重新生效,无需任何操作;
3. 非 admin 调 `/official` 403;admin 标记后前端徽标与列表排序(官方置顶)生效;
4. 运行时收藏/auto_save 写入助手库受配额钳制,超限报错不炸链路;
5. 授权链防御过滤:plugin 库被作者删除后,在途会话检索自动失效。

## 8. 测试计划

- 单元:owner 判定泛化、官方标记权限、配额钳制;
- 集成:授权链第 5 来源(插件会话命中/跨插件隔离/重部署认领)、/kbs 列表可见性矩阵
  (作者/非作者/admin × 4 scope);
- E2E 冒烟:fintech 场景——建助手库传业务资料,会话问答命中并溯源显示助手库徽标。

## 9. 实现落点(供任务拆解)

| 变更 | 文件 |
|---|---|
| 模型 + 迁移 | `core/kb/model.py`、新迁移(加列+索引,down_revision=e3a7c9f5b8d1) |
| 授权链 | `core/kb/search_tool.py` resolve_allowed_kb_ids |
| API | `api/kb.py`(create/list/owner 泛化/official)、scheduler 收藏目标解析 |
| 前端 | `web/app/kb/page.tsx`、溯源组件、admin 页治理区 |
| 测试 | `tests/test_kb_scopes.py`(新) |

预计净增 ~350 行(含测试与迁移)。
