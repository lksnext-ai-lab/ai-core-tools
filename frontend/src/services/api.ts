import { configService } from '../core/ConfigService';
import { getRuntimeConfig } from '../core/runtimeConfig';
import { authService, EMAIL_NOT_VERIFIED_CODE } from './auth';
import { getCsrfToken } from './cookies';
import type { HitlCancelResult, HitlDecision, HitlPendingApproval, StreamEvent } from '../types/streaming';
import type { IndexingDetailFields, IndexingSettingsPayload } from '../types/indexing';
import type {
  ChatActionResult,
  ChatConversation,
  ChatConversationCreateRequest,
  ChatConversationDetail,
  ChatConversationList,
  ChatFileDownload,
  ChatFileList,
  ChatFileUploadResult,
  ChatOptions,
  ChatSelection,
  ChatStreamRequest,
} from '../types/appChat';
import type {
  ExistingSandboxService,
  ExistingService,
  MoveAgentsResult,
  MoveSandboxServiceUsageResult,
  ServiceLifecycleFields,
  ServiceLifecycleWarning,
  ServiceUsage,
} from '../types/services';
import { MAX_APP_LIST_PAGE_SIZE } from '../constants/appList';

/** Non-2xx HTTP error; callers can branch on `.status` without string-sniffing. */
export class ApiError extends Error {
  /** Raw `detail` from the JSON error body (e.g. FastAPI's 422 validation array), when present. */
  constructor(
    message: string,
    readonly status: number,
    readonly detail?: unknown,
    /** Machine-readable `error_code` of the JSON error body (e.g. `SERVICE_RETIRED`), when present. */
    readonly errorCode?: string,
    /** Seconds from the `Retry-After` header (429 responses), when present and numeric. */
    readonly retryAfterSeconds?: number,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

export interface SCIMConnection {
  id: number;
  provider_type: string;
  external_directory_id: string | null;
  connection_key: string;
  display_name: string;
  auth_mode: string;
  client_id: string | null;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export interface SCIMConnectionCredential extends SCIMConnection {
  bearer_token: string;
}

export interface SCIMConnectionUpdate {
  expected_external_directory_id: string | null;
  display_name: string;
  external_directory_id: string;
  keycloak_admin_base_url?: string;
  keycloak_admin_realm?: string;
  keycloak_admin_username?: string;
  keycloak_admin_password?: string;
}

export interface KeycloakTargetSetupRequest {
  mattin_scim_base_url: string;
  keycloak_admin_base_url: string;
  keycloak_admin_realm: string;
  keycloak_admin_username: string;
  keycloak_admin_password: string;
  bearer_token: string;
  keycloak_realm: string;
  target_name: string;
  sync_groups: boolean;
}

export interface KeycloakTargetSetupResponse {
  target_id: string;
  target_name: string;
  target_url: string;
  test_ok: boolean;
  test_status: number | null;
  patch_supported: boolean;
  filter_supported: boolean;
}

export interface KeycloakReconciliationRequest {
  keycloak_admin_base_url: string;
  keycloak_admin_realm: string;
  keycloak_admin_username: string;
  keycloak_admin_password: string;
  confirm_real_reconcile?: boolean;
  preview_token?: string;
}

export interface KeycloakReconciliationSummary {
  target_id: string;
  dry_run: boolean;
  blocked: boolean;
  local_users: number;
  remote_users: number;
  user_creates: number;
  user_updates: number;
  user_removals: number;
  unmanaged_remote_users: number;
  group_upserts: number;
  group_removals: number;
  started_at: number;
  finished_at: number;
  message: string | null;
}

export interface KeycloakReconciliationResponse {
  target_id: string;
  dry_run: boolean;
  summary: KeycloakReconciliationSummary;
  outbox: Record<string, number>;
  preview_token?: string | null;
}
import type {
  MarketplaceCatalogParams,
  MarketplaceCatalogResponse,
  MarketplaceAgentDetail,
  MarketplaceConversation,
  MarketplaceProfile,
  MarketplaceProfileUpdate,
  MarketplaceVisibility,
  AgentRatingResponse,
  UserRatingResponse,
  MarketplaceQuotaUsage,
} from '../types/marketplace';
import type {
  CrawlPolicy,
  CrawlPolicyInput,
  CrawlJob,
  CrawlJobListResponse,
  TriggerCrawlResponse,
  DomainUrlDetail,
  DomainUrlListResponse,
  DomainUrlActionResponse,
} from '../types/crawl';
import type {
  A2AConnectionCreate,
  A2AConnectionDetail,
  A2AConnectionListItem,
  A2AConnectionUpdate,
  A2ADiscoverRequest,
  A2ADiscoverResponse,
  A2ARefreshResponse,
  A2ATestResult,
  A2AUsageResponse,
} from '../types/a2aConnection';
import type {
  MCPConfig,
  Skill,
  MCPServer,
  MCPServerListItem,
  ToolAgent,
  AgentMCPUsage,
  AppSlugInfo,
  ClaudePluginImportResult,
  Middleware,
  MiddlewarePayload,
  MiddlewareType,
} from '../core/types';
import type {
  ImportResponse,
  FullAppImportResponse,
  AgentImportPreview,
  AppImportPreview,
} from '../types/import';

type ConflictMode = 'fail' | 'rename' | 'override';

/** Fields accepted by the admin skill create/update endpoints. Null clears nullable fields. */
export interface SystemSkillWriteData {
  name: string;
  description?: string | null;
  content: string;
  display_name?: string | null;
  when_to_use?: string | null;
  allowed_tools?: string[] | null;
  runtime?: string | null;
  bootstrap_script_path?: string | null;
  runtime_options?: Record<string, unknown> | null;
  is_enabled?: boolean | null;
}

/** Current rate-limit usage snapshot for one active agent. */
export interface AgentRateLimitUsage {
  agent_id: number;
  usage_percentage: number;
  current_usage: number;
  limit: number;
  remaining: number;
  reset_in_seconds: number;
  is_over_limit: boolean;
}

export interface App {
  app_id: number;
  name: string;
  created_at: string;
  owner_id: number;
  owner_name?: string;
  owner_email?: string;
  role: string;
  /** Only present on the single-app detail response (GET /internal/apps/{id}); list responses use `role` instead. */
  user_role?: string;
  langsmith_configured: boolean;
  langsmith_api_key?: string;
  agent_rate_limit: number;
  max_file_size_mb?: number;
  agent_cors_origins?: string;
  enable_openai_api?: boolean;
  default_sandbox_service_id?: number | null;
  chat_code_interpreter_enabled?: boolean;
  default_embedding_service_id?: number | null;
  agent_count: number;
  repository_count: number;
  domain_count: number;
  silo_count: number;
  collaborator_count: number;
  onboarding_dismissed?: boolean;
  /** Version of the App image (GET /internal/apps/{id}/image); null/absent = no image. */
  image_updated_at?: string | null;
  /** True when a platform admin blocked the App; members still see it but cannot open it. */
  is_admin_blocked?: boolean;
  /** Why and since when the App is blocked (set only while blocked). */
  block_reason?: string | null;
  blocked_at?: string | null;
}

/** Answer of the picture uploads (user avatar, App image). */
export interface ImageUpdatedResponse {
  image_updated_at: string;
}

export type GroupAppRole = 'viewer' | 'editor';
export type GroupContribution = 'VIEWER' | 'EDITOR';

export interface MyGroup {
  readonly group_id: number;
  readonly display_name: string;
}

export interface MyGroupsPageResult {
  readonly items: MyGroup[];
  readonly total: number;
  readonly offset: number;
  readonly limit: number;
}

export interface MyGroupApp {
  readonly app_id: number;
  readonly app_name: string | null;
  readonly contribution: GroupContribution;
  readonly effective_role: string | null;
}

export interface MyGroupAppsPageResult {
  readonly group_id: number;
  readonly display_name: string;
  readonly items: MyGroupApp[];
  readonly total: number;
  readonly offset: number;
  readonly limit: number;
}

export interface EligibleGroup {
  readonly group_id: number;
  readonly display_name: string;
}

export interface EligibleGroupsPageResult {
  readonly items: EligibleGroup[];
  readonly total: number;
  readonly offset: number;
  readonly limit: number;
}

export interface GroupAppRule {
  readonly id: number;
  readonly group_id: number;
  readonly app_id: number;
  readonly role: GroupAppRole;
  readonly created_by_user_id: number | null;
  readonly is_active: boolean;
  readonly created_at: string;
  readonly updated_at: string;
  readonly group_display_name: string;
  readonly connection_id: number;
}

/** RAG retrieval-time filter applied on top of an agent's fixed silo. Mirrors RagConfigSection's RagFixedFilter shape. */
export interface AgentRagFixedFilter {
  field: string;
  op: '$eq' | '$ne' | '$gt' | '$gte' | '$lt' | '$lte' | '$in';
  value: unknown;
  _key?: string;
}

export interface Agent {
  lifecycle_warnings?: ServiceLifecycleWarning[];
  agent_id: number;
  name: string;
  description?: string;
  system_prompt: string;
  prompt_template: string;
  type: string;
  is_tool: boolean;
  has_memory: boolean;
  enable_code_interpreter: boolean;
  skill_router_enabled?: boolean;
  status?: string;
  server_tools?: string[];
  memory_max_messages: number;
  memory_max_tokens: number;
  memory_summarize_threshold: number;
  service_id?: number;
  sandbox_service_id?: number;
  silo_id?: number;
  output_parser_id?: number;
  temperature: number;
  tool_ids?: number[];
  mcp_config_ids?: number[];
  a2a_connection_ids?: number[];
  skill_ids?: number[];
  exposed_chat_filters?: string[];
  middleware_ids?: number[];
  created_at: string;
  last_used_date: string | null;
  request_count: number;
  marketplace_visibility?: MarketplaceVisibility;
  a2a_enabled?: boolean;
  a2a_card_visibility?: 'public' | 'api_key';
  a2a_name_override?: string | null;
  a2a_description_override?: string | null;
  a2a_skill_tags?: string[];
  a2a_examples?: string[];
  a2a_card_url?: string | null;
  a2a_rpc_url?: string | null;
  // OCR-specific fields
  vision_service_id?: number;
  vision_system_prompt?: string;
  text_system_prompt?: string;
  // Media processing configuration
  transcription_service_id?: number | null;
  video_ai_service_id?: number | null;
  media_embedding_service_id?: number | null;
  media_forced_language?: string | null;
  media_chunk_min_duration?: number | null;
  media_chunk_max_duration?: number | null;
  media_chunk_overlap?: number | null;
  // RAG retrieval config
  rag_k?: number;
  rag_search_type?: 'similarity' | 'mmr' | 'similarity_score_threshold';
  rag_score_threshold?: number | null;
  rag_max_retrieval_calls?: number | null;
  rag_fixed_filters?: AgentRagFixedFilter[];
  ai_service?: { name: string; model_name: string; provider: string };
  ai_services: Array<{ service_id: number; name: string }>;
  silo?: {
    silo_id: number;
    name: string;
    vector_db_type?: string;
    metadata_definition?: { fields: Array<{ name: string; type: string; description?: string }> };
  };
  silos: Array<{ silo_id: number; name: string }>;
  output_parser?: {
    parser_id: number;
    name: string;
    description?: string;
    fields: Array<{ name: string; type: string; description: string; optional?: boolean }>;
  };
  output_parsers: Array<{ parser_id: number; name: string }>;
  sandbox_services: Array<{ service_id: number; name: string }>;
  tools: Array<{ agent_id: number; name: string }>;
  mcp_configs: Array<{ config_id: number; name: string }>;
  skills: Array<{ skill_id: number; name: string; description?: string }>;
  middlewares?: Array<{ middleware_id: number; name: string; description?: string; middleware_type: MiddlewareType }>;
}

export type ScheduledTaskVisibility = 'unpublished' | 'private' | 'public';

export interface ScheduledTask {
  id: number;
  name: string;
  description?: string | null;
  agent_id: number;
  app_id: number;
  created_by: number;
  orchestrator_schedule_name: string;
  input: Record<string, unknown>;
  cron_expression: string;
  timezone: string;
  conversation_mode: 'new_per_run' | 'continuous' | string;
  persistent_conversation_id?: number | null;
  status: 'active' | 'paused' | string;
  max_concurrent_runs: number;
  max_runs_retained: number;
  marketplace_visibility: ScheduledTaskVisibility;
  created_at: string;
  updated_at: string;
  next_run_at?: string | null;
  lifecycle_warnings?: ServiceLifecycleWarning[];
}

export type OutputContentMode = 'result' | 'excerpt' | 'link_only';

export interface OutputDestination {
  id: number;
  app_id: number;
  name: string;
  provider_key: 'teams_workflow' | 'webhook' | string;
  enabled: boolean;
  has_secret: boolean;
  content_mode: OutputContentMode;
  public_config: Record<string, unknown>;
  has_credentials: boolean;
  created_at: string;
  updated_at: string;
}

export interface ScheduledTaskOutputBinding {
  destination_id: number;
  enabled: boolean;
  destination_name?: string | null;
  provider_key?: string | null;
  include_attachments?: boolean;
}

export interface OutputDeliveryAttempt {
  attempt_number: number;
  status: string;
  started_at: string;
  finished_at?: string | null;
  http_status?: number | null;
  error_summary?: string | null;
}

export interface OutputDelivery {
  id: number;
  destination_name: string;
  provider_key: string;
  event_type: string;
  status: string;
  attempt_count: number;
  next_attempt_at?: string | null;
  receipt?: Record<string, unknown> | null;
  error_summary?: string | null;
  created_at: string;
  attempts: OutputDeliveryAttempt[];
}

export type ScheduledTaskCreate = Pick<ScheduledTask, 'name' | 'agent_id' | 'input' | 'cron_expression' | 'timezone' | 'conversation_mode' | 'max_concurrent_runs'>
  & Partial<Pick<ScheduledTask, 'description' | 'max_runs_retained' | 'marketplace_visibility'>>
  & { output_bindings?: Omit<ScheduledTaskOutputBinding, 'destination_name'>[] };

export type ScheduledTaskUpdate = Partial<Pick<ScheduledTask,
  'name' | 'description' | 'input' | 'cron_expression' | 'timezone' | 'max_concurrent_runs' | 'status'
  | 'max_runs_retained' | 'marketplace_visibility'>>;

export interface ScheduledTaskRunFile {
  file_id: string;
  filename: string;
  file_type?: string | null;
}

export interface ScheduledTaskRun {
  id: number;
  scheduled_task_id: number;
  conversation_id?: number | null;
  conversation_anchor_message_id?: number | null;
  orchestrator_run_id: string;
  scheduled_time: string;
  started_at?: string | null;
  finished_at?: string | null;
  status: string;
  attempt_count: number;
  error_summary?: string | null;
  output_text?: string | null;
  output_files: ScheduledTaskRunFile[];
}

export interface ScheduledTaskRunList {
  items: ScheduledTaskRun[];
  page: number;
  per_page: number;
  total: number;
}

/** What the marketplace shows of a scheduled task (never its input). */
export interface MarketplaceScheduledTask {
  id: number;
  name: string;
  description?: string | null;
  app_id: number;
  app_name?: string | null;
  cron_expression: string;
  timezone: string;
  conversation_mode: string;
  status: string;
  marketplace_visibility: ScheduledTaskVisibility;
  next_run_at?: string | null;
  last_run_at?: string | null;
  last_run_status?: string | null;
  run_count: number;
}

export interface MarketplaceScheduledTaskCatalog {
  tasks: MarketplaceScheduledTask[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

export interface ScheduledTaskTriggerResponse {
  task_id: number;
  workflow_id: string;
  status: string;
}

export interface AIService extends Partial<ServiceLifecycleFields> {
  service_id: number;
  name: string;
  provider: string;
  model_name: string;
  created_at: string;
  needs_api_key?: boolean;
  supports_video?: boolean;
  is_system?: boolean;
}

export interface EmbeddingService extends Partial<ServiceLifecycleFields> {
  service_id: number;
  name: string;
  provider: string;
  model_name: string;
  created_at: string;
  needs_api_key?: boolean;
  is_system?: boolean;
}

export interface VectorDbOption {
  code: string;
  label: string;
}

export interface Silo extends IndexingDetailFields {
  silo_id: number;
  name: string;
  description?: string;
  type?: string;
  created_at?: string;
  lifecycle_warnings?: ServiceLifecycleWarning[];
  docs_count: number;
  vector_db_type?: string;
  metadata_definition_id?: number;
  embedding_service_id?: number;
  transcription_service_id?: number | null;
  video_ai_service_id?: number | null;
  ai_services?: Array<{ service_id: number; name: string; supports_video?: boolean }>;
  metadata_fields?: Array<{ name: string; type: string; description?: string }>;
  output_parsers?: Array<{ parser_id: number; name: string }>;
  embedding_services?: Array<{ service_id: number; name: string; provider?: string; is_system?: boolean }>;
  vector_db_options?: VectorDbOption[];
}

/** A single vector-search hit. Mirrors ResultCard's SearchResult shape. */
export interface SearchResult {
  page_content: string;
  metadata: Record<string, unknown>;
  score?: number;
  id?: string;
}

export interface Folder {
  folder_id: number;
  name: string;
  parent_folder_id?: number;
  create_date?: string;
  status?: string;
  repository_id: number;
  subfolders: Folder[];
  resource_count: number;
  folder_path: string;
}

export interface RepositoryListItem {
  repository_id: number;
  name: string;
  created_at: string;
  resource_count: number;
  lifecycle_warnings?: ServiceLifecycleWarning[];
}

export interface Media {
  media_id: number;
  name: string;
  source_type: string;
  source_url: string | null;
  duration: number | null;
  language: string | null;
  status: string;
  processing_mode: string | null;
  error_message: string | null;
  create_date: string;
  folder_id: number | null;
}

export interface Repository extends IndexingDetailFields {
  lifecycle_warnings?: ServiceLifecycleWarning[];
  repository_id: number;
  name: string;
  created_at: string;
  silo_id?: number;
  resources: Array<{
    resource_id: number;
    name: string;
    uri: string;
    file_type: string;
    created_at: string;
    folder_id?: number;
    folder_path?: string;
  }>;
  folders: Array<{ folder_id: number; name: string; parent_folder_id?: number }>;
  embedding_services: Array<{ service_id: number; name: string; provider?: string; model_name?: string; is_system?: boolean }>;
  ai_services: Array<{ service_id: number; name: string; supports_video?: boolean }>;
  media: Media[];
  embedding_service_id?: number;
  vector_db_type?: string;
  vector_db_options?: VectorDbOption[];
  transcription_service_id?: number | null;
  video_ai_service_id?: number | null;
  metadata_fields?: Array<{ name: string; type: string; description?: string }>;
}

export interface UploadResult {
  failed_files?: Array<{ filename: string; error: string }>;
  created_resources?: unknown[];
  // Uploaded but not indexed (kept; reindex once the cause is fixed)
  indexing_failures?: Array<{ resource_id: number; filename: string; error: string }>;
}

export interface DomainListItem {
  domain_id: number;
  name: string;
  description: string;
  base_url: string;
  created_at: string;
  url_count: number;
  silo_id?: number;
}

export interface Domain {
  domain_id: number;
  name: string;
  description: string;
  base_url: string;
  content_tag: string;
  content_class: string;
  content_id: string;
  created_at: string;
  url_count: number;
  silo_id?: number;
  embedding_service_id?: number;
  vector_db_type?: string;
  embedding_services: Array<{ service_id: number; name: string; is_system?: boolean }>;
  vector_db_options?: VectorDbOption[];
}

export interface APIKey {
  key_id: number;
  name: string;
  key_preview: string;
  created_at: string;
  last_used_at: string | null;
  is_active: boolean;
}

export interface DataStructureField {
  name: string;
  type: string;
  description: string;
  parser_id?: number;
  list_item_type?: string;
  list_item_parser_id?: number;
}

export interface DataStructure {
  parser_id: number;
  name: string;
  description: string;
  field_count?: number;
  fields?: DataStructureField[];
  created_at: string;
  available_parsers?: Array<{ value: number; name: string }>;
}

export interface Collaborator {
  id: number;
  user_id: number;
  user_email: string;
  user_name?: string;
  role: string;
  status: string;
  invited_at: string;
  accepted_at?: string;
  invited_by_name?: string;
  platform_role?: string;
}

export interface PendingInvitation {
  id: number;
  app_id: number;
  app_name: string;
  inviter_email: string;
  inviter_name?: string;
  role: string;
  invited_at: string;
}

export interface Conversation {
  conversation_id: number;
  agent_id: number;
  user_id?: number;
  title: string;
  session_id: string;
  created_at: string;
  updated_at: string;
  last_message?: string;
  message_count: number;
}

export interface AttachedFile {
  file_id: string;
  filename: string;
  file_type?: string;
  processing_status?: string;
  file_size_display?: string;
  has_extractable_content?: boolean;
  content_preview?: string;
}

export interface TestConnectionResult {
  status: 'success' | 'error';
  message: string;
  response?: string;
  tools?: Array<{ name: string; description: string }>;
}

export interface SystemSetting {
  key: string;
  value: string | null;
  type: string;
  category: string;
  description: string | null;
  updated_at: string | null;
  resolved_value: unknown;
  source: 'env' | 'db' | 'default';
}

export interface SubscriptionData {
  tier: string;
  billing_status: string;
  trial_end: string | null;
  call_count: number;
  call_limit: number;
  pct_used: number;
  max_apps: number;
  agents_per_app: number;
  silos_per_app: number;
  skills_per_app: number;
  mcp_servers_per_app: number;
  collaborators_per_app: number;
  admin_override_tier: string | null;
}

export interface UsageData {
  call_count: number;
  call_limit: number;
  period_start: string | null;
  pct_used: number;
}

export interface SaasUser {
  user_id: number;
  email: string;
  name: string | null;
  is_active: boolean;
  tier: string | null;
  billing_status: string | null;
  call_count: number;
  call_limit: number;
  owned_apps_count: number;
}

export interface TierConfigEntry {
  id: number;
  tier: string;
  resource_type: string;
  limit_value: number;
}

export interface SystemAIService extends Partial<ServiceLifecycleFields> {
  service_id: number;
  name: string;
  provider: string;
  model_name: string;
  api_key: string;
  base_url: string;
  api_version?: string;
  aws_access_key_id?: string;
  aws_region?: string;
  is_system: boolean;
  supports_video: boolean;
  created_at: string;
  available_providers: Array<{ value: string; name: string }>;
}

export interface SystemEmbeddingService extends Partial<ServiceLifecycleFields> {
  service_id: number;
  name: string;
  provider: string;
  model_name: string;
  api_key: string;
  base_url: string;
  api_version?: string;
  aws_access_key_id?: string;
  aws_region?: string;
  is_system: boolean;
  created_at?: string;
}

export interface SystemEmbeddingServiceImpact {
  service_id: number;
  service_name: string;
  affected_silos_count: number;
  affected_apps_count: number;
  affected_silos: Array<{ silo_id: number; silo_name: string; app_id: number; app_name: string }>;
}

export interface DataStructureUsageRef { id: number; name: string; }

export interface DataStructureListItem extends DataStructure {
  field_count: number;
  used_by_agents: DataStructureUsageRef[];
  referenced_by_parsers: DataStructureUsageRef[];
  references_parsers: DataStructureUsageRef[];
}

const MUTATING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

// DeploymentModeContext cannot be read here (not a hook), so it writes the
// resolved auth mode via setApiAuthMode(). The default is derived from the
// env/runtime OIDC flag so early requests already
// use the correct mode before the context resolves /internal/config.
let _apiAuthMode: 'oidc' | 'local' = getRuntimeConfig('VITE_OIDC_ENABLED') === 'true' ? 'oidc' : 'local';

export function setApiAuthMode(mode: 'oidc' | 'local'): void {
  _apiAuthMode = mode;
}

class ApiService {
  private get baseURL(): string {
    return configService.getApiBaseUrl();
  }

  // Renews the session once: refresh-token rotation (LOCAL) or OIDC silent renew.
  private renewSession(): Promise<boolean> {
    return _apiAuthMode === 'oidc' ? authService.renewOidcSession() : authService.refresh();
  }

  private _sessionExpiring: Promise<void> | null = null;

  // Route guards react to the expired session and navigate to /login in-app,
  // preserving the requested location. Concurrent 401s share one expiry.
  private expireSession(): void {
    if (this._sessionExpiring) return;
    // LOCAL: clear the httpOnly session cookies first. Best-effort.
    const clearCookies = _apiAuthMode === 'local' ? authService.logout() : Promise.resolve();
    this._sessionExpiring = clearCookies
      .catch(() => {})
      .finally(() => {
        this._sessionExpiring = null;
        authService.notifySessionExpired();
      });
  }

  // LOCAL: cookies carry auth; CSRF header on mutating calls. OIDC: Authorization bearer.
  private buildAuthHeaders(method: string | undefined, isFormData: boolean): Record<string, string> {
    const headers: Record<string, string> = {};

    if (!isFormData) {
      headers['Content-Type'] = 'application/json';
    }

    const effectiveMethod = (method ?? 'GET').toUpperCase();

    if (_apiAuthMode === 'oidc') {
      const token = authService.getOIDCToken();
      if (token) {
        headers['Authorization'] = `Bearer ${token}`;
      }
    } else if (MUTATING_METHODS.has(effectiveMethod)) {
        const csrf = getCsrfToken();
        if (csrf) {
          headers['X-CSRF-Token'] = csrf;
        }
    }

    return headers;
  }

  private extractErrorMessage(errorData: unknown): string | null {
    if (!errorData || typeof errorData !== 'object') return null;
    const data = errorData as Record<string, unknown>;

    if (typeof data['error'] === 'string') return data['error'];
    if (data['detail'] !== undefined) {
      const detail = data['detail'];
      if (typeof detail === 'string') return detail;
      // Structured errors ({code, message}) carry a human-readable message.
      if (detail && typeof detail === 'object' && typeof (detail as Record<string, unknown>)['message'] === 'string') {
        return (detail as Record<string, unknown>)['message'] as string;
      }
      return JSON.stringify(detail);
    }
    if (typeof data['message'] === 'string') return data['message'];
    return null;
  }

  /** For the calls that build their own error instead of using handleResponseError(). */
  private async reportUnverifiedEmail(response: Response): Promise<void> {
    if (response.status !== 403) return;
    await this.handleResponseError(response).catch(() => {});
  }

  private async handleResponseError(response: Response): Promise<never> {
    let message = `API Error: ${response.status} ${response.statusText}`;
    let detail: unknown;
    let errorCode: string | undefined;

    try {
      const errorData: unknown = await response.json();
      const extracted = this.extractErrorMessage(errorData);
      if (extracted) {
        message = extracted;
      }
      if (errorData && typeof errorData === 'object' && 'detail' in (errorData as Record<string, unknown>)) {
        detail = (errorData as Record<string, unknown>)['detail'];
      }
      const errorRecord = errorData && typeof errorData === 'object'
        ? errorData as Record<string, unknown>
        : undefined;
      const detailRecord = detail && typeof detail === 'object'
        ? detail as Record<string, unknown>
        : undefined;
      const rawCode = errorRecord?.['error_code']
        ?? detailRecord?.['error_code']
        ?? detailRecord?.['code'];
      if (typeof rawCode === 'string') {
        errorCode = rawCode;
      }
    } catch (error) {
      console.debug('Failed to parse error response JSON:', error);
      if (response.status === 403) {
        message = 'You do not have permission to perform this action.';
      }
    }

    if (response.status === 403 && errorCode === EMAIL_NOT_VERIFIED_CODE) {
      authService.notifyEmailNotVerified();
    }

    const retryAfter = Number(response.headers?.get('Retry-After'));
    throw new ApiError(
      message,
      response.status,
      detail,
      errorCode,
      Number.isFinite(retryAfter) && retryAfter > 0 ? retryAfter : undefined,
    );
  }

  async request<T = unknown>(
    endpoint: string,
    options: RequestInit = {},
    _isRetryAfterRefresh = false,
    _requestOptions: {
      suppressAuthRedirect?: boolean;
      onResponse?: (response: Response) => void;
    } = {},
  ): Promise<T> {
    const url = `${this.baseURL}${endpoint}`;
    const authHeaders = this.buildAuthHeaders(
      typeof options.method === 'string' ? options.method : 'GET',
      options.body instanceof FormData,
    );

    const config: RequestInit = {
      ...options,
      credentials: 'include',
      headers: {
        ...authHeaders,
        ...(options.headers as Record<string, string> | undefined),
      },
    };

    const response = await fetch(url, config);

    if (response.status === 401) {
      // Callers that probe optional endpoints can suppress the hard redirect.
      if (_requestOptions.suppressAuthRedirect) {
        throw new Error('Authentication required');
      }

      const isRefreshEndpoint = endpoint.includes('/auth/refresh');
      if (!_isRetryAfterRefresh && !isRefreshEndpoint) {
        const renewed = await this.renewSession();
        if (renewed) {
          // Token or cookie changed — rebuild headers on retry.
          return this.request(endpoint, options, true, _requestOptions);
        }
      }
      this.expireSession();
      throw new ApiError('Your session has expired. Please sign in again.', 401);
    }

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    _requestOptions.onResponse?.(response);
    if (response.status === 204) return null as T;
    return response.json();
  }

  async getAgentConversationStarters(agentId: number): Promise<MarketplaceProfile['conversation_starters']> {
    return this.request(`/internal/marketplace/agents/${agentId}/conversation-starters`);
  }

  async getApps(): Promise<App[]> {
    return this.request('/internal/apps/');
  }

  async getAppsPage(limit: number, offset: number): Promise<{ apps: App[]; hasMore: boolean }> {
    const requestedLimit = Number.isFinite(limit) ? Math.trunc(limit) : 1;
    const requestedOffset = Number.isFinite(offset) ? Math.trunc(offset) : 0;
    const boundedLimit = Math.min(
      MAX_APP_LIST_PAGE_SIZE,
      Math.max(1, requestedLimit),
    );
    const boundedOffset = Math.max(0, requestedOffset);
    let hasMore = false;
    const apps = await this.request<App[]>(
      `/internal/apps/?limit=${boundedLimit}&offset=${boundedOffset}`,
      {},
      false,
      {
        onResponse: (response) => {
          hasMore = response.headers.get('X-Has-More')?.toLowerCase() === 'true';
        },
      },
    );
    return { apps, hasMore };
  }

  async getSCIMConnections(): Promise<SCIMConnection[]> {
    return this.request('/internal/admin/scim-connections');
  }

  async updateSCIMConnection(
    connectionId: number,
    data: SCIMConnectionUpdate,
  ): Promise<SCIMConnection> {
    return this.request(`/internal/admin/scim-connections/${connectionId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  }

  async setSCIMConnectionActive(
    connectionId: number,
    isActive: boolean,
  ): Promise<SCIMConnection> {
    return this.request(
      `/internal/admin/scim-connections/${connectionId}/${isActive ? 'activate' : 'deactivate'}`,
      { method: 'POST' },
    );
  }

  async createSCIMConnection(data: {
    provider_type: string;
    external_directory_id: string;
    display_name: string;
    auth_mode: 'static_bearer';
  }): Promise<SCIMConnectionCredential> {
    return this.request('/internal/admin/scim-connections', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  getSCIMBaseUrl(connectionKey: string): string {
    return `${this.baseURL.replace(/\/+$/, '')}/scim/v2/${encodeURIComponent(connectionKey)}`;
  }

  async configureKeycloakSCIMTarget(
    connectionId: number,
    data: KeycloakTargetSetupRequest,
  ): Promise<KeycloakTargetSetupResponse> {
    return this.request(`/internal/admin/scim-connections/${connectionId}/keycloak-target`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async runSCIMKeycloakDryRun(
    connectionId: number,
    data: KeycloakReconciliationRequest,
  ): Promise<KeycloakReconciliationResponse> {
    return this.request(
      `/internal/admin/scim-connections/${connectionId}/keycloak-reconciliation/dry-run`,
      {
        method: 'POST',
        body: JSON.stringify(data),
      },
    );
  }

  async runSCIMKeycloakReconciliation(
    connectionId: number,
    data: KeycloakReconciliationRequest,
  ): Promise<KeycloakReconciliationResponse> {
    return this.request(
      `/internal/admin/scim-connections/${connectionId}/keycloak-reconciliation/run`,
      {
        method: 'POST',
        body: JSON.stringify(data),
      },
    );
  }

  async getApp(appId: number): Promise<App> {
    return this.request(`/internal/apps/${appId}`);
  }

  async getMyGroups(offset = 0, limit = 50): Promise<MyGroupsPageResult> {
    const query = new URLSearchParams({ offset: String(offset), limit: String(limit) });
    return this.request(`/internal/my-groups?${query}`);
  }

  async getMyGroupApps(
    groupId: number,
    offset = 0,
    limit = 50,
  ): Promise<MyGroupAppsPageResult> {
    const query = new URLSearchParams({ offset: String(offset), limit: String(limit) });
    return this.request(`/internal/my-groups/${groupId}/apps?${query}`);
  }

  async getEligibleGroups(
    appId: number,
    offset = 0,
    limit = 50,
  ): Promise<EligibleGroupsPageResult> {
    const query = new URLSearchParams({ offset: String(offset), limit: String(limit) });
    return this.request(`/internal/apps/${appId}/scim-group-rules/eligible-groups?${query}`);
  }

  async getGroupAppRules(
    appId: number,
    offset = 0,
    limit = 100,
  ): Promise<GroupAppRule[]> {
    const query = new URLSearchParams({ offset: String(offset), limit: String(limit) });
    return this.request(`/internal/apps/${appId}/scim-group-rules?${query}`);
  }

  async createGroupAppRule(
    appId: number,
    groupId: number,
    role: GroupAppRole,
  ): Promise<GroupAppRule> {
    return this.request(`/internal/apps/${appId}/scim-group-rules`, {
      method: 'POST',
      body: JSON.stringify({ group_id: groupId, role }),
    });
  }

  async updateGroupAppRule(
    appId: number,
    ruleId: number,
    role: GroupAppRole,
  ): Promise<GroupAppRule> {
    return this.request(`/internal/apps/${appId}/scim-group-rules/${ruleId}`, {
      method: 'PATCH',
      body: JSON.stringify({ role }),
    });
  }

  async revokeGroupAppRule(appId: number, ruleId: number): Promise<GroupAppRule> {
    return this.request(`/internal/apps/${appId}/scim-group-rules/${ruleId}`, {
      method: 'DELETE',
    });
  }

  async createApp(data: { name: string; langsmith_api_key?: string; agent_rate_limit?: number; max_file_size_mb?: number; agent_cors_origins?: string }): Promise<App> {
    return this.request('/internal/apps/', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateApp(appId: number, data: { name: string; langsmith_api_key?: string; agent_rate_limit?: number; max_file_size_mb?: number; agent_cors_origins?: string; enable_openai_api?: boolean; default_sandbox_service_id?: number | null; chat_code_interpreter_enabled?: boolean; default_embedding_service_id?: number | null }): Promise<App> {
    return this.request(`/internal/apps/${appId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  }

  async testAppLangsmith(appId: number, apiKey?: string): Promise<{
    valid: boolean;
    status: 'ok' | 'unauthorized' | 'network' | 'unknown';
    message: string;
    project_name?: string | null;
    source?: 'app' | 'env' | 'request' | null;
  }> {
    return this.request(`/internal/apps/${appId}/langsmith/test`, {
      method: 'POST',
      body: JSON.stringify({ api_key: apiKey ?? null }),
    });
  }

  async dismissOnboarding(appId: number): Promise<App> {
    return this.request(`/internal/apps/${appId}/onboarding-dismissed`, {
      method: 'PATCH',
    });
  }

  async deleteApp(appId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}`, {
      method: 'DELETE',
    });
  }

  async leaveApp(appId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/leave`, {
      method: 'POST',
    });
  }

  async getAppAgentUsageStats(appId: number): Promise<AgentRateLimitUsage[]> {
    return this.request(`/internal/usage-stats/${appId}`);
  }

  /**
   * A stored picture (user avatar, App image), or null when there is none. Passing its `version` makes the
   * URL immutable, so the browser's HTTP cache can answer the next load.
   */
  private async fetchImage(path: string, version?: string | null): Promise<Blob | null> {
    const query = version ? `?v=${encodeURIComponent(version)}` : '';
    const response = await fetch(`${this.baseURL}${path}${query}`, {
      credentials: 'include',
      headers: this.buildAuthHeaders('GET', true),
    });
    if (response.status === 404) return null;
    if (!response.ok) {
      await this.handleResponseError(response);
    }
    return response.blob();
  }

  private async uploadImage(path: string, file: File): Promise<ImageUpdatedResponse> {
    const formData = new FormData();
    formData.append('file', file);
    return this.request(path, { method: 'PUT', body: formData });
  }

  async getMyAvatar(version?: string | null): Promise<Blob | null> {
    return this.fetchImage('/internal/me/avatar', version);
  }

  async uploadMyAvatar(file: File): Promise<ImageUpdatedResponse> {
    return this.uploadImage('/internal/me/avatar', file);
  }

  async deleteMyAvatar(): Promise<void> {
    return this.request('/internal/me/avatar', { method: 'DELETE' });
  }

  /** Another user's profile picture, for platform admins. */
  async getUserAvatar(userId: number, version?: string | null): Promise<Blob | null> {
    return this.fetchImage(`/internal/admin/users/${userId}/avatar`, version);
  }

  async getAppImage(appId: number, version?: string | null): Promise<Blob | null> {
    return this.fetchImage(`/internal/apps/${appId}/image`, version);
  }

  async uploadAppImage(appId: number, file: File): Promise<ImageUpdatedResponse> {
    return this.uploadImage(`/internal/apps/${appId}/image`, file);
  }

  async deleteAppImage(appId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/image`, { method: 'DELETE' });
  }

  async getPendingInvitations(): Promise<PendingInvitation[]> {
    return this.request('/internal/auth/pending-invitations');
  }

  async respondToInvitation(invitationId: number, action: 'accept' | 'decline'): Promise<void> {
    return this.request(`/internal/auth/invitations/${invitationId}/respond`, {
      method: 'POST',
      body: JSON.stringify({ action }),
    });
  }

  async register(email: string, password: string): Promise<{ user_id: number; email: string }> {
    return this.request('/internal/auth/register', {
      method: 'POST',
      body: JSON.stringify({ email, password }),
    });
  }

  async getAgents(appId: number): Promise<Agent[]> {
    return this.request(`/internal/apps/${appId}/agents/`);
  }

  async getAgent(appId: number, agentId: number): Promise<Agent> {
    return this.request(`/internal/apps/${appId}/agents/${agentId}`);
  }

  async createAgent(appId: number, agentId: number, data: any): Promise<Agent> {
    return this.request(`/internal/apps/${appId}/agents/${agentId}`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateAgent(appId: number, agentId: number, data: any): Promise<Agent> {
    return this.createAgent(appId, agentId, data);
  }

  async deleteAgent(appId: number, agentId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/agents/${agentId}`, {
      method: 'DELETE',
    });
  }

  async getAgentMCPUsage(appId: number, agentId: number): Promise<AgentMCPUsage> {
    return this.request(`/internal/apps/${appId}/agents/${agentId}/mcp-usage`);
  }

  async getAvailableChatFilterFields(
    appId: number,
    agentId: number,
    toolIds: number[],
    siloId?: number | null,
  ): Promise<{ fields: { name: string; type: string; description?: string }[] }> {
    const params = new URLSearchParams();
    toolIds.forEach((id) => params.append('tool_ids', String(id)));
    if (siloId) params.append('silo_id', String(siloId));
    return this.request(
      `/internal/apps/${appId}/agents/${agentId}/available-chat-filter-fields?${params}`,
    );
  }

  async getAgentChatFilters(
    appId: number,
    agentId: number,
  ): Promise<{ filters: { field_name: string; values: string[]; has_more?: boolean }[] }> {
    return this.request(`/internal/apps/${appId}/agents/${agentId}/chat-filters`);
  }

  async searchAgentChatFilterValues(
    appId: number,
    agentId: number,
    fieldName: string,
    query: string,
    limit = 50,
  ): Promise<{ values: string[] }> {
    const params = new URLSearchParams({ q: query, limit: String(limit) });
    return this.request(
      `/internal/apps/${appId}/agents/${agentId}/chat-filters/${encodeURIComponent(fieldName)}/values?${params}`,
    );
  }

  async getMarketplaceChatFilters(
    conversationId: number,
  ): Promise<{ filters: { field_name: string; values: string[]; has_more?: boolean }[] }> {
    return this.request(`/internal/marketplace/conversations/${conversationId}/chat-filters`);
  }

  async getScheduledTasks(appId: number, agentId?: number): Promise<ScheduledTask[]> {
    const query = agentId === undefined ? '' : `?agent_id=${agentId}`;
    return this.request(`/internal/apps/${appId}/scheduled-tasks${query}`);
  }

  async getScheduledTask(appId: number, taskId: number): Promise<ScheduledTask> {
    return this.request(`/internal/apps/${appId}/scheduled-tasks/${taskId}`);
  }

  async createScheduledTask(appId: number, data: ScheduledTaskCreate): Promise<ScheduledTask> {
    return this.request(`/internal/apps/${appId}/scheduled-tasks`, { method: 'POST', body: JSON.stringify(data) });
  }

  async updateScheduledTask(appId: number, taskId: number, data: ScheduledTaskUpdate): Promise<ScheduledTask> {
    return this.request(`/internal/apps/${appId}/scheduled-tasks/${taskId}`, { method: 'PATCH', body: JSON.stringify(data) });
  }

  async deleteScheduledTask(appId: number, taskId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/scheduled-tasks/${taskId}`, { method: 'DELETE' });
  }

  async getOutputDestinations(appId: number): Promise<OutputDestination[]> {
    return this.request(`/internal/apps/${appId}/output-destinations`);
  }

  async createOutputDestination(appId: number, data: { name: string; provider_key: 'teams_workflow' | 'webhook'; webhook_url: string; content_mode?: OutputContentMode; public_config?: Record<string, unknown>; credentials?: Record<string, string> }): Promise<OutputDestination> {
    return this.request(`/internal/apps/${appId}/output-destinations`, { method: 'POST', body: JSON.stringify(data) });
  }

  async updateOutputDestination(appId: number, destinationId: number, data: { webhook_url?: string; enabled?: boolean; name?: string; content_mode?: OutputContentMode; public_config?: Record<string, unknown>; credentials?: Record<string, string>; clear_credentials?: boolean }): Promise<OutputDestination> {
    return this.request(`/internal/apps/${appId}/output-destinations/${destinationId}`, { method: 'PATCH', body: JSON.stringify(data) });
  }

  async deleteOutputDestination(appId: number, destinationId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/output-destinations/${destinationId}`, { method: 'DELETE' });
  }

  async testOutputDestination(appId: number, destinationId: number): Promise<{ accepted: boolean; http_status: number; event_id?: string | null }> {
    return this.request(`/internal/apps/${appId}/output-destinations/${destinationId}/test`, { method: 'POST' });
  }

  async getScheduledTaskOutputs(appId: number, taskId: number): Promise<{ bindings: ScheduledTaskOutputBinding[] }> {
    return this.request(`/internal/apps/${appId}/scheduled-tasks/${taskId}/outputs`);
  }

  async setScheduledTaskOutputs(appId: number, taskId: number, bindings: ScheduledTaskOutputBinding[]): Promise<{ bindings: ScheduledTaskOutputBinding[] }> {
    return this.request(`/internal/apps/${appId}/scheduled-tasks/${taskId}/outputs`, { method: 'PUT', body: JSON.stringify({ bindings }) });
  }

  async getScheduledTaskRunDeliveries(appId: number, taskId: number, runId: number): Promise<{ deliveries: OutputDelivery[] }> {
    return this.request(`/internal/apps/${appId}/scheduled-tasks/${taskId}/runs/${runId}/deliveries`);
  }

  async retryScheduledTaskDelivery(appId: number, taskId: number, runId: number, deliveryId: number): Promise<{ workflow_id: string }> {
    return this.request(`/internal/apps/${appId}/scheduled-tasks/${taskId}/runs/${runId}/deliveries/${deliveryId}/retry`, { method: 'POST' });
  }

  async getScheduledTaskRuns(appId: number, taskId: number, page = 1, perPage = 50): Promise<ScheduledTaskRunList> {
    return this.request(`/internal/apps/${appId}/scheduled-tasks/${taskId}/runs?page=${page}&per_page=${perPage}`);
  }

  async getScheduledTaskRun(appId: number, taskId: number, runId: number): Promise<ScheduledTaskRun> {
    return this.request(`/internal/apps/${appId}/scheduled-tasks/${taskId}/runs/${runId}`);
  }

  async getScheduledTaskRunFileUrl(appId: number, taskId: number, runId: number, fileId: string): Promise<string> {
    const result: { download_url: string } = await this.request(
      `/internal/apps/${appId}/scheduled-tasks/${taskId}/runs/${runId}/files/${encodeURIComponent(fileId)}/download`,
    );
    return result.download_url;
  }

  async runScheduledTaskNow(appId: number, taskId: number): Promise<ScheduledTaskTriggerResponse> {
    return this.request(`/internal/apps/${appId}/scheduled-tasks/${taskId}/run-now`, { method: 'POST' });
  }

  async getMarketplaceScheduledTasks(
    params: { search?: string; my_apps_only?: boolean; page?: number; page_size?: number } = {},
  ): Promise<MarketplaceScheduledTaskCatalog> {
    const qs = new URLSearchParams();
    if (params.search) qs.set('search', params.search);
    if (params.my_apps_only) qs.set('my_apps_only', 'true');
    if (params.page) qs.set('page', String(params.page));
    if (params.page_size) qs.set('page_size', String(params.page_size));
    const query = qs.toString();
    return this.request(`/internal/marketplace/scheduled-tasks${query ? `?${query}` : ''}`);
  }

  async getMarketplaceScheduledTask(taskId: number): Promise<MarketplaceScheduledTask> {
    return this.request(`/internal/marketplace/scheduled-tasks/${taskId}`);
  }

  async getMarketplaceScheduledTaskRuns(taskId: number, page = 1, perPage = 50): Promise<ScheduledTaskRunList> {
    return this.request(`/internal/marketplace/scheduled-tasks/${taskId}/runs?page=${page}&per_page=${perPage}`);
  }

  async getMarketplaceScheduledTaskRun(taskId: number, runId: number): Promise<ScheduledTaskRun> {
    return this.request(`/internal/marketplace/scheduled-tasks/${taskId}/runs/${runId}`);
  }

  async getMarketplaceScheduledTaskRunFileUrl(taskId: number, runId: number, fileId: string): Promise<string> {
    const result: { download_url: string } = await this.request(
      `/internal/marketplace/scheduled-tasks/${taskId}/runs/${runId}/files/${encodeURIComponent(fileId)}/download`,
    );
    return result.download_url;
  }

  async searchMarketplaceChatFilterValues(
    conversationId: number,
    fieldName: string,
    query: string,
    limit = 50,
  ): Promise<{ values: string[] }> {
    const params = new URLSearchParams({ q: query, limit: String(limit) });
    return this.request(
      `/internal/marketplace/conversations/${conversationId}/chat-filters/${encodeURIComponent(fieldName)}/values?${params}`,
    );
  }

  async updateAgentPrompt(appId: number, agentId: number, promptType: 'system' | 'template', prompt: string): Promise<Agent> {
    return this.request(`/internal/apps/${appId}/agents/${agentId}/update-prompt`, {
      method: 'POST',
      body: JSON.stringify({
        type: promptType,
        prompt: prompt
      }),
    });
  }

  async resetAgentConversation(appId: number, agentId: number, conversationId?: number | null): Promise<void> {
    const params = conversationId ? `?conversation_id=${conversationId}` : '';
    return this.request(`/internal/apps/${appId}/agents/${agentId}/reset${params}`, {
      method: 'POST',
    });
  }

  async getConversationHistory(appId: number, agentId: number): Promise<{ messages: Array<{ role: string; content: string }> }> {
    return this.request(`/internal/apps/${appId}/agents/${agentId}/conversation-history`, {
      method: 'GET',
    });
  }

  async exportAgent(
    appId: number,
    agentId: number,
    includeAIService: boolean = true,
    includeSilo: boolean = true,
    includeOutputParser: boolean = true,
    includeMCPConfigs: boolean = true,
    includeAgentTools: boolean = true
  ): Promise<Blob> {
    const headers = this.buildAuthHeaders('POST', false);

    const params = new URLSearchParams({
      include_ai_service: String(includeAIService),
      include_silo: String(includeSilo),
      include_output_parser: String(includeOutputParser),
      include_mcp_configs: String(includeMCPConfigs),
      include_agent_tools: String(includeAgentTools),
    });

    const response = await fetch(
      `${this.baseURL}/internal/apps/${appId}/agents/${agentId}/export?${params}`,
      {
        method: 'POST',
        credentials: 'include',
        headers,
      }
    );

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.blob();
  }

  async importAgent(
    appId: number,
    file: File,
    conflictMode: ConflictMode,
    newName?: string,
    selectedAIServiceId?: number,
    selectedSiloId?: number,
    selectedOutputParserId?: number
  ): Promise<ImportResponse> {
    const formData = new FormData();
    formData.append('file', file);

    const headers = this.buildAuthHeaders('POST', true);

    let url = `${this.baseURL}/internal/apps/${appId}/agents/import?conflict_mode=${conflictMode}`;
    if (newName) {
      url += `&new_name=${encodeURIComponent(newName)}`;
    }
    if (selectedAIServiceId !== undefined) {
      url += `&selected_ai_service_id=${selectedAIServiceId}`;
    }
    if (selectedSiloId !== undefined) {
      url += `&selected_silo_id=${selectedSiloId}`;
    }
    if (selectedOutputParserId !== undefined) {
      url += `&selected_output_parser_id=${selectedOutputParserId}`;
    }

    const response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      headers,
      body: formData,
    });

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.json();
  }

  async getAIServiceUsedBy(appId: number, serviceId: number): Promise<ServiceUsage> {
    return this.request(`/internal/apps/${appId}/ai-services/${serviceId}/used-by`);
  }

  async getEmbeddingServiceUsedBy(appId: number, serviceId: number): Promise<ServiceUsage> {
    return this.request(`/internal/apps/${appId}/embedding-services/${serviceId}/used-by`);
  }

  async getSystemAIServiceUsedBy(serviceId: number): Promise<ServiceUsage> {
    return this.request(`/internal/admin/system-ai-services/${serviceId}/used-by`);
  }

  async getSystemEmbeddingServiceUsedBy(serviceId: number): Promise<ServiceUsage> {
    return this.request(`/internal/admin/system-embedding-services/${serviceId}/used-by`);
  }

  async getSandboxServiceUsedBy(appId: number, serviceId: number): Promise<ServiceUsage> {
    return this.request(`/internal/apps/${appId}/sandbox-services/${serviceId}/used-by`);
  }

  async moveSandboxServiceUsage(
    appId: number,
    serviceId: number,
    targetServiceId: number,
    expectedAgentCount: number,
    expectedAppCount: number,
  ): Promise<MoveSandboxServiceUsageResult> {
    return this.request(`/internal/apps/${appId}/sandbox-services/${serviceId}/move-usage`, {
      method: 'POST',
      body: JSON.stringify({
        target_service_id: targetServiceId,
        expected_agent_count: expectedAgentCount,
        expected_app_count: expectedAppCount,
      }),
    });
  }

  async getSystemSandboxServiceUsedBy(serviceId: number): Promise<ServiceUsage> {
    return this.request(`/internal/admin/system-sandbox-services/${serviceId}/used-by`);
  }

  async moveAgentsToAIService(
    appId: number,
    serviceId: number,
    targetServiceId: number,
    expectedCount: number,
  ): Promise<MoveAgentsResult> {
    return this.request(`/internal/apps/${appId}/ai-services/${serviceId}/move-agents`, {
      method: 'POST',
      body: JSON.stringify({ target_service_id: targetServiceId, expected_count: expectedCount }),
    });
  }

  async getAIServices(appId: number): Promise<AIService[]> {
    return this.request(`/internal/apps/${appId}/ai-services/`);
  }

  async getAIService(appId: number, serviceId: number): Promise<AIService> {
    return this.request(`/internal/apps/${appId}/ai-services/${serviceId}`);
  }

  async createAIService(appId: number, data: any): Promise<AIService> {
    return this.request(`/internal/apps/${appId}/ai-services/0`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateAIService(appId: number, serviceId: number, data: any): Promise<AIService> {
    return this.request(`/internal/apps/${appId}/ai-services/${serviceId}`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async copyAIService(appId: number, serviceId: number): Promise<AIService> {
    return this.request(`/internal/apps/${appId}/ai-services/${serviceId}/copy`, {
      method: 'POST',
    });
  }
  
  async deleteAIService(appId: number, serviceId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/ai-services/${serviceId}`, {
      method: 'DELETE',
    });
  }

  async testAIServiceConnection(appId: number, serviceId: number): Promise<TestConnectionResult> {
    return this.request(`/internal/apps/${appId}/ai-services/${serviceId}/test`, {
      method: 'POST',
    });
  }

  async testAIServiceConnectionWithConfig(appId: number, data: any, serviceId?: number): Promise<TestConnectionResult> {
    const qs = serviceId != null ? `?service_id=${serviceId}` : '';
    return this.request(`/internal/apps/${appId}/ai-services/test-connection${qs}`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async listAIServiceProviderModels(
    appId: number,
    body: import('../types/services').ListProviderModelsRequest,
  ): Promise<import('../types/services').ListProviderModelsResponse> {
    return this.request(`/internal/apps/${appId}/ai-services/list-models`, {
      method: 'POST',
      body: JSON.stringify(body),
    });
  }

  async exportAIService(appId: number, serviceId: number): Promise<Blob> {
    const headers = this.buildAuthHeaders('POST', false);

    const response = await fetch(
      `${this.baseURL}/internal/apps/${appId}/ai-services/${serviceId}/export`,
      {
        method: 'POST',
        credentials: 'include',
        headers,
      }
    );

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.blob();
  }

  async importAIService(
    appId: number,
    file: File,
    conflictMode: ConflictMode,
    newName?: string
  ): Promise<ImportResponse> {
    const formData = new FormData();
    formData.append('file', file);

    const headers = this.buildAuthHeaders('POST', true);

    let url = `${this.baseURL}/internal/apps/${appId}/ai-services/import?conflict_mode=${conflictMode}`;
    if (newName) {
      url += `&new_name=${encodeURIComponent(newName)}`;
    }

    const response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      headers,
      body: formData,
    });

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.json();
  }

  async getEmbeddingServices(appId: number): Promise<EmbeddingService[]> {
    return this.request(`/internal/apps/${appId}/embedding-services/`);
  }

  async getEmbeddingService(appId: number, serviceId: number): Promise<ExistingService> {
    return this.request(`/internal/apps/${appId}/embedding-services/${serviceId}`);
  }

  async createEmbeddingService(appId: number, data: any): Promise<EmbeddingService> {
    return this.request(`/internal/apps/${appId}/embedding-services/0`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateEmbeddingService(appId: number, serviceId: number, data: any): Promise<EmbeddingService> {
    return this.request(`/internal/apps/${appId}/embedding-services/${serviceId}`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async deleteEmbeddingService(appId: number, serviceId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/embedding-services/${serviceId}`, {
      method: 'DELETE',
    });
  }

  async listEmbeddingServiceProviderModels(
    appId: number,
    body: import('../types/services').ListProviderModelsRequest,
  ): Promise<import('../types/services').ListProviderModelsResponse> {
    return this.request(`/internal/apps/${appId}/embedding-services/list-models`, {
      method: 'POST',
      body: JSON.stringify(body),
    });
  }

  async testEmbeddingServiceConnectionWithConfig(appId: number, data: any, serviceId?: number): Promise<TestConnectionResult> {
    const qs = serviceId != null ? `?service_id=${serviceId}` : '';
    return this.request(`/internal/apps/${appId}/embedding-services/test-connection${qs}`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async exportEmbeddingService(appId: number, serviceId: number): Promise<Blob> {
    const headers = this.buildAuthHeaders('POST', false);

    const response = await fetch(
      `${this.baseURL}/internal/apps/${appId}/embedding-services/${serviceId}/export`,
      {
        method: 'POST',
        credentials: 'include',
        headers,
      }
    );

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.blob();
  }

  async importEmbeddingService(
    appId: number,
    file: File,
    conflictMode: ConflictMode,
    newName?: string
  ): Promise<ImportResponse> {
    const formData = new FormData();
    formData.append('file', file);

    const headers = this.buildAuthHeaders('POST', true);

    let url = `${this.baseURL}/internal/apps/${appId}/embedding-services/import?conflict_mode=${conflictMode}`;
    if (newName) {
      url += `&new_name=${encodeURIComponent(newName)}`;
    }

    const response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      headers,
      body: formData,
    });

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.json();
  }

  async getSandboxServices(appId: number) {
    return this.request(`/internal/apps/${appId}/sandbox-services/`);
  }

  async getSandboxService(appId: number, serviceId: number) {
    return this.request(`/internal/apps/${appId}/sandbox-services/${serviceId}`);
  }

  async createSandboxService(appId: number, data: any) {
    return this.request(`/internal/apps/${appId}/sandbox-services/0`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateSandboxService(appId: number, serviceId: number, data: any) {
    return this.request(`/internal/apps/${appId}/sandbox-services/${serviceId}`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async copySandboxService(appId: number, serviceId: number) {
    return this.request(`/internal/apps/${appId}/sandbox-services/${serviceId}/copy`, {
      method: 'POST',
    });
  }

  async deleteSandboxService(appId: number, serviceId: number) {
    return this.request(`/internal/apps/${appId}/sandbox-services/${serviceId}`, {
      method: 'DELETE',
    });
  }

  async testSandboxServiceConnection(appId: number, serviceId: number) {
    return this.request(`/internal/apps/${appId}/sandbox-services/${serviceId}/test`, {
      method: 'POST',
    });
  }

  async testSandboxServiceConnectionWithConfig(appId: number, data: any, serviceId?: number) {
    const qs = serviceId != null ? `?service_id=${serviceId}` : '';
    return this.request(`/internal/apps/${appId}/sandbox-services/test-connection${qs}`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async getMCPConfigs(appId: number): Promise<MCPConfig[]> {
    return this.request(`/internal/apps/${appId}/mcp-configs/`);
  }

  async getMCPConfig(appId: number, configId: number): Promise<MCPConfig> {
    return this.request(`/internal/apps/${appId}/mcp-configs/${configId}`);
  }

  async createMCPConfig(appId: number, data: any): Promise<MCPConfig> {
    return this.request(`/internal/apps/${appId}/mcp-configs/0`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateMCPConfig(appId: number, configId: number, data: any): Promise<MCPConfig> {
    return this.request(`/internal/apps/${appId}/mcp-configs/${configId}`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async deleteMCPConfig(appId: number, configId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/mcp-configs/${configId}`, {
      method: 'DELETE',
    });
  }

  async testMCPConnection(appId: number, configId: number): Promise<TestConnectionResult> {
    return this.request(`/internal/apps/${appId}/mcp-configs/${configId}/test`, {
      method: 'POST',
    });
  }

  async testMCPConnectionWithConfig(appId: number, data: any): Promise<TestConnectionResult> {
    return this.request(`/internal/apps/${appId}/mcp-configs/test-connection`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async exportMCPConfig(appId: number, configId: number): Promise<Blob> {
    const headers = this.buildAuthHeaders('POST', false);

    const response = await fetch(
      `${this.baseURL}/internal/apps/${appId}/mcp-configs/${configId}/export`,
      {
        method: 'POST',
        credentials: 'include',
        headers,
      }
    );

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.blob();
  }

  async importMCPConfig(
    appId: number,
    file: File,
    conflictMode: ConflictMode,
    newName?: string
  ): Promise<ImportResponse> {
    const formData = new FormData();
    formData.append('file', file);

    const headers = this.buildAuthHeaders('POST', true);

    let url = `${this.baseURL}/internal/apps/${appId}/mcp-configs/import?conflict_mode=${conflictMode}`;
    if (newName) {
      url += `&new_name=${encodeURIComponent(newName)}`;
    }

    const response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      headers,
      body: formData,
    });

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.json();
  }

  // ---- Remote agents (A2A connections). Errors carry `ApiError.errorCode` (see `A2AErrorCode`). ----

  async getA2AConnections(appId: number): Promise<A2AConnectionListItem[]> {
    return this.request(`/internal/apps/${appId}/a2a-connections/`);
  }

  async getA2AConnection(appId: number, connectionId: number): Promise<A2AConnectionDetail> {
    return this.request(`/internal/apps/${appId}/a2a-connections/${connectionId}`);
  }

  async createA2AConnection(appId: number, data: A2AConnectionCreate): Promise<A2AConnectionDetail> {
    return this.request(`/internal/apps/${appId}/a2a-connections/`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateA2AConnection(
    appId: number,
    connectionId: number,
    data: A2AConnectionUpdate,
  ): Promise<A2AConnectionDetail> {
    return this.request(`/internal/apps/${appId}/a2a-connections/${connectionId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  }

  async deleteA2AConnection(appId: number, connectionId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/a2a-connections/${connectionId}`, {
      method: 'DELETE',
    });
  }

  async getA2AConnectionUsage(appId: number, connectionId: number): Promise<A2AUsageResponse> {
    return this.request(`/internal/apps/${appId}/a2a-connections/${connectionId}/usage`);
  }

  async discoverA2AConnection(appId: number, data: A2ADiscoverRequest): Promise<A2ADiscoverResponse> {
    return this.request(`/internal/apps/${appId}/a2a-connections/discover`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async testA2AConnection(appId: number, connectionId: number): Promise<A2ATestResult> {
    return this.request(`/internal/apps/${appId}/a2a-connections/${connectionId}/test`, {
      method: 'POST',
    });
  }

  async refreshA2AConnection(appId: number, connectionId: number): Promise<A2ARefreshResponse> {
    return this.request(`/internal/apps/${appId}/a2a-connections/${connectionId}/refresh`, {
      method: 'POST',
    });
  }

  async exportA2AConnection(appId: number, connectionId: number): Promise<Blob> {
    const headers = this.buildAuthHeaders('POST', false);

    const response = await fetch(
      `${this.baseURL}/internal/apps/${appId}/a2a-connections/${connectionId}/export`,
      {
        method: 'POST',
        credentials: 'include',
        headers,
      }
    );

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.blob();
  }

  async importA2AConnection(
    appId: number,
    file: File,
    conflictMode: ConflictMode,
    newName?: string
  ): Promise<ImportResponse> {
    const formData = new FormData();
    formData.append('file', file);

    const headers = this.buildAuthHeaders('POST', true);

    let url = `${this.baseURL}/internal/apps/${appId}/a2a-connections/import?conflict_mode=${conflictMode}`;
    if (newName) {
      url += `&new_name=${encodeURIComponent(newName)}`;
    }

    const response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      headers,
      body: formData,
    });

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.json();
  }

  async getSkills(appId: number): Promise<Skill[]> {
    return this.request(`/internal/apps/${appId}/skills/`);
  }

  async getSkill(appId: number, skillId: number): Promise<Skill> {
    return this.request(`/internal/apps/${appId}/skills/${skillId}`);
  }

  async createSkill(appId: number, data: any): Promise<Skill> {
    return this.request(`/internal/apps/${appId}/skills/0`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateSkill(appId: number, skillId: number, data: any): Promise<Skill> {
    return this.request(`/internal/apps/${appId}/skills/${skillId}`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async deleteSkill(appId: number, skillId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/skills/${skillId}`, {
      method: 'DELETE',
    });
  }

  async getMiddlewares(appId: number): Promise<Middleware[]> {
    return this.request(`/internal/apps/${appId}/middlewares/`);
  }

  async getMiddleware(appId: number, middlewareId: number): Promise<Middleware> {
    return this.request(`/internal/apps/${appId}/middlewares/${middlewareId}`);
  }

  async createMiddleware(appId: number, data: MiddlewarePayload): Promise<Middleware> {
    return this.request(`/internal/apps/${appId}/middlewares/0`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateMiddleware(appId: number, middlewareId: number, data: MiddlewarePayload): Promise<Middleware> {
    return this.request(`/internal/apps/${appId}/middlewares/${middlewareId}`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async deleteMiddleware(appId: number, middlewareId: number) {
    return this.request(`/internal/apps/${appId}/middlewares/${middlewareId}`, {
      method: 'DELETE',
    });
  }

  async exportMiddleware(appId: number, middlewareId: number): Promise<Blob> {
    const response = await fetch(`${this.baseURL}/internal/apps/${appId}/middlewares/${middlewareId}/export`, {
      method: 'POST',
      credentials: 'include',
      headers: this.buildAuthHeaders('POST', false),
    });
    if (!response.ok) {
      await this.handleResponseError(response);
    }
    return response.blob();
  }

  async importMiddleware(
    appId: number,
    file: File,
    conflictMode: ConflictMode,
    newName?: string,
  ): Promise<ImportResponse> {
    const formData = new FormData();
    formData.append('file', file);
    let url = `${this.baseURL}/internal/apps/${appId}/middlewares/import?conflict_mode=${conflictMode}`;
    if (newName) {
      url += `&new_name=${encodeURIComponent(newName)}`;
    }
    const response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      headers: this.buildAuthHeaders('POST', true),
      body: formData,
    });
    if (!response.ok) {
      await this.handleResponseError(response);
    }
    return response.json();
  }

  async importSkill(appId: number, file: File): Promise<Skill> {
    const formData = new FormData();
    formData.append('file', file);

    const headers = this.buildAuthHeaders('POST', true);

    const response = await fetch(
      `${this.baseURL}/internal/apps/${appId}/skills/import`,
      {
        method: 'POST',
        credentials: 'include',
        headers,
        body: formData,
      }
    );

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.json();
  }

  async importClaudePlugin(appId: number, file: File): Promise<ClaudePluginImportResult> {
    const formData = new FormData();
    formData.append('file', file);

    const headers = this.buildAuthHeaders('POST', true);

    const response = await fetch(
      `${this.baseURL}/internal/apps/${appId}/skills/import-claude-plugin`,
      {
        method: 'POST',
        credentials: 'include',
        headers,
        body: formData,
      }
    );

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.json();
  }

  async exportSkill(appId: number, skillId: number): Promise<Blob> {
    const headers = this.buildAuthHeaders('GET', false);

    const response = await fetch(
      `${this.baseURL}/internal/apps/${appId}/skills/${skillId}/export`,
      {
        method: 'GET',
        credentials: 'include',
        headers,
      }
    );

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.blob();
  }

  async setSkillEnabled(appId: number, skillId: number, isEnabled: boolean): Promise<Skill> {
    return this.request(`/internal/apps/${appId}/skills/${skillId}/enabled`, {
      method: 'PATCH',
      body: JSON.stringify({ is_enabled: isEnabled }),
    });
  }

  /**
   * Fetch the text content of a single package file of an app-scoped skill, on demand (never
   * bulk-fetched with the skill). A 404 means the preview is unavailable (e.g. binary file, or
   * the file no longer resolves) — callers should treat it as "preview unavailable", not a hard
   * failure.
   */
  async getSkillFileContent(appId: number, skillId: number, path: string): Promise<{ path: string; content: string; media_type?: string; truncated?: boolean }> {
    return this.request(`/internal/apps/${appId}/skills/${skillId}/files/content?path=${encodeURIComponent(path)}`);
  }

  /**
   * Fetch the text content of a single package file of a SYSTEM skill (platform admin route —
   * no app scoping). Same response shape and 404 semantics as {@link getSkillFileContent}.
   */
  async getSystemSkillFileContent(skillId: number, path: string): Promise<{ path: string; content: string; media_type?: string; truncated?: boolean }> {
    return this.request(`/internal/admin/system-skills/${skillId}/files/content?path=${encodeURIComponent(path)}`);
  }

  async getMCPServers(appId: number): Promise<MCPServerListItem[]> {
    return this.request(`/internal/apps/${appId}/mcp-servers/`);
  }

  async getMCPServer(appId: number, serverId: number): Promise<MCPServer> {
    return this.request(`/internal/apps/${appId}/mcp-servers/${serverId}`);
  }

  async createMCPServer(appId: number, data: any): Promise<MCPServer> {
    return this.request(`/internal/apps/${appId}/mcp-servers/`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateMCPServer(appId: number, serverId: number, data: any): Promise<MCPServer> {
    return this.request(`/internal/apps/${appId}/mcp-servers/${serverId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  }

  async deleteMCPServer(appId: number, serverId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/mcp-servers/${serverId}`, {
      method: 'DELETE',
    });
  }

  async getMCPServerToolAgents(appId: number): Promise<ToolAgent[]> {
    return this.request(`/internal/apps/${appId}/mcp-servers/tool-agents`);
  }

  async getAppSlugInfo(appId: number): Promise<AppSlugInfo> {
    return this.request(`/internal/apps/${appId}/mcp-servers/slug/info`);
  }

  async updateAppSlug(appId: number, slug: string): Promise<AppSlugInfo> {
    return this.request(`/internal/apps/${appId}/mcp-servers/slug`, {
      method: 'PUT',
      body: JSON.stringify({ slug }),
    });
  }

  async getAPIKeys(appId: number): Promise<APIKey[]> {
    return this.request(`/internal/apps/${appId}/api-keys/`);
  }

  async getAPIKey(appId: number, keyId: number): Promise<APIKey> {
    return this.request(`/internal/apps/${appId}/api-keys/${keyId}`);
  }

  async createAPIKey(appId: number, data: any): Promise<APIKey & { key_value: string; message?: string }> {
    return this.request(`/internal/apps/${appId}/api-keys/0`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateAPIKey(appId: number, keyId: number, data: any): Promise<APIKey> {
    return this.request(`/internal/apps/${appId}/api-keys/${keyId}`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async deleteAPIKey(appId: number, keyId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/api-keys/${keyId}`, {
      method: 'DELETE',
    });
  }

  async toggleAPIKey(appId: number, keyId: number): Promise<APIKey> {
    return this.request(`/internal/apps/${appId}/api-keys/${keyId}/toggle`, {
      method: 'POST',
    });
  }

  async getOutputParsers(appId: number): Promise<DataStructureListItem[]> {
    return this.request(`/internal/apps/${appId}/output-parsers/`);
  }

  async getOutputParser(appId: number, parserId: number): Promise<DataStructure> {
    return this.request(`/internal/apps/${appId}/output-parsers/${parserId}`);
  }

  async createOutputParser(appId: number, data: any): Promise<DataStructure> {
    return this.request(`/internal/apps/${appId}/output-parsers/0`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateOutputParser(appId: number, parserId: number, data: any): Promise<DataStructure> {
    return this.request(`/internal/apps/${appId}/output-parsers/${parserId}`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async deleteOutputParser(appId: number, parserId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/output-parsers/${parserId}`, {
      method: 'DELETE',
    });
  }

  async exportOutputParser(appId: number, parserId: number): Promise<Blob> {
    const headers = this.buildAuthHeaders('POST', false);

    const response = await fetch(
      `${this.baseURL}/internal/apps/${appId}/output-parsers/${parserId}/export`,
      {
        method: 'POST',
        credentials: 'include',
        headers,
      }
    );

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.blob();
  }

  async importOutputParser(
    appId: number,
    file: File,
    conflictMode: ConflictMode,
    newName?: string
  ): Promise<ImportResponse> {
    const formData = new FormData();
    formData.append('file', file);

    const headers = this.buildAuthHeaders('POST', true);

    let url = `${this.baseURL}/internal/apps/${appId}/output-parsers/import?conflict_mode=${conflictMode}`;
    if (newName) {
      url += `&new_name=${encodeURIComponent(newName)}`;
    }

    const response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      headers,
      body: formData,
    });

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.json();
  }

  async searchPlatformUsers(q: string): Promise<Array<{ user_id: number; name: string; email: string; platform_role: string; is_omniadmin: boolean }>> {
    return this.request(`/internal/users/search?q=${encodeURIComponent(q)}`);
  }

  async getOmniadminAccounts(): Promise<Array<{ user_id: number; name: string; email: string; platform_role: string; is_omniadmin: boolean }>> {
    return this.request(`/internal/users/omniadmins`);
  }

  async offerAppOwnership(appId: number, newOwnerId: number): Promise<void> {
    await this.request(`/internal/apps/${appId}/ownership/offer`, {
      method: 'POST',
      body: JSON.stringify({ new_owner_id: newOwnerId }),
    });
  }

  async cancelAppOwnershipOffer(appId: number): Promise<void> {
    await this.request(`/internal/apps/${appId}/ownership/offer`, { method: 'DELETE' });
  }

  async getCollaborators(appId: number): Promise<Collaborator[]> {
    return this.request(`/internal/collaboration/?app_id=${appId}`);
  }

  async inviteCollaborator(appId: number, email: string, role: string = 'editor'): Promise<Collaborator> {
    return this.request(`/internal/collaboration/invite?app_id=${appId}`, {
      method: 'POST',
      body: JSON.stringify({
        email,
        role
      }),
    });
  }

  async updateCollaboratorRole(appId: number, userId: number, role: string): Promise<Collaborator> {
    return this.request(`/internal/collaboration/${userId}/role?app_id=${appId}`, {
      method: 'PUT',
      body: JSON.stringify({
        role
      }),
    });
  }

  async removeCollaborator(appId: number, userId: number): Promise<void> {
    return this.request(`/internal/collaboration/${userId}?app_id=${appId}`, {
      method: 'DELETE',
    });
  }

  async getMyInvitations(): Promise<PendingInvitation[]> {
    return this.request(`/internal/collaboration/my-invitations`);
  }

  async respondToCollaborationInvitation(collaborationId: number, action: 'accept' | 'decline'): Promise<void> {
    return this.request(`/internal/collaboration/invitations/${collaborationId}/respond`, {
      method: 'POST',
      body: JSON.stringify({ action }),
    });
  }

  async uploadMedia(appId: number, repositoryId: number, files: File[], folderId?: number, config?: {
    forced_language?: string;
    chunk_min_duration?: number;
    chunk_max_duration?: number;
    chunk_overlap?: number;
  }): Promise<UploadResult> {
    const formData = new FormData();

    files.forEach(file => formData.append('files', file));

    if (folderId !== undefined && folderId !== null) {
      formData.append('folder_id', folderId.toString());
    }

    if (config?.forced_language) formData.append('forced_language', config.forced_language);
    if (config?.chunk_min_duration) formData.append('chunk_min_duration', config.chunk_min_duration.toString());
    if (config?.chunk_max_duration) formData.append('chunk_max_duration', config.chunk_max_duration.toString());
    if (config?.chunk_overlap) formData.append('chunk_overlap', config.chunk_overlap.toString());

    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/media`, {
      method: 'POST',
      body: formData,
    });
  }

  async addYouTube(appId: number, repositoryId: number, url: string, folderId?: number, config?: {
    forced_language?: string;
    chunk_min_duration?: number;
    chunk_max_duration?: number;
    chunk_overlap?: number;
  }): Promise<Media> {
    const formData = new FormData();

    formData.append('url', url);
    if (folderId !== undefined && folderId !== null) {
      formData.append('folder_id', folderId.toString());
    }
    if (config?.forced_language) formData.append('forced_language', config.forced_language);
    if (config?.chunk_min_duration) formData.append('chunk_min_duration', config.chunk_min_duration.toString());
    if (config?.chunk_max_duration) formData.append('chunk_max_duration', config.chunk_max_duration.toString());
    if (config?.chunk_overlap) formData.append('chunk_overlap', config.chunk_overlap.toString());

    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/media/youtube`, {
      method: 'POST',
      body: formData,
    });
  }

  async getMediaStatus(appId: number, repositoryId: number, mediaId: number): Promise<Media> {
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/media/${mediaId}`);
  }

  async listMedia(appId: number, repositoryId: number, folderId?: number): Promise<Media[]> {
    const params = folderId === undefined ? '' : `?folder_id=${folderId}`;
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/media${params}`);
  }

  async moveMedia(appId: number, repositoryId: number, mediaId: number, newFolderId?: number): Promise<Media> {
    const formData = new FormData();
    if (newFolderId !== undefined) {
      formData.append('new_folder_id', newFolderId.toString());
    }
    
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/media/${mediaId}/move`, {
      method: 'POST',
      body: formData,
    });
  }

  async deleteMedia(appId: number, repositoryId: number, mediaId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/media/${mediaId}`, {
      method: 'DELETE',
    })
  }

  // ==================== PLAYGROUND MEDIA API ====================

  async uploadPlaygroundMedia(appId: number, agentId: number, sessionId: string, files: File[], config?: {
    transcription_service_id?: number;
    video_ai_service_id?: number;
    embedding_service_id?: number;
    forced_language?: string;
    chunk_min_duration?: number;
    chunk_max_duration?: number;
    chunk_overlap?: number;
  }) {
    const formData = new FormData();

    files.forEach(file => formData.append('files', file));
    formData.append('session_id', sessionId);
    
    if (config?.transcription_service_id) formData.append('transcription_service_id', config.transcription_service_id.toString());
    if (config?.video_ai_service_id) formData.append('video_ai_service_id', config.video_ai_service_id.toString());
    if (config?.embedding_service_id) formData.append('embedding_service_id', config.embedding_service_id.toString());
    if (config?.forced_language) formData.append('forced_language', config.forced_language);
    if (config?.chunk_min_duration) formData.append('chunk_min_duration', config.chunk_min_duration.toString());
    if (config?.chunk_max_duration) formData.append('chunk_max_duration', config.chunk_max_duration.toString());
    if (config?.chunk_overlap) formData.append('chunk_overlap', config.chunk_overlap.toString());

    return this.request(`/internal/apps/${appId}/agents/${agentId}/playground-media`, {
      method: 'POST',
      body: formData,
    });
  }

  async addPlaygroundYouTube(appId: number, agentId: number, sessionId: string, url: string, config?: {
    transcription_service_id?: number;
    video_ai_service_id?: number;
    embedding_service_id?: number;
    forced_language?: string;
    chunk_min_duration?: number;
    chunk_max_duration?: number;
    chunk_overlap?: number;
  }) {
    const formData = new FormData();

    formData.append('url', url);
    formData.append('session_id', sessionId);
    
    if (config?.transcription_service_id) formData.append('transcription_service_id', config.transcription_service_id.toString());
    if (config?.video_ai_service_id) formData.append('video_ai_service_id', config.video_ai_service_id.toString());
    if (config?.embedding_service_id) formData.append('embedding_service_id', config.embedding_service_id.toString());
    if (config?.forced_language) formData.append('forced_language', config.forced_language);
    if (config?.chunk_min_duration) formData.append('chunk_min_duration', config.chunk_min_duration.toString());
    if (config?.chunk_max_duration) formData.append('chunk_max_duration', config.chunk_max_duration.toString());
    if (config?.chunk_overlap) formData.append('chunk_overlap', config.chunk_overlap.toString());

    return this.request(`/internal/apps/${appId}/agents/${agentId}/playground-media/youtube`, {
      method: 'POST',
      body: formData,
    });
  }

  async listPlaygroundMedia(appId: number, agentId: number, sessionId: string) {
    return this.request(`/internal/apps/${appId}/agents/${agentId}/playground-media?session_id=${encodeURIComponent(sessionId)}`);
  }

  async deletePlaygroundMedia(appId: number, agentId: number, sessionId: string) {
    return this.request(`/internal/apps/${appId}/agents/${agentId}/playground-media?session_id=${encodeURIComponent(sessionId)}`, {
      method: 'DELETE',
    });
  }

  async fetchPlaygroundMediaBlob(appId: number, agentId: number, mediaId: number, sessionId: string): Promise<Blob> {
    const url = this.getPlaygroundMediaStreamUrl(appId, agentId, mediaId, sessionId);
    const headers = this.buildAuthHeaders('GET', false);
    const response = await fetch(url, { headers, credentials: 'include' });
    if (!response.ok) {
      await this.reportUnverifiedEmail(response);
      throw new Error(`Failed to fetch media: ${response.status}`);
    }
    return response.blob();
  }

  /**
   * Build the direct stream URL for a playground media item. Used as the
   * <video>/<audio> `src` so the browser can issue HTTP Range requests for
   * true seeking instead of downloading the whole file into memory. The
   * session cookie is sent automatically for same-origin requests.
   */
  getPlaygroundMediaStreamUrl(appId: number, agentId: number, mediaId: number, sessionId: string): string {
    return `${this.baseURL}/internal/apps/${appId}/agents/${agentId}/playground-media/${mediaId}/stream?session_id=${encodeURIComponent(sessionId)}`;
  }

  // ==================== SILOS API ====================
  async getSilos(appId: number): Promise<Silo[]> {
    return this.request(`/internal/apps/${appId}/silos/`);
  }

  async getSilo(appId: number, siloId: number): Promise<Silo> {
    return this.request(`/internal/apps/${appId}/silos/${siloId}`);
  }

  async getSiloOptions(appId: number): Promise<Pick<Silo, 'vector_db_options' | 'embedding_services' | 'output_parsers'>> {
    return this.request(`/internal/apps/${appId}/silos/0`);
  }

  async createSilo(appId: number, data: { name: string; description?: string; embedding_service_id?: number; vector_db_type?: string; fixed_metadata?: boolean; transcription_service_id?: number | null; video_ai_service_id?: number | null } & IndexingSettingsPayload): Promise<Silo> {
    return this.request(`/internal/apps/${appId}/silos/`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateSilo(appId: number, siloId: number, data: { name: string; description?: string; fixed_metadata?: boolean; status?: string; transcription_service_id?: number | null; video_ai_service_id?: number | null } & IndexingSettingsPayload): Promise<Silo> {
    return this.request(`/internal/apps/${appId}/silos/${siloId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  }

  async deleteSilo(appId: number, siloId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/silos/${siloId}`, {
      method: 'DELETE',
    });
  }

  async exportSilo(appId: number, siloId: number, includeDependencies: boolean = true): Promise<Blob> {
    const headers = this.buildAuthHeaders('POST', false);

    const response = await fetch(
      `${this.baseURL}/internal/apps/${appId}/silos/${siloId}/export?include_dependencies=${includeDependencies}`,
      {
        method: 'POST',
        credentials: 'include',
        headers,
      }
    );

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.blob();
  }

  async importSilo(
    appId: number,
    file: File,
    conflictMode: ConflictMode,
    newName?: string,
    selectedEmbeddingServiceId?: number
  ): Promise<ImportResponse> {
    const formData = new FormData();
    formData.append('file', file);

    const headers = this.buildAuthHeaders('POST', true);

    let url = `${this.baseURL}/internal/apps/${appId}/silos/import?conflict_mode=${conflictMode}`;
    if (newName) {
      url += `&new_name=${encodeURIComponent(newName)}`;
    }
    if (selectedEmbeddingServiceId !== undefined) {
      url += `&selected_embedding_service_id=${selectedEmbeddingServiceId}`;
    }

    const response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      headers,
      body: formData,
    });

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.json();
  }

  async searchSiloDocuments(
    appId: number,
    siloId: number,
    query: string,
    limit?: number,
    filterMetadata?: Record<string, any>,
    searchOptions?: {
      searchType?: string;
      scoreThreshold?: number;
      fetchK?: number;
      lambdaMult?: number;
      minContentLength?: number;
      maxContentLength?: number;
    },
  ): Promise<{ results: SearchResult[] }> {
    return this.request(`/internal/apps/${appId}/silos/${siloId}/search`, {
      method: 'POST',
      body: JSON.stringify({
        query,
        ...(limit !== undefined ? { limit } : {}),
        filter_metadata: filterMetadata,
        ...(searchOptions?.searchType && searchOptions.searchType !== 'similarity' ? { search_type: searchOptions.searchType } : {}),
        ...(searchOptions?.scoreThreshold !== undefined ? { score_threshold: searchOptions.scoreThreshold } : {}),
        ...(searchOptions?.fetchK !== undefined ? { fetch_k: searchOptions.fetchK } : {}),
        ...(searchOptions?.lambdaMult !== undefined ? { lambda_mult: searchOptions.lambdaMult } : {}),
        ...(searchOptions?.minContentLength != null && { min_content_length: searchOptions.minContentLength }),
        ...(searchOptions?.maxContentLength != null && { max_content_length: searchOptions.maxContentLength }),
      }),
    });
  }

  async searchSiloDocumentsWithTiming(
    appId: number,
    siloId: number,
    query: string,
    limit?: number,
    filterMetadata?: Record<string, unknown>,
    searchOptions?: {
      searchType?: string;
      scoreThreshold?: number;
      fetchK?: number;
      lambdaMult?: number;
      minContentLength?: number;
      maxContentLength?: number;
    },
  ): Promise<{ data: { results: SearchResult[] }; serverMs: number | null }> {
    const url = `${this.baseURL}/internal/apps/${appId}/silos/${siloId}/search`;
    const body = JSON.stringify({
      query,
      ...(limit !== undefined ? { limit } : {}),
      filter_metadata: filterMetadata,
      ...(searchOptions?.searchType && searchOptions.searchType !== 'similarity'
        ? { search_type: searchOptions.searchType }
        : {}),
      ...(searchOptions?.scoreThreshold !== undefined
        ? { score_threshold: searchOptions.scoreThreshold }
        : {}),
      ...(searchOptions?.fetchK !== undefined ? { fetch_k: searchOptions.fetchK } : {}),
      ...(searchOptions?.lambdaMult !== undefined ? { lambda_mult: searchOptions.lambdaMult } : {}),
      ...(searchOptions?.minContentLength != null && { min_content_length: searchOptions.minContentLength }),
      ...(searchOptions?.maxContentLength != null && { max_content_length: searchOptions.maxContentLength }),
    });
    const headers = this.buildAuthHeaders('POST', false);
    const response = await fetch(url, { method: 'POST', body, credentials: 'include', headers });
    if (!response.ok) {
      await this.handleResponseError(response);
    }
    const serverMsHeader = response.headers.get('x-server-time-ms');
    const serverMs = serverMsHeader !== null ? Number.parseInt(serverMsHeader, 10) : null;
    const data: { results: SearchResult[] } = await response.json();
    return { data, serverMs };
  }

  async getSiloNeighbors(
    appId: number | string,
    siloId: number | string,
    sourceType: string,
    sourceId: string,
  ): Promise<{ chunks: SearchResult[] }> {
    return this.request(
      `/internal/apps/${appId}/silos/${siloId}/documents/neighbors?source_type=${encodeURIComponent(sourceType)}&source_id=${encodeURIComponent(sourceId)}`,
    );
  }

  async getSiloMetadataValues(
    appId: number | string,
    siloId: number | string,
    field: string,
    prefix?: string,
    limit = 100,
  ): Promise<{ values: string[] }> {
    const params = new URLSearchParams({ limit: String(limit) });
    if (prefix) params.set('prefix', prefix);
    return this.request(
      `/internal/apps/${appId}/silos/${siloId}/metadata/${encodeURIComponent(field)}/values?${params}`,
    );
  }

  async deleteSiloDocuments(appId: number, siloId: number, documentIds: string[]): Promise<void> {
    return this.request(`/internal/apps/${appId}/silos/${siloId}/documents`, {
      method: 'DELETE',
      body: JSON.stringify({ document_ids: documentIds }),
    });
  }

  async countSiloDocuments(
    appId: number | string,
    siloId: number | string,
    filterMetadata?: Record<string, unknown> | null,
    minContentLength?: number | null,
    maxContentLength?: number | null,
  ): Promise<{ count: number }> {
    return this.request(`/internal/apps/${appId}/silos/${siloId}/documents/count`, {
      method: 'POST',
      body: JSON.stringify({
        filter_metadata: filterMetadata ?? null,
        ...(minContentLength != null && { min_content_length: minContentLength }),
        ...(maxContentLength != null && { max_content_length: maxContentLength }),
      }),
    });
  }

  async reindexSiloResource(
    appId: number | string,
    siloId: number | string,
    resourceId: number | string,
  ): Promise<void> {
    return this.request(
      `/internal/apps/${appId}/silos/${siloId}/resources/${resourceId}/reindex`,
      { method: 'POST' },
    );
  }

  async getRepositories(appId: number): Promise<RepositoryListItem[]> {
    return this.request(`/internal/apps/${appId}/repositories/`);
  }

  async getRepository(appId: number, repositoryId: number): Promise<Repository> {
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}`);
  }

  async createRepository(appId: number, data: { name: string; embedding_service_id?: number; vector_db_type?: string; transcription_service_id?: number; video_ai_service_id?: number } & IndexingSettingsPayload): Promise<Repository> {
    return this.request(`/internal/apps/${appId}/repositories/`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateRepository(appId: number, repositoryId: number, data: { name: string; embedding_service_id?: number; vector_db_type?: string; transcription_service_id?: number; video_ai_service_id?: number } & IndexingSettingsPayload): Promise<Repository> {
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  }

  async deleteRepository(appId: number, repositoryId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}`, {
      method: 'DELETE',
    });
  }

  async uploadResources(appId: number, repositoryId: number, files: File[], folderId?: number): Promise<UploadResult> {
    const formData = new FormData();
    files.forEach(file => formData.append('files', file));

    if (folderId !== undefined && folderId !== null) {
      formData.append('folder_id', folderId.toString());
    }

    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/resources`, {
      method: 'POST',
      body: formData,
    });
  }

  async deleteResource(appId: number, repositoryId: number, resourceId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/resources/${resourceId}`, {
      method: 'DELETE',
    });
  }

  async moveResource(appId: number, repositoryId: number, resourceId: number, newFolderId?: number): Promise<void> {
    const formData = new FormData();
    if (newFolderId !== undefined) {
      formData.append('new_folder_id', newFolderId.toString());
    }
    
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/resources/${resourceId}/move`, {
      method: 'POST',
      body: formData,
    });
  }

  async downloadResource(appId: number, repositoryId: number, resourceId: number): Promise<Blob> {
    const headers = this.buildAuthHeaders('GET', false);

    const response = await fetch(
      `${this.baseURL}/internal/apps/${appId}/repositories/${repositoryId}/resources/${resourceId}/download`,
      {
        method: 'GET',
        credentials: 'include',
        headers,
      }
    );

    if (!response.ok) {
      await this.reportUnverifiedEmail(response);
      throw new Error(`Download failed: ${response.status} ${response.statusText}`);
    }

    return response.blob();
  }

  async searchRepositoryDocuments(appId: number, repositoryId: number, query: string, limit: number = 10, filterMetadata?: Record<string, any>): Promise<{ results: SearchResult[] }> {
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/search`, {
      method: 'POST',
      body: JSON.stringify({
        query,
        limit,
        filter_metadata: filterMetadata
      }),
    });
  }

  async chatWithAgent(appId: number, agentId: number, message: string, files?: File[], searchParams?: any, conversationId?: number | null): Promise<{ response: string | Record<string, unknown>; conversation_id?: number }> {
    const formData = new FormData();
    formData.append('message', message);
    
    if (searchParams) {
      formData.append('search_params', JSON.stringify(searchParams));
    }
    
    if (conversationId) {
      formData.append('conversation_id', conversationId.toString());
    }
    
    if (files && files.length > 0) {
      files.forEach((file) => {
        formData.append(`files`, file);
      });
    }

    return this.request(`/internal/apps/${appId}/agents/${agentId}/chat`, {
      method: 'POST',
      body: formData,
    });
  }

  private parseSSELines(lines: string[], onEvent: (event: StreamEvent) => void): void {
    for (const line of lines) {
      const trimmed = line.trim();
      if (!trimmed?.startsWith('data: ')) continue;
      try {
        const event = JSON.parse(trimmed.slice(6)) as StreamEvent;
        onEvent(event);
      } catch (parseError) {
        console.warn('Failed to parse SSE event:', trimmed, parseError);
      }
    }
  }

  // EventSource only supports GET, so SSE is consumed via ReadableStream over fetch POST.
  async chatWithAgentStream(
    appId: number,
    agentId: number,
    message: string,
    options: {
      files?: File[];
      searchParams?: unknown;
      conversationId?: number | null;
      onEvent: (event: StreamEvent) => void;
      signal?: AbortSignal;
    }
  ): Promise<void> {
    const formData = new FormData();
    formData.append('message', message);

    if (options.searchParams) {
      formData.append('search_params', JSON.stringify(options.searchParams));
    }
    if (options.conversationId) {
      formData.append('conversation_id', options.conversationId.toString());
    }
    if (options.files && options.files.length > 0) {
      options.files.forEach((file) => formData.append('files', file));
    }

    await this.postSSE(
      `/internal/apps/${appId}/agents/${agentId}/chat/stream`, formData, options.onEvent, options.signal,
    );
  }

  /** POST a form or JSON body and consume the SSE response (same auth/cookies/CSRF as every other call). */
  private async postSSE(
    endpoint: string,
    body: FormData | Record<string, unknown>,
    onEvent: (event: StreamEvent) => void,
    signal?: AbortSignal,
  ): Promise<void> {
    const isFormData = body instanceof FormData;
    const send = () => fetch(`${this.baseURL}${endpoint}`, {
      method: 'POST',
      credentials: 'include',
      headers: this.buildAuthHeaders('POST', isFormData),
      body: isFormData ? body : JSON.stringify(body),
      signal,
    });

    let response = await send();
    if (response.status === 401) {
      // Same contract as request(): renew the session once and retry; only then expire it.
      // The body is re-sent as is (FormData and JSON strings can be reused); headers are rebuilt with the new token.
      if (await this.renewSession()) {
        response = await send();
      }
      if (response.status === 401) {
        this.expireSession();
        throw new ApiError('Your session has expired. Please sign in again.', 401);
      }
    }

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    const reader = response.body?.getReader();
    if (!reader) {
      throw new Error('ReadableStream not supported');
    }

    const decoder = new TextDecoder();
    let buffer = '';

    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });

        const lines = buffer.split('\n\n');
        buffer = lines.pop() || '';

        this.parseSSELines(lines, onEvent);
      }
    } finally {
      reader.releaseLock();
    }
  }

  /** Answer a pending human-in-the-loop approval; streams the rest of the turn. */
  async decideApprovalStream(
    approvalId: string,
    decisions: readonly HitlDecision[],
    options: {
      onEvent: (event: StreamEvent) => void;
      signal?: AbortSignal;
    }
  ): Promise<void> {
    await this.postSSE(
      `/internal/approvals/${encodeURIComponent(approvalId)}/decisions/stream`,
      { decisions },
      options.onEvent,
      options.signal,
    );
  }

  /** Reject every action of a pending approval; returns the agent's answer. */
  async cancelApproval(approvalId: string): Promise<HitlCancelResult> {
    return this.request<HitlCancelResult>(`/internal/approvals/${encodeURIComponent(approvalId)}/cancel`, {
      method: 'POST',
    });
  }

  async uploadFileForChat(appId: number, agentId: number, file: File, conversationId?: number | null): Promise<{ file_id: string }> {
    const formData = new FormData();
    formData.append('file', file);

    if (conversationId) {
      formData.append('conversation_id', conversationId.toString());
    }

    return this.request(`/internal/apps/${appId}/agents/${agentId}/upload-file`, {
      method: 'POST',
      body: formData,
    });
  }

  async listAttachedFiles(appId: number, agentId: number, conversationId?: number | null): Promise<{ files: AttachedFile[] }> {
    const url = conversationId
      ? `/internal/apps/${appId}/agents/${agentId}/files?conversation_id=${conversationId}`
      : `/internal/apps/${appId}/agents/${agentId}/files`;
    return this.request(url);
  }

  async removeAttachedFile(appId: number, agentId: number, fileId: string, conversationId?: number | null): Promise<void> {
    const url = conversationId
      ? `/internal/apps/${appId}/agents/${agentId}/files/${fileId}?conversation_id=${conversationId}`
      : `/internal/apps/${appId}/agents/${agentId}/files/${fileId}`;
    return this.request(url, {
      method: 'DELETE',
    });
  }

  async getFileDownloadUrl(appId: number, agentId: number, fileId: string, conversationId?: number | null): Promise<string> {
    const base = `/internal/apps/${appId}/agents/${agentId}/files/${fileId}/download`;
    const url = conversationId ? `${base}?conversation_id=${conversationId}` : base;
    const response = await this.request<{ download_url: string }>(url, { method: 'GET' });
    return response.download_url;
  }

  async processOCR(appId: number, agentId: number, file: File): Promise<{ extracted_text?: string; metadata?: unknown; result?: unknown }> {
    const formData = new FormData();
    formData.append('pdf_file', file);

    return this.request(`/internal/apps/${appId}/ocr/${agentId}/process`, {
      method: 'POST',
      body: formData,
    });
  }

  async getDomains(appId: number): Promise<DomainListItem[]> {
    return this.request(`/internal/apps/${appId}/domains/`);
  }

  async getDomain(appId: number, domainId: number): Promise<Domain> {
    return this.request(`/internal/apps/${appId}/domains/${domainId}`);
  }

  async createDomain(
    appId: number,
    data: {
      name: string;
      description?: string;
      base_url: string;
      content_tag?: string;
      content_class?: string;
      content_id?: string;
      embedding_service_id?: number;
      vector_db_type?: string;
    }
  ): Promise<Domain> {
    return this.request(`/internal/apps/${appId}/domains/`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateDomain(
    appId: number,
    domainId: number,
    data: {
      name: string;
      description?: string;
      base_url: string;
      content_tag?: string;
      content_class?: string;
      content_id?: string;
    }
  ): Promise<Domain> {
    return this.request(`/internal/apps/${appId}/domains/${domainId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  }

  async deleteDomain(appId: number, domainId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/domains/${domainId}`, {
      method: 'DELETE',
    });
  }

  async listDomainUrls(
    appId: number,
    domainId: number,
    params: {
      page?: number;
      per_page?: number;
      status?: string;
      discovered_via?: string;
      q?: string;
    } = {}
  ): Promise<DomainUrlListResponse> {
    const query = new URLSearchParams();
    if (params.page !== undefined) query.set('page', String(params.page));
    if (params.per_page !== undefined) query.set('per_page', String(params.per_page));
    if (params.status) query.set('status', params.status);
    if (params.discovered_via) query.set('discovered_via', params.discovered_via);
    if (params.q) query.set('q', params.q);
    const qs = query.toString();
    return this.request(`/internal/apps/${appId}/domains/${domainId}/urls${qs ? '?' + qs : ''}`);
  }

  /** @deprecated Use listDomainUrls instead */
  async getDomainUrls(appId: number, domainId: number, page = 1, perPage = 20): Promise<DomainUrlListResponse> {
    return this.listDomainUrls(appId, domainId, { page, per_page: perPage });
  }

  async addDomainUrlManual(
    appId: number,
    domainId: number,
    url: string
  ): Promise<DomainUrlActionResponse> {
    return this.request(`/internal/apps/${appId}/domains/${domainId}/urls`, {
      method: 'POST',
      body: JSON.stringify({ url }),
    });
  }

  /** @deprecated Use addDomainUrlManual instead */
  async addUrlToDomain(appId: number, domainId: number, data: { url: string }): Promise<DomainUrlActionResponse> {
    return this.addDomainUrlManual(appId, domainId, data.url);
  }

  async getDomainUrl(appId: number, domainId: number, urlId: number): Promise<DomainUrlDetail> {
    return this.request(`/internal/apps/${appId}/domains/${domainId}/urls/${urlId}`);
  }

  async deleteDomainUrl(appId: number, domainId: number, urlId: number): Promise<DomainUrlActionResponse> {
    return this.request(`/internal/apps/${appId}/domains/${domainId}/urls/${urlId}`, {
      method: 'DELETE',
    });
  }

  /** @deprecated Use deleteDomainUrl instead */
  async deleteUrlFromDomain(appId: number, domainId: number, urlId: number): Promise<DomainUrlActionResponse> {
    return this.deleteDomainUrl(appId, domainId, urlId);
  }

  async recrawlDomainUrl(appId: number, domainId: number, urlId: number): Promise<DomainUrlActionResponse> {
    return this.request(`/internal/apps/${appId}/domains/${domainId}/urls/${urlId}/recrawl`, {
      method: 'POST',
    });
  }

  async getUrlContent(appId: number, domainId: number, urlId: number): Promise<{ content: string }> {
    return this.request(`/internal/apps/${appId}/domains/${domainId}/urls/${urlId}/content`);
  }

  async getCrawlPolicy(appId: number, domainId: number): Promise<CrawlPolicy> {
    return this.request(`/internal/apps/${appId}/domains/${domainId}/crawl-policy`);
  }

  async updateCrawlPolicy(appId: number, domainId: number, data: CrawlPolicyInput): Promise<CrawlPolicy> {
    return this.request(`/internal/apps/${appId}/domains/${domainId}/crawl-policy`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  }

  async triggerCrawl(appId: number, domainId: number): Promise<TriggerCrawlResponse> {
    return this.request(`/internal/apps/${appId}/domains/${domainId}/crawl-jobs`, {
      method: 'POST',
    });
  }

  async listCrawlJobs(
    appId: number,
    domainId: number,
    params: { page?: number; per_page?: number } = {}
  ): Promise<CrawlJobListResponse> {
    const query = new URLSearchParams();
    if (params.page !== undefined) query.set('page', String(params.page));
    if (params.per_page !== undefined) query.set('per_page', String(params.per_page));
    const qs = query.toString();
    return this.request(`/internal/apps/${appId}/domains/${domainId}/crawl-jobs${qs ? '?' + qs : ''}`);
  }

  async getCrawlJob(appId: number, domainId: number, jobId: number): Promise<CrawlJob> {
    return this.request(`/internal/apps/${appId}/domains/${domainId}/crawl-jobs/${jobId}`);
  }

  async cancelCrawl(appId: number, domainId: number, jobId: number): Promise<CrawlJob> {
    return this.request(`/internal/apps/${appId}/domains/${domainId}/crawl-jobs/${jobId}/cancel`, {
      method: 'POST',
    });
  }

  async getVersion(): Promise<{ name: string; version: string }> {
    return this.request('/internal/version/');
  }

  async getFolders(appId: number, repositoryId: number): Promise<Folder[]> {
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/folders/`);
  }

  async getFolderTree(appId: number, repositoryId: number): Promise<{ folders: Folder[] }> {
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/folders/tree`);
  }

  async getFolder(appId: number, repositoryId: number, folderId: number): Promise<Folder> {
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/folders/${folderId}`);
  }

  async createFolder(appId: number, repositoryId: number, name: string, parentFolderId?: number): Promise<Folder> {
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/folders/`, {
      method: 'POST',
      body: JSON.stringify({
        name,
        parent_folder_id: parentFolderId || null
      }),
    });
  }

  async updateFolder(appId: number, repositoryId: number, folderId: number, name: string): Promise<Folder> {
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/folders/${folderId}`, {
      method: 'PUT',
      body: JSON.stringify({ name }),
    });
  }

  async deleteFolder(appId: number, repositoryId: number, folderId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/folders/${folderId}`, {
      method: 'DELETE',
    });
  }

  async moveFolder(appId: number, repositoryId: number, folderId: number, newParentFolderId?: number): Promise<Folder> {
    return this.request(`/internal/apps/${appId}/repositories/${repositoryId}/folders/${folderId}/move`, {
      method: 'POST',
      body: JSON.stringify({
        new_parent_folder_id: newParentFolderId || null
      }),
    });
  }

  async uploadResourcesToFolder(appId: number, repositoryId: number, folderId: number, files: File[]): Promise<UploadResult> {
    return this.uploadResources(appId, repositoryId, files, folderId);
  }

  async createConversation(agentId: number, title?: string): Promise<Conversation> {
    const titleParam = title ? `&title=${encodeURIComponent(title)}` : '';
    return this.request(`/internal/conversations?agent_id=${agentId}${titleParam}`, {
      method: 'POST',
    });
  }

  async listConversations(agentId: number, limit = 50, offset = 0): Promise<{ conversations: Conversation[]; total: number }> {
    return this.request(`/internal/conversations?agent_id=${agentId}&limit=${limit}&offset=${offset}`);
  }

  async getConversation(conversationId: number): Promise<Conversation> {
    return this.request(`/internal/conversations/${conversationId}`);
  }

  async getConversationWithHistory(conversationId: number): Promise<{
    session_id?: string | null;
    messages: Array<{ role: string; content: string }>;
    pending_approval?: HitlPendingApproval | null;
  }> {
    return this.request(`/internal/conversations/${conversationId}/history`);
  }

  async updateConversation(conversationId: number, data: { title?: string }): Promise<Conversation> {
    return this.request(`/internal/conversations/${conversationId}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    });
  }

  async deleteConversation(conversationId: number): Promise<void> {
    return this.request(`/internal/conversations/${conversationId}`, {
      method: 'DELETE',
    });
  }

  // ─── App Chat (`/internal/apps/{appId}/chat`) ────────────────────────────────

  async getAppChatOptions(appId: number): Promise<ChatOptions> {
    return this.request(`/internal/apps/${appId}/chat/options`);
  }

  /** The caller's default selection; null when the App has no usable model. */
  async getAppChatDefaults(appId: number): Promise<ChatSelection | null> {
    return this.request(`/internal/apps/${appId}/chat/defaults`);
  }

  async listAppChatConversations(appId: number, limit = 50, offset = 0): Promise<ChatConversationList> {
    return this.request(`/internal/apps/${appId}/chat/conversations?limit=${limit}&offset=${offset}`);
  }

  async createAppChatConversation(
    appId: number,
    data: ChatConversationCreateRequest = {},
  ): Promise<ChatConversation> {
    return this.request(`/internal/apps/${appId}/chat/conversations`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async getAppChatConversation(appId: number, conversationId: number): Promise<ChatConversationDetail> {
    return this.request(`/internal/apps/${appId}/chat/conversations/${conversationId}`);
  }

  async renameAppChatConversation(appId: number, conversationId: number, title: string): Promise<ChatConversation> {
    return this.request(`/internal/apps/${appId}/chat/conversations/${conversationId}`, {
      method: 'PATCH',
      body: JSON.stringify({ title }),
    });
  }

  async deleteAppChatConversation(appId: number, conversationId: number): Promise<void> {
    return this.request(`/internal/apps/${appId}/chat/conversations/${conversationId}`, {
      method: 'DELETE',
    });
  }

  async resetAppChatConversation(appId: number, conversationId: number): Promise<ChatActionResult> {
    return this.request(`/internal/apps/${appId}/chat/conversations/${conversationId}/reset`, {
      method: 'POST',
    });
  }

  /**
   * Send one Chat turn and consume its SSE response (same mechanism as the playground stream).
   * Without `conversationId` the backend creates the conversation and reports it in the `metadata` event.
   * 403/404/409/422 are real HTTP errors raised before the stream starts (`ApiError`, with `errorCode`).
   */
  async streamAppChatMessage(
    appId: number,
    request: ChatStreamRequest,
    options: { onEvent: (event: StreamEvent) => void; signal?: AbortSignal },
  ): Promise<void> {
    const formData = new FormData();
    formData.append('message', request.message);
    formData.append('selection', JSON.stringify(request.selection));
    if (request.conversationId) {
      formData.append('conversation_id', request.conversationId.toString());
    }
    request.files?.forEach((file) => formData.append('files', file));
    if (request.fileReferences && request.fileReferences.length > 0) {
      formData.append('file_references', JSON.stringify(request.fileReferences));
    }
    if (request.searchParams) {
      formData.append('search_params', JSON.stringify(request.searchParams));
    }

    await this.postSSE(`/internal/apps/${appId}/chat/stream`, formData, options.onEvent, options.signal);
  }

  async uploadAppChatFile(appId: number, conversationId: number, file: File): Promise<ChatFileUploadResult> {
    const formData = new FormData();
    formData.append('file', file);
    return this.request(`/internal/apps/${appId}/chat/conversations/${conversationId}/files`, {
      method: 'POST',
      body: formData,
    });
  }

  async listAppChatFiles(appId: number, conversationId: number): Promise<ChatFileList> {
    return this.request(`/internal/apps/${appId}/chat/conversations/${conversationId}/files`);
  }

  /** Unlike the playground, an unknown file id is a 404 (not `success: false`). */
  async removeAppChatFile(appId: number, conversationId: number, fileId: string): Promise<ChatActionResult> {
    return this.request(
      `/internal/apps/${appId}/chat/conversations/${conversationId}/files/${encodeURIComponent(fileId)}`,
      { method: 'DELETE' },
    );
  }

  /** Signed link that expires after 5 minutes: request it on click, never cache it. */
  async getAppChatFileDownload(appId: number, conversationId: number, fileId: string): Promise<ChatFileDownload> {
    return this.request(
      `/internal/apps/${appId}/chat/conversations/${conversationId}/files/${encodeURIComponent(fileId)}/download`,
    );
  }

  async getMarketplaceCatalog(
    params: MarketplaceCatalogParams = {},
  ): Promise<MarketplaceCatalogResponse> {
    const queryParams = new URLSearchParams();
    if (params.search) queryParams.set('search', params.search);
    if (params.category) queryParams.set('category', params.category);
    if (params.my_apps_only) queryParams.set('my_apps_only', 'true');
    if (params.page) queryParams.set('page', String(params.page));
    if (params.page_size) queryParams.set('page_size', String(params.page_size));
    if (params.sort_by) queryParams.set('sort_by', params.sort_by);
    const qs = queryParams.toString();
    const endpoint = qs
      ? '/internal/marketplace/agents?' + qs
      : '/internal/marketplace/agents';
    return this.request(endpoint);
  }

  async getMarketplaceAgentDetail(
    agentId: number,
  ): Promise<MarketplaceAgentDetail> {
    return this.request(`/internal/marketplace/agents/${agentId}`);
  }

  async getMarketplaceCategories(): Promise<{ categories: string[] }> {
    return this.request('/internal/marketplace/categories');
  }

  async rateMarketplaceAgent(
    agentId: number,
    rating: number,
  ): Promise<AgentRatingResponse> {
    return this.request(`/internal/marketplace/agents/${agentId}/rate`, {
      method: 'POST',
      body: JSON.stringify({ rating }),
    });
  }

  async getMyMarketplaceRating(agentId: number): Promise<UserRatingResponse> {
    return this.request(`/internal/marketplace/agents/${agentId}/my-rating`);
  }

  async createMarketplaceConversation(
    agentId: number,
    title?: string,
  ): Promise<any> {
    const titleParam = title
      ? `?title=${encodeURIComponent(title)}`
      : '';
    return this.request(
      `/internal/marketplace/agents/${agentId}/conversations${titleParam}`,
      { method: 'POST' },
    );
  }

  async getMarketplaceConversations(
    limit = 50,
    offset = 0,
  ): Promise<{ conversations: MarketplaceConversation[]; total: number }> {
    return this.request(
      `/internal/marketplace/conversations?limit=${limit}&offset=${offset}`,
    );
  }

  async getMarketplaceConversationHistory(
    conversationId: number,
  ): Promise<any> {
    return this.request(
      `/internal/marketplace/conversations/${conversationId}`,
    );
  }

  async sendMarketplaceMessage(
    conversationId: number,
    message: string,
    fileReferences?: string[],
  ): Promise<any> {
    const formData = new FormData();
    formData.append('message', message);
    if (fileReferences && fileReferences.length > 0) {
      formData.append('file_references', JSON.stringify(fileReferences));
    }
    return this.request(
      `/internal/marketplace/conversations/${conversationId}/chat`,
      {
        method: 'POST',
        body: formData,
      },
    );
  }

  // Mirrors chatWithAgentStream so marketplace UI can reuse useStreamingChat.
  async chatMarketplaceStream(
    conversationId: number,
    message: string,
    options: {
      files?: File[];
      fileReferences?: string[];
      searchParams?: unknown;
      onEvent: (event: StreamEvent) => void;
      signal?: AbortSignal;
    },
  ): Promise<void> {
    const formData = new FormData();
    formData.append('message', message);

    if (options.fileReferences && options.fileReferences.length > 0) {
      formData.append('file_references', JSON.stringify(options.fileReferences));
    }
    if (options.searchParams) {
      formData.append('search_params', JSON.stringify(options.searchParams));
    }
    if (options.files && options.files.length > 0) {
      options.files.forEach((file) => formData.append('files', file));
    }

    const url = `${this.baseURL}/internal/marketplace/conversations/${conversationId}/chat/stream`;
    const headers = this.buildAuthHeaders('POST', true);

    const response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      headers,
      body: formData,
      signal: options.signal,
    });

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    const reader = response.body?.getReader();
    if (!reader) {
      throw new Error('ReadableStream not supported');
    }

    const decoder = new TextDecoder();
    let buffer = '';

    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split('\n\n');
        buffer = lines.pop() || '';
        this.parseSSELines(lines, options.onEvent);
      }
    } finally {
      reader.releaseLock();
    }
  }

  async uploadMarketplaceFile(conversationId: number, file: File): Promise<any> {
    const formData = new FormData();
    formData.append('file', file);
    return this.request(
      `/internal/marketplace/conversations/${conversationId}/upload-file`,
      { method: 'POST', body: formData },
    );
  }

  async listMarketplaceFiles(conversationId: number): Promise<any> {
    return this.request(`/internal/marketplace/conversations/${conversationId}/files`);
  }

  async removeMarketplaceFile(conversationId: number, fileId: string): Promise<any> {
    return this.request(
      `/internal/marketplace/conversations/${conversationId}/files/${fileId}`,
      { method: 'DELETE' },
    );
  }

  async getMarketplaceFileDownloadUrl(conversationId: number, fileId: string): Promise<string> {
    const response = await this.request<{ download_url: string }>(
      `/internal/marketplace/conversations/${conversationId}/files/${fileId}/download`,
      { method: 'GET' },
    );
    return response.download_url;
  }

  async getMarketplaceQuotaUsage(): Promise<MarketplaceQuotaUsage> {
    return this.request('/internal/marketplace/quota-usage');
  }

  async getAgentMarketplaceProfile(
    appId: number,
    agentId: number,
  ): Promise<MarketplaceProfile> {
    return this.request(
      `/internal/apps/${appId}/agents/${agentId}/marketplace-profile`,
    );
  }

  async updateAgentMarketplaceProfile(
    appId: number,
    agentId: number,
    data: MarketplaceProfileUpdate,
  ): Promise<MarketplaceProfile> {
    return this.request(
      `/internal/apps/${appId}/agents/${agentId}/marketplace-profile`,
      {
        method: 'PUT',
        body: JSON.stringify(data),
      },
    );
  }

  async updateAgentMarketplaceVisibility(
    appId: number,
    agentId: number,
    visibility: MarketplaceVisibility,
  ): Promise<{ marketplace_visibility: string }> {
    return this.request(
      `/internal/apps/${appId}/agents/${agentId}/marketplace-visibility`,
      {
        method: 'PUT',
        body: JSON.stringify({ marketplace_visibility: visibility }),
      },
    );
  }

  async exportFullApp(appId: number): Promise<Blob> {
    const response = await fetch(`${this.baseURL}/internal/apps/${appId}/export`, {
      method: 'POST',
      credentials: 'include',
      headers: this.buildAuthHeaders('POST', false),
    });

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.blob();
  }

  async importFullApp(
    file: File,
    conflictMode: ConflictMode,
    newName?: string
  ): Promise<FullAppImportResponse> {
    const formData = new FormData();
    formData.append('file', file);
    
    const params = new URLSearchParams();
    params.append('conflict_mode', conflictMode);

    if (newName) {
      params.append('new_name', newName);
    }

    const url = `${this.baseURL}/internal/apps/import?${params}`;
    const response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      headers: this.buildAuthHeaders('POST', true),
      body: formData,
    });

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.json();
  }

  async previewAgentImport(appId: number, file: File): Promise<AgentImportPreview> {
    const formData = new FormData();
    formData.append('file', file);

    const url = `${this.baseURL}/internal/apps/${appId}/agents/preview-import`;
    const response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      headers: this.buildAuthHeaders('POST', true),
      body: formData,
    });

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.json();
  }

  async previewAppImport(file: File): Promise<AppImportPreview> {
    const formData = new FormData();
    formData.append('file', file);

    const url = `${this.baseURL}/internal/apps/preview-import`;
    const response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      headers: this.buildAuthHeaders('POST', true),
      body: formData,
    });

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.json();
  }

  async importAgentWithOptions(
    appId: number,
    file: File,
    options: {
      conflictMode: string;
      newName?: string;
      selectedAIServiceId?: number;
      importBundledSilo?: boolean;
      importBundledOutputParser?: boolean;
      importBundledMCPConfigs?: boolean;
      importBundledA2AConnections?: boolean;
      importBundledAgentTools?: boolean;
    }
  ): Promise<ImportResponse> {
    const formData = new FormData();
    formData.append('file', file);

    const params = new URLSearchParams();
    params.append('conflict_mode', options.conflictMode);
    if (options.newName) {
      params.append(
        'new_name',
        options.newName
      );
    }
    if (options.selectedAIServiceId !== undefined) {
      params.append(
        'selected_ai_service_id',
        String(options.selectedAIServiceId)
      );
    }
    if (options.importBundledSilo === false) {
      params.append('import_bundled_silo', 'false');
    }
    if (options.importBundledOutputParser === false) {
      params.append('import_bundled_output_parser', 'false');
    }
    if (options.importBundledMCPConfigs === false) {
      params.append('import_bundled_mcp_configs', 'false');
    }
    if (options.importBundledA2AConnections === false) {
      params.append('import_bundled_a2a_connections', 'false');
    }
    if (options.importBundledAgentTools === false) {
      params.append('import_bundled_agent_tools', 'false');
    }

    const url = `${this.baseURL}/internal/apps/${appId}/agents/import?${params}`;
    const response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      headers: this.buildAuthHeaders('POST', true),
      body: formData,
    });

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.json();
  }

  async importAppWithOptions(
    file: File,
    options: {
      conflictMode: string;
      newAppName?: string;
      componentSelection?: Record<string, string[]>;
      apiKeys?: Record<string, string>;
    }
  ): Promise<FullAppImportResponse> {
    const formData = new FormData();
    formData.append('file', file);

    const params = new URLSearchParams();
    params.append('conflict_mode', options.conflictMode);
    if (options.newAppName) {
      params.append('new_name', options.newAppName);
    }

    if (options.componentSelection) {
      formData.append(
        'component_selection_json',
        JSON.stringify(options.componentSelection),
      );
    }
    if (options.apiKeys && Object.keys(options.apiKeys).length > 0) {
      formData.append(
        'api_keys_json',
        JSON.stringify(options.apiKeys),
      );
    }

    const url = `${this.baseURL}/internal/apps/import?${params}`;
    const response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      headers: this.buildAuthHeaders('POST', true),
      body: formData,
    });

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.json();
  }

  async fetchSystemSettings(): Promise<SystemSetting[]> {
    return this.request('/internal/admin/settings');
  }

  async updateSystemSetting(key: string, value: string): Promise<SystemSetting> {
    return this.request(`/internal/admin/settings/${encodeURIComponent(key)}`, {
      method: 'PUT',
      body: JSON.stringify({ value }),
    });
  }

  async resetSystemSetting(key: string): Promise<SystemSetting> {
    return this.request(`/internal/admin/settings/${encodeURIComponent(key)}`, {
      method: 'DELETE',
    });
  }

  async getSubscription(): Promise<SubscriptionData> {
    return this.request('/internal/subscription');
  }

  async createCheckoutSession(tier: string): Promise<{ checkout_url: string }> {
    return this.request('/internal/subscription/checkout', {
      method: 'POST',
      body: JSON.stringify({ tier }),
    });
  }

  async createPortalSession(): Promise<{ portal_url: string }> {
    return this.request('/internal/subscription/portal', {
      method: 'POST',
    });
  }

  async getUsage(): Promise<UsageData> {
    return this.request('/internal/usage');
  }

  async getAdminSaasUsers(): Promise<SaasUser[]> {
    return this.request('/internal/admin/saas/users');
  }

  async overrideUserTier(userId: number, tier: string): Promise<SaasUser> {
    return this.request(`/internal/admin/saas/users/${userId}/tier`, {
      method: 'PUT',
      body: JSON.stringify({ tier }),
    });
  }

  async getTierConfig(): Promise<TierConfigEntry[]> {
    return this.request('/internal/admin/saas/tier-config');
  }

  async updateTierConfig(data: { tier: string; resource_type: string; limit_value: number }): Promise<TierConfigEntry> {
    return this.request('/internal/admin/saas/tier-config', {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  }

  async getSystemAIServices(): Promise<SystemAIService[]> {
    return this.request('/internal/admin/system-ai-services');
  }

  async getSystemAIService(serviceId: number): Promise<SystemAIService> {
    return this.request(`/internal/admin/system-ai-services/${serviceId}`);
  }

  async createSystemAIService(data: {
    name: string;
    provider: string;
    model_name: string;
    api_key: string;
    base_url?: string;
    end_of_service_at?: string | null;
    deprecation_notice?: string | null;
  }): Promise<SystemAIService> {
    return this.request('/internal/admin/system-ai-services', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateSystemAIService(serviceId: number, data: {
    name: string;
    provider: string;
    model_name: string;
    api_key: string;
    base_url?: string;
    end_of_service_at?: string | null;
    deprecation_notice?: string | null;
  }): Promise<SystemAIService> {
    return this.request(`/internal/admin/system-ai-services/${serviceId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  }

  async deleteSystemAIService(serviceId: number): Promise<void> {
    return this.request(`/internal/admin/system-ai-services/${serviceId}`, {
      method: 'DELETE',
    });
  }

  async getSystemSkills(): Promise<Skill[]> {
    return this.request('/internal/admin/system-skills');
  }

  async getSystemSkill(skillId: number): Promise<Skill> {
    return this.request(`/internal/admin/system-skills/${skillId}`);
  }

  async createSystemSkill(data: SystemSkillWriteData): Promise<Skill> {
    return this.request('/internal/admin/system-skills', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateSystemSkill(skillId: number, data: SystemSkillWriteData): Promise<Skill> {
    return this.request(`/internal/admin/system-skills/${skillId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  }

  async deleteSystemSkill(skillId: number): Promise<void> {
    return this.request(`/internal/admin/system-skills/${skillId}`, {
      method: 'DELETE',
    });
  }

  async importSystemSkill(file: File): Promise<Skill> {
    const formData = new FormData();
    formData.append('file', file);

    const headers = this.buildAuthHeaders('POST', true);

    const response = await fetch(
      `${this.baseURL}/internal/admin/system-skills/import`,
      {
        method: 'POST',
        credentials: 'include',
        headers,
        body: formData,
      }
    );

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.json();
  }

  async exportSystemSkill(skillId: number): Promise<Blob> {
    const headers = this.buildAuthHeaders('GET', false);

    const response = await fetch(
      `${this.baseURL}/internal/admin/system-skills/${skillId}/export`,
      {
        method: 'GET',
        credentials: 'include',
        headers,
      }
    );

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    return response.blob();
  }

  async setSystemSkillEnabled(skillId: number, isEnabled: boolean): Promise<Skill> {
    return this.request(`/internal/admin/system-skills/${skillId}/enabled`, {
      method: 'PATCH',
      body: JSON.stringify({ is_enabled: isEnabled }),
    });
  }

  async getSystemEmbeddingServices(): Promise<SystemEmbeddingService[]> {
    return this.request('/internal/admin/system-embedding-services');
  }

  async createSystemEmbeddingService(data: {
    name: string;
    provider: string;
    model_name: string;
    api_key: string;
    base_url?: string;
    end_of_service_at?: string | null;
    deprecation_notice?: string | null;
  }): Promise<SystemEmbeddingService> {
    return this.request('/internal/admin/system-embedding-services', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateSystemEmbeddingService(serviceId: number, data: {
    name: string;
    provider: string;
    model_name: string;
    api_key: string;
    base_url?: string;
    end_of_service_at?: string | null;
    deprecation_notice?: string | null;
  }): Promise<SystemEmbeddingService> {
    return this.request(`/internal/admin/system-embedding-services/${serviceId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  }

  async getSystemEmbeddingServiceImpact(serviceId: number): Promise<SystemEmbeddingServiceImpact> {
    return this.request(`/internal/admin/system-embedding-services/${serviceId}/impact`);
  }

  async deleteSystemEmbeddingService(serviceId: number): Promise<void> {
    return this.request(`/internal/admin/system-embedding-services/${serviceId}`, {
      method: 'DELETE',
    });
  }

  async listSystemAIServiceProviderModels(
    body: import('../types/services').ListProviderModelsRequest,
  ): Promise<import('../types/services').ListProviderModelsResponse> {
    return this.request('/internal/admin/system-ai-services/list-models', {
      method: 'POST',
      body: JSON.stringify(body),
    });
  }

  async listSystemEmbeddingServiceProviderModels(
    body: import('../types/services').ListProviderModelsRequest,
  ): Promise<import('../types/services').ListProviderModelsResponse> {
    return this.request('/internal/admin/system-embedding-services/list-models', {
      method: 'POST',
      body: JSON.stringify(body),
    });
  }

  async testSystemAIServiceConnectionWithConfig(data: any, serviceId?: number): Promise<TestConnectionResult> {
    const qs = serviceId != null ? `?service_id=${serviceId}` : '';
    return this.request(`/internal/admin/system-ai-services/test-connection${qs}`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async testSystemEmbeddingServiceConnectionWithConfig(data: any, serviceId?: number): Promise<TestConnectionResult> {
    const qs = serviceId != null ? `?service_id=${serviceId}` : '';
    return this.request(`/internal/admin/system-embedding-services/test-connection${qs}`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async getSystemSandboxServices() {
    return this.request('/internal/admin/system-sandbox-services');
  }

  async getSystemSandboxService(serviceId: number): Promise<ExistingSandboxService> {
    return this.request(`/internal/admin/system-sandbox-services/${serviceId}`);
  }

  async createSystemSandboxService(data: any) {
    return this.request('/internal/admin/system-sandbox-services', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateSystemSandboxService(serviceId: number, data: any) {
    return this.request(`/internal/admin/system-sandbox-services/${serviceId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  }

  async deleteSystemSandboxService(serviceId: number) {
    return this.request(`/internal/admin/system-sandbox-services/${serviceId}`, {
      method: 'DELETE',
    });
  }

  async testSystemSandboxServiceConnectionWithConfig(data: any, serviceId?: number) {
    const qs = serviceId != null ? `?service_id=${serviceId}` : '';
    return this.request(`/internal/admin/system-sandbox-services/test-connection${qs}`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async getPlatformChatbotConfig(): Promise<{
    enabled: boolean;
    agent_name: string | null;
    agent_description: string | null;
  }> {
    // Mounted on public pages (/login, /set-password); 401 must not trigger
    // global redirect — the provider's catch block disables the widget instead.
    return this.request(
      '/internal/platform-chatbot/config',
      {},
      false,
      { suppressAuthRedirect: true },
    );
  }

  async sendPlatformChatbotMessage(
    message: string,
    sessionId: string
  ): Promise<{ response: string | Record<string, unknown>; agent_id: number; conversation_id: number | null; metadata: Record<string, unknown> }> {
    return this.request('/internal/platform-chatbot/chat', {
      method: 'POST',
      body: JSON.stringify({ message, session_id: sessionId }),
    });
  }

  async streamPlatformChatbotMessage(
    message: string,
    sessionId: string,
    options: { onEvent: (event: StreamEvent) => void; signal?: AbortSignal }
  ): Promise<void> {
    const url = `${this.baseURL}/internal/platform-chatbot/chat/stream`;
    const headers = this.buildAuthHeaders('POST', false);

    const response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      headers,
      body: JSON.stringify({ message, session_id: sessionId }),
      signal: options.signal,
    });

    if (!response.ok) {
      await this.handleResponseError(response);
    }

    const reader = response.body?.getReader();
    if (!reader) {
      throw new Error('ReadableStream not supported');
    }

    const decoder = new TextDecoder();
    let buffer = '';

    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });

        const lines = buffer.split('\n\n');
        buffer = lines.pop() || '';

        this.parseSSELines(lines, options.onEvent);
      }
    } finally {
      reader.releaseLock();
    }
  }
}

export const apiService = new ApiService();
