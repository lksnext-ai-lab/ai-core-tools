import { AppRole } from '../types/roles';
import type { TFunction } from 'i18next';
import { ApiError } from '../services/api';
import type {
  A2AApiKeyLocation,
  A2AAuthIn,
  A2AAuthOut,
  A2AAuthScheme,
  A2AConnectionCreate,
  A2AConnectionDetail,
  A2AConnectionUpdate,
  A2AErrorCode,
} from '../types/a2aConnection';
import { hasMinRole } from './roleUtils';

/**
 * Exporting a connection is VIEWER-level only when it carries no credentials (scheme "none");
 * any other scheme needs ADMINISTRATOR (the backend answers 403 otherwise).
 * An unknown scheme (detail not loaded yet) is treated as "not allowed" for non-admins.
 */
export function canExportConnection(role: AppRole | string, scheme: A2AAuthScheme | null | undefined): boolean {
  if (hasMinRole(role, AppRole.ADMINISTRATOR)) return true;
  return scheme === 'none';
}

/** Returns the URL only when it is an absolute http(s) URL; anything else (javascript:, data:, ...) is dropped. */
export function safeHttpUrl(value: string | null | undefined): string | null {
  if (!value) return null;
  try {
    const url = new URL(value);
    return url.protocol === 'http:' || url.protocol === 'https:' ? url.href : null;
  } catch {
    return null;
  }
}

/** Seconds-granularity relative time ("3 minutes ago") in the given locale; null for a missing/invalid date. */
export function relativeTime(
  value: string | null | undefined,
  locale: string,
  now: number = Date.now(),
): string | null {
  if (!value) return null;
  const then = new Date(value).getTime();
  if (Number.isNaN(then)) return null;
  const diffSeconds = Math.round((then - now) / 1000);
  const units: Array<[Intl.RelativeTimeFormatUnit, number]> = [
    ['day', 86400],
    ['hour', 3600],
    ['minute', 60],
  ];
  const formatter = new Intl.RelativeTimeFormat(locale, { numeric: 'auto' });
  for (const [unit, size] of units) {
    if (Math.abs(diffSeconds) >= size) return formatter.format(Math.round(diffSeconds / size), unit);
  }
  return formatter.format(Math.round(diffSeconds / 60), 'minute');
}

/** Why a connection cannot be used, as the backend reports it (`unusable_reason`). */
export const UNUSABLE_REASONS = [
  'NOT_VERIFIED',
  'MISSING_CREDENTIALS',
  'NO_SNAPSHOT',
  'NO_COMPATIBLE_BINDING',
] as const;
export type UnusableReason = (typeof UNUSABLE_REASONS)[number];

export function isUnusableReason(value: string | null): value is UnusableReason {
  return value !== null && (UNUSABLE_REASONS as readonly string[]).includes(value);
}

/** Row hints that come from a failed test/refresh and tell the admin what to do next. */
export type RowHint = 'A2A_NOT_VERIFIED' | 'A2A_RPC_ORIGIN_NOT_CONFIRMED';

export function isRowHint(code: string | null): code is RowHint {
  return code === 'A2A_NOT_VERIFIED' || code === 'A2A_RPC_ORIGIN_NOT_CONFIRMED';
}

/** What the create/edit form (opened from the settings page) is currently showing. */
export type FormTarget = { readonly mode: 'create' } | { readonly mode: 'edit'; readonly id: number };

export type A2ARowAction = 'test' | 'refresh' | 'export';

// ------------------------------------------------------------ typed error codes

