// CLI 浏览器授权页(019/设计 039):登录 + developer 校验 + 人工确认 → 签发一次性授权码
// 有 port(回环端口)→ 自动跳回 CLI;无 port → 大字显示授权码手动粘贴。

"use client";

import { Suspense, useEffect, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { cliCreateCode, getToken, me, type AuthUser } from "../../../lib/api/auth";
import { ApiError } from "../../../lib/api/client";

type Phase = "loading" | "confirm" | "need-developer" | "done-redirect" | "done-manual" | "error";

export default function CliAuthPage() {
  return (
    <Suspense fallback={<div className="p-8 text-center text-sm text-slate-500">加载中…</div>}>
      <CliAuthContent />
    </Suspense>
  );
}

function CliAuthContent() {
  const router = useRouter();
  const params = useSearchParams();
  const state = params.get("state") ?? "";
  const port = params.get("port");

  const [phase, setPhase] = useState<Phase>("loading");
  const [user, setUser] = useState<AuthUser | null>(null);
  const [code, setCode] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!state) {
      setError("缺少授权参数(state),请从 CLI 重新发起。");
      setPhase("error");
      return;
    }
    if (!getToken()) {
      const next = `/auth/cli?${params.toString()}`;
      router.replace(`/auth?next=${encodeURIComponent(next)}`);
      return;
    }
    me()
      .then((u) => {
        setUser(u);
        if (u.role === "developer" || u.role === "admin") {
          setPhase("confirm");
        } else {
          setPhase("need-developer");
        }
      })
      .catch(() => {
        // 令牌失效:清态重走登录
        const next = `/auth/cli?${params.toString()}`;
        router.replace(`/auth?next=${encodeURIComponent(next)}`);
      });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state]);

  const handleConfirm = async () => {
    setBusy(true);
    setError(null);
    try {
      const r = await cliCreateCode(state, `web:${user?.email ?? ""}`);
      if (port) {
        setPhase("done-redirect");
        // 回环跳转:CLI 本地服务校验 state 并换令牌
        window.location.href = `http://127.0.0.1:${port}/callback?code=${encodeURIComponent(r.code)}&state=${encodeURIComponent(state)}`;
      } else {
        setCode(r.code);
        setPhase("done-manual");
      }
    } catch (err) {
      if (err instanceof ApiError && err.code === "rate_limited") {
        setError("授权请求过于频繁,请稍后再试");
      } else {
        setError(err instanceof Error ? err.message : String(err));
      }
      setPhase("error");
    } finally {
      setBusy(false);
    }
  };

  return (
    <main className="flex min-h-screen items-center justify-center bg-slate-50">
      <div className="w-full max-w-sm rounded-lg border border-slate-200 bg-white p-6 shadow-sm text-center">
        <div className="mx-auto mb-4 flex h-14 w-14 items-center justify-center rounded-full bg-indigo-50 text-2xl">
          ⌨️
        </div>

        {phase === "loading" && (
          <>
            <h2 className="text-base font-bold text-slate-900">正在核验登录状态…</h2>
            <p className="mt-2 text-xs text-slate-500">CLI 授权请求处理中</p>
          </>
        )}

        {phase === "confirm" && (
          <>
            <h2 className="text-base font-bold text-slate-900">CLI 请求授权</h2>
            <p className="mt-2 text-xs leading-relaxed text-slate-500">
              本机终端上的 <span className="font-medium text-slate-800">agentplatform CLI</span>{" "}
              请求以你的身份({user?.email})执行需登录操作。
            </p>
            <p className="mt-2 rounded bg-slate-50 px-3 py-2 text-xs text-slate-500">
              账号角色:<span className="font-medium text-slate-800">{user?.role}</span>
              {user?.role === "admin" ? "(管理员,含开发者权限)" : ""}
            </p>
            <button
              type="button"
              onClick={handleConfirm}
              disabled={busy}
              className="mt-4 w-full rounded bg-indigo-600 py-2 text-sm font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
            >
              {busy ? "签发中…" : "确认授权"}
            </button>
            <p className="mt-2 text-[11px] text-slate-400">授权将签发一次性授权码(10 分钟有效),仅本机 CLI 可用</p>
          </>
        )}

        {phase === "need-developer" && (
          <>
            <h2 className="text-base font-bold text-slate-900">需要开发者权限</h2>
            <p className="mt-2 text-xs leading-relaxed text-slate-500">
              当前账号 <span className="font-medium text-slate-800">{user?.email}</span> 为普通用户,
              CLI 授权需要 developer 及以上角色。
            </p>
            <p className="mt-2 text-xs text-slate-500">请联系平台管理员分配 developer 角色后重试。</p>
          </>
        )}

        {phase === "done-redirect" && (
          <>
            <h2 className="text-base font-bold text-emerald-700">授权成功</h2>
            <p className="mt-2 text-xs text-slate-500">正在跳回本地 CLI…若未自动返回,请查看终端提示。</p>
          </>
        )}

        {phase === "done-manual" && code && (
          <>
            <h2 className="text-base font-bold text-slate-900">授权码已签发</h2>
            <p className="mt-2 text-xs text-slate-500">请把下面的授权码粘贴回终端(10 分钟内有效,仅可使用一次):</p>
            <p className="mt-3 select-all rounded bg-slate-50 px-3 py-3 font-mono text-sm break-all text-indigo-700">
              {code}
            </p>
          </>
        )}

        {phase === "error" && (
          <>
            <h2 className="text-base font-bold text-red-600">授权未完成</h2>
            <p className="mt-2 rounded bg-red-50 px-3 py-2 text-xs text-red-600">{error}</p>
            <p className="mt-2 text-xs text-slate-500">请回到终端重新发起 CLI 授权。</p>
          </>
        )}
      </div>
    </main>
  );
}
