import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import type { ToolStats } from '../../types/metrics';
import { ChartCard } from './TimeseriesCharts';
import { formatCount, formatMs, formatPercent } from './format';
import Table, { type TableColumn } from '../ui/Table';
import { Badge } from '../ui/Badge';
import { ChevronDown } from 'lucide-react';
import { TOOL_POLICY_REASONS } from '../../utils/toolAuthorization';

const KNOWN_REASONS: ReadonlySet<string> = new Set(TOOL_POLICY_REASONS);

/** Translated label for a policy reason; unrecognised values fall back to the generic "unknown reason" label. */
export function reasonLabel(t: TFunction, reason: string): string {
  return t(`metricsDashboard.tools.reasons.${KNOWN_REASONS.has(reason) ? reason : 'unknown'}`);
}

function BlockedCell({ count, byReason, toolName, detailsKey }: Readonly<{
  count: number;
  byReason?: Record<string, number>;
  toolName: string;
  detailsKey: 'deniedDetails' | 'wouldDenyDetails';
}>) {
  const { t } = useTranslation('common');
  if (!count) return <span>{formatCount(0)}</span>;
  const entries = Object.entries(byReason ?? {}).sort((a, b) => b[1] - a[1]);
  if (!entries.length) return <span>{formatCount(count)}</span>;
  return (
    <details className="group inline-block text-right">
      <summary
        className="inline-flex cursor-pointer list-none items-center gap-1 rounded px-1 tabular-nums text-fg focus:outline-none focus-visible:ring-2 focus-visible:ring-focus dark:text-fg-dark dark:focus-visible:ring-focus-dark [&::-webkit-details-marker]:hidden"
        aria-label={t(`metricsDashboard.tools.${detailsKey}`, { tool: toolName, count: formatCount(count) })}
      >
        {formatCount(count)}
        <ChevronDown className="h-3 w-3 shrink-0 transition-transform group-open:rotate-180 motion-reduce:transition-none" aria-hidden="true" />
      </summary>
      <ul className="mt-1 space-y-0.5 text-left" aria-label={t('metricsDashboard.tools.byReason')}>
        {entries.map(([reason, n]) => (
          <li key={reason} className="flex justify-between gap-3 whitespace-nowrap">
            <span>{reasonLabel(t, reason)}</span>
            <span className="tabular-nums">{formatCount(n)}</span>
          </li>
        ))}
      </ul>
    </details>
  );
}

export function ToolsTable({ tools }: { tools: ToolStats[] | null }) {
  const { t } = useTranslation('common');
  const typeLabels: Record<ToolStats['tool_type'], string> = {
    AGENT: t('metricsDashboard.tools.types.subAgent'),
    MCP: 'MCP',
    A2A: 'A2A',
    RETRIEVER: t('metricsDashboard.tools.types.knowledgeBase'),
    BUILTIN: t('metricsDashboard.tools.types.builtIn'),
  };
  const columns: TableColumn<ToolStats>[] = [
    {
      header: t('metricsDashboard.tools.tool'),
      className: 'max-w-[16rem] py-2 pr-4',
      render: (tool) => (
        <span className="block truncate font-mono text-xs text-fg dark:text-fg-dark" title={tool.tool_name}>
          {tool.tool_name}
        </span>
      ),
    },
    {
      header: t('metricsDashboard.tools.type'),
      className: 'py-2 pr-4',
      render: (tool) => <Badge label={typeLabels[tool.tool_type] ?? tool.tool_type} variant="default" />,
    },
    {
      header: t('metricsDashboard.tools.calls'),
      headerClassName: 'text-right',
      className: 'whitespace-nowrap py-2 pr-4 text-right tabular-nums text-xs text-fg-secondary dark:text-fg-secondary-dark',
      render: (tool) => formatCount(tool.calls),
    },
    {
      header: t('metricsDashboard.table.errorRate'),
      headerClassName: 'whitespace-nowrap text-right',
      className: 'whitespace-nowrap py-2 pr-4 text-right tabular-nums text-xs text-fg-secondary dark:text-fg-secondary-dark',
      render: (tool) => formatPercent(tool.error_rate),
    },
    {
      header: t('metricsDashboard.tools.denied'),
      headerClassName: 'whitespace-nowrap text-right',
      className: 'py-2 pr-4 text-right align-top tabular-nums text-xs text-fg-secondary dark:text-fg-secondary-dark',
      render: (tool) => <BlockedCell count={tool.denied ?? 0} byReason={tool.denied_by_reason} toolName={tool.tool_name} detailsKey="deniedDetails" />,
    },
    {
      header: t('metricsDashboard.tools.wouldDeny'),
      headerClassName: 'whitespace-nowrap text-right',
      className: 'py-2 pr-4 text-right align-top tabular-nums text-xs text-fg-secondary dark:text-fg-secondary-dark',
      render: (tool) => <BlockedCell count={tool.would_deny ?? 0} byReason={tool.would_deny_by_reason} toolName={tool.tool_name} detailsKey="wouldDenyDetails" />,
    },
    {
      header: t('metricsDashboard.tools.average'),
      headerClassName: 'text-right',
      className: 'whitespace-nowrap py-2 pr-4 text-right tabular-nums text-xs text-fg-secondary dark:text-fg-secondary-dark',
      render: (tool) => formatMs(tool.avg_duration_ms),
    },
    {
      header: 'p95',
      headerClassName: 'text-right',
      className: 'whitespace-nowrap py-2 text-right tabular-nums text-xs text-fg-secondary dark:text-fg-secondary-dark',
      render: (tool) => formatMs(tool.p95_duration_ms),
    },
  ];

  return (
    <ChartCard title={t('metricsDashboard.tools.title')} subtitle={t('metricsDashboard.tools.description')}>
      <Table
        columns={columns}
        data={tools ?? []}
        keyExtractor={(tool) => `${tool.tool_type}:${tool.tool_name}`}
        emptyMessage={tools === null ? t('metricsDashboard.loading') : t('metricsDashboard.tools.noCalls')}
        emptyIcon={tools === null ? null : undefined}
      />
    </ChartCard>
  );
}
