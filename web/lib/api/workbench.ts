// 工作台定制(设计 039/M50):卡片显隐排序 + 快捷区 + 插件指令卡

import { apiGet, apiPut } from "./client";

export interface WorkbenchCardPref {
  id: string;
  source?: "builtin" | "plugin";
  visible?: boolean;
  order?: number;
}

export interface QuickPrompt {
  id: string;
  label: string;
  text: string;
  assistant?: string | null;
}

export interface WorkbenchPrefsData {
  cards: WorkbenchCardPref[];
  quick_assistants: string[];
  quick_prompts: QuickPrompt[];
}

export async function getWorkbenchPrefs(): Promise<WorkbenchPrefsData> {
  return apiGet<WorkbenchPrefsData>("/auth/me/workbench");
}

export async function putWorkbenchPrefs(data: WorkbenchPrefsData): Promise<void> {
  await apiPut("/auth/me/workbench", data);
}