/** Every `error_code` of the A2A routes; each has an `a2aErrors.<CODE>` message in every locale. */
export const A2A_ERROR_CODES = [
  'A2A_CLIENT_DISABLED',
  'A2A_CREDENTIALS_REQUIRED',
  'A2A_BLOCKED_DESTINATION',
  'A2A_INVALID_URL',
  'A2A_INVALID_CARD',
  'A2A_CARD_TOO_LARGE',
  'A2A_NO_COMPATIBLE_BINDING',
  'A2A_UNSUPPORTED_PROTOCOL_VERSION',
  'A2A_UNREACHABLE',
  'A2A_AUTH_FAILED',
  'A2A_PROTOCOL_ERROR',
  'A2A_TIMEOUT',
  'A2A_RESPONSE_TOO_LARGE',
  'A2A_CONTEXT_REJECTED',
  'A2A_HOP_LIMIT',
  'A2A_FILE_NOT_FOUND',
  'A2A_FILE_REJECTED',
  'A2A_FILES_TOO_LARGE',
  'A2A_FILE_TYPE_NOT_ACCEPTED',
  'A2A_NAME_CONFLICT',
  'A2A_CONNECTION_NOT_FOUND',
  'A2A_RPC_ORIGIN_NOT_CONFIRMED',
  'A2A_CONNECTION_CHANGED',
  'A2A_NOT_VERIFIED',
  'A2A_REMOTE_FAILED',
  'A2A_RATE_LIMITED',
] as const satisfies readonly A2AErrorCode[];

/** Compile-time check: fails to build when an `A2AErrorCode` is missing from `A2A_ERROR_CODES`. */
export type AssertAllA2AErrorCodesListed =
  Exclude<A2AErrorCode, (typeof A2A_ERROR_CODES)[number]> extends never ? true : never;

export function isA2AErrorCode(value: string | undefined): value is A2AErrorCode {
  return value !== undefined && (A2A_ERROR_CODES as readonly string[]).includes(value);
}

/** Non-blocking card findings (`WarningCode` of the backend); anything else renders a generic message. */
export const A2A_WARNING_CODES = [
  'AUTH_MISMATCH',
  'AUTH_UNSUPPORTED_SCHEME',
  'EXTENDED_CARD_UNAVAILABLE',
  'EXTENDED_CARD_SKIPPED_CROSS_ORIGIN',
  'CARD_REDIRECTED_CROSS_ORIGIN',
  'INVALID_INPUT_MODES',
] as const;
export type A2AWarningCode = (typeof A2A_WARNING_CODES)[number];

export function isA2AWarningCode(value: string): value is A2AWarningCode {
  return (A2A_WARNING_CODES as readonly string[]).includes(value);
}

// ------------------------------------------------------------ secrets on update

/** Origin of an absolute URL, or null. */
export function originOf(value: string | null | undefined): string | null {
  if (!value) return null;
  try {
    return new URL(value.trim()).origin;
  } catch {
    return null;
  }
}

/** True when the stored (masked) auth holds a secret. */
export function hasStoredSecret(auth: A2AAuthOut | null | undefined): boolean {
  if (!auth) return false;
  if (auth.scheme === 'api_key') return auth.value !== '';
  if (auth.scheme === 'bearer') return auth.token !== '';
  if (auth.scheme === 'basic') return auth.password !== '';
  return false;
}

/** The auth fields that decide whether a stored secret may stay with the connection. */
export interface AuthDraft {
  readonly scheme: A2AAuthScheme;
  readonly applyToCardFetch: boolean;
  readonly location: A2AApiKeyLocation;
  /** The API key's header/query name, named as in the form draft (not ``name``: that is the connection's name). */
  readonly apiKeyName: string;
  readonly username: string;
}

export type ReentryReason = 'cardOrigin' | 'rpcOrigin' | 'scheme' | 'cardFetch' | 'apiKeyTarget' | 'basicUsername';

/**
 * Why the secrets must be typed again before saving (mirrors the backend rule: a stored secret never moves
 * to another target). Empty when nothing is stored, or when the new scheme carries no secret.
 */
