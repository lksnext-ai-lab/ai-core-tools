import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Plus, Trash2 } from 'lucide-react';
import type { ArgRule, ArgRuleScalar, ArgRuleType, ToolArgsSchema } from '../../core/types';
import { useToolCatalog } from '../../hooks/useToolCatalog';
import {
  ARG_RULE_TYPES,
  MAX_LIST_TEXTS,
  MAX_LIST_VALUES,
  defaultRule,
  hasTool,
  isServerTool,
  newRow,
  newToolDraft,
  parseScalar,
  policyWarnings,
  regexWarnings,
  ruleFieldId,
  schemaArgNames,
  schemaArgScalarType,
  serverToolLabel,
  withTool,
  withoutTool,
  type RuleRow,
  type ToolAuthDraft,
  type ToolDraft,
} from '../../utils/toolAuthorization';
import Alert from '../ui/Alert';
import { Badge } from '../ui/Badge';
import { ButtonApp } from '../ui/ButtonApp';
import { ExpansionDetails } from '../ui/ExpansionDetails';
import { FormCheckbox, FormField, FormRadio, FormSelect } from '../ui/FormField';
import SegmentedTabs from '../ui/SegmentedTabs';
import Table from '../ui/Table';
import { TagInput } from '../ui/TagInput';
import ToolPicker, { type ToolPickerExtraGroup } from './ToolPicker';

export interface ToolAuthorizationFieldsProps {
  readonly appId: number;
  readonly draft: ToolAuthDraft;
  readonly setDraft: (update: (prev: ToolAuthDraft) => ToolAuthDraft) => void;
  readonly disabled?: boolean;
  /** Group error (e.g. "deny with no tools") rendered under the tool picker. */
  readonly groupError?: ReactNode;
  readonly groupDescribedBy?: string;
  /** Blocking and server errors keyed by the id of the control that holds them. */
  readonly fieldErrors: Readonly<Record<string, string>>;
  /** Asks to bring a rule control into view and focus it (opens the collapsed panel that holds it). */
  readonly revealRequest?: RevealRequest | null;
  /** Called when the requested control does not exist, so the caller can show the error elsewhere. */
  readonly onRevealMissing?: (id: string) => void;
}

export interface RevealRequest {
  readonly id: string;
  /** Changes on every request, so asking for the same control twice works. */
  readonly seq: number;
}

const labelClass = 'block text-sm font-medium text-fg dark:text-fg-dark mb-1';
const helpClass = 'text-xs text-fg-secondary dark:text-fg-secondary-dark';
const warningClass = 'mt-1 text-xs text-bronze dark:text-bronze-dark';
const cellClass = 'px-2 py-2 align-top';

type ArgSchemas = ReadonlyMap<string, Readonly<Record<string, unknown>>>;

interface ToolRulesEditorProps {
  readonly name: string;
  readonly tool: ToolDraft;
  readonly schema: ToolArgsSchema | Readonly<Record<string, unknown>> | undefined;
  readonly disabled: boolean;
  readonly fieldErrors: Readonly<Record<string, string>>;
  readonly warnings: Readonly<Record<string, string>>;
  readonly onChange: (name: string, update: (prev: ToolDraft) => ToolDraft) => void;
}

