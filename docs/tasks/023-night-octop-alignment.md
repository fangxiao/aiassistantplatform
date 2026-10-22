# 任务拆解 · 夜间 Octop 对齐批(M51,2026-10-22 夜,用户全权委托)

- 授权:用户「全都做……晚上别停了……做好测试」(整夜自主,明早验收)
- 锚点:每完成一项打 ✅ + 提交;长会话摘要后以本文件为续作依据
- 执行纪律:每项 pytest 全绿 + tsc 零错才提交;能 E2E 即 E2E;hub 消息同批次处理并重挂守望

## 批次(体验四件 → 骨架两件 → 重量三件)

- [x] 1. steer 排队续跑 v2(会话锁串行化,流结束/取消自动放行排队请求):生成期间再发消息 → 会话锁排队 → 当前轮完自动续答
      (session_lock 已预埋 steer.py,接线 chat 发送端 + 前端排队态提示)
- [x] 2. 渲染器 React 外部注入 v2(SharedReactBridge→window.__AP_REACT__,设计 028 契约更新):web 注入 window.__AP_REACT__/__AP_JSX__,
      插件声明 `ui.react: "shared"` 时 externals 共享;文档契约更新
- [x] 3. 插件三级开关(L1 registry×L2 manifest disabled×L3 会话 preferences.tool_toggles,chat 层合并→build_tools exclude):plugin.yaml 工具级 disabled + 会话级 assistant→tool 开关
      (运行时合并:全局 registry 有无 × 助手声明 × 工具禁用;下一轮生效)
- [x] 4. KB 图片 OCR(rapidocr-onnxruntime,中英实测通过,惰性加载):rapidocr(或等价轻量)入 pipeline,图片 mime 走 OCR 出文本
- [x] 5. 备份子系统(pg_dump -Fc + uploads→tar.gz + 版本化 manifest + 保留 N 份 + admin API;容器内 E2E 进行中):GET /api/admin/backup(触发 pg_dump→tar+manifest),
      保留策略 N 份,恢复说明文档化(恢复操作留人工 SOP)
- [x] 6. PWA(manifest+icon+SW 离线壳;API/SSE 直通不缓存;仅生产注册):web manifest.json + 图标 + 简单 service worker(离线壳页)
- [x] 7. 记忆分层召回(fact 全量+episode 2-gram 相关检索,迁移 b9d4f7a2c6e8);原计划:
      注入按层级配额(long 全量,episode 按相关)
- [x] 8. 飞书个人机器人骨架(owner_user_id 列+用户 CRUD(≤2)+事件路由派生,迁移 c3e8a1f5d7b2;真实回调待凭证):users.feishu_bots CRUD(Fernet 加密)+ 回调按
      bot 归属路由到用户会话(单测 mock 回调载荷,真凭证到位即激活)
- [x] 9. 邮件触发骨架(IMAP 轮询器+凭证加密存取+水位+触发链 mock 单测;真实邮箱联调待凭证):scheduled_tasks 增 kind=email_trigger + IMAP 轮询器
      (单测 mock IMAP;新邮件→prompt 注入助手会话)

## 闸门(不夜间做)

- EC2 部署 / git push(等用户晨间指令)
- 8/9 的真实凭证联调(骨架 + mock 单测为今夜上限)
