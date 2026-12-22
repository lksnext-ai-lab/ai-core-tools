import { ArrowDown, ArrowUp, Layers, Lock } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import type { MiddlewareType } from '../../core/types';
import { useAgentEffectiveTools } from '../../hooks/useAgentEffectiveTools';
import Alert from '../ui/Alert';
import { MIDDLEWARE_TYPE_INFO } from '../../constants/middlewares';
import { Badge } from '../ui/Badge';
import { ButtonCard } from '../ui/ButtonCard';
import { ButtonApp } from '../ui/ButtonApp';
import { CardApp } from '../ui/CardApp';
import { ToolPolicyNotices } from './ToolPolicyNotices';

export interface AgentMiddlewareOption {
  middleware_id: number;
  name: string;
  description?: string;
  middleware_type: MiddlewareType;
  /** Stored config, when the caller has it (only `mode` is read). */
  config?: { mode?: string } | null;
}

interface AgentMiddlewaresCardProps {
  readonly middlewares: AgentMiddlewareOption[];
  /** Selected ids in execution order. */
  readonly selectedIds: number[];
  readonly hasMemory: boolean;
  readonly onChange: (ids: number[]) => void;
  /** Human approval needs conversation memory to pause and resume. */
  readonly onRequireMemory: () => void;
  readonly onManage: () => void;
  /** Saved agent: enables the tool-permission warnings (effective-tools). Absent for a new agent. */
  readonly appId?: number;
  readonly agentId?: number;
  /** Middleware ids of the agent as last saved: the warnings are computed from the saved agent, not the form. */
  readonly savedSelectedIds?: readonly number[];
}

const POLICY_TYPE: MiddlewareType = 'tool_authorization';

/** The tool-permissions policy always runs last (the backend ignores its `order`): keep it last here too. */
function withPolicyLast(ids: number[], byId: Map<number, AgentMiddlewareOption>): number[] {
  const isPolicy = (id: number) => byId.get(id)?.middleware_type === POLICY_TYPE;
  return [...ids.filter((id) => !isPolicy(id)), ...ids.filter(isPolicy)];
}

