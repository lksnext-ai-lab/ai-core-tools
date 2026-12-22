import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { apiService, type AIService } from '../../services/api';
import { ServiceOptionStatus, serviceStatusId } from '../ui/ServiceOptionStatus';
import type { Middleware, MiddlewarePayload, MiddlewareType } from '../../core/types';
import { MIDDLEWARE_TYPES } from '../../constants/middlewares';
import { selectableServiceOptions, serviceOptionLabel } from '../../utils/serviceLifecycle';
import FormActions from '../ui/FormActions';
import { ButtonCard } from '../ui/ButtonCard';
import { FormField, FormSelect, FormTextArea } from '../ui/FormField';
import CardApp from '../ui/CardApp';
import Alert from '../ui/Alert';
import Table from '../ui/Table';
import ToolPicker from './ToolPicker';
import ToolAuthorizationFields, { type RevealRequest } from './ToolAuthorizationFields';
import {
  draftFromConfig,
  draftToConfig,
  locateServerError,
  newToolAuthDraft,
  ruleErrors,
  type ToolAuthDraft,
} from '../../utils/toolAuthorization';

// Limits mirror backend/schemas/middleware_schemas.py so errors show before saving.
const PII_TYPES = ['email', 'credit_card', 'ip', 'mac_address', 'url'] as const;

const PII_STRATEGIES = [
  'redact',
  'mask',
  'hash',
  'block',
] as const;

const GUARDRAIL_RULES = [
  { group: 'input', key: 'block_malicious_prompts' },
  { group: 'input', key: 'block_jailbreak' },
  { group: 'output', key: 'prevent_pii_leakage' },
  { group: 'output', key: 'block_toxic_biased' },
  { group: 'output', key: 'enforce_business_facts' },
] as const;

const DECISIONS = ['approve', 'edit', 'reject'] as const;
type Decision = typeof DECISIONS[number];
type InterruptEntry = [string, { allowed_decisions: Decision[] }];

const DEFAULT_CONFIG: Record<MiddlewareType, Record<string, any>> = {
  guardrails: {
    input: { block_malicious_prompts: true, block_jailbreak: true },
    output: { prevent_pii_leakage: true, block_toxic_biased: true, enforce_business_facts: true },
    custom_prompt: '',
  },
  pii: {
    pii_types: ['email', 'credit_card'],
    strategy: 'redact',
    apply_to_input: true,
    apply_to_output: true,
    apply_to_tool_results: true,
    llm_detector: { enabled: false, ai_service: 'agent_llm', extra_entities: [] },
  },
  human_in_the_loop: {
    interrupt_on: {}, description_prefix: 'Tool execution requires approval', approval_timeout_seconds: 3600,
  },
  tool_authorization: { default: 'deny', mode: 'observe', tools: {} },
  model_call_limit: { max_calls: 25 },
  tool_call_limit: { max_calls: 50 },
  summarization: { summarization_model: 'agent_llm', trigger_tokens: null, keep_messages: 20, trim_tokens: null },
};

interface MiddlewareFormProps {
  middleware?: Middleware | null;
  appId: number;
  onSubmit: (data: MiddlewarePayload) => Promise<void>;
  onCancel: () => void;
  /** Reports whether the form differs from what it opened with (unsaved changes). */
  onDirtyChange?: (dirty: boolean) => void;
}

const labelClass = 'block text-sm font-medium text-fg dark:text-fg-dark mb-1';

const inRange = (v: unknown, min: number, max: number) => Number.isInteger(v) && (v as number) >= min && (v as number) <= max;
const inOptionalRange = (v: unknown, min: number, max: number) => v == null || inRange(v, min, max);

/** Each validation error belongs to one field (or group of fields) of the form. */
type FieldKey =
  | 'name' | 'max_calls'
  | 'trigger_tokens' | 'keep_messages' | 'trim_tokens'
  | 'pii_types' | 'pii_targets'
  | 'approval_timeout' | 'approval_tools' | 'approval_decisions'
  | 'tool_auth_tools' | 'tool_auth_rules'
  | 'custom_prompt';

/** Field -> message. Insertion order follows the visual order of the form. */
type FieldErrors = Partial<Record<FieldKey, string>>;
/** For approval decisions the message alone isn't enough to locate it: keep the tool too. */
interface ValidationResult {
  errors: FieldErrors;
  decisionTool?: string;
  /** Tool permissions: blocking problems of the rules keyed by the id of the control that holds them. */
  ruleErrors?: Record<string, string>;
}

