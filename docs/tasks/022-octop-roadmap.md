# 任务拆解 · Octop 补齐路线(M46-M49,2026-10-21 夜间全权执行)

- 文档版本:v1.0
- 日期:2026-10-21 晚
- 授权:用户「全部都做……中间所有都按照你的推荐方案来不需要问我了」(整夜自主,明早验收)
- 依据:[补齐清单](../research/octop-analysis.md) 28 项四档分级;⛔ 项维持不做
- 状态锚点:每完成一项打 ✅ 并提交;长会话摘要后以本文件为续作依据

## M46 · 安全与治理底座(P0)

- [x] 1. HITL 工具审批:泛化 http_action 写确认闸门——任意工具 approval 模式
      (守卫规则 severity=approval → input.confirm 挂起 → 续跑)
- [x] 2. YAML 命令守卫:规则=数据(工具×参数×正则×severity: block/warn/approval),
      ~/.agentplatform/security/tool_guard.yaml,保存校验+恢复出厂+审计
- [x] 3. AGENTS.md 可执行契约:平台仓根新增(import 边界矩阵+hard bans+
      Where-to-look 索引+豁免清单)
- [x] 4. 中文工具名拼音化(注册/loop 工具名清洗,原名进描述)
- [x] 5. 首启核查结论:已有 INITIAL_ADMIN_EMAIL 幂等引导首 admin(main lifespan);
      缺 Octop 式「无用户全站 503+向导」形态。试用无碍;**上线公网前检查项**:
      ① .env 配 INITIAL_ADMIN_EMAIL ② invite_required=True ③ plugin_review_required=True
      (认证行为变更不夜间擅动,留用户晨间裁决)

## M47 · 生态入口与运行时韧性(P0-P1)

- [x] 6. Agent-as-MCP 入口:/api/mcp 暴露 list_assistants/call_assistant(走既有
      agent 管线,token 鉴权)
- [x] 7. steer 软停止:/stop 端点+loop 工具轮边界干净收口+前端接线;排队续跑留后续
- [x] 8. workspace jail:白名单根已有(files.py),新增敏感路径黑名单(.env/.git/.ssh/.pem//etc 等)——
      审计发现 cwd 根下 .env 可被任意登录用户直读,已修(统一 404)
- [x] 9. 凭证核查:LlmEndpointOut 无 api_key 字段(零回显),PATCH exclude_unset 不误清——
      设计已达标,测试钉死(test_tool_guard.py::TestFilesJailAndSecrets)

## M48 · 多智能体与插件表达力(P1 大件)

- [x] 10. 插件 hook kind:plugin.yaml hooks 声明,before_llm/after_tool 会话级生效(设计 034)
- [x] 11. 团队派发 v1(设计 035):编制声明+tool:team_dispatch+成员子会话完整管线+深度 1 防递归;异步/房间流式留 v2
- [x] 12. 专家模板 domain-expert(SOUL/IDENTITY/快捷指令三段式,init --template 即用)
      + 发布快照导出 GET /plugins/{id}/export(owner/admin,载荷可重部署)——设计 036

## M48.5 · 个人工作空间(hub 20261022-1007,用户裁决一二期全做)

- [x] 21. 一期(设计 037):save-message+space 端点+SpacePanel+200MB 配额;原计划:消息卡「💾 保存为文档」(markdown 落盘 uploads + artifacts 登记
      kind=doc)+ /files 双分组(我上传的/助手生成的)+ 200MB 用户配额与容量条
- [x] 22. 二期(设计 037):tool:file_doc(第 20 项内置)+ 产出物转存知识库闭环;原计划二期:工具级文件产出(助手直接生成 .xlsx/.md 归档为该用户 Artifact)
      + 个人库一键同步(产出物→沉淀→自动挂载检索闭环)

## M49 · 渠道与连接器(P1)

- [x] 13. ACP 出站 v1(设计 038):tool:acp_run(注册表第 21 项)→ claude -p 子进程;
      manifest 声明 acp_runners 白名单(三道闸门)+ 次数/超时/输出护栏;
      stdio 会话与权限弹窗透传留 v2
- [x] 14. 插件 webhook 通道(设计 038-14):POST /channel/webhook/{plugin}/{token}
      (白牌 token 鉴权可轮换,稳定 user_key 会话,同步回复;长连接通道并入 16)
- [x] 15. Connector remote 模式 v1(设计 038-15):catalog.json 单一事实源
      + tool:mcp_call(第 22 项内置,流式 HTTP MCP 客户端);context7 实测连通
      (list/call 真 E2E);gateway 适配器桥与 OAuth 留 v2
- [ ] 16. IM 渠道扩面(按 gateway 模式评估钉钉/TG 至少一条打通);
      飞书个人机器人绑定(用户级 bot 凭证+按归属路由,用户裁决 20261022 进 M49)
- [ ] 17. 邮件触发定时任务

## 随手项(穿插完成)

- [x] 18. CHANGELOG.md 建立(用户语言,2026-10-21/22 条目)
- [x] 19. KB pptx 解析(python-pptx:文本框+备注;上传链路同步放行)
- [x] 20. 核查结论:官方插件随 boot 幂等重种(平台管理语义,卸载即复活是有意为之——与 Octop bundled 同款);私有/社区插件卸载即清(storage+资源),无复活路径

## 运营项(维持闸门,不夜间执行)

- EC2 部署:等 fintech/savetoken 复验回音 + 用户晨间指令(用户此前明确「测完再说」)
- git push:未授权 push,分支本地累积
- hub remote SSH:✅ 已获授权按推荐方案执行(夜间开场即修)

## 执行纪律

- 每项:E2E(真实 PG+网关能测即测)+ 单测 + 提交(引用设计/任务文档)
- hub 消息随到随处理(✅ 自决;原 ⛔ 项按用户本次全权委托可自决,涉 EC2/对外发布除外)
- 守望保持在线;每完成一个里程碑重建本地容器并刷 REVISION
