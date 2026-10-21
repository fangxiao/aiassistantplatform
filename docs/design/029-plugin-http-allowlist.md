# 029 · 插件级 http_request 域名白名单(Plugin HTTP Allowlist,M45/hub 20261021-1834)

- 文档版本:v1.0(用户 2026-10-21 批准「按顺序全部做」;savetoken 诉求)
- 关联:ADR 0008(三道闸门)、http_request(全局 allowlist)、设计 026(同构的助手声明制)

## 决策

1. `plugin.yaml` 可选 `http_allowlist: [精确 host]`:至多 10 个,禁通配符/IP/端口/大写
   (校验在 validate_manifest,部署即拒);
2. 运行时取**全局 ∪ 当前插件**并集:`loop.stream_agent(http_allowlist=...)` 经
   contextvar(`set_extra_allowlist`)注入,asyncio 子任务上下文复制对工具执行可见;
   全局为空但插件声明了域名 → 该插件可用(最小权限放行,其余插件仍禁用);
3. 审批闸门:域名清单随插件走发布审批;SSRF/协议校验不变且优先;
4. 提示语义:拒绝消息明示"或插件声明 http_allowlist"。

## 验证

test_http_allowlist.py 8 例:manifest 校验(通配/IP/大写/超量)、并集、
contextvar 链路、run 拒绝路径;loop/chat 回归绿。