function validateCallLimit(config: Record<string, any>, t: TFunction<'common'>): ValidationResult {
  return inRange(config.max_calls, 1, 10000) ? { errors: {} } : { errors: { max_calls: t('middlewareForm.validation.callLimit') } };
}

function validateSummarization(config: Record<string, any>, t: TFunction<'common'>): ValidationResult {
  const errors: FieldErrors = {};
  if (!inOptionalRange(config.trigger_tokens, 500, 1000000)) {
    errors.trigger_tokens = t('middlewareForm.validation.summarizationTrigger');
  }
  if (!inRange(config.keep_messages, 1, 500)) errors.keep_messages = t('middlewareForm.validation.keepMessages');
  if (!inOptionalRange(config.trim_tokens, 500, 1000000)) {
    errors.trim_tokens = t('middlewareForm.validation.trimTokens');
  }
  return { errors };
}

function validatePii(config: Record<string, any>, t: TFunction<'common'>): ValidationResult {
  const errors: FieldErrors = {};
  if (!config.pii_types?.length) errors.pii_types = t('middlewareForm.validation.selectPiiType');
  if (!config.apply_to_input && !config.apply_to_output && !config.apply_to_tool_results) {
    errors.pii_targets = t('middlewareForm.validation.selectPiiTarget');
  }
  return { errors };
}

function validateHumanApproval(config: Record<string, any>, t: TFunction<'common'>): ValidationResult {
  const errors: FieldErrors = {};
  let decisionTool: string | undefined;
  if (!inRange(config.approval_timeout_seconds ?? 3600, 60, 604800)) {
    errors.approval_timeout = t('middlewareForm.validation.approvalTimeout');
  }
  const tools = Object.entries(config.interrupt_on ?? {}) as Array<[string, { allowed_decisions: Decision[] }]>;
  if (tools.length === 0) {
    errors.approval_tools = t('middlewareForm.validation.selectApprovalTool');
  } else {
    const empty = tools.find(([, rule]) => rule.allowed_decisions.length === 0);
    if (empty) {
      decisionTool = empty[0];
      errors.approval_decisions = t('middlewareForm.validation.allowDecision', { tool: empty[0] });
    }
  }
  return { errors, decisionTool };
}

function validateGuardrails(config: Record<string, any>, t: TFunction<'common'>): ValidationResult {
  return (config.custom_prompt ?? '').length > 4000
    ? { errors: { custom_prompt: t('middlewareForm.validation.customRules') } }
    : { errors: {} };
}

function validateToolAuthorization(draft: ToolAuthDraft, t: TFunction<'common'>): ValidationResult {
  const errors: FieldErrors = {};
  if (draft.default === 'deny' && draft.mode === 'enforce' && Object.keys(draft.tools).length === 0) {
    errors.tool_auth_tools = t('middlewareForm.validation.toolAuthNoTools');
  }
  const rules = ruleErrors(draft, t);
  const count = Object.keys(rules).length;
  if (count > 0) errors.tool_auth_rules = t('middlewareForm.validation.toolAuthRules', { count });
  return { errors, ruleErrors: rules };
}

/** Validators of the types whose config is the payload itself (tool permissions validate their draft instead). */
const CONFIG_VALIDATORS: Record<Exclude<MiddlewareType, 'tool_authorization'>, (config: Record<string, any>, t: TFunction<'common'>) => ValidationResult> = {
  model_call_limit: validateCallLimit,
  tool_call_limit: validateCallLimit,
  summarization: validateSummarization,
  pii: validatePii,
  human_in_the_loop: validateHumanApproval,
  guardrails: validateGuardrails,
};

function validate(type: MiddlewareType, name: string, config: Record<string, any>, toolAuth: ToolAuthDraft, t: TFunction<'common'>): ValidationResult {
  const errors: FieldErrors = {};
  if (!name.trim()) errors.name = t('middlewareForm.validation.nameRequired');
  else if (name.trim().length > 100) errors.name = t('middlewareForm.validation.nameMaxLength');
  const configResult = type === 'tool_authorization' ? validateToolAuthorization(toolAuth, t) : CONFIG_VALIDATORS[type](config, t);
  return { errors: { ...errors, ...configResult.errors }, decisionTool: configResult.decisionTool, ruleErrors: configResult.ruleErrors };
}

