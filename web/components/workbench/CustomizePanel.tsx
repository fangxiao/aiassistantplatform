"use client";

/** 工作台定制面板(设计 039/M50):卡片显隐/排序 + 角色模板 + 快捷区 + 插件指令卡。 */

import React, { useEffect, useState } from "react";
import { apiPatch } from "../../lib/api/client";
import { setUser } from "../../lib/api/auth";
import { AssistantInfo } from "../../lib/types";
import { QuickPrompt, WorkbenchCardPref, WorkbenchPrefsData, putWorkbenchPrefs } from "../../lib/api/workbench";

export const BUILTIN_CARDS: { id: string; label: string }[] = [
  { id: "sessions", label: "会话中心" },
  { id: "todos", label: "我的待办" },
  { id: "files", label: "我的文件" },
  { id: "memory", label: "助手记忆" },
  { id: "briefing", label: "每日简报" },
  { id: "assistants", label: "我的助手" },
  { id: "scheduler", label: "定时任务" },
  { id: "kb", label: "知识库" },
  { id: "channels", label: "通道动态" },
  { id: "study", label: "学习进度" },
];

const TEMPLATES: { id: string; label: string; icon: string; personas: string[]; cards: string[] }[] = [
  { id: "student", label: "学生", icon: "🎓", personas: ["student"], cards: ["sessions", "todos", "study", "files", "assistants"] },
  { id: "parent", label: "家长", icon: "👨‍👩‍👧", personas: ["parent"], cards: ["sessions", "todos", "briefing", "scheduler", "files"] },
  { id: "developer", label: "开发者", icon: "🧑‍💻", personas: ["developer"], cards: ["sessions", "todos", "memory", "briefing", "scheduler", "assistants", "kb", "files"] },
];

interface Props {
  open: boolean;
  prefs: WorkbenchPrefsData;
  assistants: AssistantInfo[];
  onClose: () => void;
  onSaved: (next: WorkbenchPrefsData) => void;
}

