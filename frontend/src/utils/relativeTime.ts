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
