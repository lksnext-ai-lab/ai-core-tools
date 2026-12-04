import { AppRole } from '../types/roles';
import type { A2AAuthScheme } from '../types/a2aConnection';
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
