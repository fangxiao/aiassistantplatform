import type { Metadata } from "next";

import "./globals.css";
import { SharedReactBridge } from "../components/SharedReactBridge";

export const metadata: Metadata = {
  title: "agentplatform",
  description: "AI 助手开发与分发平台",
  manifest: "/manifest.json",
  icons: { icon: "/icon.svg" },
};

export default function RootLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="zh-CN">
      <body>
        <SharedReactBridge />
        {children}
      </body>
    </html>
  );
}
