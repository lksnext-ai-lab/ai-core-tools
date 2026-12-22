import React from 'react';

export interface ClientConfig {
  clientId: string;
  name: string;
  theme: ThemeConfig;
  auth: AuthConfig;
  branding: BrandingConfig;
  api?: ApiConfig;
  navigation?: NavigationConfig;
}

export interface ThemeConfig {
  name: string;
  colors: {
    primary: string;
    secondary: string;
    accent: string;
    background: string;
    surface: string;
    text: string;
  };
  logo?: string;
  favicon?: string;
  customStyles?: string;
}

export interface AuthConfig {
  type: 'session' | 'oidc';
  oidc?: {
    enabled: boolean;
    authority: string;
    clientId: string;
    redirectUri: string;
    scope?: string;
    audience?: string;
  };
}

export interface ApiConfig {
  baseUrl: string;
  timeout?: number;
  retries?: number;
}

export interface BrandingConfig {
  companyName: string;
  logo: string;
  favicon: string;
  headerTitle?: string;
}

export interface MCPConfig {
  config_id: number;
  name: string;
  description?: string;
  transport_type?: string;
  created_at: string;
}

export interface Skill {
  skill_id: number;
  name: string;
  description?: string;
  content?: string;
  created_at: string;
  display_name?: string;
  is_system?: boolean;
  is_enabled?: boolean;
  is_frozen?: boolean;
  source?: 'yaml' | 'admin';
  file_count?: number;
  frontmatter?: Record<string, unknown>;
  allowed_tools?: string[];
  runtime?: string;
  bootstrap_script_path?: string;
  runtime_options?: Record<string, unknown>;
  files?: SkillFileInfo[];
}

export interface SkillFileInfo {
  path: string;
  media_type?: string;
  size_bytes: number;
  checksum_sha256?: string;
  is_text: boolean;
}

// Claude Code plugin import (step_035/036) — see backend/schemas/skill_schemas.py
export type ClaudePluginSkillStatus = 'imported' | 'skipped' | 'failed';

export interface ClaudePluginSkillResult {
  name: string;
  status: ClaudePluginSkillStatus;
  reason?: string | null;
  skill_id?: number | null;
  bootstrap_script_path?: string | null;
  runtime?: string | null;
  has_bootstrap: boolean;
}

export interface ClaudePluginImportResult {
  skills: ClaudePluginSkillResult[];
  imported_count: number;
  skipped_count: number;
  failed_count: number;
}

export type MiddlewareType =
  | 'summarization'
  | 'model_call_limit'
  | 'tool_call_limit'
  | 'pii'
  | 'human_in_the_loop'
  | 'guardrails'
  | 'tool_authorization';

export interface Middleware {
  middleware_id: number;
  name: string;
  description?: string;
  middleware_type: MiddlewareType;
  config?: Record<string, any> | null;
  created_at?: string | null;
}

export interface MiddlewarePayload {
  name: string;
  description?: string;
  middleware_type: MiddlewareType;
  config: Record<string, any> | null;
}

// ---- Tool permissions (`tool_authorization` middleware). Mirror backend/schemas/middleware_schemas.py ----

export type ToolAuthorizationMode = 'enforce' | 'observe';
export type ToolAuthorizationDefault = 'deny' | 'allow';
export type ArgRuleScalar = string | number | boolean;

export type ArgRule =
  | { type: 'any' }
  | { type: 'exact'; value: ArgRuleScalar }
  | { type: 'one_of'; values: ArgRuleScalar[] }
  | { type: 'not_one_of'; values: ArgRuleScalar[] }
  | { type: 'pattern'; pattern: string }
  | { type: 'regex'; pattern: string }
  | { type: 'range'; min?: number; max?: number }
  | { type: 'subpath'; root: string }
  | { type: 'url_safe'; allow_domains: string[] }
  | { type: 'url_pattern'; pattern: string }
  | { type: 'cidr'; cidr: string }
  | { type: 'shlex'; allow: string[] };

export type ArgRuleType = ArgRule['type'];

export interface ToolRule {
  args: Record<string, ArgRule>;
  allow_unknown_args: boolean;
}

export interface ToolAuthorizationConfig {
  default: ToolAuthorizationDefault;
  mode: ToolAuthorizationMode;
  tools: Record<string, ToolRule>;
}

