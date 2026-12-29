import type { TFunction } from 'i18next';
import { ApiError } from '../services/api';

/**
 * Catalogues of the input channel codes. Each is the single source of its type and is kept in step with
 * the backend by `tests/unit/input_channels/test_frontend_code_parity.py` and `inputChannelCodes.test.ts`.
 */

/** `error_code` values of the admin routes (`services/input_channels/api_errors.py`), `inputChannels.apiErrors.<CODE>`. */
export const INPUT_CHANNEL_API_ERROR_CODES = [
  'INPUT_CHANNELS_DISABLED',
  'INPUT_CHANNEL_NOT_FOUND',
  'INPUT_CHANNEL_INVALID_CONFIG',
  'INPUT_CHANNEL_INVALID_AGENT',
  'INPUT_CHANNEL_CREDENTIALS_REQUIRED',
  'INPUT_CHANNEL_UNKNOWN_PROVIDER',
  'INPUT_CHANNEL_NAME_CONFLICT',
  'INPUT_CHANNEL_IDENTITY_CONFLICT',
  'INPUT_CHANNEL_RATE_LIMITED',
  'INPUT_CHANNEL_CONNECTION_TEST_FAILED',
  'INPUT_CHANNEL_LIMIT_REACHED',
  'INPUT_CHANNEL_BUSY',
  'INPUT_CHANNEL_INTERNAL_ERROR',
  'INPUT_CHANNEL_CHANGED',
] as const;
export type InputChannelApiErrorCode = (typeof INPUT_CHANNEL_API_ERROR_CODES)[number];

/** Named access to the codes the UI reacts to (a typo no longer compiles). */
export const API_ERROR = {
  CREDENTIALS_REQUIRED: 'INPUT_CHANNEL_CREDENTIALS_REQUIRED',
  NAME_CONFLICT: 'INPUT_CHANNEL_NAME_CONFLICT',
  INVALID_AGENT: 'INPUT_CHANNEL_INVALID_AGENT',
  CHANGED: 'INPUT_CHANNEL_CHANGED',
  NOT_FOUND: 'INPUT_CHANNEL_NOT_FOUND',
} as const satisfies Record<string, InputChannelApiErrorCode>;

/** Persisted `last_error_code` values (`services/input_channels/error_codes.py`), `inputChannels.errors.<CODE>`. */
export const INPUT_CHANNEL_RUNTIME_ERROR_CODES = [
  'AUTH_REJECTED',
  'TOKEN_EXPIRED',
  'TOKEN_NOT_YET_VALID',
  'ACCESS_DENIED',
  'CREDENTIALS_REJECTED',
  'TOKEN_UNAVAILABLE',
  'REPLY_ENDPOINT_REJECTED',
  'CONVERSATION_NOT_FOUND',
  'PROVIDER_REJECTED',
  'PROVIDER_THROTTLED',
  'PROVIDER_UNAVAILABLE',
  'TIMEOUT_AFTER_SEND',
  'NETWORK_ERROR',
  'REPLY_TOO_LONG',
  'UNSUPPORTED',
  'INTERNAL_ERROR',
  'CONFIG_INVALID',
  'AGENT_ERROR',
  'SERVICE_RETIRED',
  'STEP_LIMIT_REACHED',
  'APPROVAL_REQUIRED',
  'QUOTA_EXCEEDED',
  'BILLING_FALLBACK_OWNER',
  'CONVERSATION_BUSY',
  'CONVERSATION_BUSY_TIMEOUT',
  'WORKFLOW_LOST',
  'STUCK_EVENT',
] as const;
export type InputChannelRuntimeErrorCode = (typeof INPUT_CHANNEL_RUNTIME_ERROR_CODES)[number];

/** `warning_code` values a channel can carry (non-blocking notices), `inputChannels.warnings.<CODE>`. */
export const INPUT_CHANNEL_WARNING_CODES = ['BILLING_FALLBACK_OWNER'] as const;
export type InputChannelWarningCode = (typeof INPUT_CHANNEL_WARNING_CODES)[number];

/** Statuses of `POST .../test` (lower-cased by the backend), `inputChannels.testResult.<status>`. */
export const INPUT_CHANNEL_TEST_STATUSES = [
  'ok',
  'invalid_credentials',
  'account_not_found',
  'network_error',
  'unsupported',
] as const;
export type InputChannelTestStatus = (typeof INPUT_CHANNEL_TEST_STATUSES)[number];

function includes<T extends string>(list: readonly T[], value: string | null | undefined): value is T {
  return !!value && (list as readonly string[]).includes(value);
}

export function isInputChannelApiErrorCode(code: string | undefined): code is InputChannelApiErrorCode {
  return includes(INPUT_CHANNEL_API_ERROR_CODES, code);
}

export function isRuntimeErrorCode(code: string | null | undefined): code is InputChannelRuntimeErrorCode {
  return includes(INPUT_CHANNEL_RUNTIME_ERROR_CODES, code);
}

export function isWarningCode(code: string | null | undefined): code is InputChannelWarningCode {
  return includes(INPUT_CHANNEL_WARNING_CODES, code);
}

export function isTestStatus(status: string): status is InputChannelTestStatus {
  return includes(INPUT_CHANNEL_TEST_STATUSES, status);
}

/**
 * The message of an API failure: fixed i18n text only, never the server text. Typed codes map to
 * `inputChannels.apiErrors.<CODE>`; generic validation / not-found / conflict answers to fixed keys.
 */
export function describeInputChannelError(err: unknown, t: TFunction, fallback: string): string {
  if (!(err instanceof ApiError)) return fallback;
  if (isInputChannelApiErrorCode(err.errorCode)) {
    if (err.errorCode === 'INPUT_CHANNEL_RATE_LIMITED' && err.retryAfterSeconds !== undefined) {
      return t('inputChannels.apiErrors.rateLimitedRetry', { count: err.retryAfterSeconds });
    }
    return t(`inputChannels.apiErrors.${err.errorCode}`);
  }
  if (err.errorCode === 'VALIDATION_ERROR' || err.status === 422) return t('inputChannels.genericErrors.validation');
  if (err.errorCode === 'NOT_FOUND' || err.status === 404) return t('inputChannels.genericErrors.notFound');
  if (err.errorCode === 'CONFLICT' || err.status === 409) return t('inputChannels.genericErrors.conflict');
  return fallback;
}

/** Message of a connection test answer: `inputChannels.testResult.<status>`, generic failure for an unknown one. */
export function describeTestStatus(status: string, t: TFunction): string {
  return isTestStatus(status) ? t(`inputChannels.testResult.${status}`) : t('inputChannels.testFailed');
}
