# ADR 0014 · 知识库归属用 owner_kind 判别,插件库挂 name、官方库用标记

- 状态:提议(2026-10-21,随设计 026 待确认)
- 关联:设计 026 / 设计 008 §3.3 / ADR 0007 / ADR 0008

## 背景

知识库需要「助手专属」与「官方」两类新归属。可选路径:扩 visibility 枚举、
新建归属表、或在现有表加归属判别列。插件标识可用 id(uuid,重部署是否稳定存疑)
或 name(ADR 0007 全局唯一、同名重部署原地覆盖)。

## 决策

1. **owner_kind 判别列**(user/plugin)而非新 visibility 值:plugin 库可见性由归属
   规则推导,不需要枚举表达;避免 `ALTER TYPE ADD VALUE` 不可回滚(shared 的教训);
2. **plugin 库 owner_id 存插件 name 而非 uuid**:name 全局唯一 + 重部署稳定 →
   插件重部署后专属库自动重新认领,零迁移成本;插件卸载不删库(orphan 作者可清理);
3. **官方库 = public + is_official 标记**(仅 admin 可设):与 M35 官方插件标识同构,
   官方背书(admin)与开发者发布(developer 建 public)是两件事,分开收权;
4. **授权链第 5 来源**(owner_kind=plugin AND owner_id=当前插件名)进
   resolve_allowed_kb_ids 单一收敛点,防御过滤同步扩展;
5. 身份模型不动:不引入组织/团队实体(平台仅 admin ⊃ developer ⊃ user 三档),
   plugin 库与 shared 库同为「资源挂归属」模式。

## 备选与理由

- **visibility 加 plugin 枚举值**:枚举膨胀 + 不可回滚,且「谁能读」由 owner 推导
  而非可见性档位表达,语义错位;
- **plugin 库挂 uuid**:重部署若换 id 则失联,需迁移挂钩与认领流程,复杂度不值;
- **官方库独立 visibility=official**:与 public 的差异只有治理标记,不值一个档位。

## 后果

- owner_id 语义随 owner_kind 分叉(user uuid 字符串 / plugin name)——所有 owner 比较
  必须先看 owner_kind,严禁裸比较 owner_id;测试矩阵须覆盖混淆场景;
- 插件 name 成为持久契约(改名 = 专属库失联):插件改名场景须提示作者存在专属库,
  或提供改名时的归属迁移入口(一期先提示);
- 配额与成本:plugin 库 embedding 用量按插件归集(洞察页),计费挂钩留二期。
