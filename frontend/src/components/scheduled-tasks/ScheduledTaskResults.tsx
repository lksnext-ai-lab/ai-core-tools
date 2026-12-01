import { ChevronRight, Paperclip } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import type { ScheduledTaskRun } from '../../services/api';
import { RunStatusBadge } from './RunStatusBadge';
import { formatDateTime, outputPreview } from './format';
import ButtonLink from '../ui/ButtonLink';
import CardApp from '../ui/CardApp';

interface Props {
  readonly conversationMode: string;
  readonly runs: ScheduledTaskRun[] | null;
  readonly maxRunsRetained?: number;
  /** Full-page results view of the task; `?run=<id>` selects a run there. */
  readonly resultsHref: string;
}

/**
 * Compact run list for side panels: one line per run, each opening the
 * full-page results view. Reports are never rendered here (they are long-form
 * content and need the reading width of a page).
 */
export function ScheduledTaskResults({ conversationMode, runs, maxRunsRetained, resultsHref }: Readonly<Props>) {
  const { t } = useTranslation('common');
  const continuous = conversationMode === 'continuous';
  const runHref = (run: ScheduledTaskRun) => `${resultsHref}?run=${run.id}`;
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="font-display text-[17px] font-medium text-fg dark:text-fg-dark">
            {continuous ? t('scheduledTaskDetailPage.results.conversation') : t('scheduledTaskDetailPage.results.runs')}
          </h3>
          {maxRunsRetained !== undefined && (
            <p className="text-xs text-fg-tertiary dark:text-fg-tertiary-dark">
              {t('scheduledTaskDetailPage.results.retention', { count: maxRunsRetained })}
            </p>
          )}
        </div>
        {runs !== null && runs.length > 0 && (
          <ButtonLink
            label={t('scheduledTaskDetailPage.results.openResults')}
            to={resultsHref}
            variant="secondary"
            size="small"
          />
        )}
      </div>
      {runs === null && <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">{t('scheduledTaskDetailPage.results.loading')}</p>}
      {runs !== null && runs.length === 0 && (
        <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">{t('scheduledTaskDetailPage.results.empty')}</p>
      )}
      {runs !== null && runs.length > 0 && (
        <CardApp className="!p-0 overflow-hidden">
          <ul className="divide-y divide-line dark:divide-line-dark">
            {runs.map((run) => (
              <li key={run.id}>
                <Link
                  to={runHref(run)}
                  className="flex min-w-0 items-center gap-3 px-4 py-3 transition-colors hover:bg-surface-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent dark:hover:bg-surface-hover-dark"
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-sm font-medium text-fg dark:text-fg-dark">{formatDateTime(run.scheduled_time)}</span>
                      <RunStatusBadge status={run.status} />
                      {run.output_files?.length > 0 && (
                        <span className="inline-flex items-center gap-1 text-xs text-fg-secondary dark:text-fg-secondary-dark">
                          <Paperclip className="h-3 w-3" aria-hidden="true" />
                          {t('scheduledTaskDetailPage.results.fileCount', { count: run.output_files.length })}
                        </span>
                      )}
                    </div>
                    <p className="mt-1 truncate text-xs text-fg-secondary dark:text-fg-secondary-dark">
                      {run.status === 'failed'
                        ? run.error_summary
                        : outputPreview(run.output_text, 160, t('scheduledTaskDetailPage.results.imageMarker'))}
                    </p>
                  </div>
                  <ChevronRight className="h-4 w-4 flex-shrink-0 text-fg-tertiary dark:text-fg-tertiary-dark" aria-hidden="true" />
                </Link>
              </li>
            ))}
          </ul>
        </CardApp>
      )}
    </div>
  );
}
