"use client";

/** 渲染器 React 外部注入(M51-2/Octop 吸收·v2,设计 028 §5)。

宿主把 React 挂到 window.__AP_REACT__,插件渲染器声明共享时免自打包:
- 插件 ESM 内 `const React = window.__AP_REACT;` 即用;
- 消除宿主/插件双 React 实例的 hooks 崩溃,插件体积最小化。
仅挂客户端引用(createElement/Fragment/hooks 纯函数),不挂 ReactDOM
(插件渲染仍走宿主 mount/unmount 生命周期,见 PluginRenderer)。
 */

import React from "react";
import { useEffect } from "react";

declare global {
  interface Window {
    __AP_REACT__?: typeof React;
  }
}

export function SharedReactBridge() {
  useEffect(() => {
    if (typeof window !== "undefined") {
      if (!window.__AP_REACT__) {
        window.__AP_REACT__ = React;
      }
      // M51-6 PWA:Service Worker 注册(仅生产;API/SSE 在 sw.js 中直通不缓存)
      if (process.env.NODE_ENV === "production" && "serviceWorker" in navigator) {
        navigator.serviceWorker.register("/sw.js").catch(() => undefined);
      }
    }
  }, []);
  return null;
}