/** Id of the control that receives focus for each field error. */
function focusTargetId(field: FieldKey, decisionTool?: string, firstRuleError?: string): string {
  switch (field) {
    case 'name': return 'mw-name';
    case 'max_calls': return 'mw-limit';
    case 'trigger_tokens': return 'mw-trigger';
    case 'keep_messages': return 'mw-keep';
    case 'trim_tokens': return 'mw-trim';
    case 'pii_types': return `mw-pii-type-${PII_TYPES[0]}`;
    case 'pii_targets': return 'mw-apply_to_input';
    case 'approval_timeout': return 'mw-approval-timeout';
    case 'approval_tools': return 'mw-custom-tool';
    case 'approval_decisions': return `mw-decision-${DECISIONS[0]}-${decisionTool ?? ''}`;
    case 'tool_auth_tools': return 'mw-custom-tool';
    case 'tool_auth_rules': return firstRuleError ?? '';
    case 'custom_prompt': return 'mw-custom-prompt';
  }
}

/** Id of the inline error message rendered under a group of checkboxes. */
const groupErrorId = (field: FieldKey) => `mw-${field}-error`;

/** `"ai_service:12"` -> 12; anything else (e.g. `agent_llm`) -> null. */
function savedServiceId(value: unknown): number | null {
  if (typeof value !== 'string' || !value.startsWith('ai_service:')) return null;
  const id = Number.parseInt(value.slice('ai_service:'.length), 10);
  return Number.isNaN(id) ? null : id;
}

