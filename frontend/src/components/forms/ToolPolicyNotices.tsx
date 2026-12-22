import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import type { EffectiveToolsResponse } from '../../core/types';
import Alert from '../ui/Alert';

export interface ToolPolicyNoticesProps {
  /** Null while loading or when the agent has no tool permissions. */
  readonly effective: EffectiveToolsResponse | null;
  /** The effective-tools request failed. */
  readonly loadFailed?: boolean;
}

const MAX_NAMES = 8;

function uniqueSorted(names: Iterable<string>): string[] {
  return [...new Set(names)].sort((a, b) => a.localeCompare(b));
}

/** Warnings about what the agent's tool permissions block, computed from the saved agent (effective-tools). */
export function ToolPolicyNotices(props: ToolPolicyNoticesProps) {
  const { t } = useTranslation('common');
  const notice = useNotice(props);
  if (!notice) return null;
  return (
    <>
      {notice}
      <p className="mt-1 text-xs text-fg-secondary dark:text-fg-secondary-dark">
        {t('agentFormPage.middlewares.toolPolicy.notices.savedNote')}
      </p>
    </>
  );
}

function useNotice({ effective, loadFailed = false }: ToolPolicyNoticesProps): ReactNode {
  const { t } = useTranslation('common');
  const P = 'agentFormPage.middlewares.toolPolicy.notices';

  const names = (list: readonly string[]) => {
    const shown = list.slice(0, MAX_NAMES).join(', ');
    return list.length > MAX_NAMES ? `${shown} ${t(`${P}.more`, { count: list.length - MAX_NAMES })}` : shown;
  };

  if (loadFailed) {
    return <Alert type="warning" polite message={t(`${P}.loadFailed`)} className="mt-3" />;
  }
  if (!effective) return null;
  if (effective.policy_status === 'invalid') {
    return <Alert type="error" title={t(`${P}.invalidTitle`)} message={t(`${P}.invalid`)} className="mt-3" />;
  }
  if (effective.policy_status === 'unavailable') {
    return <Alert type="warning" title={t(`${P}.unavailableTitle`)} message={t(`${P}.unavailable`)} className="mt-3" />;
  }
  if (effective.policy_status !== 'valid' || !effective.policy) return null;

  // `status` is the policy outcome: in observe mode "denied" means "would be blocked".
  const observe = effective.policy.mode === 'observe';
  const kind = observe ? 'Observe' : 'Enforce';
  const denied = effective.tools.filter((tool) => tool.status === 'denied');
  const deniedByDefault = effective.policy.default === 'deny'
    ? uniqueSorted(denied.filter((tool) => !tool.hitl).map((tool) => tool.name))
    : [];
  const hitlDenied = uniqueSorted(denied.filter((tool) => tool.hitl).map((tool) => tool.name));
  const reserved = new Set(effective.reserved_rule_names);
  const orphans = effective.orphan_rules.filter((name) => !reserved.has(name));
  const reservedRules = effective.reserved_rule_names;
  const hasMcp = effective.mcp_configs.length > 0;
  const unverified = hasMcp ? effective.unverified_rules : [];

  const items: Array<{ key: string; text: string }> = [];
  if (deniedByDefault.length > 0) {
    items.push({ key: 'denied', text: t(`${P}.denied${kind}`, { count: deniedByDefault.length, names: names(deniedByDefault) }) });
  }
  if (hitlDenied.length > 0) {
    items.push({ key: 'hitl', text: t(`${P}.hitl${kind}`, { count: hitlDenied.length, names: names(hitlDenied) }) });
  }
  if (orphans.length > 0) {
    items.push({ key: 'orphan', text: t(`${P}.orphan`, { count: orphans.length, names: names(orphans) }) });
  }
  if (reservedRules.length > 0) {
    items.push({ key: 'reserved', text: t(`${P}.reserved`, { count: reservedRules.length, names: names(reservedRules) }) });
  }
  if (hasMcp) {
    items.push({ key: 'mcp', text: t(`${P}.mcp`) });
    if (unverified.length > 0) {
      items.push({ key: 'unverified', text: t(`${P}.unverified`, { count: unverified.length, names: names(unverified) }) });
    }
  }
  if (items.length === 0) return null;

  // The MCP note alone is informative; anything else deserves a warning.
  const onlyInfo = items.every((item) => item.key === 'mcp');
  return (
    <Alert
      type={onlyInfo ? 'info' : 'warning'}
      polite
      title={t(`${P}.title`)}
      className="mt-3"
      message={(
        <ul className="list-disc pl-4 space-y-1 [overflow-wrap:anywhere]">
          {items.map((item) => <li key={item.key}>{item.text}</li>)}
        </ul>
      )}
    />
  );
}
