import { useTranslation } from 'react-i18next';
import Alert from '../ui/Alert';
import { FormCheckbox, FormField, FormSelect } from '../ui/FormField';
import { A2ASecretField } from './A2ASecretField';
import type { A2AApiKeyLocation, A2AAuthOut, A2AAuthScheme } from '../../types/a2aConnection';
import type { A2AConnectionDraft, FocusKey, ReentryReason, SecretDraft } from '../../utils/a2aConnections';

const SCHEMES: readonly A2AAuthScheme[] = ['none', 'api_key', 'bearer', 'basic'];
const LOCATIONS: readonly A2AApiKeyLocation[] = ['header', 'query'];

export interface A2AAuthSectionProps {
  readonly draft: A2AConnectionDraft;
  readonly storedAuth: A2AAuthOut | null;
  readonly isEditing: boolean;
  readonly reasons: readonly ReentryReason[];
  readonly secretRequired: boolean;
  readonly errors: Partial<Record<FocusKey, string>>;
  readonly onChange: (changes: Partial<A2AConnectionDraft>) => void;
}

/** The stored mask of a secret, only while the scheme still matches the stored one. */
function storedMask(auth: A2AAuthOut | null, scheme: A2AAuthScheme): string {
  if (auth?.scheme !== scheme) return '';
  if (auth.scheme === 'api_key') return auth.value;
  if (auth.scheme === 'bearer') return auth.token;
  if (auth.scheme === 'basic') return auth.password;
  return '';
}

export function A2AAuthSection({
  draft,
  storedAuth,
  isEditing,
  reasons,
  secretRequired,
  errors,
  onChange,
}: Readonly<A2AAuthSectionProps>) {
  const { t } = useTranslation('common');
  const f = 'a2aConnectionForm.auth';
  const mask = storedMask(storedAuth, draft.scheme);
  const secretProps = (
    id: string,
    label: string,
    state: SecretDraft,
    key: FocusKey,
    set: (s: SecretDraft) => void,
  ) => ({
    id,
    label,
    state,
    mask,
    required: secretRequired,
    error: errors[key],
    onChange: set,
  });

  return (
    <fieldset className="space-y-4">
      <legend className="text-sm font-semibold text-fg dark:text-fg-dark mb-2">{t(`${f}.legend`)}</legend>
      <FormSelect
        id="a2a-auth-scheme"
        label={t(`${f}.scheme`)}
        value={draft.scheme}
        onChange={(e) => onChange({ scheme: e.target.value as A2AAuthScheme })}
        options={SCHEMES.map((value) => ({ value, label: t(`${f}.schemes.${value}`) }))}
      />

      {reasons.length > 0 && (
        <Alert
          type="warning"
          polite
          title={t(`${f}.reentryTitle`)}
          message={
            <div className="space-y-1">
              <p>{t(`${f}.reentryMessage`)}</p>
              <ul className="list-disc list-inside">
                {reasons.map((reason) => (
                  <li key={reason}>{t(`${f}.reentryReasons.${reason}`)}</li>
                ))}
              </ul>
            </div>
          }
        />
      )}

      {draft.scheme === 'api_key' && (
        <>
          <FormSelect
            id="a2a-api-key-location"
            label={t(`${f}.location`)}
            value={draft.location}
            onChange={(e) => onChange({ location: e.target.value as A2AApiKeyLocation })}
            options={LOCATIONS.map((value) => ({ value, label: t(`${f}.locations.${value}`) }))}
          />
          <FormField
            id="a2a-api-key-name"
            label={t(`${f}.apiKeyName`)}
            value={draft.apiKeyName}
            onChange={(e) => onChange({ apiKeyName: e.target.value })}
            required
            error={errors.apiKeyName}
            placeholder="X-API-Key"
          />
          <A2ASecretField
            {...secretProps('a2a-api-key-value', t(`${f}.apiKeyValue`), draft.apiKeyValue, 'apiKeyValue', (s) =>
              onChange({ apiKeyValue: s }),
            )}
          />
        </>
      )}
      {draft.scheme === 'bearer' && (
        <A2ASecretField
          {...secretProps('a2a-token', t(`${f}.token`), draft.token, 'token', (s) => onChange({ token: s }))}
        />
      )}
      {draft.scheme === 'basic' && (
        <>
          <FormField
            id="a2a-username"
            label={t(`${f}.username`)}
            value={draft.username}
            onChange={(e) => onChange({ username: e.target.value })}
            autoComplete="off"
            required
            error={errors.username}
          />
          <A2ASecretField
            {...secretProps('a2a-password', t(`${f}.password`), draft.password, 'password', (s) =>
              onChange({ password: s }),
            )}
          />
        </>
      )}
      {draft.scheme !== 'none' && (
        <>
          <FormCheckbox
            id="a2a-apply-card-fetch"
            label={t(`${f}.applyToCardFetch`)}
            checked={draft.applyToCardFetch}
            onChange={(e) => onChange({ applyToCardFetch: e.target.checked })}
            helpText={t(`${f}.applyToCardFetchHelp`)}
          />
          {isEditing && (
            <p className="text-xs text-fg-secondary dark:text-fg-secondary-dark">{t(`${f}.discoverNote`)}</p>
          )}
        </>
      )}
    </fieldset>
  );
}

export default A2AAuthSection;
