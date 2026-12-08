"use client";

// 插件自定义渲染器宿主(设计 028):mount/unmount 生命周期桥接 vanilla ESM 渲染器;
// 任何失败(未声明 UI/加载失败/抛错)回落 FallbackRenderer,不阻塞消息流。

import React, { useEffect, useRef, useState } from "react";
import { loadRendererModule } from "../../lib/pluginUi";
import { ContentBlock } from "../../lib/types";
import { FallbackRenderer } from "./FallbackRenderer";

export interface PluginHostApi {
  /** 触发平台既有 interact_events 回传链路 */
  interact: (action: string, payload?: Record<string, unknown>) => void;
  /** 在当前会话发送一条用户消息触发下一轮执行 */
  sendMessage: (text: string) => void;
}

interface PluginRendererProps {
  block: ContentBlock;
  onInteract?: (action: string, value: any, args?: Record<string, any>) => void;
}

export function PluginRenderer({ block, onInteract }: PluginRendererProps) {
  const hostRef = useRef<HTMLDivElement | null>(null);
  const onInteractRef = useRef(onInteract);
  onInteractRef.current = onInteract;
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let unmount: (() => void) | undefined;
    let dead = false;
    void (async () => {
      const rendererId = block.type.slice("plugin.".length);
      const mod = await loadRendererModule();
      const def = mod?.default as Record<string, any> | undefined;
      const mount = def?.[rendererId];
      if (typeof mount !== "function") {
        if (!dead) setFailed(true);
        return;
      }
      if (dead || !hostRef.current) return;
      try {
        const api: PluginHostApi = {
          interact: (action: string, payload?: Record<string, unknown>) => {
            onInteractRef.current?.(action, payload ?? {}, payload);
          },
          sendMessage: (text: string) => {
            const trimmed = String(text ?? "").trim();
            if (trimmed) onInteractRef.current?.("plugin.send_message", trimmed);
          },
        };
        const r = mount(hostRef.current, block.data ?? {}, api);
        if (typeof r === "function") unmount = r;
      } catch {
        if (!dead) setFailed(true);
      }
    })();
    return () => {
      dead = true;
      try {
        unmount?.();
      } catch {
        // unmount 失败不影响后续渲染
      }
    };
  }, [block]);

  if (failed) {
    return <FallbackRenderer block={block} reason="插件渲染器不可用" />;
  }
  return <div ref={hostRef} className="my-2" data-plugin-renderer={block.type} />;
}
