# 038 · M49 渠道与连接器批·设计就绪稿(2026-10-22)

- 状态:设计就绪,实现待续(路线图 13-17 项)
- 关联:设计 014(MCP)、017(飞书通道)、Octop 分析 §3.1/3.4

## 13. ACP 出站委派(acp_runner)

- 形态:内置工具 `tool:acp_run` → `subprocess` 起 `claude -p`/`codex exec`
  (stdio JSON-RPC 或 CLI 单发),工作目录=沙箱目录;
- 权限门:插件 manifest 声明 `acp_runners: [claude]`(三道闸门同构);
  外部 agent 的确认请求透传为 input.confirm(复用守卫审批流);
- 成本护栏:单会话调用次数 cap(settings);输出作为工具结果回填。

## 14. 插件 channel kind

- plugin.yaml `channels: [{kind, config}]` → 注册进 gateway 通道表
  (kind 归插件所有,冲突拒);v1 先打通「webhook 轮询型」通道(无长连接),
  长连接通道(IM bot)与 16 合并做。

## 15. Connector 三模式骨架

- `core/connectors/catalog.json`(单一事实源:id/鉴权类型/模式);
- 三模式:remote(透传厂商 MCP URL)/ gateway(进程内适配器桥 MCP,
  注册表 kind=tool 自动生成)/ internal(自托管);
- v1 落骨架 + 1 个 remote 示例(如 context7);OAuth 栈留后续。

## 16. IM 扩面 + 飞书个人机器人

- 飞书个人:users 表级 bot 凭证(Fernet 加密),回调按 bot 归属路由
  到该用户的会话(通道会话 key:`<plugin>:feishu-personal:<open_id>`);
- 钉钉/TG:按 gateway 归一化模式各接一条(webhook 优先)。

## 17. 邮件触发

- 用户配置 IMAP(凭证加密)→ 调度器轮询(间隔可配)→ 新邮件即触发
  对应助手会话,prompt 携带邮件摘要;与 cron 触发器同注册表。

## 实现顺序建议

14→15(骨架小)→16(飞书个人,用户已点名)→13→17。
