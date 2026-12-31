/** An uploaded file that the server stored under another name, so it did not overwrite an existing one. */
export interface RenamedFile {
  readonly original: string;
  readonly stored: string;
}

/** Above this size the server may shorten the stem so the name (suffix included) fits in 200 bytes. */
const SHORTENED_NAME_BYTES = 190;

/** Whether ``stored`` is ``name`` itself or ``name`` with the server's numeric suffix (``report-2.pdf``). */
function couldBeStoredAs(name: string, stored: string): boolean {
  if (name === stored) return true;
  const dot = name.lastIndexOf('.');
  const extension = dot > 0 ? name.slice(dot) : '';
  if (!stored.endsWith(extension)) return false;
  const stem = name.slice(0, name.length - extension.length);
  const storedStem = stored.slice(0, stored.length - extension.length);
  const shortened = new TextEncoder().encode(name).length > SHORTENED_NAME_BYTES;
  const matches = (candidate: string) => candidate === stem || (shortened && stem.startsWith(candidate));
  return matches(storedStem) || matches(storedStem.replace(/-\d+$/, ''));
}

function countByName(names: readonly string[]): Map<string, number> {
  const counts = new Map<string, number>();
  names.forEach(name => counts.set(name, (counts.get(name) ?? 0) + 1));
  return counts;
}

/**
 * Pairs the sent files with the stored ones and returns those whose name changed. The upload response
 * keeps the sending order in ``storedNames`` and leaves the failed files out of it (``failedNames``).
 */
export function findRenamedFiles(
  sentNames: readonly string[],
  storedNames: readonly string[],
  failedNames: readonly string[] = [],
): RenamedFile[] {
  const unsent = countByName(sentNames);
  const failures = countByName(failedNames);
  const renamed: RenamedFile[] = [];
  let next = 0;
  for (const name of sentNames) {
    const left = unsent.get(name) ?? 0;
    unsent.set(name, left - 1);
    const failed = failures.get(name) ?? 0;
    const stored = storedNames[next];
    if (failed >= left || stored === undefined || !couldBeStoredAs(name, stored)) {
      if (failed > 0) failures.set(name, failed - 1);
      continue;
    }
    next += 1;
    if (stored !== name) renamed.push({ original: name, stored });
  }
  return renamed;
}
