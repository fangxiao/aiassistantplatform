# 025 · 截断自动续写设计(Auto-Continue on Truncation)

- 文档版本:v1.0
- 日期:2026-10-21
- 流程阶段:阶段 2 · 设计(方向与三道闸门已经用户确认)
- 来源:hub 20261021-1043-b59828(plugin-offline-fintech-expert 第二层诉求)
- 关联:ADR 0013、设计 016(草稿检查点/续跑)、024(载荷卸载,降低截断诱因)、ADR 0008(角色与发布审批)

## 1. 问题

长文分析场景终答常触发 `max_tokens` 截断(finish_reason=length)。已提供的用户侧手段:
- 截断提示文字(20261014,loop 注入);
- 「▶️ 继续生成」按钮(20261021,前端消费 done.truncated + `/continue?reason=truncated`)。

仍剩一层:用户不点按钮时,截断答案就停在那。插件侧希望引擎能静默级联续写。

## 2. 决策:助手声明制 + 三道闸门

自动续写改变对外行为并放大 token 成本,**默认全局关闭**,由助手作者显式背书:

| 闸门 | 机制 |
|---|---|
| ① 部署闸门 | plugin.yaml 只有 developer 及以上角色能写/部署(ADR 0008);普通用户不可配置 |
| ② 审批闸门 | 助手上架公共池需 admin 审批,行为声明随包被审 |
| ③ 数值钳制 | 运行时 `min(声明值或全局默认, 全局cap)`,声明离谱值也被截住 |

配置面(无用户级设置页,刻意不建):

```yaml
# plugin.yaml(助手作者声明,可选)
auto_continue_max_rounds: 3
```

| 配置 | 默认 | 说明 |
|---|---|---|
| `settings.agent_auto_continue_max_rounds` | 0 | 平台默认(未声明的助手继承,0=关) |
| `settings.agent_auto_continue_rounds_cap` | 3 | 全局上限钳制 |

## 3. 机制

loop 终答轮(无工具调用)退出前判定:`auto_continue_rounds > 0` 且
`finish_reason ∈ {length, max_tokens}` 且本轮有正文 → 不退出:
半截答案回填 assistant 消息 + 注入 `_CONTINUATION_DIRECTIVE` 续写指令 → 再跑一轮。
对前端是同一条 delta 流的连续拼接(接缝注入 `\n\n`);额度逐轮递减耗尽即停;
续写后仍截断则落既有截断提示 + 手动按钮兜底。

与 `/continue?reason=truncated`(手动)互补:自动续写 exhausted 后用户仍可手动点按钮。

## 4. 验收(已覆盖)

- 截断 + 有额度 → 第二次 LLM 调用,消息序列正确(assistant 回填 + 续写指令),两段拼接进终答;
- 默认关闭 → 截断即停,无额外调用;
- 额度耗尽 → 精确 1+N 次调用,不无限循环;
- 回归:loop/payload/chat 系列 60 例全过。

真实 LLM 长文 E2E 随下次平台运行态验证(fintech 的「业务模式流程对比」场景)。
