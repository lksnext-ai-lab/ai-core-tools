import { useEffect, useId, useState } from 'react';
import { RefreshCw } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { apiService, type AgentMcpToolPolicy, type McpToolCatalog, type McpToolProfile, type McpToolRef } from '../../services/api';
import Alert from '../ui/Alert';
import ButtonApp from '../ui/ButtonApp';
import { FormCheckbox, FormSelect } from '../ui/FormField';
import { MCP_TOOL_POLICY_MODES, isMcpToolPolicyMode } from './mcpToolPolicy';

const toolKey = ({ server, tool }: McpToolRef) => JSON.stringify([server, tool]);

type CatalogState =
  | { readonly status: 'idle' | 'loading' | 'failed' }
  | { readonly status: 'loaded'; readonly catalog: McpToolCatalog };

export interface AgentMcpToolPolicyEditorProps {
  readonly appId: number;
  readonly configId: number;
  readonly name: string;
  readonly policy?: AgentMcpToolPolicy;
  readonly onChange: (policy: AgentMcpToolPolicy) => void;
  /** Overrides the generated id of the mode select (used to focus the first invalid link). */
  readonly selectId?: string;
  /** Validation message shown on the mode select. */
  readonly error?: string;
}

export function AgentMcpToolPolicyEditor({
  appId, configId, name, policy, onChange, selectId, error,
}: AgentMcpToolPolicyEditorProps) {
  const { t } = useTranslation('common', { keyPrefix: 'agentFormPage.advanced.mcpPolicy' });
  const generatedId = useId();
  // No preselected mode: a new link (or a legacy one that grants no tools) needs an explicit choice.
  const mode = policy && isMcpToolPolicyMode(policy.mode) ? policy.mode : '';

  return (
    <div className="min-w-0 space-y-3 border-t border-line pt-4 dark:border-line-dark">
      <FormSelect
        id={selectId ?? generatedId}
        label={t('label', { name })}
        value={mode}
        error={error}
        options={[
          { value: '', label: t('choose') },
          ...MCP_TOOL_POLICY_MODES.map(value => ({ value, label: t(value) })),
        ]}
        onChange={event => {
          const nextMode = MCP_TOOL_POLICY_MODES.find(option => option === event.target.value);
          if (!nextMode || nextMode === mode) return;
          onChange(nextMode === 'profiles'
            ? { config_id: configId, mode: nextMode, profile_ids: [] }
            : { config_id: configId, mode: nextMode, tools: [] });
        }}
      />
      {mode === 'custom' && (
        <McpCatalogToolPicker
          key={`${appId}:${configId}`}
          appId={appId}
          configId={configId}
          tools={policy?.tools ?? []}
          onChange={tools => onChange({ config_id: configId, mode: 'custom', tools })}
        />
      )}
      {mode === 'profiles' && (
        <McpProfileSelection
          key={`${appId}:${configId}`}
          appId={appId}
          configId={configId}
          profileIds={policy?.mode === 'profiles' ? policy.profile_ids : []}
          onChange={profile_ids => onChange({ config_id: configId, mode: 'profiles', profile_ids })}
        />
      )}
    </div>
  );
}

interface McpProfileSelectionProps {
  readonly appId: number;
  readonly configId: number;
  readonly profileIds: readonly number[];
  readonly onChange: (profileIds: readonly number[]) => void;
}

function McpProfileSelection({ appId, configId, profileIds, onChange }: McpProfileSelectionProps) {
  const { t } = useTranslation('common', { keyPrefix: 'agentFormPage.advanced.mcpPolicy' });
  const id = useId();
  const [attempt, setAttempt] = useState(0);
  const [result, setResult] = useState<readonly McpToolProfile[] | 'loading' | 'failed'>('loading');

  useEffect(() => {
    let active = true;
    async function load() {
      try {
        const profiles = await apiService.getMCPToolProfiles(appId, configId);
        if (active) setResult(profiles.filter(profile => profile.config_id === configId));
      } catch {
        if (active) setResult('failed');
      }
    }
    void load();
    return () => { active = false; };
  }, [appId, configId, attempt]);

  const profiles = typeof result === 'string' ? [] : result;
  const missing = profileIds.filter(profileId => !profiles.some(profile => profile.profile_id === profileId));
  const tools = new Map(profiles.filter(profile => profileIds.includes(profile.profile_id))
    .flatMap(profile => profile.tools.map(tool => [toolKey(tool), tool] as const)));

  function handleProfileChange(profileId: number, checked: boolean) {
    onChange(checked ? [...profileIds, profileId] : profileIds.filter(id => id !== profileId));
  }

  return (
    <div className="space-y-3">
      {result === 'loading' && <Alert type="info" message={t('profileLoading')} />}
      {result === 'failed' && (
        <>
          <Alert type="error" message={t('profileFailed')} />
          <ButtonApp type="button" variant="secondary" size="small" label={t('profileRetry')} onClick={() => {
            setResult('loading');
            setAttempt(value => value + 1);
          }} />
        </>
      )}
      {typeof result !== 'string' && !profiles.length && <Alert type="info" message={t('profileEmpty')} />}
      {(profiles.length > 0 || missing.length > 0) && (
        <fieldset className="min-w-0 space-y-1">
          <legend className="text-sm font-medium text-fg dark:text-fg-dark">{t('profiles')}</legend>
          {profiles.map(profile => (
            <FormCheckbox key={profile.profile_id} id={`${id}-${profile.profile_id}`} className="break-all"
              label={profile.name} checked={profileIds.includes(profile.profile_id)}
              onChange={event => handleProfileChange(profile.profile_id, event.target.checked)} />
          ))}
          {missing.map(profileId => (
            <FormCheckbox key={profileId} id={`${id}-${profileId}`} label={t('profileUnavailable', { id: profileId })}
              checked onChange={event => handleProfileChange(profileId, event.target.checked)} />
          ))}
        </fieldset>
      )}
      <div className="text-sm text-fg-secondary dark:text-fg-secondary-dark" aria-live="polite">
        <p className="font-medium">{t('profileTools')}</p>
        {tools.size > 0 ? (
          <ul className="list-inside list-disc break-all">
            {[...tools].map(([key, tool]) => <li key={key}>{t('toolReference', { ...tool })}</li>)}
          </ul>
        ) : (!profileIds.length || !missing.length) && <p>{t('profileNoTools')}</p>}
      </div>
    </div>
  );
}

