import { useRef, type ReactNode } from 'react';
import { ChevronLeft, ChevronRight, Copy, Paperclip, Printer } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import type { ScheduledTaskRun } from '../../services/api';
import Alert from '../ui/Alert';
import ButtonApp from '../ui/ButtonApp';
import ButtonCard from '../ui/ButtonCard';
import CardApp from '../ui/CardApp';
import InlineFileDownload from '../playground/InlineFileDownload';
import MessageContent from '../playground/MessageContent';
import { RunStatusBadge } from './RunStatusBadge';
import { formatDateTime, outputPreview, runDuration } from './format';
import { printElement } from './printRun';

export interface RunsBrowserProps {
  /** Task name: heading of the printed report and default PDF file name. */
  readonly title: string;
  /** Runs to browse, newest first. */
  readonly runs: ScheduledTaskRun[];
  /** Run shown in the reading pane; falls back to the newest run when missing or unknown. */
  readonly selectedRunId: number | null;
  readonly onSelect: (runId: number) => void;
  readonly resolveFileUrl: (runId: number, fileId: string) => Promise<string>;
  readonly maxRunsRetained?: number;
  /** Extra content under the selected run's output (e.g. delivery status). */
  readonly renderRunExtras?: (run: ScheduledTaskRun) => ReactNode;
}

/**
 * Results of a scheduled task at full page width: run history on the left,
 * the selected run's report on the right (one run at a time, reading width).
 */
export function RunsBrowser({
  title,
  runs,
  selectedRunId,
  onSelect,
  resolveFileUrl,
  maxRunsRetained,
  renderRunExtras,
}: Readonly<RunsBrowserProps>) {
  const { t } = useTranslation('common');
  const index = Math.max(0, runs.findIndex((run) => run.id === selectedRunId));
  const selected = runs[index];
  const newer = index > 0 ? runs[index - 1] : undefined;
  const older = index < runs.length - 1 ? runs[index + 1] : undefined;

  return (
    <div className="grid gap-6 lg:grid-cols-[minmax(0,18rem)_minmax(0,1fr)]">
      <nav aria-label={t('scheduledTaskDetailPage.results.historyLabel')} className="min-w-0">
        <ul className="flex max-h-80 flex-col gap-2 overflow-y-auto lg:max-h-none">
          {runs.map((run) => (
            <li key={run.id}>
              <ButtonCard
                variant="selectable"
                selected={run.id === selected.id}
                onClick={() => onSelect(run.id)}
                ariaLabel={formatDateTime(run.scheduled_time)}
              >
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-sm font-medium text-fg dark:text-fg-dark">{formatDateTime(run.scheduled_time)}</span>
                  <RunStatusBadge status={run.status} />
                  {run.output_files?.length > 0 && (
                    <span className="inline-flex items-center gap-1 text-xs text-fg-secondary dark:text-fg-secondary-dark">
                      <Paperclip className="h-3 w-3" aria-hidden="true" />
                      {run.output_files.length}
                    </span>
                  )}
                </div>
                <p className="mt-1 line-clamp-2 text-xs text-fg-secondary dark:text-fg-secondary-dark">
                  {run.status === 'failed'
                    ? run.error_summary
                    : outputPreview(run.output_text, 120, t('scheduledTaskDetailPage.results.imageMarker'))}
                </p>
              </ButtonCard>
            </li>
          ))}
        </ul>
        {maxRunsRetained !== undefined && (
          <p className="mt-3 text-xs text-fg-tertiary dark:text-fg-tertiary-dark">
            {t('scheduledTaskDetailPage.results.retention', { count: maxRunsRetained })}
          </p>
        )}
      </nav>

      <div className="min-w-0 space-y-4">
        <RunReader title={title} run={selected} resolveFileUrl={resolveFileUrl} newer={newer} older={older} onSelect={onSelect} />
        {renderRunExtras?.(selected)}
      </div>
    </div>
  );
}

interface RunReaderProps {
  readonly title: string;
  readonly run: ScheduledTaskRun;
  readonly newer?: ScheduledTaskRun;
  readonly older?: ScheduledTaskRun;
  readonly onSelect: (runId: number) => void;
  readonly resolveFileUrl: RunsBrowserProps['resolveFileUrl'];
}