/** Pick an agent's middlewares (one per type) and their execution order. */
function AgentMiddlewaresCard({
  middlewares, selectedIds, hasMemory, onChange, onRequireMemory, onManage, appId, agentId, savedSelectedIds = [],
}: AgentMiddlewaresCardProps) {
  const { t } = useTranslation('common');
  const byId = new Map(middlewares.map((m) => [m.middleware_id, m]));
  // Display order: the policy is always last, whatever its position in `selectedIds`.
  const selected = withPolicyLast(selectedIds, byId)
    .map((id) => byId.get(id))
    .filter((m): m is AgentMiddlewareOption => !!m);
  const selectedTypes = new Set(selected.map((m) => m.middleware_type));
  const policy = selected.find((m) => m.middleware_type === POLICY_TYPE);
  const movableCount = selected.filter((m) => m.middleware_type !== POLICY_TYPE).length;

  // Effective tools describe the SAVED agent: fetched lazily, only when the saved agent has a policy.
  const savedPolicy = middlewares.find((m) => m.middleware_type === POLICY_TYPE && savedSelectedIds.includes(m.middleware_id));
  const effectiveTools = useAgentEffectiveTools(appId, agentId, !!policy && !!savedPolicy, savedPolicy?.middleware_id ?? null);
  const effective = effectiveTools.data;
  const loadFailed = effectiveTools.status === 'error';
  // The selected policy is not the saved one (or nothing is saved yet): warnings would describe another policy.
  const policyUnsaved = !!policy && policy.middleware_id !== savedPolicy?.middleware_id;
  const observe = (policy?.config?.mode ?? (policyUnsaved ? undefined : effective?.policy?.mode)) === 'observe';

  const toggle = (mw: AgentMiddlewareOption) => {
    if (selectedIds.includes(mw.middleware_id)) {
      onChange(withPolicyLast(selectedIds.filter((id) => id !== mw.middleware_id), byId));
      return;
    }
    if (mw.middleware_type === 'human_in_the_loop' && !hasMemory) {
      onRequireMemory();
    }
    onChange(withPolicyLast([...selectedIds, mw.middleware_id], byId));
  };

  const move = (index: number, delta: -1 | 1) => {
    const next = selected.map((m) => m.middleware_id);
    // The pinned policy is never part of a swap (and has no buttons).
    const target = index + delta;
    [next[index], next[target]] = [next[target], next[index]];
    onChange(withPolicyLast(next, byId));
  };

  return (
    <CardApp
      titulo={t('agentFormPage.middlewares.title')}
      icon={Layers}
      subtitulo={t('agentFormPage.middlewares.subtitle')}
    >
       {middlewares.length === 0 ? (
        <div className="text-center py-8">
          <div className="w-16 h-16 rounded-full bg-bronze-bg-soft dark:bg-bronze-bg-soft-dark  flex items-center justify-center mx-auto mb-4">
            <Layers className="w-8 h-8 text-bronze dark:text-bronze-dark" />
          </div>
          <h4 className="text-lg font-medium text-fg dark:text-fg-dark mb-2">
            {t('agentFormPage.middlewares.emptyTitle')}
          </h4>
          <p className="text-fg-tertiary dark:text-fg-tertiary-dark mb-4">
            {t('agentFormPage.middlewares.emptyDescription')}
          </p>
          <ButtonApp
            label={t('agentFormPage.middlewares.manage')}
            onClick={onManage}
            variant="primary"
            size="medium"
            icon={<Layers className="w-4 h-4" />}
            className="mx-auto mb-4"
          />
        </div>
      ) : (
        <>
          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
            {middlewares.map((mw) => {
              const isSelected = selectedIds.includes(mw.middleware_id);
              // LangChain allows one middleware of each type per agent.
              const blocked = !isSelected && selectedTypes.has(mw.middleware_type);
              const typeLabel = t(`middlewaresPage.types.${mw.middleware_type}.label`);
              const helpText = [
                blocked
                  ? t('agentFormPage.middlewares.onlyOnePerType')
                  : mw.description || t(`middlewaresPage.types.${mw.middleware_type}.description`),
                mw.middleware_type === 'human_in_the_loop' && !isSelected && !blocked && !hasMemory
                  ? t('agentFormPage.middlewares.memoryEnabled')
                  : undefined,
              ].filter(Boolean).join(' ');
              return (
                <ButtonCard
                  key={mw.middleware_id}
                  onClick={() => toggle(mw)}
                  ariaLabel={t('agentFormPage.middlewares.selectMiddleware', { name: mw.name })}
                  disabled={blocked}
                  variant="selectable-check"
                  selected={isSelected}
                  checkboxLabel={mw.name}
                  checkboxHelpText={helpText}
                  // Long names/descriptions without spaces wrap inside the card instead of overflowing.
                  className="min-w-0 [overflow-wrap:anywhere]"
                >
                  {mw.middleware_type === POLICY_TYPE && isSelected && observe && (
                    <Badge label={t('agentFormPage.middlewares.toolPolicy.observeBadge')} variant="warning" className="mt-2 self-start" />
                  )}
                  {mw.name !== MIDDLEWARE_TYPE_INFO[mw.middleware_type]?.label && (
                    <Badge label={typeLabel} variant="default" className="mt-2 self-start" />
                  )}
                </ButtonCard>
              );
            })}
          </div>

          {selected.length > 1 && (
            <div className="mt-6">
              <h4 className="text-sm font-semibold text-fg dark:text-fg-dark">
                {t('agentFormPage.middlewares.executionOrder')}
              </h4>
              <p className="text-xs text-fg-secondary dark:text-fg-secondary-dark mb-2">
                {t('agentFormPage.middlewares.executionOrderHelp')}
              </p>
              <ol className="space-y-2">
                {selected.map((mw, index) => {
                  if (mw.middleware_type === POLICY_TYPE) {
                    return (
                      <li
                        key={mw.middleware_id}
                        className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-surface dark:bg-surface-dark border border-line dark:border-line-dark p-3"
                      >
                        <span className="text-sm text-fg dark:text-fg-dark min-w-0 flex items-center gap-2">
                          <Lock className="w-4 h-4 shrink-0 text-fg-secondary dark:text-fg-secondary-dark" aria-hidden="true" />
                          <span className="text-fg-secondary dark:text-fg-secondary-dark tabular-nums">{index + 1}.</span>
                          <span className="truncate">{mw.name}</span>
                        </span>
                        <span className="flex shrink-0 items-center gap-2">
                          {observe && (
                            <Badge label={t('agentFormPage.middlewares.toolPolicy.observeBadge')} variant="warning" />
                          )}
                          <Badge label={t('agentFormPage.middlewares.toolPolicy.alwaysLast')} variant="default" />
                        </span>
                        <span className="basis-full text-xs text-fg-secondary dark:text-fg-secondary-dark">
                          {t('agentFormPage.middlewares.toolPolicy.pinnedHelp')}
                        </span>
                      </li>
                    );
                  }
                  return (
                    <li
                      key={mw.middleware_id}
                      className="flex items-center justify-between gap-2 rounded-lg bg-surface dark:bg-surface-dark border border-line dark:border-line-dark p-3"
                    >
                      <span className="text-sm text-fg dark:text-fg-dark min-w-0 truncate">
                        <span className="text-fg-secondary dark:text-fg-secondary-dark tabular-nums mr-2">{index + 1}.</span>
                        {mw.name}
                      </span>
                      <span className="flex shrink-0 gap-1">
                        <button
                          type="button"
                          onClick={() => move(index, -1)}
                          disabled={index === 0}
                          aria-label={t('agentFormPage.middlewares.moveUp', { name: mw.name })}
                          className="p-1 rounded text-fg-secondary dark:text-fg-secondary-dark hover:bg-surface-hover disabled:opacity-30 disabled:hover:bg-transparent focus:outline-none focus-visible:ring-2 focus-visible:ring-focus dark:focus-visible:ring-focus-dark"
                        >
                          <ArrowUp className="w-4 h-4" aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          onClick={() => move(index, 1)}
                          disabled={index === movableCount - 1}
                          aria-label={t('agentFormPage.middlewares.moveDown', { name: mw.name })}
                          className="p-1 rounded text-fg-secondary dark:text-fg-secondary-dark hover:bg-surface-hover disabled:opacity-30 disabled:hover:bg-transparent focus:outline-none focus-visible:ring-2 focus-visible:ring-focus dark:focus-visible:ring-focus-dark"
                        >
                          <ArrowDown className="w-4 h-4" aria-hidden="true" />
                        </button>
                      </span>
                    </li>
                  );
                })}
              </ol>
            </div>
          )}

          {policy && policyUnsaved && (
            <Alert type="info" polite message={t('agentFormPage.middlewares.toolPolicy.notices.saveToRefresh')} className="mt-3" />
          )}
          {policy && !policyUnsaved && <ToolPolicyNotices effective={effective} loadFailed={loadFailed} />}
        </>
      )}
    </CardApp>
  );
}

export default AgentMiddlewaresCard;
