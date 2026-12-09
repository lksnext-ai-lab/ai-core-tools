/**
 * Remote agent (A2A) connections. Mirrors `backend/schemas/a2a_connection_schemas.py` and
 * `backend/services/a2a_client/codes.py`. Secrets exist only on input types; output auth is masked.
 */

// ------------------------------------------------------------------ error codes

/** `error_code` values of the A2A connection routes (`A2AErrorCode` plus the HTTP-edge codes). */
export type A2AErrorCode =
  | 'A2A_CLIENT_DISABLED'
  | 'A2A_CREDENTIALS_REQUIRED'
  | 'A2A_BLOCKED_DESTINATION'
  | 'A2A_INVALID_URL'
  | 'A2A_INVALID_CARD'
  | 'A2A_CARD_TOO_LARGE'
  | 'A2A_NO_COMPATIBLE_BINDING'
  | 'A2A_UNSUPPORTED_PROTOCOL_VERSION'
  | 'A2A_UNREACHABLE'
  | 'A2A_AUTH_FAILED'
  | 'A2A_PROTOCOL_ERROR'
  | 'A2A_TIMEOUT'
  | 'A2A_RESPONSE_TOO_LARGE'
  | 'A2A_CONTEXT_REJECTED'
  | 'A2A_HOP_LIMIT'
  | 'A2A_FILE_NOT_FOUND'
  | 'A2A_FILE_REJECTED'
  | 'A2A_FILES_TOO_LARGE'
  | 'A2A_FILE_TYPE_NOT_ACCEPTED'
  | 'A2A_NAME_CONFLICT'
  | 'A2A_CONNECTION_NOT_FOUND'
  | 'A2A_RPC_ORIGIN_NOT_CONFIRMED'
  | 'A2A_CONNECTION_CHANGED'
  | 'A2A_NOT_VERIFIED'
  | 'A2A_REMOTE_FAILED'
  | 'A2A_RATE_LIMITED';

// ------------------------------------------------------------------------- auth

export type A2AAuthScheme = 'none' | 'api_key' | 'bearer' | 'basic';
export type A2AApiKeyLocation = 'header' | 'query';

/**
 * Secret fields: omitted/null keeps the stored secret, "" clears it, a string replaces it
 * (the backend strips pasted whitespace).
 */
export type A2AAuthIn =
  | { scheme: 'none'; apply_to_card_fetch?: boolean }
  | {
      scheme: 'api_key';
      apply_to_card_fetch?: boolean;
      location?: A2AApiKeyLocation;
      name: string;
      value?: string | null;
    }
  | { scheme: 'bearer'; apply_to_card_fetch?: boolean; token?: string | null }
  | { scheme: 'basic'; apply_to_card_fetch?: boolean; username: string; password?: string | null };

/** Masked: a secret field is "" when not set, otherwise a mask (never the secret). */
export type A2AAuthOut =
  | { scheme: 'none'; apply_to_card_fetch: boolean }
  | { scheme: 'api_key'; apply_to_card_fetch: boolean; location: A2AApiKeyLocation; name: string; value: string }
  | { scheme: 'bearer'; apply_to_card_fetch: boolean; token: string }
  | { scheme: 'basic'; apply_to_card_fetch: boolean; username: string; password: string };

// ---------------------------------------------------------------- card preview

export interface A2ACardSkill {
  id: string;
  name: string;
  description: string;
  tags: string[];
  examples: string[];
  input_modes: string[];
  output_modes: string[];
}

export interface A2ACardInterface {
  url: string;
  protocol_binding: string;
  protocol_version: string;
  tenant: string;
}

export interface A2ACardSecurityScheme {
  name: string;
  kind: string;
  location: string;
  param_name: string;
  http_scheme: string;
}

/** Normalized discovery preview (`CardPreview`). URLs are stripped of userinfo and query. */
export interface A2ACardPreview {
  name: string;
  description: string;
  version: string;
  provider: { organization: string; url: string };
  documentation_url: string;
  card_url: string;
  interfaces: A2ACardInterface[];
  capabilities: { streaming: boolean; push_notifications: boolean; extended_card: boolean };
  default_input_modes: string[];
  default_output_modes: string[];
  /** `null` = any file type is accepted; `[]` = declared but none valid (nothing can be sent). */
  accepted_input_modes: string[] | null;
  skills: A2ACardSkill[];
  security_schemes: A2ACardSecurityScheme[];
  security_requirements: string[][];
  usable: boolean;
  unusable_reason: string | null;
  rpc_url: string | null;
  rpc_binding: string | null;
  rpc_protocol_version: string | null;
  rpc_tenant: string | null;
  rpc_origin: string | null;
  rpc_origin_differs: boolean;
}

// -------------------------------------------------------------------- requests

export interface A2AConnectionCreate {
  name: string;
  card_url: string;
  auth?: A2AAuthIn;
  selected_skill_ids?: string[];
  description_override?: string | null;
  send_files_enabled?: boolean;
  /** The RPC origin the admin confirmed (preview `rpc_origin`) when it differs from the card origin. */
  confirmed_rpc_origin?: string | null;
}

/** Omitted = unchanged; `description_override: null` clears it. */
export interface A2AConnectionUpdate {
  name?: string;
  card_url?: string;
  auth?: A2AAuthIn;
  selected_skill_ids?: string[];
  description_override?: string | null;
  send_files_enabled?: boolean;
  confirmed_rpc_origin?: string | null;
}

export interface A2ADiscoverRequest {
  card_url: string;
  auth?: A2AAuthIn;
  selected_skill_ids?: string[];
}

// ------------------------------------------------------------------- responses

export interface A2AConnectionListItem {
  id: number;
  name: string;
  tool_name: string;
  remote_name: string;
  card_url: string;
  last_verified_at: string | null;
  last_verification_status: string | null;
  usable: boolean;
  unusable_reason: string | null;
  send_files_enabled: boolean;
  used_by_count: number;
  /** Credential scheme of the connection (no secrets); drives the export permission rule. */
  auth_scheme: A2AAuthScheme;
}

export interface A2AConnectionDetail extends A2AConnectionListItem {
  auth: A2AAuthOut;
  description_override: string | null;
  selected_skill_ids: string[];
  preview: A2ACardPreview | null;
  rpc_url: string | null;
  rpc_origin: string | null;
  rpc_origin_differs: boolean;
  warnings: string[];
  card_fetched_at: string | null;
  last_verification_error: string | null;
}

export interface A2ADiscoverResponse {
  usable: boolean;
  unusable_reason: string | null;
  rpc_origin: string | null;
  rpc_origin_differs: boolean;
  preview: A2ACardPreview;
  warnings: string[];
}

export interface A2ATestResult {
  status: 'ok' | 'error';
  error_code: A2AErrorCode | (string & {}) | null;
  checked_at: string;
}

export interface A2ARefreshDiff {
  rpc_url_changed: boolean;
  rpc_origin_now_differs: boolean;
  removed_selected_skills: string[];
  security_changed: boolean;
  input_modes_changed: boolean;
  has_changes: boolean;
}

export interface A2ARefreshResponse {
  detail: A2AConnectionDetail;
  diff: A2ARefreshDiff;
}

export interface A2AUsageAgent {
  agent_id: number;
  name: string;
}

export interface A2AUsageResponse {
  connection_id: number;
  count: number;
  agents: A2AUsageAgent[];
}
