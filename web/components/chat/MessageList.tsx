// 消息流列表:自动滚动到底部 + onInteract 转发

"use client";

import React, { useEffect, useRef } from "react";
import type { ChatMessage } from "../../lib/types";
import MessageItem from "./MessageItem";

interface MessageListProps {
  messages: ChatMessage[];
  streaming?: boolean;
  onInteract?: (action: string, value: any, args?: Record<string, any>) => void;
  onSaveToKb?: (content: string) => void;
  onRegenerate?: () => void;
  onResume?: (message: ChatMessage) => void;
  onContinue?: (message: ChatMessage) => void;
  onSaveDoc?: (message: ChatMessage) => void;
}

export default function MessageList({
  messages,
  streaming = false,
  onInteract,
  onSaveToKb,
  onRegenerate,
  onResume,
  onContinue,
  onSaveDoc,
}: MessageListProps) {
  const bottomRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  return (
    <div className="flex-1 space-y-4 overflow-y-auto bg-slate-50 p-4">
      {messages.length === 0 && (
        <div className="mt-16 text-center text-slate-400 text-sm">
          <p className="text-2xl mb-2">💬</p>
          <p className="font-medium text-slate-600">开始与助手对话</p>
          <p className="text-xs text-slate-400 mt-1">支持显式调用 skill/tool 与富交互组件渲染</p>
        </div>
      )}
      {messages.map((m, index) => (
        <MessageItem
          key={m.id}
          message={m}
          isStreaming={streaming}
          isLast={index === messages.length - 1}
          onInteract={onInteract}
          onSaveToKb={onSaveToKb}
          onRegenerate={
            index === messages.length - 1 && m.role === "assistant" ? onRegenerate : undefined
          }
          onResume={m.resumable && onResume ? () => onResume(m) : undefined}
          onContinue={m.truncated && onContinue ? () => onContinue(m) : undefined}
          onSaveDoc={onSaveDoc ? () => onSaveDoc(m) : undefined}
        />
      ))}
      <div ref={bottomRef} />
    </div>
  );
}
