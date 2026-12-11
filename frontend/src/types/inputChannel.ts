/**
 * Input channels (inbound messaging). Mirrors `backend/schemas/input_channel_schemas.py`,
 * `backend/services/input_channels/api_errors.py` and `backend/services/input_channels/error_codes.py`.
 * Credentials exist only on input types: they are never returned.
 */

// The catalogues of error, warning and test status codes live in `utils/inputChannels.ts`.

export type InputChannelReplyLanguage = 'en' | 'es' | 'eu';

export interface InputChannel {
  readonly id: number;
  readonly public_id: string;
  readonly name: string;
  readonly provider_key: string;
  readonly provider_name: string | null;
  readonly provider_supported: boolean;
  readonly agent_id: number;
  readonly agent_name: string | null;
  readonly enabled: boolean;
  readonly reply_language: string;
  readonly public_config: Record<string, unknown>;
  readonly has_credentials: boolean;
  /** `null` when the server has no public base URL configured. */
  readonly messaging_endpoint_url: string | null;
  readonly last_event_at: string | null;
  readonly last_reply_at: string | null;
  readonly last_error_code: string | null;
  readonly last_error_at: string | null;
  readonly warning_code: string | null;
  readonly created_at: string;
  readonly updated_at: string;
}

export interface InputChannelListResponse {
  readonly enabled: boolean;
  readonly processing_available: boolean;
  readonly items: InputChannel[];
}

export interface InputChannelProviderCapabilities {
  readonly typing_indicator: boolean;
  readonly max_reply_chars: number;
  readonly reply_format: string;
  readonly mention_required_in_shared: boolean;
  readonly credential_bound_fields: string[];
  readonly connection_test_fields: string[];
}

export interface InputChannelCredentialField {
  readonly name: string;
  readonly required: boolean;
}

export interface InputChannelProvider {
  readonly key: string;
  readonly name: string;
  readonly capabilities: InputChannelProviderCapabilities;
  readonly config: {
    readonly public_config_schema: Record<string, unknown>;
    readonly credential_fields: InputChannelCredentialField[];
  };
}

export interface InputChannelAgentOption {
  readonly id: number;
  readonly name: string;
  /** `rag`, `mcp`, `a2a`, `code_interpreter`, `agent_tools`. */
  readonly tool_kinds: string[];
}

export interface InputChannelCreate {
  name: string;
  provider_key: string;
  agent_id: number;
  enabled?: boolean;
  reply_language?: InputChannelReplyLanguage;
  public_config?: Record<string, unknown>;
  credentials?: Record<string, string> | null;
}

/** Omitted fields are kept. `credentials` omitted keeps the stored secrets; present replaces them. */
export interface InputChannelUpdate {
  name?: string;
  agent_id?: number;
  enabled?: boolean;
  reply_language?: InputChannelReplyLanguage;
  public_config?: Record<string, unknown>;
  credentials?: Record<string, string | null> | null;
}

/** Row action in flight on the list page. */
export type InputChannelRowAction = 'toggle' | 'test';

export interface InputChannelBusyState {
  readonly id: number;
  readonly action: InputChannelRowAction;
}

export interface InputChannelTestResult {
  readonly status: string;
}