/** JSON-schema subset of a tool's arguments: `{properties: {name: {type}}, required: [...]}`. */
export interface ToolArgsSchema {
  properties?: Record<string, { type?: unknown } | undefined>;
  required?: string[];
}

export interface ToolCatalogItem {
  name: string;
  group: 'platform' | 'server';
  /** Null/absent for tools without a static input model. */
  args_schema?: ToolArgsSchema | null;
}

export interface ToolCatalogResponse {
  tools: ToolCatalogItem[];
}

export type EffectiveToolGroup = 'agent' | 'a2a' | 'platform' | 'server';

export interface EffectiveTool {
  name: string;
  group: EffectiveToolGroup;
  /**
   * Result of the policy, not of enforcement: read it with `policy.mode`. In `observe`, `denied` means
   * "would be denied". Null when the agent has no valid policy.
   */
  status: 'allowed' | 'restricted' | 'denied' | null;
  hitl: boolean;
  contexts: Array<'root' | 'sub_agent'>;
}

export interface EffectiveToolsResponse {
  agent_id: number;
  policy: {
    middleware_id: number | null;
    name: string | null;
    /** Null when the stored policy is invalid or cannot be validated right now. */
    mode: ToolAuthorizationMode | null;
    default: ToolAuthorizationDefault | null;
  } | null;
  policy_status: 'none' | 'valid' | 'invalid' | 'unavailable';
  tools: EffectiveTool[];
  mcp_configs: Array<{ config_id: number; name: string }>;
  orphan_rules: string[];
  unverified_rules: string[];
  reserved_rule_names: string[];
}

// MCP Server types - for exposing agents as MCP tools
export interface MCPServerAgent {
  agent_id: number;
  agent_name: string;
  agent_description?: string;
  tool_name_override?: string;
  tool_description_override?: string;
  is_available: boolean;  // Whether agent is still valid (exists and is_tool=true)
  unavailable_reason?: string;  // Reason if not available
}

// Agent MCP usage info
export interface AgentMCPUsage {
  agent_id: number;
  is_tool: boolean;
  mcp_servers: Array<{
    server_id: number;
    server_name: string;
    app_id: number;
  }>;
  used_in_mcp_servers: boolean;
}

export interface MCPConnectionHints {
  claude_desktop: Record<string, unknown>;
  cursor: Record<string, unknown>;
  curl_example: string;
  endpoint_url: string;
  endpoint_url_by_id: string;
}

export interface MCPServer {
  server_id: number;
  name: string;
  slug: string;
  description?: string;
  is_active: boolean;
  rate_limit: number;
  agent_count?: number;
  endpoint_url: string;
  endpoint_url_by_id?: string;
  agents?: MCPServerAgent[];
  connection_hints?: MCPConnectionHints;
  create_date?: string;
  update_date?: string;
}

export interface MCPServerListItem {
  server_id: number;
  name: string;
  slug: string;
  description?: string;
  is_active: boolean;
  agent_count: number;
  endpoint_url: string;
  create_date?: string;
}

export interface CreateMCPServer {
  name: string;
  slug?: string;
  description?: string;
  is_active?: boolean;
  rate_limit?: number;
  agent_ids?: number[];
}

export interface UpdateMCPServer {
  name?: string;
  slug?: string;
  description?: string;
  is_active?: boolean;
  rate_limit?: number;
  agent_ids?: number[];
}

export interface AppSlugInfo {
  app_id: number;
  slug?: string;
  mcp_base_url: string;
}

export interface ToolAgent {
  agent_id: number;
  name: string;
  description?: string;
}

export interface NavigationItem {
  path: string;
  name: string;
  icon?: React.ReactNode;
  section?: string;
  protected?: boolean;
  adminOnly?: boolean;
  editorOnly?: boolean;  // Only shown to editors and admins (not viewers)
  saasOnly?: boolean;  // Only shown when deployment_mode === 'saas'
  children?: NavigationItem[];  // Renders as a collapsible group in the sidebar
}

export interface NavigationConfig {
  mainFeatures?: NavigationItem[];
  appNavigation?: NavigationItem[];
  settingsNavigation?: NavigationItem[];
  settings?: NavigationItem[];
  admin?: NavigationItem[];
  custom?: NavigationItem[];
}

export type { AppConfig, OrganizationConfig } from './AppConfig';