export interface McpCatalogToolPickerProps {
  readonly appId: number;
  readonly configId: number;
  readonly tools: readonly McpToolRef[];
  readonly onChange: (tools: readonly McpToolRef[]) => void;
}

export function McpCatalogToolPicker({ appId, configId, tools, onChange }: McpCatalogToolPickerProps) {
  const { t } = useTranslation('common', { keyPrefix: 'agentFormPage.advanced.mcpPolicy' });
  const id = useId();
  const [state, setState] = useState<CatalogState>({ status: 'idle' });
  const catalog = state.status === 'loaded' ? state.catalog : undefined;
  const selected = new Set(tools.map(toolKey));
  const servers = catalog?.servers.map(server => ({
    ...server,
    refs: server.status === 'complete'
      ? server.tools.map(tool => ({ server: server.server, tool: tool.name }))
      : [],
  })) ?? [];
  const visible = new Set(servers.flatMap(server => server.refs.map(toolKey)));
  const unlisted = tools.filter(tool => !visible.has(toolKey(tool)));
  const status = catalog?.status ?? state.status;
  const canRetry = status === 'failed' || status === 'partial' || status === 'unpublished';
  let action: 'load' | 'retry' | 'reload' = 'reload';
  if (state.status === 'idle') action = 'load';
  if (canRetry) action = 'retry';

  async function handleLoadCatalog() {
    setState({ status: 'loading' });
    try {
      const catalog = await apiService.getMCPToolsCatalog(appId, configId);
      setState({ status: 'loaded', catalog });
    } catch {
      setState({ status: 'failed' });
    }
  }

  function handleToolChange(tool: McpToolRef, checked: boolean) {
    onChange(checked ? [...tools, tool] : tools.filter(item => toolKey(item) !== toolKey(tool)));
  }

  return (
    <div className="space-y-3">
      <ButtonApp
        type="button"
        label={t(action)}
        variant="secondary"
        size="small"
        icon={<RefreshCw size={14} aria-hidden="true" />}
        loading={state.status === 'loading'}
        onClick={() => void handleLoadCatalog()}
      />
      {status === 'loading' && <Alert type="info" message={t('loading')} />}
      {status === 'empty' && <Alert type="info" message={t('empty')} />}
      {status === 'failed' && <Alert type="error" message={t('failed')} />}
      {status === 'partial' && <Alert type="warning" polite message={t('partial')} />}
      {status === 'unpublished' && <Alert type="warning" polite message={t('unpublished')} />}
      {servers.map((server, serverIndex) => (
        <fieldset key={server.server} className="min-w-0 space-y-1">
          <legend className="break-all text-sm font-medium text-fg dark:text-fg-dark">{server.server}</legend>
          {server.refs.map((tool, toolIndex) => (
            <FormCheckbox
              key={toolKey(tool)}
              id={`${id}-${serverIndex}-${toolIndex}`}
              className="break-all"
              label={tool.tool}
              checked={selected.has(toolKey(tool))}
              onChange={event => handleToolChange(tool, event.target.checked)}
            />
          ))}
          {server.status !== 'complete' && (
            <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">
              {t(`server.${server.status}`)}
            </p>
          )}
        </fieldset>
      ))}
      {unlisted.length > 0 && (
        <fieldset className="min-w-0 space-y-1">
          <legend className="text-sm font-medium text-fg dark:text-fg-dark">{t('unlisted')}</legend>
          {unlisted.map((tool, index) => (
            <FormCheckbox
              key={toolKey(tool)}
              id={`${id}-unlisted-${index}`}
              className="break-all"
              label={t('toolReference', { server: tool.server, tool: tool.tool })}
              checked
              onChange={event => handleToolChange(tool, event.target.checked)}
            />
          ))}
        </fieldset>
      )}
    </div>
  );
}