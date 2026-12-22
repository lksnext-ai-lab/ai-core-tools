import { memo, useEffect, useId, useMemo, useRef, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { apiService } from '../../services/api';
import type { MCPConfig } from '../../core/types';
import { agentToolName } from '../../constants/middlewares';
import { ButtonApp } from '../ui/ButtonApp';
import { FormField } from '../ui/FormField';

interface ToolOption {
  name: string;
  label: string;
}

export interface ToolPickerExtraGroup {
  readonly id: string;
  readonly label: string;
  readonly tools: readonly { readonly name: string; readonly description?: string }[];
}

export interface ToolPickerProps {
  readonly appId: number;
  /** Names of the selected tools. */
  readonly selected: readonly string[];
  readonly onToggle: (name: string) => void;
  /** Called with the trimmed, non-empty name typed in the "other tool" input. */
  readonly onAddCustom: (name: string) => void;
  readonly disabled?: boolean;
  /** Rendered right after each tool's checkbox (agent, A2A, MCP and extra groups). Keep it referentially stable. */
  readonly renderToolExtra?: (name: string) => ReactNode;
  /** Additional fieldset groups rendered after the MCP servers (empty groups render nothing). Keep it referentially stable. */
  readonly extraGroups?: readonly ToolPickerExtraGroup[];
  /**
   * Called when the tools of an MCP server load, with each tool's args schema. Tools without a
   * usable (non-empty object) schema are not reported. Keep it referentially stable.
   */
  readonly onToolSchema?: (name: string, argsSchema: Readonly<Record<string, unknown>>) => void;
  /** Id of the element describing the custom-tool input (e.g. the form's group error). */
  readonly ariaDescribedBy?: string;
  /** Rendered under the custom-tool input, e.g. the form's group error message. */
  readonly error?: ReactNode;
}

const labelClass = 'block text-sm font-medium text-fg dark:text-fg-dark mb-1';

function ToolPickerImpl({
  appId, selected, onToggle, onAddCustom, disabled = false, renderToolExtra, extraGroups, onToolSchema,
  ariaDescribedBy, error,
}: Readonly<ToolPickerProps>) {
  const { t } = useTranslation('common');
  const [agentTools, setAgentTools] = useState<ToolOption[]>([]);
  const [a2aTools, setA2aTools] = useState<ToolOption[]>([]);
  const [mcpConfigs, setMcpConfigs] = useState<MCPConfig[]>([]);
  const [mcpTools, setMcpTools] = useState<Record<number, ToolOption[] | string>>({});
  const [loadingMcp, setLoadingMcp] = useState<number | null>(null);
  const [customTool, setCustomTool] = useState('');
  const groupBaseId = useId();

  const appIdRef = useRef(appId);
  appIdRef.current = appId;

  useEffect(() => {
    let cancelled = false;
    setAgentTools([]);
    setA2aTools([]);
    setMcpConfigs([]);
    setMcpTools({});
    setLoadingMcp(null);
    apiService.getAgents(appId)
      .then((agents) => {
        if (cancelled) return;
        setAgentTools(agents.filter((a) => a.is_tool).map((a) => ({ name: agentToolName(a.name), label: a.name })));
      })
      .catch(() => { if (!cancelled) setAgentTools([]); });
    apiService.getMCPConfigs(appId)
      .then((list) => { if (!cancelled) setMcpConfigs(list); })
      .catch(() => { if (!cancelled) setMcpConfigs([]); });
    // A failed load only hides the remote-agent options; the other tools stay selectable.
    apiService.getA2AConnections(appId)
      .then((list) => {
        if (!cancelled) setA2aTools(list.map((c) => ({ name: c.tool_name, label: c.name })));
      })
      .catch(() => { if (!cancelled) setA2aTools([]); });
    return () => { cancelled = true; };
  }, [appId]);

  const loadMcpTools = async (cfg: MCPConfig) => {
    const requestedAppId = appId;
    const stale = () => appIdRef.current !== requestedAppId;
    setLoadingMcp(cfg.config_id);
    try {
      const result = await apiService.testMCPConnection(requestedAppId, cfg.config_id);
      if (stale()) return;
      const loaded = result.status === 'success' ? (result.tools ?? []) : [];
      if (onToolSchema) {
        loaded.forEach((tool) => {
          const args = tool.args;
          if (typeof args === 'object' && args !== null && Object.keys(args).length > 0) onToolSchema(tool.name, args);
        });
      }
      setMcpTools((prev) => ({
        ...prev,
        [cfg.config_id]: result.status === 'success'
          ? loaded.map((tool) => ({ name: tool.name, label: tool.name }))
          : result.message || t('middlewareForm.mcp.connectionFailed'),
      }));
    } catch (err) {
      if (stale()) return;
      setMcpTools((prev) => ({
        ...prev,
        [cfg.config_id]: err instanceof Error ? err.message : t('middlewareForm.mcp.loadToolsFailed'),
      }));
    } finally {
      if (!stale()) setLoadingMcp(null);
    }
  };

  const addCustomTool = () => {
    const toolName = customTool.trim();
    if (toolName) onAddCustom(toolName);
    setCustomTool('');
  };

  const selectedSet = useMemo(() => new Set(selected), [selected]);
  const isSelected = (name: string) => selectedSet.has(name);
  const knownNames = useMemo(() => new Set<string>([
    ...agentTools.map((x) => x.name),
    ...a2aTools.map((x) => x.name),
    ...Object.values(mcpTools).flatMap((v) => (Array.isArray(v) ? v.map((x) => x.name) : [])),
    ...(extraGroups ?? []).flatMap((g) => g.tools.map((x) => x.name)),
  ]), [agentTools, a2aTools, mcpTools, extraGroups]);
  const extraSelected = useMemo(() => selected.filter((name) => !knownNames.has(name)), [selected, knownNames]);

  return (
    <>
      <fieldset className="space-y-2">
        <legend className={labelClass}>{t('middlewareForm.approval.agentsAsTools')}</legend>
        {agentTools.length === 0 && (
          <p className="text-xs text-fg-secondary dark:text-fg-secondary-dark">{t('middlewareForm.approval.noAgents')}</p>
        )}
        {agentTools.map((tool) => (
          <div key={tool.name}>
            <FormField
              id={`mw-agent-tool-${tool.name}`}
              type="checkbox"
              label={<>{tool.label} <code className="text-xs text-fg-secondary dark:text-fg-secondary-dark">{tool.name}</code></>}
              checked={isSelected(tool.name)}
              onChange={() => onToggle(tool.name)}
              disabled={disabled}
              className="flex items-center gap-2"
            />
            {renderToolExtra?.(tool.name)}
          </div>
        ))}
      </fieldset>
      <fieldset className="space-y-2">
        <legend className={labelClass}>{t('middlewareForm.approval.a2aTools')}</legend>
        {a2aTools.length === 0 && (
          <p className="text-xs text-fg-secondary dark:text-fg-secondary-dark">{t('middlewareForm.approval.noA2a')}</p>
        )}
        {a2aTools.map((tool) => (
          <div key={tool.name}>
            <FormField
              id={`mw-a2a-tool-${tool.name}`}
              type="checkbox"
              label={<>{tool.label} <code className="text-xs text-fg-secondary dark:text-fg-secondary-dark">{tool.name}</code></>}
              checked={isSelected(tool.name)}
              onChange={() => onToggle(tool.name)}
              disabled={disabled}
              className="flex items-center gap-2"
            />
            {renderToolExtra?.(tool.name)}
          </div>
        ))}
      </fieldset>
      <fieldset className="space-y-2">
        <legend className={labelClass}>{t('middlewareForm.approval.mcpTools')}</legend>
        {mcpConfigs.length === 0 && (
          <p className="text-xs text-fg-secondary dark:text-fg-secondary-dark">{t('middlewareForm.approval.noMcpServers')}</p>
        )}
        <p role="status" className="sr-only">
          {loadingMcp === null ? '' : t('middlewareForm.approval.loadingToolsOf', { name: mcpConfigs.find((c) => c.config_id === loadingMcp)?.name ?? '' })}
        </p>
        {mcpConfigs.map((cfg) => {
          const tools = mcpTools[cfg.config_id];
          return (
            <div key={cfg.config_id} role="group" aria-labelledby={`${groupBaseId}-mcp-${cfg.config_id}`}
              className="rounded-lg border border-line p-3 dark:border-line-dark">
              <div className="flex items-center justify-between gap-2">
                <span id={`${groupBaseId}-mcp-${cfg.config_id}`} className="text-sm font-medium text-fg truncate dark:text-fg-dark">{cfg.name}</span>
                {!Array.isArray(tools) && (
                  <button type="button" onClick={() => void loadMcpTools(cfg)} disabled={loadingMcp !== null}
                    aria-label={loadingMcp === cfg.config_id
                      ? `${t('middlewareForm.approval.loadingTools')} ${cfg.name}`
                      : t('middlewareForm.approval.showToolsOf', { name: cfg.name })}
                    className="shrink-0 text-xs px-2 py-1 rounded focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent border border-line-strong text-fg-secondary hover:bg-surface-hover disabled:opacity-50 dark:border-line-strong-dark dark:text-fg-secondary-dark dark:hover:bg-surface-hover-dark">
                    {loadingMcp === cfg.config_id
                      ? t('middlewareForm.approval.loadingTools')
                      : t('middlewareForm.approval.showTools')}
                  </button>
                )}
              </div>
              {typeof tools === 'string' && <p role="alert" className="mt-1 text-xs text-error dark:text-error-dark">{tools}</p>}
              {Array.isArray(tools) && tools.length === 0 && (
                <p className="mt-1 text-xs text-fg-secondary dark:text-fg-secondary-dark">{t('middlewareForm.approval.noTools')}</p>
              )}
              {Array.isArray(tools) && tools.map((tool) => (
                <div key={tool.name}>
                  <FormField
                    id={`mw-mcp-tool-${cfg.config_id}-${tool.name}`}
                    type="checkbox"
                    label={<code className="text-xs">{tool.name}</code>}
                    checked={isSelected(tool.name)}
                    onChange={() => onToggle(tool.name)}
                    disabled={disabled}
                    className="mt-1 flex items-center gap-2"
                  />
                  {renderToolExtra?.(tool.name)}
                </div>
              ))}
            </div>
          );
        })}
      </fieldset>
      {(extraGroups ?? []).filter((group) => group.tools.length > 0).map((group) => (
        <fieldset key={group.id} className="space-y-2">
          <legend className={labelClass}>{group.label}</legend>
          {group.tools.map((tool) => (
            <div key={tool.name}>
              <FormField
                id={`mw-${group.id}-tool-${tool.name}`}
                type="checkbox"
                label={<>{tool.name}{tool.description && (
                  <span className="ml-1 text-xs text-fg-secondary dark:text-fg-secondary-dark">{tool.description}</span>
                )}</>}
                checked={isSelected(tool.name)}
                onChange={() => onToggle(tool.name)}
                disabled={disabled}
                className="flex items-center gap-2"
              />
              {renderToolExtra?.(tool.name)}
            </div>
          ))}
        </fieldset>
      ))}
      <div>
        <div className="flex gap-2">
          <FormField id="mw-custom-tool" label={t('middlewareForm.approval.otherTool')} className="min-w-0 flex-1" value={customTool} onChange={(e) => setCustomTool(e.target.value)}
            onKeyDown={(e) => { if (e.key === 'Enter' && !e.nativeEvent.isComposing) { e.preventDefault(); addCustomTool(); } }}
            placeholder={t('middlewareForm.approval.otherToolPlaceholder')} disabled={disabled}
            ariaDescribedBy={ariaDescribedBy} />
          <ButtonApp
            type="button"
            label={t('middlewareForm.approval.addTool')}
            onClick={addCustomTool}
            disabled={!customTool.trim() || disabled}
            variant="primary"
            size="control"
            className="shrink-0 self-end"
          />
        </div>
        <div className="mt-2 grid grid-cols-1 gap-x-4 gap-y-2 sm:grid-cols-3">
          {extraSelected.map((toolName) => (
            <div key={toolName}>
              <FormField
                id={`mw-extra-tool-${toolName}`}
                type="checkbox"
                label={toolName}
                checked
                onChange={() => onToggle(toolName)}
                className="flex items-center gap-2"
              />
              {renderToolExtra?.(toolName)}
            </div>
          ))}
        </div>
        {error}
      </div>
    </>
  );
}

const ToolPicker = memo(ToolPickerImpl);

export default ToolPicker;
