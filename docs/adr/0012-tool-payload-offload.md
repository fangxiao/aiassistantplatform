# ADR 0012 · 工具载荷治理采用压缩投影,不新增 artifact 存储

- 状态:已接受(2026-10-21 用户确认,L1/L2、会话内老化、声明式摘要三项均纳入)
- 关联:设计 024 / ADR 0011(上下文压缩)/ 设计 019(交付物域)/ Octop 分析(research/octop-analysis.md)

## 背景

工单 20261020-1418-b7da6b:领域计算 + output_block + kb_search 组合链路 6 轮内耗尽上下文,
已算数据因无终答轮丢弃(先期对策:MAX_ITERATIONS 10 + 末轮提示,治标)。另:writewx 长文
HTML 终答跨轮整段回灌。Octop 的解法是 ToolMessage.artifact 外置数据,但我们的消息模型
(blocks 为数据面、build_history 仅投影 markdown 文本)已具备投影/存储分离,病灶不同。

## 决策

1. **会话内 L1**:单条工具结果 > 6000 字符时,给模型的副本替换为「首 3000 + 尾 1000 +
   总长说明(+工具声明 result_digest)」压缩信封;完整结果仍随 ToolTrace 事件下发前端
   (事件先于 append,顺序天然成立);
2. **会话内 L1.5 老化**:第 5 轮起,较早轮次(保留最近 2 轮)的工具消息归档为
   「首 800 + 尾 200 + 补救提示」短摘要;幂等;
3. **跨轮 L2**:单条 assistant 历史文本 > 8000 字符时,投影为头部 2000 + 尾部 500 +
   截断标记(有 artifact 登记则附交付物引用);DB blocks 原文不动;
4. **声明式摘要**:skill_tools 新增 nullable 列 result_digest,plugin.yaml 资源条目可选
   声明,平台内置工具用静态映射;迁移仅加列,存量无感;
5. 三阈值(agent_tool_result_max_chars / agent_tool_aging_start_round /
   history_message_max_chars)均可配置、置 0 即关闭,不构成行为锁定;
6. 不新增 Message 字段、不改 22 组件信封、不动 ADR 0011 摘要机制(互补:0011 管轮次淘汰,
   本 ADR 管单条瘦身与会话内累积)。

## 备选与理由

- **照抄 Octop artifact 字段**:需动 Message schema + 前端契约 + 历史序列化,而我们的
  blocks 投影已隔离富组件数据,收益不抵成本;
- **只调大 MAX_ITERATIONS/提前触发摘要**:治标(工单已验证不够),且摘要会丢工具数据细节;
- **只做单条阈值不做老化**:管不住"多条中等结果 × 多轮累积"(工单 1418 组合链路形态);
  老化保留最近 2 轮完整,终答素材不受影响。

## 后果

- 工具结果进入模型上下文的形态不再与前端/落库一致——排查"模型为何答错"时须看压缩信封,
  信封必须自带总长与首尾摘录(可诊断性);老化的补救路径(重新调用)在信封中明示;
- head/tail 是无知识截断:对"关键信息在中段"的工具输出有信息损失,result_digest 声明
  是缓解手段,插件生态按需采纳;
- 压缩函数须与 build_history 同口径(Unicode 字符计数),防止两处阈值语义漂移;
- loop 新增轮次-索引簿记(tool_msg_rounds),只原地改写不增删,拦截器重绑定 messages
  前完成,索引稳定性有注记守护。
