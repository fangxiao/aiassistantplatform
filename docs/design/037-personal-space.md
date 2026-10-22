# 037 · 个人工作空间一期(Personal Space,M48.5/hub 20261022-1007)

- 文档版本:v1.0(用户裁决一二期全做,2026-10-22)
- 关联:设计 019(artifacts)、20261015(我的文件)、设计 008(个人库)

## 一期范围(本提交)

1. **消息卡「💾 存文档」**:assistant 消息正文(blocks_to_text)落盘
   `uploads/doc-<ts>-<msg6>.md` + artifacts 登记 `kind=doc`;
2. **配额**:上传件 + artifacts 文件本体合计 ≤ `settings.storage_quota_mb`(200MB),
   超限 400 `quota_exceeded`;
3. **/files 页双分组**:MyFilesCard(我上传的)+ SpacePanel(容量条 +
   助手生成的产出物列表,doc/html/image 分类图标,签名 URL 打开);
4. 端点:`POST /files/save-message`(会话属主)、`GET /files/space`(用量+清单)。

## 二期(下一项)

工具级文件产出(.xlsx 直归档)与个人库一键同步(转存链路复用)。

## 验证

test_plugin_ui.py::TestPersonalSpace 2 例(保存+空间/配额拒)+ tsc 零错;
conftest 集中导入补 files/artifacts 模型(第三次同款脆弱,已根治入清单)。
