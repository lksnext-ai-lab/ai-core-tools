import type { ProviderDraft, ProviderErrors, ProviderValidationInput } from '../types';

/** Same pattern as `_GUID_RE` of `backend/connectors/providers/teams_bot/config.py`. */
export const GUID_RE = /^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$/;

export const APP_TYPES = ['single_tenant', 'multi_tenant'] as const;
export type TeamsBotAppType = (typeof APP_TYPES)[number];

/** Backend `TeamsBotCredentials`: 1..512 printable ASCII characters, not blank. */
const MAX_SECRET_LENGTH = 512;
const SECRET_CHARS_RE = /^[\x20-\x7E]+$/;
/** Backend `_MAX_ALLOWED_TENANTS`. */
export const MAX_ALLOWED_TENANTS = 100;

export interface TeamsBotDraft {
  readonly app_type: TeamsBotAppType;
  readonly bot_app_id: string;
  /** '' when empty (the backend stores `null`). */
  readonly bot_tenant_id: string;
  readonly allowed_tenant_ids: readonly string[];
}

const KEY = 'inputChannels.teamsBot.validation';

function isAppType(value: unknown): value is TeamsBotAppType {
  return typeof value === 'string' && (APP_TYPES as readonly string[]).includes(value);
}

export function readTeamsBotDraft(draft: ProviderDraft): TeamsBotDraft {
  const allowed = Array.isArray(draft.allowed_tenant_ids) ? draft.allowed_tenant_ids : [];
  return {
    app_type: isAppType(draft.app_type) ? draft.app_type : 'single_tenant',
    bot_app_id: typeof draft.bot_app_id === 'string' ? draft.bot_app_id : '',
    bot_tenant_id: typeof draft.bot_tenant_id === 'string' ? draft.bot_tenant_id : '',
    allowed_tenant_ids: allowed.filter((item): item is string => typeof item === 'string'),
  };
}

const KNOWN_KEYS = ['app_type', 'bot_app_id', 'bot_tenant_id', 'allowed_tenant_ids'];

export function initialTeamsBotDraft(stored: Readonly<Record<string, unknown>> | null): ProviderDraft {
  // Unknown stored keys travel in the draft untouched so an edit never drops them.
  return stored === null
    ? { app_type: 'single_tenant', bot_app_id: '', bot_tenant_id: '', allowed_tenant_ids: [] }
    : { ...stored, ...readTeamsBotDraft(stored) };
}

const normalized = (value: string) => value.trim().toLowerCase();

/** The `public_config` the backend expects (GUIDs lower-cased like the backend stores them). */
export function buildTeamsBotPublicConfig(draft: ProviderDraft): Record<string, unknown> {
  const d = readTeamsBotDraft(draft);
  const extra = Object.fromEntries(Object.entries(draft).filter(([key]) => !KNOWN_KEYS.includes(key)));
  const tenant = normalized(d.bot_tenant_id);
  let botTenant: string | null = null;
  // Multi tenant keeps a stored tenant (the field is hidden); an empty or invalid hidden value becomes null.
  if (d.app_type === 'single_tenant') botTenant = tenant;
  else if (GUID_RE.test(tenant)) botTenant = tenant;
  return {
    ...extra,
    app_type: d.app_type,
    bot_app_id: normalized(d.bot_app_id),
    bot_tenant_id: botTenant,
    allowed_tenant_ids: d.allowed_tenant_ids.map(normalized).filter((item) => item !== ''),
  };
}

/**
 * Changes the bot tenant. The allowed tenants follow it while they are still the default (empty, or only
 * the previous bot tenant) and the new value is a valid GUID.
 */
export function withBotTenant(draft: ProviderDraft, nextTenant: string): ProviderDraft {
  const d = readTeamsBotDraft(draft);
  const previous = normalized(d.bot_tenant_id);
  const allowed = d.allowed_tenant_ids;
  const followsTenant =
    allowed.length === 0 || (allowed.length === 1 && (normalized(allowed[0]) === '' || normalized(allowed[0]) === previous));
  const next = normalized(nextTenant);
  return {
    ...draft,
    ...d,
    bot_tenant_id: nextTenant,
    allowed_tenant_ids: followsTenant ? (GUID_RE.test(next) ? [next] : []) : allowed,
  };
}

export function validateTeamsBot({ draft, secrets, secretsRequired }: ProviderValidationInput): ProviderErrors {
  const d = readTeamsBotDraft(draft);
  const errors: Record<string, string> = {};

  const appId = d.bot_app_id.trim();
  if (appId === '') errors.bot_app_id = `${KEY}.required`;
  else if (!GUID_RE.test(appId)) errors.bot_app_id = `${KEY}.guid`;

  if (d.app_type === 'single_tenant') {
    const tenant = d.bot_tenant_id.trim();
    if (tenant === '') errors.bot_tenant_id = `${KEY}.required`;
    else if (!GUID_RE.test(tenant)) errors.bot_tenant_id = `${KEY}.guid`;
  }

  const entries = d.allowed_tenant_ids.map(normalized);
  const filled = entries.filter((item) => item !== '');
  if (filled.length === 0) errors.allowed_tenant_ids = `${KEY}.allowedRequired`;
  else if (filled.length > MAX_ALLOWED_TENANTS) errors.allowed_tenant_ids = `${KEY}.allowedTooMany`;
  const seen = new Set<string>();
  entries.forEach((entry, index) => {
    if (entry === '') {
      errors[`allowed_tenant_ids.${index}`] = `${KEY}.required`;
    } else if (!GUID_RE.test(entry)) {
      errors[`allowed_tenant_ids.${index}`] = `${KEY}.guid`;
    } else if (seen.has(entry)) {
      errors[`allowed_tenant_ids.${index}`] = `${KEY}.duplicate`;
    }
    seen.add(entry);
  });

  const secret = secrets.client_secret ?? '';
  if (secret.trim() === '') {
    if (secretsRequired.client_secret) errors['secret.client_secret'] = `${KEY}.secretRequired`;
  } else if (secret.length > MAX_SECRET_LENGTH || !SECRET_CHARS_RE.test(secret)) {
    errors['secret.client_secret'] = `${KEY}.secretInvalid`;
  }
  return errors;
}
