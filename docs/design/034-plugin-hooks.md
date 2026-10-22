# 034 · 插件钩子(Plugin Hooks,M48/Octop 吸收·hook kind)

- 文档版本:v1.0(2026-10-22,用户批准 M48 全做)
- 关联:interceptors.py(M38 全局管道)、设计 028(ui_files 落盘先例)、AGENTS.md §6

## 决策

1. **不进注册表**(避免 skill_tool_kind 扩枚举——ALTER TYPE 不可回滚,AGENTS.md §4 纪律):
   plugin.yaml `hooks: [{path, content}]` 声明,部署时随包落盘
   `installed_plugins/<name>/hooks/…`(复用 ui_files 的越界拒止写入);
2. **会话级生效**:chat 服务按当前会话插件解析 hook 文件绝对路径传入
   `stream_agent(plugin_hooks=…)`;loop 运行时懒加载(importlib,坏钩子静默跳过);
3. **契约 v1**(模块级函数,全部可选):
   - `async before_llm(messages: list[dict], ctx: dict) -> list[dict]`(平台拦截器之后)
   - `async after_tool(result: str, tool_id: str, ctx: dict) -> str`(工具结果链式加工)
   单钩子异常跳过不阻塞链路;before_llm_response/before_tool 钩子点留 v2;
4. 与全局拦截器的关系:平台管道先跑(脱敏/审计不可绕过),插件钩子是「本插件
   会话的增强」,不能削弱平台拦截。

## 验证

test_agent_loop.py::TestPluginHooks 2 例:两钩子链式生效/无钩子行为不变;
回归 28/28。测试 fixture:tests/fixtures/hook_demo.py。
