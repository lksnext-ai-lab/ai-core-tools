import { createRef, useEffect, useMemo, useRef, useState, type FormEvent, type RefObject } from 'react';
import { useTranslation } from 'react-i18next';
import { Zap } from 'lucide-react';
import Alert from '../ui/Alert';
import ButtonApp from '../ui/ButtonApp';
import { FormActions } from '../ui/FormActions';
import { FormCheckbox, FormField, FormSelect } from '../ui/FormField';
import { LoadingState } from '../ui/LoadingState';
import { ApiError, apiService } from '../../services/api';
import { useInputChannelFormData } from '../../hooks/useInputChannelFormData';
import { isSupportedLanguage, languageNames, supportedLanguages } from '../../i18n';
import type {
  InputChannel,
  InputChannelCreate,
  InputChannelReplyLanguage,
  InputChannelUpdate,
} from '../../types/inputChannel';
import {
  changedConfigKeys,
  fieldId,
  isReentryRequired,
  isSecretRequired,
  savingTestsConnection,
} from '../../utils/inputChannelForm';
import { API_ERROR, describeInputChannelError } from '../../utils/inputChannels';
import ConnectionTestResult from './ConnectionTestResult';
import ExposureNotice from './ExposureNotice';
import MessagingEndpointField from './MessagingEndpointField';
import UnsupportedProvider from './UnsupportedProvider';
import { getProviderUi } from './providers/registry';
import type { ProviderDraft, SecretControl } from './providers/types';

export interface InputChannelFormProps {
  readonly appId: number;
  /** The channel being edited; absent to create one. */
  readonly channel?: InputChannel;
  /** The channel was saved. After a creation the form stays open to show the endpoint URL. */
  readonly onSaved: (channel: InputChannel, mode: 'create' | 'edit') => void;
  readonly onCancel: () => void;
  /** The server says the channel changed or is gone: the caller should tell the user (`message`) and reload it. */
  readonly onStale?: (message: string) => void;
}

const IDS = { name: 'ic-name', provider: 'ic-provider', agent: 'ic-agent', language: 'ic-language' } as const;
const FIRST_FIELDS = ['name', 'provider', 'agent'] as const;

function ProviderFallback({ hasProvider }: Readonly<{ hasProvider: boolean }>) {
  const { t } = useTranslation('common');
  if (hasProvider) return <UnsupportedProvider />;
  return <Alert type="warning" polite message={t('inputChannels.form.noProviders')} />;
}

export function InputChannelForm({ appId, channel, onSaved, onCancel, onStale }: Readonly<InputChannelFormProps>) {
  const { t } = useTranslation('common');
  const data = useInputChannelFormData(appId);

  if (data.loading) return <LoadingState variant="page" message={t('inputChannels.form.loading')} />;
  if (data.failed) {
    return (
      <div className="space-y-4 p-4">
        <Alert type="error" message={t('inputChannels.form.loadFailed')} />
        <div className="flex justify-end">
          <ButtonApp label={t('close')} onClick={onCancel} variant="secondary" size="medium" />
        </div>
      </div>
    );
  }
  return (
    <InputChannelFormBody
      appId={appId}
      channel={channel}
      data={data}
      onSaved={onSaved}
      onCancel={onCancel}
      onStale={onStale}
    />
  );
}

interface BodyProps extends InputChannelFormProps {
  readonly data: ReturnType<typeof useInputChannelFormData>;
}