export function CustomizePanel({ open, prefs, assistants, onClose, onSaved }: Props) {
  const [cards, setCards] = useState<WorkbenchCardPref[]>(prefs.cards);
  const [quickAssistants, setQuickAssistants] = useState<string[]>(prefs.quick_assistants);
  const [prompts, setPrompts] = useState<QuickPrompt[]>(prefs.quick_prompts);
  const [pLabel, setPLabel] = useState("");
  const [pText, setPText] = useState("");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (open) {
      setCards(prefs.cards);
      setQuickAssistants(prefs.quick_assistants);
      setPrompts(prefs.quick_prompts);
    }
  }, [open, prefs]);

  if (!open) return null;

  // 插件指令卡:来自已部署助手 manifest.workbench_cards
  const pluginCards = assistants.flatMap((a) => {
    const wcs = (a.manifest?.workbench_cards as { id: string; label: string; prompt: string }[] | undefined) || [];
    return wcs.map((wc) => ({ key: `${a.name}:${wc.id}`, label: wc.label, assistant: a.name }));
  });

  const builtinIds = BUILTIN_CARDS.map((c) => c.id);
  const list = (): WorkbenchCardPref[] => {
    const known = cards.filter((c) => builtinIds.includes(c.id) || c.source === "plugin");
    const missing = builtinIds.filter((id) => !known.some((c) => c.id === id));
    return [...known, ...missing.map((id) => ({ id, source: "builtin" as const, visible: false, order: 99 }))];
  };
  const ordered = list().sort((a, b) => (a.order ?? 99) - (b.order ?? 99));

  const toggle = (id: string) => {
    setCards((cs) => {
      const cur = cs.find((c) => c.id === id);
      if (cur) return cs.map((c) => (c.id === id ? { ...c, visible: !c.visible } : c));
      return [...cs, { id, source: builtinIds.includes(id) ? "builtin" : "plugin", visible: true, order: cs.length }];
    });
  };
  const move = (id: string, dir: -1 | 1) => {
    const arr = [...ordered];
    const i = arr.findIndex((c) => c.id === id);
    const j = i + dir;
    if (i < 0 || j < 0 || j >= arr.length) return;
    [arr[i], arr[j]] = [arr[j], arr[i]];
    setCards(arr.map((c, idx) => ({ ...c, order: idx })));
  };

  const applyTemplate = async (t: (typeof TEMPLATES)[number]) => {
    const nextCards = BUILTIN_CARDS.map((c, idx) => ({
      id: c.id,
      source: "builtin" as const,
      visible: t.cards.includes(c.id),
      order: t.cards.indexOf(c.id) >= 0 ? t.cards.indexOf(c.id) : 50 + idx,
    }));
    // 保留插件卡现状
    const pluginKept = cards.filter((c) => c.source === "plugin");
    setCards([...nextCards, ...pluginKept]);
    try {
      await apiPatch("/auth/me/personas", { personas: t.personas });
      const u = (await import("../../lib/api/auth")).getUser();
      if (u) setUser({ ...u, personas: t.personas });
    } catch {
      /* 模板保存失败不阻断本地卡片调整 */
    }
  };

  const save = async () => {
    setSaving(true);
    const data: WorkbenchPrefsData = { cards, quick_assistants: quickAssistants, quick_prompts: prompts };
    try {
      await putWorkbenchPrefs(data);
      onSaved(data);
      onClose();
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm">
      <div className="flex max-h-[85vh] w-full max-w-lg flex-col rounded-2xl bg-white shadow-2xl">
        <div className="flex items-center justify-between border-b border-slate-100 px-5 py-3">
          <h2 className="text-sm font-bold text-slate-900">⚙ 定制我的工作台</h2>
          <button type="button" onClick={onClose} className="text-xs text-slate-400 hover:text-slate-600">✕</button>
        </div>
        <div className="flex-1 space-y-5 overflow-y-auto px-5 py-4">
          <div>
            <p className="mb-2 text-xs font-bold text-slate-700">一键模板(可再微调)</p>
            <div className="flex gap-2">
              {TEMPLATES.map((t) => (
                <button
                  key={t.id}
                  type="button"
                  onClick={() => void applyTemplate(t)}
                  className="flex-1 rounded-lg border border-slate-200 px-2 py-2 text-xs text-slate-700 transition hover:border-indigo-300 hover:text-indigo-600"
                >
                  {t.icon} {t.label}
                </button>
              ))}
            </div>
          </div>

          <div>
            <p className="mb-2 text-xs font-bold text-slate-700">卡片(勾选显示;↑↓ 排序)</p>
            <div className="space-y-1">
              {ordered.map((c) => {
                const label = c.source === "plugin"
                  ? pluginCards.find((p) => p.key === c.id)?.label ?? c.id
                  : BUILTIN_CARDS.find((b) => b.id === c.id)?.label ?? c.id;
                return (
                  <div key={c.id} className="flex items-center justify-between rounded-lg border border-slate-100 px-3 py-1.5">
                    <label className="flex items-center gap-2 text-xs text-slate-700">
                      <input type="checkbox" checked={!!c.visible} onChange={() => toggle(c.id)} />
                      {c.source === "plugin" ? "🧩 " : ""}{label}
                    </label>
                    <span className="flex gap-1">
                      <button type="button" onClick={() => move(c.id, -1)} className="rounded px-1.5 text-[10px] text-slate-400 hover:bg-slate-100">↑</button>
                      <button type="button" onClick={() => move(c.id, 1)} className="rounded px-1.5 text-[10px] text-slate-400 hover:bg-slate-100">↓</button>
                    </span>
                  </div>
                );
              })}
            </div>
          </div>

          {pluginCards.length > 0 && (
            <div>
              <p className="mb-2 text-xs font-bold text-slate-700">🧩 插件指令卡(助手提供,一键带指令开聊)</p>
              <div className="space-y-1">
                {pluginCards.map((pc) => (
                  <label key={pc.key} className="flex items-center gap-2 rounded-lg border border-slate-100 px-3 py-1.5 text-xs text-slate-700">
                    <input
                      type="checkbox"
                      checked={!!cards.find((c) => c.id === pc.key)?.visible}
                      onChange={() => toggle(pc.key)}
                    />
                    {pc.label} <span className="text-[10px] text-slate-400">({pc.assistant})</span>
                  </label>
                ))}
              </div>
            </div>
          )}

          <div>
            <p className="mb-2 text-xs font-bold text-slate-700">⭐ 常用助手(钉到工作台顶部)</p>
            <div className="flex flex-wrap gap-1">
              {assistants.slice(0, 12).map((a) => {
                const on = quickAssistants.includes(a.name);
                return (
                  <button
                    key={a.id}
                    type="button"
                    onClick={() => setQuickAssistants((qs) => (on ? qs.filter((n) => n !== a.name) : [...qs, a.name]))}
                    className={`rounded-full border px-2.5 py-1 text-[11px] transition ${on ? "border-indigo-400 bg-indigo-50 text-indigo-700" : "border-slate-200 text-slate-600 hover:border-slate-300"}`}
                  >
                    {on ? "★ " : ""}{a.display_name || a.name}
                  </button>
                );
              })}
            </div>
          </div>

          <div>
            <p className="mb-2 text-xs font-bold text-slate-700">⚡ 自定义指令(一键带 prompt 开聊)</p>
            <div className="space-y-1">
              {prompts.map((q) => (
                <div key={q.id} className="flex items-center justify-between rounded-lg border border-slate-100 px-3 py-1.5 text-xs">
                  <span className="truncate text-slate-700">{q.label}</span>
                  <button type="button" onClick={() => setPrompts((ps) => ps.filter((x) => x.id !== q.id))} className="text-rose-400 hover:text-rose-600">删除</button>
                </div>
              ))}
              <div className="flex gap-1">
                <input
                  value={pLabel}
                  onChange={(e) => setPLabel(e.target.value)}
                  placeholder="名称(如 晨报)"
                  className="w-24 rounded border border-slate-200 px-2 py-1 text-xs"
                />
                <input
                  value={pText}
                  onChange={(e) => setPText(e.target.value)}
                  placeholder="指令内容(如 帮我生成今日简报)"
                  className="flex-1 rounded border border-slate-200 px-2 py-1 text-xs"
                />
                <button
                  type="button"
                  disabled={!pLabel.trim() || !pText.trim()}
                  onClick={() => {
                    setPrompts((ps) => [...ps, { id: `q${Date.now()}`, label: pLabel.trim(), text: pText.trim() }]);
                    setPLabel("");
                    setPText("");
                  }}
                  className="rounded bg-slate-800 px-2 py-1 text-xs text-white disabled:opacity-40"
                >
                  添加
                </button>
              </div>
            </div>
          </div>
        </div>
        <div className="flex justify-end gap-2 border-t border-slate-100 px-5 py-3">
          <button type="button" onClick={onClose} className="rounded-lg px-3 py-1.5 text-xs text-slate-500 hover:text-slate-700">取消</button>
          <button
            type="button"
            disabled={saving}
            onClick={() => void save()}
            className="rounded-lg bg-indigo-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-indigo-500 disabled:opacity-50"
          >
            {saving ? "保存中…" : "保存"}
          </button>
        </div>
      </div>
    </div>
  );
}
