// Agent configuration constants
export const DEFAULT_AGENT_TEMPERATURE = 0.7;

// Must contain {question}: the backend formats the user message into it.
export const DEFAULT_PROMPT_TEMPLATE = '{question}';

// Mirrors the backend SYSTEM_METADATA_FIELDS: always filterable, whatever the silo's metadata definition.
export const SYSTEM_METADATA_FIELDS: readonly string[] = ['name', 'file_type', 'url', 'page'];
