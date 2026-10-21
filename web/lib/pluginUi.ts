// 插件自定义渲染器(设计 028/Octop 吸收②):助手可自带 ESM 渲染 output_block
// type="plugin.<renderer_id>" 的块。聊天页按当前助手 setPluginUiContext,
// BlockRenderer 经 loadRendererModule 懒加载(带模块缓存)。
//
// v1 契约(vanilla ESM,React 注入留 v2):
//   export default { [rendererId]: (el: HTMLElement, props: unknown) => (() => void) | void }
//   返回函数即 unmount;块 data 原样作为 props。

import { API_BASE } from "./api/client";

export interface PluginUiContext {
  pluginName: string;
  entry: string; // 如 ui/dist/index.js
  manifestPath: string; // 如 ui/dist/manifest.json(校验/发现用,v1 渲染不强制)
}

let ctx: PluginUiContext | null = null;
const modCache = new Map<string, Record<string, unknown>>();

export function setPluginUiContext(next: PluginUiContext | null): void {
  ctx = next;
}

export function pluginAssetUrl(pluginName: string, path: string): string {
  return `${API_BASE}/plugins/${encodeURIComponent(pluginName)}/ui/${path}`;
}

export async function loadRendererModule(): Promise<Record<string, any> | null> {
  if (!ctx) return null;
  const url = pluginAssetUrl(ctx.pluginName, ctx.entry);
  if (!modCache.has(url)) {
    try {
      modCache.set(url, await import(/* webpackIgnore: true */ url));
    } catch {
      return null;
    }
  }
  return modCache.get(url) as Record<string, any> | null;
}
