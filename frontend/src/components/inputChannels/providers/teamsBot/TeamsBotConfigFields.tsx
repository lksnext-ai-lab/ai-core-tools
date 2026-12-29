import { useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { Plus, X } from 'lucide-react';
import ButtonApp from '../../../ui/ButtonApp';
import { FormField, FormSelect } from '../../../ui/FormField';
import { fieldId } from '../../../../utils/inputChannelForm';
import { WriteOnlySecretField } from '../../WriteOnlySecretField';
import type { ProviderConfigFieldsProps } from '../types';
import { APP_TYPES, MAX_ALLOWED_TENANTS, readTeamsBotDraft, withBotTenant, type TeamsBotAppType } from './teamsBotValidation';

const ADD_BUTTON = 'add-button';
const GUID_PLACEHOLDER = '00000000-0000-0000-0000-000000000000';

/** Teams bot section of the channel form. Everything the user types is provider data kept in the form draft. */
export function TeamsBotConfigFields({ mode, draft, onChange, errors, disabled, secrets }: Readonly<ProviderConfigFieldsProps>) {
  const { t } = useTranslation('common');
  const d = readTeamsBotDraft(draft);
  const pendingFocus = useRef<string | null>(null);
  const addRef = useRef<HTMLButtonElement>(null);
  const prefix = 'inputChannels.teamsBot.fields';

  useEffect(() => {
    if (pendingFocus.current === ADD_BUTTON) addRef.current?.focus();
    else if (pendingFocus.current) document.getElementById(pendingFocus.current)?.focus();
    pendingFocus.current = null;
  });

  const patch = (next: Partial<ReturnType<typeof readTeamsBotDraft>>) => onChange({ ...draft, ...d, ...next });
  const secret = secrets.client_secret;
  const setTenant = (index: number, value: string) =>
    patch({ allowed_tenant_ids: d.allowed_tenant_ids.map((item, i) => (i === index ? value : item)) });

  return (
    <div className="space-y-4">
      <FormSelect
        id={fieldId('app_type')}
        label={t(`${prefix}.appType`)}
        value={d.app_type}
        onChange={(e) => patch({ app_type: e.target.value as TeamsBotAppType })}
        options={APP_TYPES.map((value) => ({ value, label: t(`inputChannels.teamsBot.appTypes.${value}`) }))}
        disabled={disabled}
        required
        helpText={t(`inputChannels.teamsBot.appTypeHelp.${d.app_type}`)}
      />

      <FormField
        id={fieldId('bot_app_id')}
        label={t(`${prefix}.botAppId`)}
        value={d.bot_app_id}
        onChange={(e) => patch({ bot_app_id: e.target.value })}
        placeholder={GUID_PLACEHOLDER}
        autoComplete="off"
        disabled={disabled}
        required
        error={errors.bot_app_id}
        helpText={t(`${prefix}.botAppIdHelp`)}
      />

      {d.app_type === 'single_tenant' && (
        <FormField
          id={fieldId('bot_tenant_id')}
          label={t(`${prefix}.botTenantId`)}
          value={d.bot_tenant_id}
          onChange={(e) => onChange(withBotTenant(draft, e.target.value))}
          placeholder={GUID_PLACEHOLDER}
          autoComplete="off"
          disabled={disabled}
          required
          error={errors.bot_tenant_id}
          helpText={t(`${prefix}.botTenantIdHelp`)}
        />
      )}

      <fieldset
        id={fieldId('allowed_tenant_ids')}
        tabIndex={-1}
        className="space-y-2 outline-none"
        aria-describedby={errors.allowed_tenant_ids ? `${fieldId('allowed_tenant_ids')}-error` : `${fieldId('allowed_tenant_ids')}-help`}
      >
        <legend className="text-sm font-medium text-fg dark:text-fg-dark">
          {t(`${prefix}.allowedTenants`)}
          <span className="text-error dark:text-error-dark ml-1" aria-hidden="true">
            *
          </span>
        </legend>
        <p id={`${fieldId('allowed_tenant_ids')}-help`} className="text-xs text-fg-secondary dark:text-fg-secondary-dark">
          {t(`${prefix}.allowedTenantsHelp`)}
        </p>
        {d.allowed_tenant_ids.map((tenant, index) => (
          <div key={index} className="flex items-start gap-2">
            <FormField
              className="flex-1"
              id={fieldId(`allowed_tenant_ids.${index}`)}
              label={t(`${prefix}.allowedTenantN`, { index: index + 1 })}
              labelClassName="sr-only"
              value={tenant}
              onChange={(e) => setTenant(index, e.target.value)}
              placeholder={GUID_PLACEHOLDER}
              autoComplete="off"
              disabled={disabled}
              error={errors[`allowed_tenant_ids.${index}`]}
            />
            <ButtonApp
              label=""
              ariaLabel={t(`${prefix}.removeTenant`, { index: index + 1 })}
              icon={<X className="w-4 h-4" aria-hidden="true" />}
              variant="muted"
              size="control"
              disabled={disabled}
              onClick={() => {
                pendingFocus.current = ADD_BUTTON;
                patch({ allowed_tenant_ids: d.allowed_tenant_ids.filter((_, i) => i !== index) });
              }}
            />
          </div>
        ))}
        {errors.allowed_tenant_ids && (
          <p id={`${fieldId('allowed_tenant_ids')}-error`} className="text-xs text-error dark:text-error-dark">
            {errors.allowed_tenant_ids}
          </p>
        )}
        <ButtonApp
          ref={addRef}
          label={t(`${prefix}.addTenant`)}
          icon={<Plus className="w-4 h-4" aria-hidden="true" />}
          variant="secondary"
          size="small"
          disabled={disabled || d.allowed_tenant_ids.length >= MAX_ALLOWED_TENANTS}
          onClick={() => {
            pendingFocus.current = fieldId(`allowed_tenant_ids.${d.allowed_tenant_ids.length}`);
            patch({ allowed_tenant_ids: [...d.allowed_tenant_ids, ''] });
          }}
        />
      </fieldset>

      {secret && (
        <WriteOnlySecretField
          label={t(`${prefix}.clientSecret`)}
          secret={secret}
          error={errors['secret.client_secret']}
          disabled={disabled}
          helpText={mode === 'create' ? t(`${prefix}.clientSecretHelp`) : undefined}
        />
      )}
    </div>
  );
}

export default TeamsBotConfigFields;
