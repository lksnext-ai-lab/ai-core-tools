/**
 * App-wide date display: `yyyy/mm/dd`, 24-hour `HH:mm` (no seconds) when a time
 * is shown. Same format in every UI language. Values are shown in the viewer's
 * local time zone unless `timeZone` is given (e.g. 'UTC' for calendar days
 * stored as 00:00 UTC).
 *
 * Use these instead of `toLocaleString` / `toLocaleDateString` /
 * `toLocaleTimeString`, which give `mm/dd/yyyy` and 12-hour times in English.
 */

export type DateInput = Date | string | number;

export interface DateFormatOptions {
  readonly timeZone?: string;
}

const INVALID = '—';
const formatters = new Map<string, Intl.DateTimeFormat>();

function formatterFor(timeZone: string | undefined): Intl.DateTimeFormat {
  const key = timeZone ?? '';
  let formatter = formatters.get(key);
  if (!formatter) {
    // Fixed locale: only the numeric parts are used, rearranged below.
    formatter = new Intl.DateTimeFormat('en-US', {
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hourCycle: 'h23',
      timeZone,
    });
    formatters.set(key, formatter);
  }
  return formatter;
}

type Parts = Record<'year' | 'month' | 'day' | 'hour' | 'minute', string>;

function partsOf(value: DateInput, options?: DateFormatOptions): Parts | null {
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return null;
  const parts = {} as Parts;
  for (const part of formatterFor(options?.timeZone).formatToParts(date)) {
    if (part.type in { year: 1, month: 1, day: 1, hour: 1, minute: 1 }) {
      parts[part.type as keyof Parts] = part.value;
    }
  }
  return parts;
}

/** `2026/11/30` ("—" for an invalid date). */
export function formatDate(value: DateInput, options?: DateFormatOptions): string {
  const p = partsOf(value, options);
  return p ? `${p.year}/${p.month}/${p.day}` : INVALID;
}

/** `2026/11/30 07:00` ("—" for an invalid date). */
export function formatDateTime(value: DateInput, options?: DateFormatOptions): string {
  const p = partsOf(value, options);
  return p ? `${p.year}/${p.month}/${p.day} ${p.hour}:${p.minute}` : INVALID;
}

/** `07:00` ("—" for an invalid date). */
export function formatTime(value: DateInput, options?: DateFormatOptions): string {
  const p = partsOf(value, options);
  return p ? `${p.hour}:${p.minute}` : INVALID;
}