function MiddlewareForm({ middleware, appId, onSubmit, onCancel, onDirtyChange }: Readonly<MiddlewareFormProps>) {
  const { t } = useTranslation('common');
  const isEditing = !!middleware;
  const [type, setType] = useState<MiddlewareType>(middleware?.middleware_type ?? 'guardrails');
  const [name, setName] = useState(middleware?.name ?? t('middlewaresPage.types.guardrails.label'));
  const [nameTouched, setNameTouched] = useState(isEditing);
  const [description, setDescription] = useState(middleware?.description ?? '');
  const [config, setConfig] = useState<Record<string, any>>(
    middleware ? { ...DEFAULT_CONFIG[middleware.middleware_type], ...middleware.config } : DEFAULT_CONFIG.guardrails,
  );
  const [revealRequest, setRevealRequest] = useState<RevealRequest | null>(null);
  const [toolAuth, setToolAuthState] = useState<ToolAuthDraft>(
    () => (middleware?.middleware_type === 'tool_authorization' ? draftFromConfig(middleware.config) : newToolAuthDraft()),
  );
  /** Server error located at a rule control (id -> reason); cleared as soon as the rules change. */
  const [serverRuleError, setServerRuleError] = useState<Record<string, string>>({});
  const setToolAuth = useCallback((update: (prev: ToolAuthDraft) => ToolAuthDraft) => {
    setToolAuthState(update);
    setServerRuleError({});
    setRevealRequest(null);
  }, []);
  /** Validation errors show only after the first save attempt; from then on they update live. */
  const [submitAttempted, setSubmitAttempted] = useState(false);
  /** Error returned by the server when saving — shown as a banner inside the panel. */
  const [serverError, setServerError] = useState<string | null>(null);
  const revealRule = useCallback((id: string) => setRevealRequest((prev) => ({ id, seq: (prev?.seq ?? 0) + 1 })), []);
  /** Message of the last 422 that was shown at a rule, kept to show it as a banner if that rule cannot be found. */
  const lastServerMessage = useRef<string | null>(null);
  const handleRevealMissing = useCallback(() => {
    setServerRuleError({});
    setServerError(lastServerMessage.current ?? t('middlewaresPage.saveFailed'));
  }, [t]);
  const serverErrorRef = useRef<HTMLDivElement>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);

  // Bring the server error into view and move focus to it, so it can't go unnoticed.
  useEffect(() => {
    if (serverError) serverErrorRef.current?.focus();
  }, [serverError]);

  const [aiServices, setAiServices] = useState<AIService[]>([]);
  const [entitiesText, setEntitiesText] = useState<string>(
    (middleware?.config?.llm_detector?.extra_entities ?? []).join(', '),
  );

  useEffect(() => {
    if (!nameTouched) setName(t(`middlewaresPage.types.${type}.label`));
  }, [nameTouched, t, type]);

  // Unsaved changes = the editable values differ from the ones the form opened with.
  // Setting a value back to what it was no longer counts as a change.
  const snapshot = JSON.stringify({ type, name, description, config, entitiesText, toolAuth });
  const [initialSnapshot] = useState(snapshot);
  const isDirty = snapshot !== initialSnapshot;
  useEffect(() => {
    onDirtyChange?.(isDirty);
  }, [isDirty, onDirtyChange]);

  const needsServices = type === 'summarization' || type === 'pii';
  useEffect(() => {
    if (!needsServices) return;
    // Only this app's services can be referenced (validated by the backend too).
    apiService.getAIServices(appId).then((list) => setAiServices(list.filter((s) => !s.is_system))).catch(() => setAiServices([]));
  }, [appId, needsServices]);

  const selectType = (next: MiddlewareType) => {
    setType(next);
    setConfig(DEFAULT_CONFIG[next]);
    setToolAuthState(newToolAuthDraft());
    setServerRuleError({});
    setRevealRequest(null);
    setSubmitAttempted(false);
  };

  const patch = (changes: Record<string, any>) => setConfig((prev) => ({ ...prev, ...changes }));
  const patchGroup = (group: string, changes: Record<string, any>) =>
    setConfig((prev) => ({ ...prev, [group]: { ...prev[group], ...changes } }));
  const numberValue = (raw: string) => (raw === '' ? '' : Number(raw));
  const optionalNumberValue = (raw: string) => (raw === '' ? null : Number(raw));

  const interruptOn: Record<string, { allowed_decisions: Decision[] }> = config.interrupt_on ?? {};
  const toggleTool = useCallback((toolName: string) => {
    setConfig((prev) => {
      const next = { ...(prev.interrupt_on ?? {}) };
      if (next[toolName]) delete next[toolName];
      else next[toolName] = { allowed_decisions: ['approve', 'reject'] };
      return { ...prev, interrupt_on: next };
    });
  }, []);
  const toggleDecision = (toolName: string, decision: Decision) => {
    const current = interruptOn[toolName].allowed_decisions;
    const allowed = current.includes(decision) ? current.filter((d) => d !== decision) : [...current, decision];
    patch({ interrupt_on: { ...interruptOn, [toolName]: { allowed_decisions: DECISIONS.filter((d) => allowed.includes(d)) } } });
  };
  const addCustomTool = useCallback((toolName: string) => {
    setConfig((prev) => {
      const current = prev.interrupt_on ?? {};
      if (current[toolName]) return prev;
      return { ...prev, interrupt_on: { ...current, [toolName]: { allowed_decisions: ['approve', 'reject'] } } };
    });
  }, []);
  const selectedTools = useMemo(() => Object.keys(interruptOn), [interruptOn]);

  const buildPayloadConfig = () => (type === 'tool_authorization'
    ? draftToConfig(toolAuth)
    : type === 'pii'
    ? {
      ...config,
      llm_detector: {
        ...config.llm_detector,
        extra_entities: entitiesText.split(',').map((e) => e.trim()).filter(Boolean),
      },
    }
    : config);

  const validation = validate(type, name, type === 'tool_authorization' ? {} : buildPayloadConfig(), toolAuth, t);
  const firstRuleError = Object.keys(validation.ruleErrors ?? {})[0];
  const fieldErrors: FieldErrors = submitAttempted ? validation.errors : {};
  const errorFields = Object.keys(fieldErrors) as FieldKey[];
  const focusField = (field: FieldKey) => {
    const targetId = focusTargetId(field, validation.decisionTool, firstRuleError);
    // Rule controls may sit in a collapsed panel: the tool fields open it, then focus the control.
    if (field === 'tool_auth_rules') revealRule(targetId);
    else document.getElementById(targetId)?.focus();
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const payloadConfig = buildPayloadConfig();
    setSubmitAttempted(true);
    const firstInvalid = (Object.keys(validation.errors) as FieldKey[])[0];
    if (firstInvalid) {
      // Take the user to the first field to fix, even if it's out of view in the panel.
      focusField(firstInvalid);
      return;
    }
    setServerError(null);
    setIsSubmitting(true);
    try {
      await onSubmit({ name: name.trim(), description: description.trim(), middleware_type: type, config: payloadConfig });
    } catch (err) {
      const message = err instanceof Error && err.message ? err.message : t('middlewaresPage.saveFailed');
      // A 422 pointing at a rule is shown next to that rule; anything else is a general form error.
      const located = type === 'tool_authorization' ? locateServerError(message, toolAuth) : null;
      if (located) {
        lastServerMessage.current = message;
        setServerRuleError({ [located.id]: located.reason || t('middlewaresPage.saveFailed') });
        revealRule(located.id);
      } else {
        setServerError(message);
      }
    } finally {
      setIsSubmitting(false);
    }
  };

  const serviceSelect = (id: string, label: string, value: string, savedValue: unknown, onChange: (v: string) => void) => (
    <>
      <FormSelect
        id={id}
        label={label}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        options={[
          { value: 'agent_llm', label: t('middlewareForm.agentModel') },
          ...selectableServiceOptions(aiServices, savedServiceId(savedValue)).map((service) => ({
            value: `ai_service:${service.service_id}`,
            label: serviceOptionLabel(service, `${service.name} (${service.provider} · ${service.model_name})`),
          })),
        ]}
        disabled={isSubmitting}
        ariaDescribedBy={serviceStatusId(aiServices, savedServiceId(value), id)}
      />
      <ServiceOptionStatus selectId={id} options={aiServices} selectedId={savedServiceId(value)} />
    </>
  );

  /** Inline error under a group of checkboxes (the group points to it with aria-describedby). */
  const groupError = (field: FieldKey) => (fieldErrors[field] ? (
    <p id={groupErrorId(field)} role="alert" className="mt-2 text-xs text-error dark:text-error-dark">{fieldErrors[field]}</p>
  ) : null);
  const groupDescribedBy = (field: FieldKey) => (fieldErrors[field] ? groupErrorId(field) : undefined);

  return (
    <form onSubmit={handleSubmit} className="space-y-6 px-4 pt-3" noValidate>
      <h2 className="font-display text-[21px] font-normal tracking-[-0.02em] text-fg dark:text-fg-dark">
        {t(isEditing ? 'middlewaresPage.editTitle' : 'middlewaresPage.createTitle')}
      </h2>

      {serverError && (
        <div ref={serverErrorRef} tabIndex={-1} className="scroll-mt-4 rounded-lg outline-none">
          <Alert type="error" title={t('middlewaresPage.saveFailed')} message={serverError} />
        </div>
      )}

      {/* Validation summary: only with 2+ errors; each item takes the user to its field */}
      {errorFields.length >= 2 && (
        <Alert
          type="error"
          title={t('middlewareForm.validation.summaryTitle', { count: errorFields.length })}
          message={(
            <ul className="list-disc space-y-1 pl-4">
              {errorFields.map((field) => (
                <li key={field}>
                  <button
                    type="button"
                    onClick={() => focusField(field)}
                    className="text-left underline underline-offset-2"
                  >
                    {fieldErrors[field]}
                  </button>
                </li>
              ))}
            </ul>
          )}
        />
      )}

      {/* Type */}
      {isEditing ? (
        <div>
          <p className={labelClass}>{t('middlewareForm.type')}</p>
          <CardApp variant="selected" className="gap-1">
            <p className="text-sm font-medium text-fg dark:text-fg-dark">
              {t(`middlewaresPage.types.${type}.label`)}
            </p>
            <p className="text-xs font-normal text-fg-secondary dark:text-fg-secondary-dark">
              {t(`middlewaresPage.types.${type}.description`)}
            </p>
          </CardApp>
        </div>
      ) : (
        <fieldset>
          <legend className={labelClass}>{t('middlewareForm.whatShouldItDo')}</legend>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
            {MIDDLEWARE_TYPES.map((value) => (
              <ButtonCard
                key={value}
                variant="selectable-radio"
                selected={type === value}
                radioName="middleware_type"
                radioValue={value}
                ariaLabel={t(`middlewaresPage.types.${value}.label`)}
                onClick={() => {
                  if (type !== value) selectType(value);
                }}
              >
                <span className="min-w-0 text-sm font-medium text-fg dark:text-fg-dark">
                  {t(`middlewaresPage.types.${value}.label`)}
                  <span className="block text-xs font-normal text-fg-secondary dark:text-fg-secondary-dark">
                    {t(`middlewaresPage.types.${value}.description`)}
                  </span>
                </span>
              </ButtonCard>
            ))}
          </div>
        </fieldset>
      )}

      {/* Name / description */}
      <div className="grid grid-cols-1 gap-4">
        <FormField
          id="mw-name"
          label={t('middlewareForm.name')}
          value={name}
          maxLength={100}
          onChange={(e) => { setName(e.target.value); setNameTouched(true); }}
          disabled={isSubmitting}
          required
          error={fieldErrors.name}
        />
        <FormField
          id="mw-description"
          label={t('middlewareForm.description')}
          value={description}
          maxLength={1000}
          onChange={(e) => setDescription(e.target.value)}
          placeholder={t('middlewareForm.descriptionPlaceholder')}
          disabled={isSubmitting}
        />
      </div>

      {/* Call limits */}
      {(type === 'model_call_limit' || type === 'tool_call_limit') && (
        <div>
          <FormField
            id="mw-limit"
            type="number"
            label={t(type === 'model_call_limit'
              ? 'middlewareForm.limits.modelCalls'
              : 'middlewareForm.limits.toolCalls')}
            min={1}
            max={10000}
            step={1}
            value={config.max_calls}
            onChange={(e) => patch({ max_calls: numberValue(e.target.value) })}
            disabled={isSubmitting}
            error={fieldErrors.max_calls}
          />
          <p className="mt-1 text-xs text-fg-secondary dark:text-fg-secondary-dark">
            {type === 'model_call_limit'
              ? t('middlewareForm.limits.modelCallsHelp')
              : t('middlewareForm.limits.toolCallsHelp')}
          </p>
        </div>
      )}

      {/* Summarization */}
      {type === 'summarization' && (
        <div className="space-y-4">
          <div>
            {serviceSelect('mw-sum-model', t('middlewareForm.summarization.model'), config.summarization_model, middleware?.config?.summarization_model, (v) => patch({ summarization_model: v }))}
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
            <div>
              <FormField id="mw-trigger" type="number" label={t('middlewareForm.summarization.trigger')} min={500} step={500}
                value={config.trigger_tokens ?? ''} placeholder={t('middlewareForm.summarization.automatic')} ariaDescribedBy="mw-sum-help"
                onChange={(e) => patch({ trigger_tokens: optionalNumberValue(e.target.value) })} disabled={isSubmitting}
                error={fieldErrors.trigger_tokens} />
            </div>
            <div>
              <FormField id="mw-keep" type="number" label={t('middlewareForm.summarization.keepMessages')} min={1} max={500} value={config.keep_messages}
                onChange={(e) => patch({ keep_messages: numberValue(e.target.value) })} disabled={isSubmitting}
                error={fieldErrors.keep_messages} />
            </div>
            <div>
              <FormField id="mw-trim" type="number" label={t('middlewareForm.summarization.maxTokens')} min={500} step={500}
                value={config.trim_tokens ?? ''} placeholder={t('middlewareForm.summarization.autoLimit')} ariaDescribedBy="mw-sum-help"
                onChange={(e) => patch({ trim_tokens: optionalNumberValue(e.target.value) })} disabled={isSubmitting}
                error={fieldErrors.trim_tokens} />
            </div>
          </div>
          <p id="mw-sum-help" className="text-xs text-fg-secondary dark:text-fg-secondary-dark">
            {t('middlewareForm.summarization.help')}
          </p>
        </div>
      )}

      {/* PII */}
      {type === 'pii' && (
        <div className="space-y-4">
          <fieldset aria-describedby={groupDescribedBy('pii_types')}>
            <CardApp className="space-y-4">
            <legend className={labelClass}>{t('middlewareForm.pii.detect')}</legend>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
              {PII_TYPES.map((piiType) => (
                <FormField
                  key={piiType}
                  id={`mw-pii-type-${piiType}`}
                  type="checkbox"
                  label={t(`middlewareForm.pii.types.${piiType}`)}
                  checked={config.pii_types.includes(piiType)}
                  disabled={isSubmitting}
                  className="flex items-center gap-2"
                  onChange={() => patch({
                      pii_types: config.pii_types.includes(piiType)
                        ? config.pii_types.filter((v: string) => v !== piiType)
                        : [...config.pii_types, piiType],
                  })}
                />
              ))}
            </div>
            {groupError('pii_types')}
            </CardApp>
          </fieldset>
          <div>
            <label htmlFor="mw-strategy" className={labelClass}>{t('middlewareForm.pii.whenFound')}</label>
              <FormSelect
                id="mw-strategy"
                label={t('middlewareForm.pii.whenFound')}
                value={config.strategy}
                onChange={(e) => patch({ strategy: e.target.value })}
                options={PII_STRATEGIES.map((strategy) => ({
                  value: strategy,
                  label: t('middlewareForm.pii.strategies.' + strategy + '.label')
                    + ' — '
                    + t('middlewareForm.pii.strategies.' + strategy + '.hint'),
                }))}
                disabled={isSubmitting}
              />
          </div>
          <fieldset aria-describedby={groupDescribedBy('pii_targets')}>
            <CardApp className="space-y-4">
            <legend className={labelClass}>{t('middlewareForm.pii.applyTo')}</legend>
            <div className="flex flex-wrap gap-x-6 gap-y-2">
              {[
                ['apply_to_input', 'middlewareForm.pii.userMessages'],
                ['apply_to_tool_results', 'middlewareForm.pii.toolResults'],
                ['apply_to_output', 'middlewareForm.pii.agentAnswers'],
              ].map(([key, labelKey]) => (
                <FormField
                  key={key}
                  id={`mw-${key}`}
                  type="checkbox"
                  label={t(labelKey)}
                  checked={!!config[key]}
                  onChange={(e) => patch({ [key]: e.target.checked })}
                  disabled={isSubmitting}
                  className="flex items-center gap-2"
                />
              ))}
            </div>
            {config.apply_to_output && (
              <p className="mt-1 text-xs text-fg-secondary dark:text-fg-secondary-dark">
                {t('middlewareForm.pii.answersComplete')}
              </p>
            )}
            {groupError('pii_targets')}
            </CardApp>
          </fieldset>
          
          <div className="rounded-lg border border-line p-3 space-y-3 dark:border-line-dark">
            <FormField
              id="mw-pii-llm-detector"
              type="checkbox"
              label={t('middlewareForm.pii.llmDetector')}
              checked={!!config.llm_detector?.enabled}
              disabled={isSubmitting}
              onChange={(e) => patchGroup('llm_detector', { enabled: e.target.checked })}
              className="flex items-center gap-2"
            />
            {config.llm_detector?.enabled && (
              <>
                <p className="text-xs text-fg-secondary dark:text-fg-secondary-dark">
                  {t('middlewareForm.pii.extraModelCall')}
                </p>
                <div>
                  {serviceSelect('mw-pii-model', t('middlewareForm.pii.detectionModel'), config.llm_detector.ai_service, middleware?.config?.llm_detector?.ai_service, (v) => patchGroup('llm_detector', { ai_service: v }))}
                </div>
                <div>
                  <FormField id="mw-pii-entities" label={t('middlewareForm.pii.extraTypes')} disabled={isSubmitting}
                    placeholder={t('middlewareForm.pii.extraTypesPlaceholder')} value={entitiesText}
                    onChange={(e) => setEntitiesText(e.target.value)} />
                </div>
              </>
            )}
          </div>
        </div>
      )}

      {/* Human approval */}
      {type === 'human_in_the_loop' && (
        <div className="space-y-4">
          <Alert
            type="info"
            message={t('middlewareForm.approval.info')}
          />
          <div>
            <FormField
              id="mw-approval-timeout" type="number" min={1} max={10080} step={1}
              label={t('middlewareForm.approval.timeToAnswer')}
              value={
                typeof config.approval_timeout_seconds === 'number'
                  ? Math.round(config.approval_timeout_seconds / 60)
                  : 60
              }
              onChange={(e) => {
                const minutes = numberValue(e.target.value);
                patch({ approval_timeout_seconds: minutes === '' ? '' : minutes * 60 });
              }}
              disabled={isSubmitting} ariaDescribedBy="mw-approval-timeout-help"
              error={fieldErrors.approval_timeout}
            />
            <p id="mw-approval-timeout-help" className="mt-1 text-xs text-fg-tertiary dark:text-fg-tertiary-dark">
              {t('middlewareForm.approval.timeoutHelp')}
            </p>
          </div>
          <ToolPicker
            appId={appId}
            selected={selectedTools}
            onToggle={toggleTool}
            onAddCustom={addCustomTool}
            disabled={isSubmitting}
            ariaDescribedBy={groupDescribedBy('approval_tools')}
            error={groupError('approval_tools')}
          />

          {Object.keys(interruptOn).length > 0 && (
            <div>
              <p className={labelClass}>{t('middlewareForm.approval.reviewerActions')}</p>
              <Table
                data={Object.entries(interruptOn)}
                keyExtractor={([toolName]) => toolName}
                columns={[
                  {
                    header: t('middlewareForm.approval.toolColumn'),
                    accessor: ([toolName]) => toolName,
                    className: 'px-2 py-1 text-left text-xs text-fg dark:text-fg-dark',
                  },
                  ...DECISIONS.map((decision) => ({
                    header: t(`middlewareForm.approval.decisions.${decision}`),
                    headerClassName: 'text-center',
                    className: 'px-2 py-1 text-center',
                    render: ([toolName, rule]: InterruptEntry) => (
                      <FormField
                        id={`mw-decision-${decision}-${toolName}`}
                        type="checkbox"
                        checked={rule.allowed_decisions.includes(decision)}
                        onChange={() => toggleDecision(toolName, decision)}
                        disabled={isSubmitting}
                        ariaLabel={t('middlewareForm.approval.decisionAria', {
                          decision: t(`middlewareForm.approval.decisions.${decision}`),
                          tool: toolName,
                        })}
                        className="flex justify-center"
                      />
                    ),
                  })),
                ]}
              />
              {groupError('approval_decisions')}
            </div>
          )}
        </div>
      )}

      {/* Tool permissions */}
      {type === 'tool_authorization' && (
        <ToolAuthorizationFields
          appId={appId}
          draft={toolAuth}
          setDraft={setToolAuth}
          disabled={isSubmitting}
          groupError={groupError('tool_auth_tools')}
          groupDescribedBy={groupDescribedBy('tool_auth_tools')}
          fieldErrors={{ ...(submitAttempted ? validation.ruleErrors : {}), ...serverRuleError }}
          revealRequest={revealRequest}
          onRevealMissing={handleRevealMissing}
        />
      )}

      {/* Guardrails */}
      {type === 'guardrails' && (
        <div className="space-y-4">
          <fieldset className="grid grid-cols-1 gap-x-6 gap-y-2 sm:grid-cols-2">
            <legend className={labelClass}>{t('middlewareForm.guardrails.rulesTitle')}</legend>
            {GUARDRAIL_RULES.map((rule) => (
              <FormField
                key={rule.key}
                id={`mw-guardrail-${rule.key}`}
                type="checkbox"
                label={t(`middlewareForm.guardrails.rules.${rule.key}`)}
                checked={config[rule.group]?.[rule.key] !== false}
                disabled={isSubmitting}
                onChange={(e) => patchGroup(rule.group, { [rule.key]: e.target.checked })}
                className="flex items-center gap-2"
              />
            ))}
          </fieldset>
          <div>
            <FormTextArea
              id="mw-custom-prompt"
              label={t('middlewareForm.guardrails.additionalRules')}
              rows={4}
              maxLength={4000}
              value={config.custom_prompt ?? ''}
              onChange={(e) => patch({ custom_prompt: e.target.value })}
              disabled={isSubmitting}
              placeholder={t('middlewareForm.guardrails.additionalRulesPlaceholder')}
              error={fieldErrors.custom_prompt}
            />
          </div>
          <p className="text-xs text-fg-secondary dark:text-fg-secondary-dark">
            {t('middlewareForm.guardrails.help')}
          </p>
        </div>
      )}

      {/* Fixed footer: sticks to the bottom of the side panel's scroll area while the body scrolls */}
      <div className="sticky -bottom-4 z-10 -mx-[1.625rem] -mb-4 border-t border-line bg-surface px-[1.625rem] py-4 dark:border-line-dark dark:bg-surface-dark">
        <FormActions
          onCancel={onCancel}
          isSubmitting={isSubmitting}
          isEditing={isEditing}
          submitDisabled={isEditing && !isDirty}
          containerClassName="!border-t-0 !pt-0"
        />
      </div>
    </form>
  );
}

export default MiddlewareForm;
