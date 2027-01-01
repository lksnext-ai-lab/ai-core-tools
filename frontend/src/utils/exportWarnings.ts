/** The warnings of an export file: what it left out. They are only inside the downloaded file. */
export async function readExportWarnings(file: Blob): Promise<string[]> {
  try {
    const content: unknown = JSON.parse(await file.text());
    const warnings = (content as { warnings?: unknown } | null)?.warnings;
    return Array.isArray(warnings) ? warnings.filter((item): item is string => typeof item === 'string') : [];
  } catch {
    // The download already happened: an unreadable file must not turn it into an error.
    return [];
  }
}
