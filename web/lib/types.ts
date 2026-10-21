// 前端共享类型(对齐 003 v2.0 消息信封 / 004 数据模型 / 005 API)

export interface ContentBlock {
  type: string;
  data: Record<string, any>;
  meta?: { id?: string; group?: string };
}

export interface ToolCallInfo {
  id?: string;
  kind?: string;
  name: string;
  args: unknown;
  result: string;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant" | "tool" | "system";
  text: string;
  // M34:工具轮过渡语("我来调用X…")——收到 tool_call 时正文转入此字段,淡色渲染
  transition?: string;
  blocks?: ContentBlock[];
  toolCalls?: ToolCallInfo[];
  reasoning?: string;   // 模型深度思考内容（流式，展示为思考进度指示器）
  resumable?: string | null; // 断点续跑(ADR 0009):值为服务端草稿 message_id,可续跑
  truncated?: boolean; // max_tokens 截断(hub 20261021-1043):可一键「继续生成」接着写
  created_at?: string;
}

export interface SessionInfo {
  id: string;
  plugin_id: string | null;
  title: string | null;
  mounted_kb_ids?: string[]; // 会话挂载知识库 (M12)
  model_override?: string | null; // 会话级模型动态切换 (T18.19)
  created_at?: string;
  updated_at?: string;
}

export type ReviewStatus = "pending_review" | "approved" | "rejected";

export interface AssistantInfo {
  id: string;
  name: string;
  display_name?: string | null;
  version: string;
  description: string | null;
  author: string | null;
  model: string | null;
  depends_on: string[];
  mounted_kb_ids?: string[]; // 助手运行时挂载的已发布知识库 (T12.17)
  review_status?: ReviewStatus; // 发布审批(owner/admin 可见未过审项,M20)
  is_owner?: boolean; // 独立链接/统计等运营操作仅 owner/admin(015 §4.2),前端按此显隐按钮
  source?: string; // M35:official=平台维护(✓徽标)/ community
  last_review_reason?: string | null;
  deployed_at: string;
  manifest: Record<string, any>;
}

export interface PluginInfo {
  id: string;
  name: string;
  display_name?: string | null;
  version: string;
  status: "active" | "disabled";
  review_status?: ReviewStatus;
  last_review_reason?: string | null;
  owner_id: string | null;
  mounted_kb_ids?: string[]; // 助手运行时挂载的已发布知识库 (T12.17)
  deployed_at: string;
  manifest: Record<string, any>;
}

export interface UserAdminInfo {
  id: string;
  email: string;
  nickname?: string | null;
  role: "user" | "developer" | "admin";
  disabled: boolean;
  email_verified?: boolean; // M24 P2:邮箱验证状态
  created_at: string;
}

export interface LlmEndpointInfo {
  id: string;
  name: string;
  base_url: string;
  model: string;
  is_default: boolean;
  endpoint_type?: "chat" | "embedding"; // M12: kb 向量化端点
}

export interface BuiltinResourceInfo {
  id: string;
  name: string;
  version: string;
  description: string;
  schema: Record<string, any>;
  dependency_example: string;
  use_count?: number; // M26:跨版本调用总次数(热度徽标/默认排序)
}

export interface ContentBlockDef {
  type: string;
  category: "display" | "interactive" | "action";
  category_name: string;
  name: string;
  description: string;
  sample_data: Record<string, any>;
  python_snippet: string;
}

export interface CapabilitiesInfo {
  platform: string;
  version: string;
  summary: {
    builtin_skills_count: number;
    builtin_tools_count: number;
    content_blocks_count: number;
  };
  builtin_skills: BuiltinResourceInfo[];
  builtin_tools: BuiltinResourceInfo[];
  content_blocks: ContentBlockDef[];
}

// ===== 知识库 (M12) =====

export interface KbInfo {
  id: string;
  name: string;
  slug: string;
  visibility: "private" | "shared" | "public";
  version: string;
  description: string | null;
  status: string;
  doc_count: number;
  chunk_count: number;
  size_bytes: number;
  can_write: boolean; // 服务端计算:private=owner / shared=owner+成员 / public=developer(设计 008 §11.2/§12.2)
  can_manage?: boolean; // 服务端计算(§12.2):改名/成员/数据源等管理入口渲染用
  is_context_pack?: boolean; // M27:组织上下文包 🏢 徽标
  owner_kind?: "user" | "plugin"; // 设计 026:plugin=助手专属库(仅作者可见,会话内自动挂载)
  is_official?: boolean; // 设计 026:官方库标记(仅 admin 可设,公共库限定)
}

export interface KbMemberInfo {
  user_id: string;
  email: string | null;
  role: string;
  created_at: string | null;
}

export type KbDocStatus = "pending" | "parsing" | "embedding" | "ready" | "failed" | "deleted";

export interface KbDocumentInfo {
  id: string;
  kb_id: string;
  filename: string;
  mime: string;
  size_bytes: number;
  status: KbDocStatus;
  error: string | null;
  origin?: "upload" | "session" | "connector";
  source_app?: string | null;
  source_session_id?: string | null;
  source_message_id?: string | null;
  external_url?: string | null; // 连接器文档的原文链接 (M13)
  created_at?: string | null;
}

export interface KbSearchHit {
  kb_id: string;
  kb_name: string;
  document_id: string;
  document_name: string;
  chunk_index: number;
  score: number;
  text: string;
  source_span: { start: number; end: number };
}

export interface KbSearchResponse {
  results: KbSearchHit[];
  hint?: string | null;
}