/** Reading pane for one run: metadata, its files, then the report. */
function RunReader({ title, run, newer, older, onSelect, resolveFileUrl }: RunReaderProps) {
  const { t } = useTranslation('common');
  const articleRef = useRef<HTMLElement>(null);
  const duration = runDuration(run);
  const files = run.output_files ?? [];
  const outputText = run.output_text ?? '';

  const copyOutput = async () => {
    try {
      await navigator.clipboard.writeText(outputText);
      toast.success(t('scheduledTaskDetailPage.results.copied'));
    } catch {
      toast.error(t('scheduledTaskDetailPage.results.copyFailed'));
    }
  };

  const savePdf = () => {
    if (articleRef.current) void printElement(articleRef.current, `${title} - ${formatDateTime(run.scheduled_time)}`);
  };

  return (
    <CardApp className="p-6" aria-live="polite">
      <article ref={articleRef}>
        <h1 className="run-print-only mb-2 font-display text-2xl font-medium">{title}</h1>
        <header className="flex flex-wrap items-center justify-between gap-3 border-b border-line pb-4 dark:border-line-dark">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <time dateTime={run.scheduled_time} className="font-display text-[17px] font-medium text-fg dark:text-fg-dark">
              {formatDateTime(run.scheduled_time)}
            </time>
            <RunStatusBadge status={run.status} />
            {duration && (
              <span className="text-xs text-fg-secondary dark:text-fg-secondary-dark">
                {t('scheduledTaskDetailPage.results.duration', { duration })}
              </span>
            )}
          </div>
          <div className="flex flex-wrap gap-2" data-print-exclude>
            <ButtonApp
              label={t('scheduledTaskDetailPage.results.copyOutput')}
              variant="muted"
              size="compact"
              icon={<Copy className="h-3.5 w-3.5" aria-hidden="true" />}
              disabled={!outputText}
              onClick={() => { void copyOutput(); }}
            />
            <ButtonApp
              label={t('scheduledTaskDetailPage.results.savePdf')}
              variant="muted"
              size="compact"
              icon={<Printer className="h-3.5 w-3.5" aria-hidden="true" />}
              disabled={!outputText && run.status !== 'failed'}
              onClick={savePdf}
            />
            <ButtonApp
              label={t('scheduledTaskDetailPage.results.newerRun')}
              variant="muted"
              size="compact"
              icon={<ChevronLeft className="h-3.5 w-3.5" aria-hidden="true" />}
              disabled={!newer}
              onClick={() => { if (newer) onSelect(newer.id); }}
            />
            <ButtonApp
              label={t('scheduledTaskDetailPage.results.olderRun')}
              variant="muted"
              size="compact"
              icon={<ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />}
              disabled={!older}
              onClick={() => { if (older) onSelect(older.id); }}
            />
          </div>
        </header>

        {files.length > 0 && (
          <section aria-label={t('scheduledTaskDetailPage.results.generatedFiles')} className="flex flex-wrap items-center gap-2 border-b border-line py-4 dark:border-line-dark">
            <span className="mr-1 inline-flex items-center gap-1 text-xs text-fg-secondary dark:text-fg-secondary-dark">
              <Paperclip className="h-3.5 w-3.5" aria-hidden="true" />
              {t('scheduledTaskDetailPage.results.generatedFiles')}
            </span>
            {files.map((file) => (
              <InlineFileDownload
                key={file.file_id}
                fileId={file.file_id}
                filename={file.filename}
                resolveUrl={(fileId) => resolveFileUrl(run.id, fileId)}
              />
            ))}
          </section>
        )}

        <div className="max-w-3xl pt-5">
          {run.status === 'failed' && (
            <Alert
              type="error"
              className="mb-4"
              message={<span className="whitespace-pre-wrap break-words">{run.error_summary || t('scheduledTaskDetailPage.results.runFailed')}</span>}
            />
          )}
          {run.output_text ? (
            <MessageContent content={run.output_text} resolveFileUrl={(fileId) => resolveFileUrl(run.id, fileId)} />
          ) : (
            run.status !== 'failed' && (
              <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">
                {run.status === 'succeeded' ? t('scheduledTaskDetailPage.results.noOutput') : t('scheduledTaskDetailPage.results.notFinished')}
              </p>
            )
          )}
        </div>
      </article>
    </CardApp>
  );
}

export default RunsBrowser;
