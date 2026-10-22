# 028 · 插件自定义渲染器设计(Plugin Custom Renderers,M45/Octop 吸收②)

- 文档版本:v1.0(2026-10-21 用户批准「按顺序全部做」)
- 流程阶段:阶段 2 · 设计(已实现 v1)
- 来源:[Octop 分析](../research/octop-analysis.md) P0 #2(插件自带前端 + React 外部注入)
- 关联:设计 003(消息信封/output_block)、006(插件规范)、028 实现 commit

## 1. 问题与取舍

22 种内置组件是「平台画好的格子」;插件垂直场景(股票 K 线、审批流程图)画不进格子。
Octop 的解法:插件自带 ESM 渲染器,Dashboard 懒加载,React 经 window 注入。

**v1 裁剪**(相对 Octop):
- **vanilla ESM 契约**而非 React 注入——插件自打包框架(体积换零依赖/零冲突);
  React 注入(host 提供 window.React + JSX runtime)留 v2,契约不破坏;
- **文本打包通道**:部署随包 `ui_files: [{path, content}]`(纯文本,v1 不收二进制/字体);
- MIME 白名单 js/mjs/json,静态资产无执行位(浏览器侧模块加载)。

## 2. 机制

```
plugin.yaml:
  ui: { entry: ui/dist/index.js }            # manifest 字段随部署存 plugins.manifest
  ui_files: [{path: ui/dist/index.js, content: <ESM 源码>}]

部署: loader._write_plugin_ui_files → ~/.agentplatform/installed_plugins/<name>/<path>
      (resolve 后必须在插件根内,越界即拒)

助手输出: output_block type="plugin.<renderer_id>"(22 内置之外的开放命名空间)

Web: 会话助手 manifest.ui → setPluginUiContext → BlockRenderer 对 plugin.* 前缀
      走 PluginRenderer:动态 import(entry,模块缓存)→ default[rendererId]
      (el, props) => unmount;任何失败回落 FallbackRenderer

资产: GET /api/plugins/{name}/ui/{path} —— 可见插件限定(过审/owner/admin),
      路径清洗 + MIME 白名单(js/mjs/json)
```

v1 渲染器契约(vanilla ESM):

```js
export default {
  "kline": (el, props) => { /* 渲染;props 即 block.data */ return () => { /* unmount */ }; },
};
```

## 3. 安全边界

- 资产仅 js/json、仅可见插件、路径钉死插件根内;
- 渲染器代码与平台前端同源运行(CSP 沿用平台既有策略);插件过审时 UI 产物随包
  一并被审(审批闸门对代码+UI 一致生效);
- 渲染失败隔离:单块回落 FallbackRenderer,不阻塞消息流。

## 4. 已实现与验证

- 后端:manifest 字段校验 / ui_files 落盘与越界拒止 / 资产端点;
- 前端:pluginUi 上下文 + PluginRenderer(mount/unmount 生命周期)+ BlockRenderer 前缀分发;
- 测试:test_plugin_ui.py 5 例(写入/越界/端点 MIME/可见性/404);tsc 零错。
- 待 E2E:随 fintech 或示例插件出首个真实渲染器(契约联调)。

## 5. 后续(v2+)

- ~~React 外部注入~~ **已于 M51-2 落地**:宿主经 `window.__AP_REACT__` 暴露
  React 客户端引用(SharedReactBridge,layout 全局挂载),插件渲染器内
  `const React = window.__AP_REACT__` 即用,免自打包;
- manifest.json 渲染器绑定校验(v1 仅约定,发现用);
- ui_files 二进制资产(图标)与 CLI 打包辅助。