export function reentryReasons(
  original: A2AAuthOut | null | undefined,
  draft: AuthDraft,
  target: { readonly cardOriginChanged: boolean; readonly rpcOriginChanged: boolean },
): ReentryReason[] {
  if (!original || draft.scheme === 'none') return [];
  const reasons: ReentryReason[] = [];
  // A new scheme always needs its own secret; the other rules only matter when a secret is stored.
  if (original.scheme !== draft.scheme) reasons.push('scheme');
  if (!hasStoredSecret(original)) return reasons;
  if (target.cardOriginChanged) reasons.push('cardOrigin');
  if (target.rpcOriginChanged) reasons.push('rpcOrigin');
  if (original.scheme === draft.scheme) {
    if (original.apply_to_card_fetch !== draft.applyToCardFetch) reasons.push('cardFetch');
    if (
      original.scheme === 'api_key' &&
      (original.name !== draft.apiKeyName.trim() || original.location !== draft.location)
    ) {
      reasons.push('apiKeyTarget');
    }
    if (original.scheme === 'basic' && original.username !== draft.username.trim()) reasons.push('basicUsername');
  }
  return reasons;
}

/** Display text of a secret input: the typed value, else the stored mask (unless a re-entry is required). */
export function secretDisplay(value: string, touched: boolean, mask: string, reentryRequired: boolean): string {
  if (touched) return value;
  return reentryRequired ? '' : mask;
}

/**
 * The text of a secret input after a change event. While the stored mask is shown (untouched), typing
 * replaces it: whatever the user kept of the mask is dropped.
 */
export function nextSecretValue(typed: string, touched: boolean, mask: string): string {
  if (touched || mask === '') return typed;
  if (typed.startsWith(mask)) return typed.slice(mask.length);
  if (mask.startsWith(typed)) return '';
  return typed;
}

// ------------------------------------------------------------------ form draft

export interface SecretDraft {
  readonly value: string;
  /** The user typed in (or cleared) the field: the value is sent. Untouched = the stored secret is kept. */
  readonly touched: boolean;
}

export const UNTOUCHED_SECRET: SecretDraft = { value: '', touched: false };

/** Everything the user can edit in the connection form (secrets are never pre-filled with real values). */
export interface A2AConnectionDraft {
  readonly name: string;
  readonly cardUrl: string;
  readonly scheme: A2AAuthScheme;
  readonly applyToCardFetch: boolean;
  readonly location: A2AApiKeyLocation;
  readonly apiKeyName: string;
  readonly username: string;
  readonly apiKeyValue: SecretDraft;
  readonly token: SecretDraft;
  readonly password: SecretDraft;
  readonly selectedSkills: readonly string[];
  readonly descriptionOverride: string;
  readonly sendFiles: boolean;
}

export type SecretField = 'apiKeyValue' | 'token' | 'password';

/** The secret input of each scheme. */
export const SECRET_FIELD: Record<A2AAuthScheme, SecretField | null> = {
  none: null,
  api_key: 'apiKeyValue',
  bearer: 'token',
  basic: 'password',
};

export function draftFromDetail(detail: A2AConnectionDetail | null): A2AConnectionDraft {
  const auth = detail?.auth;
  return {
    name: detail?.name ?? '',
    cardUrl: detail?.card_url ?? '',
    scheme: auth?.scheme ?? 'none',
    applyToCardFetch: auth?.apply_to_card_fetch ?? false,
    location: auth?.scheme === 'api_key' ? auth.location : 'header',
    apiKeyName: auth?.scheme === 'api_key' ? auth.name : '',
    username: auth?.scheme === 'basic' ? auth.username : '',
    apiKeyValue: UNTOUCHED_SECRET,
    token: UNTOUCHED_SECRET,
    password: UNTOUCHED_SECRET,
    selectedSkills: detail?.selected_skill_ids ?? [],
    descriptionOverride: detail?.description_override ?? '',
    sendFiles: detail?.send_files_enabled ?? false,
  };
}

/**
 * Identifies what a discovery was run for. Raw secrets are never part of it, only whether each one was
 * touched, so typing more characters does not make the preview stale.
 */
export function discoveryKey(d: A2AConnectionDraft): string {
  return JSON.stringify([
    d.cardUrl.trim(),
    d.scheme,
    d.applyToCardFetch,
    d.location,
    d.apiKeyName.trim(),
    d.username.trim(),
    d.apiKeyValue.touched,
    d.token.touched,
    d.password.touched,
  ]);
}

function secretOut(secret: SecretDraft): string | undefined {
  return secret.touched ? secret.value : undefined;
}