function ToolRulesEditor({ name, tool, schema, disabled, fieldErrors, warnings, onChange }: ToolRulesEditorProps) {
  const { t } = useTranslation('common');
  const argNames = schemaArgNames(schema);
  const patchRow = (key: string, update: (row: RuleRow) => RuleRow) =>
    onChange(name, (prev) => ({ ...prev, rows: prev.rows.map((row) => (row.key === key ? update(row) : row)) }));
  const setRule = (key: string, rule: ArgRule) => patchRow(key, (row) => ({ ...row, rule }));
  const addButtonRef = useRef<HTMLButtonElement>(null);
  const removeRow = (key: string) => {
    onChange(name, (prev) => ({ ...prev, rows: prev.rows.filter((row) => row.key !== key) }));
    // The focused button disappears with its row: keep focus inside the editor.
    requestAnimationFrame(() => addButtonRef.current?.focus());
  };

  const fieldId = (row: RuleRow, part: Parameters<typeof ruleFieldId>[2]) => ruleFieldId(tool.uid, row.key, part);
  const aria = (row: RuleRow, part: string) => t(`middlewareForm.toolAuth.rules.aria.${part}`, {
    tool: name, n: tool.rows.indexOf(row) + 1,
  });

  const renderValue = (row: RuleRow) => {
    const { rule } = row;
    const valueId = fieldId(row, 'value');
    const hint = schemaArgScalarType(schema, row.arg.trim());
    const error = fieldErrors[valueId];
    const errorId = error ? `${valueId}-error` : undefined;
    const warning = warnings[valueId];
    const warningId = warning ? `${valueId}-warning` : undefined;
    const warningNode = warning && <p id={warningId} className={warningClass}>{warning}</p>;
    const text = (value: string, onText: (v: string) => void, placeholder?: string) => (
      <>
        <FormField
          id={valueId}
          ariaLabel={aria(row, 'value')}
          value={value}
          onChange={(e) => onText(e.target.value)}
          placeholder={placeholder}
          disabled={disabled}
          error={error}
          ariaDescribedBy={warningId}
        />
        {warningNode}
      </>
    );
    const list = (values: readonly ArgRuleScalar[], onList: (v: string[]) => void, max: number) => (
      <>
        <TagInput
          id={valueId}
          ariaLabel={aria(row, 'value')}
          tags={values.map(String)}
          onChange={onList}
          maxTags={max}
          disabled={disabled}
          preserveCase
          placeholder={t('middlewareForm.toolAuth.rules.listPlaceholder')}
          ariaInvalid={!!error}
          ariaDescribedBy={[errorId, warningId].filter(Boolean).join(' ') || undefined}
        />
        {error && <p id={errorId} role="alert" className="mt-1 text-xs text-error dark:text-error-dark">{error}</p>}
        {warningNode}
      </>
    );
    switch (rule.type) {
      case 'any':
        return <p className={helpClass}>{t('middlewareForm.toolAuth.rules.anyHelp')}</p>;
      case 'exact':
        return text(String(rule.value), (v) => setRule(row.key, { type: 'exact', value: parseScalar(v, hint) }));
      case 'one_of':
      case 'not_one_of': {
        const type = rule.type;
        return list(rule.values, (v) => setRule(row.key, { type, values: v.map((x): ArgRuleScalar => parseScalar(x, hint)) }), MAX_LIST_VALUES);
      }
      case 'pattern':
      case 'regex':
      case 'url_pattern': {
        const type = rule.type;
        return text(rule.pattern, (v) => setRule(row.key, { type, pattern: v }), t(`middlewareForm.toolAuth.rules.placeholders.${type}`));
      }
      case 'subpath':
        return text(rule.root, (v) => setRule(row.key, { type: 'subpath', root: v }), t('middlewareForm.toolAuth.rules.placeholders.subpath'));
      case 'cidr':
        return text(rule.cidr, (v) => setRule(row.key, { type: 'cidr', cidr: v }), t('middlewareForm.toolAuth.rules.placeholders.cidr'));
      case 'url_safe':
        return list(rule.allow_domains, (v) => setRule(row.key, { type: 'url_safe', allow_domains: v }), MAX_LIST_TEXTS);
      case 'shlex':
        return list(rule.allow, (v) => setRule(row.key, { type: 'shlex', allow: v }), MAX_LIST_TEXTS);
      case 'range': {
        const setBound = (bound: 'min' | 'max', raw: string) => {
          const { [bound]: _removed, ...rest } = rule;
          setRule(row.key, raw.trim() === '' || Number.isNaN(Number(raw)) ? rest : { ...rest, [bound]: Number(raw) });
        };
        return (
          <div className="grid grid-cols-2 gap-2">
            <FormField
              id={fieldId(row, 'min')} type="number" ariaLabel={aria(row, 'min')} value={rule.min ?? ''}
              placeholder={t('middlewareForm.toolAuth.rules.min')} disabled={disabled}
              error={fieldErrors[fieldId(row, 'min')]}
              onChange={(e) => setBound('min', e.target.value)}
            />
            <FormField
              id={fieldId(row, 'max')} type="number" ariaLabel={aria(row, 'max')} value={rule.max ?? ''}
              placeholder={t('middlewareForm.toolAuth.rules.max')} disabled={disabled}
              error={fieldErrors[fieldId(row, 'max')]}
              onChange={(e) => setBound('max', e.target.value)}
            />
          </div>
        );
      }
    }
  };

  const typeOptions = ARG_RULE_TYPES.map((type) => ({ value: type, label: t(`middlewareForm.toolAuth.rules.types.${type}`) }));

  return (
    <div className="space-y-3">
      {tool.rows.length === 0 ? (
        <p className={helpClass}>{t('middlewareForm.toolAuth.rules.none')}</p>
      ) : (
        <Table
          scrollRegionLabel={t('middlewareForm.toolAuth.rules.tableRegion', { tool: name })}
          data={[...tool.rows]}
          keyExtractor={(row) => row.key}
          columns={[
            {
              header: t('middlewareForm.toolAuth.rules.columns.arg'),
              className: `${cellClass} min-w-[9rem]`,
              render: (row: RuleRow) => {
                const argId = fieldId(row, 'arg');
                return argNames ? (
                  <FormSelect
                    id={argId}
                    label={aria(row, 'arg')}
                    labelClassName="sr-only"
                    value={row.arg}
                    onChange={(e) => patchRow(row.key, (r) => ({ ...r, arg: e.target.value }))}
                    options={[
                      { value: '', label: t('middlewareForm.toolAuth.rules.chooseArg') },
                      ...(row.arg !== '' && !argNames.includes(row.arg) ? [{ value: row.arg, label: row.arg }] : []),
                      ...argNames.map((n) => ({ value: n, label: n })),
                    ]}
                    disabled={disabled}
                    error={fieldErrors[argId]}
                  />
                ) : (
                  <FormField
                    id={argId}
                    ariaLabel={aria(row, 'arg')}
                    value={row.arg}
                    onChange={(e) => patchRow(row.key, (r) => ({ ...r, arg: e.target.value }))}
                    placeholder={t('middlewareForm.toolAuth.rules.argPlaceholder')}
                    disabled={disabled}
                    error={fieldErrors[argId]}
                  />
                );
              },
            },
            {
              header: t('middlewareForm.toolAuth.rules.columns.type'),
              className: `${cellClass} min-w-[9rem]`,
              render: (row: RuleRow) => (
                <FormSelect
                  id={fieldId(row, 'type')}
                  label={aria(row, 'type')}
                  labelClassName="sr-only"
                  value={row.rule.type}
                  onChange={(e) => setRule(row.key, defaultRule(e.target.value as ArgRuleType))}
                  options={typeOptions}
                  disabled={disabled}
                  error={fieldErrors[fieldId(row, 'type')]}
                />
              ),
            },
            {
              header: t('middlewareForm.toolAuth.rules.columns.value'),
              className: `${cellClass} min-w-[12rem]`,
              render: renderValue,
            },
            {
              header: t('middlewareForm.toolAuth.rules.columns.remove'),
              headerClassName: 'text-center',
              className: `${cellClass} text-center`,
              render: (row: RuleRow) => (
                <ButtonApp
                  label=""
                  ariaLabel={aria(row, 'remove')}
                  icon={<Trash2 className="h-4 w-4" aria-hidden="true" />}
                  variant="muted"
                  size="compact"
                  disabled={disabled}
                  onClick={() => removeRow(row.key)}
                />
              ),
            },
          ]}
        />
      )}
      <ButtonApp
        ref={addButtonRef}
        label={t('middlewareForm.toolAuth.rules.add')}
        ariaLabel={t('middlewareForm.toolAuth.rules.addAria', { tool: name })}
        icon={<Plus className="h-4 w-4" aria-hidden="true" />}
        variant="secondary"
        size="compact"
        disabled={disabled}
        onClick={() => onChange(name, (prev) => ({ ...prev, rows: [...prev.rows, newRow()] }))}
      />
      {tool.rows.length > 0 && (
        <FormCheckbox
          id={`mw-ta-${tool.uid}-unknown`}
          label={t('middlewareForm.toolAuth.rules.allowUnknown')}
          helpText={t('middlewareForm.toolAuth.rules.allowUnknownHelp')}
          checked={tool.allowUnknownArgs}
          onChange={(e) => onChange(name, (prev) => ({ ...prev, allowUnknownArgs: e.target.checked }))}
          disabled={disabled}
        />
      )}
    </div>
  );
}

