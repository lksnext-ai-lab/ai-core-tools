/** Provider-neutral helpers of the input channel form (change detection, secret requirement, field ids). */

/** DOM id of a form field (`allowed.2` -> `ic-field-allowed-2`). */
export function fieldId(name: string): string {
  return `ic-field-${name.replaceAll('.', '-')}`;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** Structural equality of JSON values (key order does not matter). */
export function sameJson(a: unknown, b: unknown): boolean {
  if (Array.isArray(a) || Array.isArray(b)) {
    return Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((item, i) => sameJson(item, b[i]));
  }
  if (isRecord(a) && isRecord(b)) {
    const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
    return [...keys].every((key) => sameJson(a[key], b[key]));
  }
  return a === b;
}

/** Keys of `public_config` whose value differs between the stored and the edited configuration. */
export function changedConfigKeys(original: Readonly<Record<string, unknown>>, current: Readonly<Record<string, unknown>>): string[] {
  const keys = new Set([...Object.keys(original), ...Object.keys(current)]);
  return [...keys].filter((key) => !sameJson(original[key], current[key]));
}

export interface SecretRequirementInput {
  readonly mode: 'create' | 'edit';
  readonly hasStoredCredentials: boolean;
  readonly changedKeys: readonly string[];
  /** `credential_bound_fields` of the provider (`GET input-channel-providers`). */
  readonly credentialBoundFields: readonly string[];
}

/** True when the credentials must be typed to save: on create, when none are stored, or a bound field changed. */
export function isSecretRequired({ mode, hasStoredCredentials, changedKeys, credentialBoundFields }: SecretRequirementInput): boolean {
  if (mode === 'create' || !hasStoredCredentials) return true;
  return credentialBoundFields.some((key) => changedKeys.includes(key));
}

/** True when a field bound to the credentials changed on an existing channel with stored credentials. */
export function isReentryRequired({ mode, hasStoredCredentials, changedKeys, credentialBoundFields }: SecretRequirementInput): boolean {
  return mode === 'edit' && hasStoredCredentials && credentialBoundFields.some((key) => changedKeys.includes(key));
}

/** True when saving makes the server test the connection (new secret or a field that needs a re-test). */
export function savingTestsConnection(
  changedKeys: readonly string[],
  replacingSecret: boolean,
  credentialBoundFields: readonly string[],
  connectionTestFields: readonly string[],
): boolean {
  return (
    replacingSecret ||
    changedKeys.some((key) => credentialBoundFields.includes(key) || connectionTestFields.includes(key))
  );
}