/** The `auth` request body. An untouched secret is omitted, which keeps the stored one. */
export function buildAuth(d: A2AConnectionDraft): A2AAuthIn {
  switch (d.scheme) {
    case 'api_key':
      return {
        scheme: 'api_key',
        apply_to_card_fetch: d.applyToCardFetch,
        location: d.location,
        name: d.apiKeyName.trim(),
        value: secretOut(d.apiKeyValue),
      };
    case 'bearer':
      return { scheme: 'bearer', apply_to_card_fetch: d.applyToCardFetch, token: secretOut(d.token) };
    case 'basic':
      return {
        scheme: 'basic',
        apply_to_card_fetch: d.applyToCardFetch,
        username: d.username.trim(),
        password: secretOut(d.password),
      };
    default:
      return { scheme: 'none', apply_to_card_fetch: false };
  }
}

/** True when the auth the draft would send differs from the stored one (or carries a typed/cleared secret). */
export function authChanged(stored: A2AAuthOut | null | undefined, d: A2AConnectionDraft): boolean {
  if (!stored || stored.scheme !== d.scheme) return true;
  if (stored.scheme === 'none') return false;
  if (stored.apply_to_card_fetch !== d.applyToCardFetch) return true;
  if (stored.scheme === 'api_key') {
    return stored.name !== d.apiKeyName.trim() || stored.location !== d.location || d.apiKeyValue.touched;
  }
  if (stored.scheme === 'bearer') return d.token.touched;
  return stored.username !== d.username.trim() || d.password.touched;
}

export function buildCreatePayload(d: A2AConnectionDraft, confirmedOrigin: string | null): A2AConnectionCreate {
  const body: A2AConnectionCreate = {
    name: d.name.trim(),
    card_url: d.cardUrl.trim(),
    auth: buildAuth(d),
    selected_skill_ids: [...d.selectedSkills],
    description_override: d.descriptionOverride.trim() || null,
    send_files_enabled: d.sendFiles,
  };
  if (confirmedOrigin) body.confirmed_rpc_origin = confirmedOrigin;
  return body;
}

function sameSet(a: readonly string[], b: readonly string[]): boolean {
  const byText = (x: string, y: string) => x.localeCompare(y);
  return a.length === b.length && [...a].sort(byText).join('\u0000') === [...b].sort(byText).join('\u0000');
}

/** Only the fields that changed: an omitted field keeps its stored value on the backend. */
export function buildUpdatePayload(
  detail: A2AConnectionDetail,
  d: A2AConnectionDraft,
  opts: { readonly cardUrlChanged: boolean; readonly confirmedOrigin: string | null },
): A2AConnectionUpdate {
  const body: A2AConnectionUpdate = {};
  if (d.name.trim() !== detail.name) body.name = d.name.trim();
  if (opts.cardUrlChanged) body.card_url = d.cardUrl.trim();
  if (authChanged(detail.auth, d)) body.auth = buildAuth(d);
  if (!sameSet(d.selectedSkills, detail.selected_skill_ids)) body.selected_skill_ids = [...d.selectedSkills];
  if (d.descriptionOverride.trim() !== (detail.description_override ?? '')) {
    body.description_override = d.descriptionOverride.trim() || null;
  }
  if (d.sendFiles !== detail.send_files_enabled) body.send_files_enabled = d.sendFiles;
  if (opts.confirmedOrigin) body.confirmed_rpc_origin = opts.confirmedOrigin;
  return body;
}

export type FocusKey =
  'name' | 'cardUrl' | 'discover' | 'apiKeyName' | 'apiKeyValue' | 'token' | 'username' | 'password' | 'confirm';

/** Order in which invalid fields receive focus. */
export const FOCUS_ORDER: readonly FocusKey[] = [
  'name',
  'cardUrl',
  'discover',
  'apiKeyName',
  'apiKeyValue',
  'token',
  'username',
  'password',
  'confirm',
];

export type ValidationCode =
  | 'nameRequired'
  | 'cardUrlRequired'
  | 'cardUrlInvalid'
  | 'apiKeyNameRequired'
  | 'usernameRequired'
  | 'secretRequired'
  | 'discoverRequired'
  | 'confirmRequired';

