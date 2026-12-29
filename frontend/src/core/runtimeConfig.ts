/** A missing, non-string or blank value counts as not set (Compose passes missing variables as ""). */
function setValue(value: unknown): string | undefined {
  return typeof value === 'string' && value.trim() !== '' ? value : undefined;
}

/**
 * Reads a `VITE_*` setting: the value injected at container startup
 * (`config.js`), then the build-time environment (`.env`), then the fallback.
 */
export function getRuntimeConfig(key: string, fallback: string = ''): string {
  const runtimeConfig = (globalThis as { __RUNTIME_CONFIG__?: Readonly<Record<string, unknown>> }).__RUNTIME_CONFIG__;
  return setValue(runtimeConfig?.[key]) ?? setValue(import.meta.env[key]) ?? fallback;
}