/** Body of the "Tool permissions" middleware form: mode, default, tool picker and per-tool argument rules. */
function ToolAuthorizationFields({
  appId, draft, setDraft, disabled = false, groupError, groupDescribedBy, fieldErrors, revealRequest, onRevealMissing,
}: Readonly<ToolAuthorizationFieldsProps>) {
  const { t } = useTranslation('common');
  const catalog = useToolCatalog(appId);
  const [mcpSchemas, setMcpSchemas] = useState<ArgSchemas>(() => new Map());

  const selected = useMemo(() => Object.keys(draft.tools), [draft.tools]);
  /** Panels the user opened or closed; the rest follow their default (open when the tool has rules). */
  const [panelOpen, setPanelOpen] = useState<Readonly<Record<string, boolean>>>({});

  // A control inside a collapsed panel cannot take focus: open its panel first, then focus it.
  const revealId = revealRequest?.id;
  const revealSeq = revealRequest?.seq;
  const revealOwnerUid = useMemo(
    () => Object.values(draft.tools).find((tool) => revealId?.startsWith(`mw-ta-${tool.uid}-`))?.uid,
    [draft.tools, revealId],
  );
  useEffect(() => {
    if (!revealId) return;
    if (revealOwnerUid) setPanelOpen((prev) => ({ ...prev, [revealOwnerUid]: true }));
    const frame = requestAnimationFrame(() => {
      const element = document.getElementById(revealId);
      if (element) element.focus();
      else onRevealMissing?.(revealId);
    });
    return () => cancelAnimationFrame(frame);
  }, [revealId, revealSeq, revealOwnerUid, onRevealMissing]);

  const toggleTool = useCallback((name: string) => {
    setDraft((prev) => ({
      ...prev,
      tools: hasTool(prev.tools, name) ? withoutTool(prev.tools, name) : withTool(prev.tools, name, newToolDraft()),
    }));
  }, [setDraft]);
  const addCustomTool = useCallback((name: string) => {
    setDraft((prev) => (hasTool(prev.tools, name) ? prev : { ...prev, tools: withTool(prev.tools, name, newToolDraft()) }));
  }, [setDraft]);
  const patchTool = useCallback((name: string, update: (prev: ToolDraft) => ToolDraft) => {
    setDraft((prev) => (hasTool(prev.tools, name) ? { ...prev, tools: withTool(prev.tools, name, update(prev.tools[name])) } : prev));
  }, [setDraft]);
  const onToolSchema = useCallback((name: string, schema: Readonly<Record<string, unknown>>) => {
    setMcpSchemas((prev) => new Map(prev).set(name, schema));
  }, []);

  const extraGroups = useMemo<ToolPickerExtraGroup[]>(() => [{
    id: 'platform',
    label: t('middlewareForm.toolAuth.platformTools'),
    tools: catalog.tools.map((tool) => ({
      name: tool.name,
      description: isServerTool(tool.name) ? serverToolLabel(tool.name) : undefined,
    })),
  }], [catalog.tools, t]);

  const catalogSchemas = useMemo(() => {
    const map = new Map<string, ToolArgsSchema>();
    for (const tool of catalog.tools) if (tool.args_schema) map.set(tool.name, tool.args_schema);
    return map;
  }, [catalog.tools]);

  const platformNames = useMemo(
    () => (catalog.status === 'ready' ? new Set(catalog.tools.filter((x) => x.group === 'platform').map((x) => x.name)) : null),
    [catalog],
  );
  const warnings = policyWarnings(draft, platformNames);
  const ruleWarnings = regexWarnings(draft, t);
  const blockingNotes = warnings.filter((w) => w !== 'observe');

  return (
    <div className="space-y-4">
      <Alert
        type="info"
        message={(
          <div className="space-y-2">
            <p>{t('middlewareForm.toolAuth.info')}</p>
            <ul className="list-disc space-y-1 pl-4">
              <li>{t('middlewareForm.toolAuth.limits.topLevel')}</li>
              <li>{t('middlewareForm.toolAuth.limits.subpath')}</li>
              <li>{t('middlewareForm.toolAuth.limits.urlSafe')}</li>
              <li>{t('middlewareForm.toolAuth.limits.shlex')}</li>
            </ul>
          </div>
        )}
      />

      <div>
        <p id="mw-ta-mode-label" className={labelClass}>{t('middlewareForm.toolAuth.mode.label')}</p>
        <SegmentedTabs
          ariaLabel={t('middlewareForm.toolAuth.mode.label')}
          activeTab={draft.mode}
          onChange={(mode) => setDraft((prev) => ({ ...prev, mode }))}
          tabs={[
            { id: 'enforce', label: t('middlewareForm.toolAuth.mode.enforce') },
            { id: 'observe', label: t('middlewareForm.toolAuth.mode.observe') },
          ]}
        />
        <p className={`mt-1 ${helpClass}`}>
          {t(draft.mode === 'enforce' ? 'middlewareForm.toolAuth.mode.enforceHelp' : 'middlewareForm.toolAuth.mode.observeHelp')}
        </p>
      </div>

      <fieldset className="space-y-2">
        <legend className={labelClass}>{t('middlewareForm.toolAuth.default.label')}</legend>
        <FormRadio
          id="mw-ta-default-deny"
          name="mw-ta-default"
          label={t('middlewareForm.toolAuth.default.deny')}
          helpText={t('middlewareForm.toolAuth.default.denyHelp')}
          checked={draft.default === 'deny'}
          onChange={() => setDraft((prev) => ({ ...prev, default: 'deny' }))}
          disabled={disabled}
        />
        <FormRadio
          id="mw-ta-default-allow"
          name="mw-ta-default"
          label={t('middlewareForm.toolAuth.default.allow')}
          helpText={t('middlewareForm.toolAuth.default.allowHelp')}
          checked={draft.default === 'allow'}
          onChange={() => setDraft((prev) => ({ ...prev, default: 'allow' }))}
          disabled={disabled}
        />
      </fieldset>

      <div className="space-y-3">
        <p className={helpClass}>
          {t(draft.default === 'deny' ? 'middlewareForm.toolAuth.pickerHelpDeny' : 'middlewareForm.toolAuth.pickerHelpAllow')}
        </p>
        {catalog.status === 'error' && (
          <p role="alert" className="text-xs text-error dark:text-error-dark">{t('middlewareForm.toolAuth.catalogFailed')}</p>
        )}
        <ToolPicker
          appId={appId}
          selected={selected}
          onToggle={toggleTool}
          onAddCustom={addCustomTool}
          onToolSchema={onToolSchema}
          extraGroups={extraGroups}
          disabled={disabled}
          ariaDescribedBy={groupDescribedBy}
          error={groupError}
        />
      </div>

      {selected.some((name) => !isServerTool(name)) && (
        <div className="space-y-2">
          <p className={labelClass}>{t('middlewareForm.toolAuth.rules.title')}</p>
          {selected.filter((name) => !isServerTool(name)).map((name) => {
            const tool = draft.tools[name];
            const errorCount = Object.keys(fieldErrors).filter((id) => id.startsWith(`mw-ta-${tool.uid}-`)).length;
            return (
              <ExpansionDetails
                key={tool.uid}
                open={panelOpen[tool.uid] ?? tool.rows.length > 0}
                onOpenChange={(open) => setPanelOpen((prev) => ({ ...prev, [tool.uid]: open }))}
                header={<code className="text-sm">{name}</code>}
                headerExtra={(
                  <span className="flex shrink-0 items-center gap-2">
                    {errorCount > 0 && (
                      <Badge variant="error" label={t('middlewareForm.toolAuth.rules.errorsBadge', { count: errorCount })} />
                    )}
                    <Badge
                      variant={tool.rows.length > 0 ? 'secondary' : 'default'}
                      label={t('middlewareForm.toolAuth.rules.count', { count: tool.rows.length })}
                    />
                  </span>
                )}
              >
                <ToolRulesEditor
                  name={name}
                  tool={tool}
                  schema={catalogSchemas.get(name) ?? mcpSchemas.get(name)}
                  disabled={disabled}
                  fieldErrors={fieldErrors}
                  warnings={ruleWarnings}
                  onChange={patchTool}
                />
              </ExpansionDetails>
            );
          })}
        </div>
      )}

      {warnings.includes('observe') && (
        <Alert type="info" message={t('middlewareForm.toolAuth.warnings.observe')} />
      )}
      {blockingNotes.length > 0 && (
        <Alert
          type="warning"
          message={(
            <ul className="list-disc space-y-1 pl-4">
              {blockingNotes.map((key) => <li key={key}>{t(`middlewareForm.toolAuth.warnings.${key}`)}</li>)}
            </ul>
          )}
        />
      )}
    </div>
  );
}

export default ToolAuthorizationFields;
