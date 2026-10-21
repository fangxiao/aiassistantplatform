# 030 · 插件全局文档存储(Plugin Global Docs,M45/hub 20261021-1014)

- 文档版本:v1.0(用户 2026-10-21 批准「按顺序全部做」;savetoken 诉求)
- 关联:core/storage(用户态 plugin_data)、设计 026/029(同构助手声明制)

## 决策

1. **不建新表**:`plugin_data.user_id` 置 nullable,**NULL = 插件全局文档**
   (savetoken 明确反对 `__plugin__` 哨兵值污染按 user 的审计/清理——NULL 语义显式);
2. partial unique index(`user_id IS NULL` 时 plugin+collection+doc_id 唯一),
   迁移 f7a3d8e2c5b4(降级先 DELETE NULL 行再复 NOT NULL);
3. 服务层独立函数族(put/get_plugin_doc、list/delete_plugin_docs),用户态路径零改动;
   隔离由查询谓词双向保证(用户态 `user_id ==` 不见 NULL 行);
4. 访问面 v1:服务层 + 开发者 API 随用随加;运行时写入(AC-4.6 晋升链路)
   待 SDK 上下文注入方案与 savetoken 联调后补。

## 验证

- test_http_allowlist.py::TestPluginGlobalDocs:put/覆盖/get/list/delete + 用户态隔离;
- conftest 根治模型注册顺序(action_logs/plugin_data 两次踩坑 → 建表前集中导入)。
