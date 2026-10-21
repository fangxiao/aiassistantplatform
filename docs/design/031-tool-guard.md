# 031 · 通用工具守卫与 HITL 审批(Tool Guard & Approval,M46/Octop 吸收③)

- 文档版本:v1.0(2026-10-21 夜间全权执行)
- 关联:Octop 分析 P0③、http_action 写闸门(M17 先例)、AGENTS.md §7

## 决策

1. **规则=数据**:`~/.agentplatform/security/tool_guard.yaml`(首访播种默认),
   glob 匹配工具 + 正则匹配参数序列化文本,severity ∈ block/warn/approval;
   保存前校验(400 不落盘)、可恢复出厂、mtime 缓存即时生效;
2. **闸门单点**:loop `_execute_inner` 通用工具路径执行前评估——block 回填
   拒绝 JSON;approval 生成 pending(与 http_action 写闸门同形态):
   `input.confirm(action=guard:<id>)` → interact 确认 →
   `tool_guard.confirm_and_run` 经注册表解析真实执行(TTL 10 分钟);
3. **管理面**:`/api/tool-guard/rules`(GET/PUT/reset,仅 admin);
4. warn 当前仅记录(放行),审计接入留后续;http_request 写确认内建闸门
   与守卫可叠加(默认规则含双保险条目),重复确认由规则取舍。

## 验证

test_tool_guard.py 6 例:评估(block/approval/pass)、YAML 校验、pending 形态
识别(不误吞 http_action 形态)、loop 拦截回填、approval 挂起不执行。