export function validateDraft(
  d: A2AConnectionDraft,
  ctx: {
    readonly secretRequired: boolean;
    readonly needsDiscover: boolean;
    readonly live: boolean;
    readonly confirmPending: boolean;
  },
): Partial<Record<FocusKey, ValidationCode>> {
  const errors: Partial<Record<FocusKey, ValidationCode>> = {};
  if (!d.name.trim()) errors.name = 'nameRequired';
  if (!d.cardUrl.trim()) errors.cardUrl = 'cardUrlRequired';
  else if (!safeHttpUrl(d.cardUrl.trim())) errors.cardUrl = 'cardUrlInvalid';
  if (d.scheme === 'api_key' && !d.apiKeyName.trim()) errors.apiKeyName = 'apiKeyNameRequired';
  if (d.scheme === 'basic' && !d.username.trim()) errors.username = 'usernameRequired';
  const secretField = SECRET_FIELD[d.scheme];
  if (ctx.secretRequired && secretField) {
    const secret = d[secretField];
    if (!secret.touched || secret.value === '') errors[secretField] = 'secretRequired';
  }
  if (!errors.cardUrl && ctx.needsDiscover && !ctx.live) errors.discover = 'discoverRequired';
  if (ctx.confirmPending) errors.confirm = 'confirmRequired';
  return errors;
}

// ---------------------------------------------------------------- error messages

/**
 * The message of an API failure: fixed i18n text only, never the server text. Typed A2A codes map to
 * `a2aErrors.<CODE>`; generic validation / not-found / conflict answers map to fixed keys.
 */
export function describeA2AError(err: unknown, t: TFunction, fallback: string): string {
  if (!(err instanceof ApiError)) return fallback;
  if (isA2AErrorCode(err.errorCode)) {
    if (err.errorCode === 'A2A_RATE_LIMITED' && err.retryAfterSeconds !== undefined) {
      return t('a2aConnectionForm.errors.rateLimitedRetry', { count: err.retryAfterSeconds });
    }
    return t(`a2aErrors.${err.errorCode}`);
  }
  if (err.errorCode === 'VALIDATION_ERROR' || err.status === 422) return t('a2aConnectionForm.errors.validation');
  if (err.errorCode === 'NOT_FOUND' || err.status === 404) return t('a2aConnectionForm.errors.notFound');
  if (err.errorCode === 'CONFLICT' || err.status === 409) return t('a2aConnectionForm.errors.conflict');
  return fallback;
}

// ------------------------------------------------------------ agent <-> connection links

/** Same set of ids, whatever the order. */
export function sameIdSet(a: readonly number[], b: readonly number[]): boolean {
  if (a.length !== b.length) return false;
  const set = new Set(a);
  return set.size === new Set(b).size && b.every((id) => set.has(id));
}

/**
 * Save payload fragment for the agent's linked connections. The backend treats an omitted
 * `a2a_connection_ids` as "unchanged", so it is only sent when the user changed the selection.
 * Both sides should already be pruned to the connections that exist (the card reports them once
 * loaded), so a changed selection never re-sends a stale id.
 */
export function a2aLinkPayload(
  original: readonly number[],
  current: readonly number[],
): { a2a_connection_ids?: number[] } {
  return sameIdSet(original, current) ? {} : { a2a_connection_ids: [...current] };
}

/** Typed errors of saving the links (`a2aErrors.<code>`); null for any other failure. */
export function a2aLinkErrorKey(err: unknown): 'a2aErrors.A2A_CONNECTION_NOT_FOUND' | 'a2aErrors.A2A_LINK_CONFLICT' | null {
  if (!(err instanceof ApiError)) return null;
  if (err.errorCode === 'A2A_CONNECTION_NOT_FOUND') return 'a2aErrors.A2A_CONNECTION_NOT_FOUND';
  if (err.errorCode === 'A2A_LINK_CONFLICT') return 'a2aErrors.A2A_LINK_CONFLICT';
  return null;
}