function InputChannelFormBody({ appId, channel, data, onSaved, onCancel, onStale }: Readonly<BodyProps>) {
  const { t, i18n } = useTranslation('common');
  const { providers, agents } = data;
  const mode = channel ? 'edit' : 'create';

  const [name, setName] = useState(channel?.name ?? '');
  // Create only offers providers this version has a form for.
  const creatable = useMemo(() => providers.filter((item) => getProviderUi(item.key) !== null), [providers]);
  const [providerKey, setProviderKey] = useState(channel?.provider_key ?? creatable[0]?.key ?? '');
  const [agentId, setAgentId] = useState(channel ? String(channel.agent_id) : '');
  const [enabled, setEnabled] = useState(channel?.enabled ?? true);
  const [language, setLanguage] = useState<InputChannelReplyLanguage>(() => {
    if (channel && isSupportedLanguage(channel.reply_language)) return channel.reply_language;
    return isSupportedLanguage(i18n.resolvedLanguage) ? i18n.resolvedLanguage : 'en';
  });
  const ui = getProviderUi(providerKey);
  const provider = providers.find((item) => item.key === providerKey) ?? null;
  const [draft, setDraft] = useState<ProviderDraft>(() => ui?.initialConfig(channel?.public_config ?? null) ?? {});
  const [replacingState, setReplacingState] = useState<Record<string, boolean>>({});

  const [errors, setErrors] = useState<Record<string, string>>({});
  const [serverError, setServerError] = useState<{ message: string; focusId?: string } | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [created, setCreated] = useState<InputChannel | null>(null);
  const [testing, setTesting] = useState(false);
  const [testStatus, setTestStatus] = useState<string | null>(null);
  const [testError, setTestError] = useState<string | null>(null);

  const testingRef = useRef(false);
  const bannerRef = useRef<HTMLDivElement>(null);
  const createdRef = useRef<HTMLDivElement>(null);

  const credentialFields = useMemo(() => provider?.config.credential_fields ?? [], [provider]);
  const boundFields = provider?.capabilities.credential_bound_fields ?? [];
  const testFields = provider?.capabilities.connection_test_fields ?? [];
  const hasStored = channel?.has_credentials ?? false;
  // One uncontrolled input per credential field: the typed values are read on submit, never kept in state.
  const secretKey = credentialFields.map((field) => field.name).join('|');
  const secretRefs = useMemo<Record<string, RefObject<HTMLInputElement | null>>>(
    () => Object.fromEntries(credentialFields.map((field) => [field.name, createRef<HTMLInputElement>()])),
    [secretKey],
  );

  const original = useMemo(
    () => (ui && channel ? ui.buildPublicConfig(ui.initialConfig(channel.public_config)) : null),
    [ui, channel],
  );
  const current = ui ? ui.buildPublicConfig(draft) : {};
  const changedKeys = original ? changedConfigKeys(original, current) : [];
  const requirement = { mode, hasStoredCredentials: hasStored, changedKeys, credentialBoundFields: boundFields } as const;
  const hasSecrets = ui !== null && credentialFields.length > 0;
  const anySecretRequired = hasSecrets && isSecretRequired(requirement);
  const reentry = hasSecrets && isReentryRequired(requirement);
  const secretsRequired: Record<string, boolean> = Object.fromEntries(
    credentialFields.map((field) => [field.name, anySecretRequired && field.required]),
  );
  const replacingOf = (name: string) => hasSecrets && (replacingState[name] === true || secretsRequired[name] === true);
  const replacingAny = credentialFields.some((field) => replacingOf(field.name));
  const testsOnSave =
    mode === 'edit' && ui !== null && savingTestsConnection(changedKeys, replacingAny, boundFields, testFields);

  useEffect(() => {
    if (!serverError) return;
    const target = serverError.focusId ? document.getElementById(serverError.focusId) : null;
    (target ?? bannerRef.current)?.focus();
  }, [serverError]);

  useEffect(() => {
    if (created) createdRef.current?.focus();
  }, [created]);

  const secrets: Record<string, SecretControl> = Object.fromEntries(
    credentialFields.map((field) => [
      field.name,
      {
        id: fieldId(`secret.${field.name}`),
        name: field.name,
        inputRef: secretRefs[field.name],
        hasStored,
        required: secretsRequired[field.name],
        reentry: reentry && secretsRequired[field.name],
        replacing: replacingOf(field.name),
        onReplacingChange: (replacing: boolean) => setReplacingState((prev) => ({ ...prev, [field.name]: replacing })),
      } satisfies SecretControl,
    ]),
  );

  function readSecrets(): Record<string, string> {
    return Object.fromEntries(credentialFields.map((field) => [field.name, secretRefs[field.name]?.current?.value ?? '']));
  }

  function clearSecrets() {
    for (const field of credentialFields) {
      const input = secretRefs[field.name]?.current;
      if (input) input.value = '';
    }
  }

  function changeProvider(next: string) {
    setProviderKey(next);
    setDraft(getProviderUi(next)?.initialConfig(null) ?? {});
    setReplacingState({});
    setErrors({});
  }

  function focusFirst(found: Record<string, string>) {
    const first = Object.keys(found)[0];
    if (!first) return;
    const id = (FIRST_FIELDS as readonly string[]).includes(first) ? IDS[first as keyof typeof IDS] : fieldId(first);
    document.getElementById(id)?.focus();
  }

  function validate(values: Record<string, string>): Record<string, string> {
    const found: Record<string, string> = {};
    if (name.trim() === '') found.name = 'inputChannels.form.validation.nameRequired';
    if (mode === 'create' && provider === null) found.provider = 'inputChannels.form.validation.providerRequired';
    if (agentId === '') found.agent = 'inputChannels.form.validation.agentRequired';
    if (ui) {
      Object.assign(found, ui.validate({ mode, draft, secrets: values, secretsRequired }));
      for (const field of credentialFields) {
        const key = `secret.${field.name}`;
        if (replacingOf(field.name) && (values[field.name] ?? '').trim() === '' && !found[key]) {
          found[key] = 'inputChannels.secret.required';
        }
      }
    }
    return found;
  }

  async function submit(values: Record<string, string>): Promise<InputChannel> {
    const base = { name: name.trim(), agent_id: Number(agentId), enabled, reply_language: language };
    // Only the secrets being replaced; on create that is every required one.
    const replaced = credentialFields.filter((field) => replacingOf(field.name));
    const credentials = replaced.length > 0 ? Object.fromEntries(replaced.map((field) => [field.name, values[field.name]])) : undefined;
    if (!channel) {
      const body: InputChannelCreate = { ...base, provider_key: providerKey, public_config: current };
      if (credentials) body.credentials = credentials;
      return apiService.createInputChannel(appId, body);
    }
    const body: InputChannelUpdate = {};
    if (base.name !== channel.name) body.name = base.name;
    if (base.agent_id !== channel.agent_id) body.agent_id = base.agent_id;
    if (base.enabled !== channel.enabled) body.enabled = base.enabled;
    if (base.reply_language !== channel.reply_language) body.reply_language = base.reply_language;
    if (ui && changedKeys.length > 0) body.public_config = current;
    if (credentials) body.credentials = credentials;
    return apiService.updateInputChannel(appId, channel.id, body);
  }

  function showFailure(err: unknown) {
    let focusId: string | undefined;
    if (err instanceof ApiError) {
      if (err.errorCode === API_ERROR.CREDENTIALS_REQUIRED && credentialFields.length > 0) {
        setReplacingState(Object.fromEntries(credentialFields.map((field) => [field.name, true])));
        focusId = fieldId(`secret.${credentialFields[0].name}`);
      } else if (err.errorCode === API_ERROR.NAME_CONFLICT) focusId = IDS.name;
      else if (err.errorCode === API_ERROR.INVALID_AGENT) focusId = IDS.agent;
    }
    const message = describeInputChannelError(err, t, t('inputChannels.form.saveFailed'));
    if (err instanceof ApiError && (err.errorCode === API_ERROR.CHANGED || err.errorCode === API_ERROR.NOT_FOUND)) {
      onStale?.(message);
    }
    setServerError({ message, focusId });
  }

  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    setServerError(null);
    // The secret is read from the input only now and never kept in React state.
    const values = readSecrets();
    const found = validate(values);
    setErrors(Object.fromEntries(Object.entries(found).map(([key, code]) => [key, t(code)])));
    if (Object.keys(found).length > 0) {
      focusFirst(found);
      return;
    }
    setSubmitting(true);
    try {
      const saved = await submit(values);
      clearSecrets();
      setReplacingState({});
      if (mode === 'create') setCreated(saved);
      onSaved(saved, mode);
    } catch (err) {
      showFailure(err);
    } finally {
      setSubmitting(false);
    }
  }

  async function handleTest() {
    if (!channel || testingRef.current) return;
    testingRef.current = true;
    setTesting(true);
    setTestStatus(null);
    setTestError(null);
    try {
      setTestStatus((await apiService.testInputChannel(appId, channel.id)).status);
    } catch (err) {
      setTestError(describeInputChannelError(err, t, t('inputChannels.testFailed')));
    } finally {
      testingRef.current = false;
      setTesting(false);
    }
  }

  const selectedAgent = agents.find((item) => String(item.id) === agentId) ?? null;
  const SetupSteps = ui?.SetupSteps;

  if (created) {
    return (
      <div className="space-y-4 px-4 pt-3 pb-4">
        <div ref={createdRef} tabIndex={-1} className="outline-none">
          <Alert
            type="success"
            title={t('inputChannels.form.created.title')}
            message={t('inputChannels.form.created.message', { name: created.name })}
          />
        </div>
        <MessagingEndpointField id="ic-created-endpoint" url={created.messaging_endpoint_url} />
        {SetupSteps && <SetupSteps endpointKnown docsPath={ui?.docsPath ?? ''} />}
        <div className="flex justify-end">
          <ButtonApp label={t('close')} onClick={onCancel} variant="primary" size="medium" />
        </div>
      </div>
    );
  }

  const agentOptions = [
    { value: '', label: t('inputChannels.form.agentPlaceholder') },
    ...agents.map((item) => ({ value: String(item.id), label: item.name })),
  ];
  if (channel && !agents.some((item) => item.id === channel.agent_id)) {
    agentOptions.push({ value: String(channel.agent_id), label: channel.agent_name ?? t('inputChannels.agentUnknown') });
  }

  return (
    <form onSubmit={handleSubmit} className="space-y-6 px-4 pt-3 pb-4" noValidate aria-busy={submitting}>
      {serverError && (
        <div ref={bannerRef} tabIndex={-1} className="rounded-lg outline-none">
          <Alert type="error" title={t('inputChannels.form.errorTitle')} message={serverError.message} />
        </div>
      )}

      {channel && <MessagingEndpointField id="ic-endpoint" url={channel.messaging_endpoint_url} />}

      <div className="space-y-4">
        <FormField
          id={IDS.name}
          label={t('inputChannels.form.name')}
          value={name}
          onChange={(e) => setName(e.target.value)}
          maxLength={255}
          required
          error={errors.name}
          helpText={t('inputChannels.form.nameHelp')}
        />

        {mode === 'create' ? (
          creatable.length > 1 && (
            <FormSelect
              id={IDS.provider}
              label={t('inputChannels.form.provider')}
              value={providerKey}
              onChange={(e) => changeProvider(e.target.value)}
              options={creatable.map((item) => ({ value: item.key, label: item.name }))}
              required
              error={errors.provider}
            />
          )
        ) : (
          <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">
            {t('inputChannels.form.providerReadOnly', { provider: channel?.provider_name ?? t('inputChannels.unsupported') })}
          </p>
        )}

        <FormSelect
          id={IDS.agent}
          label={t('inputChannels.form.agent')}
          value={agentId}
          onChange={(e) => setAgentId(e.target.value)}
          options={agentOptions}
          required
          error={errors.agent}
          helpText={agents.length === 0 ? t('inputChannels.form.noAgents') : t('inputChannels.form.agentHelp')}
        />

        <ExposureNotice
          agent={selectedAgent}
          providerName={provider?.name ?? channel?.provider_name ?? null}
          accessKey={ui?.exposureAccessKey}
        />

        <FormSelect
          id={IDS.language}
          label={t('inputChannels.form.replyLanguage')}
          value={language}
          onChange={(e) => setLanguage(e.target.value as InputChannelReplyLanguage)}
          options={supportedLanguages.map((value) => ({ value, label: languageNames[value] }))}
          helpText={t('inputChannels.form.replyLanguageHelp')}
        />

        <FormCheckbox
          id="ic-enabled"
          variant="toggle"
          label={t('inputChannels.form.enabled')}
          checked={enabled}
          onChange={(e) => setEnabled(e.target.checked)}
          helpText={t('inputChannels.form.enabledHelp')}
        />
      </div>

      <section aria-labelledby="ic-provider-section" className="space-y-4">
        <h3 id="ic-provider-section" className="text-sm font-semibold text-fg dark:text-fg-dark">
          {t('inputChannels.form.providerSection', { provider: provider?.name ?? channel?.provider_name ?? '' })}
        </h3>
        {ui ? (
          <ui.ConfigFields mode={mode} draft={draft} onChange={setDraft} errors={errors} disabled={submitting} secrets={secrets} />
        ) : (
          <ProviderFallback hasProvider={providerKey !== ''} />
        )}
        {SetupSteps && <SetupSteps endpointKnown={mode === 'edit'} docsPath={ui?.docsPath ?? ''} />}
      </section>

      {testsOnSave && <Alert type="info" polite message={t('inputChannels.form.testOnSave')} />}

      {channel && channel.provider_supported && (
        <section aria-labelledby="ic-test-section" className="space-y-2">
          <h3 id="ic-test-section" className="text-sm font-semibold text-fg dark:text-fg-dark">
            {t('inputChannels.form.testSection')}
          </h3>
          <p className="text-xs text-fg-secondary dark:text-fg-secondary-dark">{t('inputChannels.form.testHelp')}</p>
          <ButtonApp
            label={testing ? t('inputChannels.testing') : t('inputChannels.actions.test')}
            icon={<Zap className="w-4 h-4" aria-hidden="true" />}
            variant="secondary"
            size="medium"
            disabled={submitting}
            onClick={() => void handleTest()}
          />
          <ConnectionTestResult status={testStatus} error={testError} testing={testing} />
        </section>
      )}

      <FormActions
        onCancel={onCancel}
        isSubmitting={submitting}
        isEditing={mode === 'edit'}
        submitDisabled={submitting || (mode === 'create' && ui === null)}
      />
    </form>
  );
}

export default InputChannelForm;
