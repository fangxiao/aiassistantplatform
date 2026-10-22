"use client";

/** 个人工作空间面板(M48.5/设计 037 一期):容量条 + 助手生成的产出物。 */

import React, { useEffect, useState } from "react";
import { API_BASE, apiGet, apiPost } from "../../lib/api/client";

interface GeneratedItem {
  id: string;
  kind: string;
  title: string;
  path: string | null;
  created_at: string | null;
  url: string | null;
}

export function SpacePanel() {
  const [data, setData] = useState<{
    used_bytes: number;
    quota_bytes: number;
    generated: GeneratedItem[];
  } | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    apiGet<typeof data>("/files/space")
      .then((d) => setData(d))
      .catch((e) => setError(e instanceof Error ? e.message : String(e)));
  }, []);

  if (error) return <p className="text-xs text-rose-500">空间信息加载失败:{error}</p>;
  if (!data) return <p className="text-xs text-slate-400">加载中……</p>;

  const pct = Math.min(100, Math.round((data.used_bytes / Math.max(1, data.quota_bytes)) * 100));
  const mb = (n: number) => `${(n / 1048576).toFixed(1)} MB`;

  return (
    <section className="mt-6 rounded-2xl border border-slate-200 bg-white p-5 shadow-xs">
      <h3 className="text-sm font-bold text-slate-900">个人工作空间</h3>
      <div className="mt-3">
        <div className="flex items-center justify-between text-[11px] text-slate-500">
          <span>已用 {mb(data.used_bytes)} / {mb(data.quota_bytes)}</span>
          <span>{pct}%</span>
        </div>
        <div className="mt-1 h-2 rounded-full bg-slate-100">
          <div
            className={`h-2 rounded-full transition-all ${pct > 90 ? "bg-rose-400" : pct > 70 ? "bg-amber-400" : "bg-emerald-400"}`}
            style={{ width: `${pct}%` }}
          />
        </div>
      </div>
      <h4 className="mt-5 text-xs font-bold text-slate-700">助手生成的产出物({data.generated.length})</h4>
      {data.generated.length === 0 ? (
        <p className="mt-2 text-xs text-slate-400">暂无——会话消息卡上点「💾 存文档」即可归档</p>
      ) : (
        <ul className="mt-2 space-y-1.5">
          {data.generated.map((g) => (
            <li key={g.id} className="flex items-center justify-between gap-2 text-xs">
              <span className="truncate text-slate-700">
                {g.kind === "doc" ? "📄" : g.kind === "image" ? "🖼" : "🌐"} {g.title}
              </span>
              <span className="flex shrink-0 items-center gap-2">
                {(g.kind === "doc" || g.kind === "html") && (
                  <button
                    type="button"
                    onClick={() => {
                      apiPost(`/files/artifacts/${g.id}/ingest`, {})
                        .then(() => alert("已转存个人知识库,后续会话可自动检索"))
                        .catch((e) => alert(`转存失败: ${e instanceof Error ? e.message : e}`));
                    }}
                    className="text-[10px] text-emerald-600 hover:underline"
                    title="沉淀为知识:入个人库后随会话自动挂载检索(M48.5 二期)"
                  >
                    转存知识库
                  </button>
                )}
                {g.url && (
                  <a
                    href={`${API_BASE.replace(/\/api$/, "")}${g.url}`}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="text-indigo-500 hover:underline"
                  >
                    打开
                  </a>
                )}
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
