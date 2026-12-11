import { useTranslation } from 'react-i18next';
import { AlertTriangle, CheckCircle2, Loader } from 'lucide-react';
import { describeTestStatus } from '../../utils/inputChannels';

export interface ConnectionTestResultProps {
  /** Status answered by `POST .../test` (`null` before any test). */
  readonly status: string | null;
  /** Translated message of a request that failed before a status was returned. */
  readonly error?: string | null;
  readonly testing?: boolean;
}

/** Result of a connection test: always-mounted live region, icon and text (colour is never the only signal). */
export function ConnectionTestResult({ status, error = null, testing = false }: Readonly<ConnectionTestResultProps>) {
  const { t } = useTranslation('common');
  let content: { text: string; tone: 'success' | 'error' | 'neutral'; icon: 'ok' | 'fail' | 'busy' } | null = null;
  if (testing) content = { text: t('inputChannels.testing'), tone: 'neutral', icon: 'busy' };
  else if (error) content = { text: error, tone: 'error', icon: 'fail' };
  else if (status !== null) {
    content = { text: describeTestStatus(status, t), tone: status === 'ok' ? 'success' : 'error', icon: status === 'ok' ? 'ok' : 'fail' };
  }

  const toneClass = {
    success: 'border-success-border bg-success-bg text-success dark:border-success-border-dark dark:bg-success-bg-dark dark:text-success-dark',
    error: 'border-error-border bg-error-bg text-error dark:border-error-border-dark dark:bg-error-bg-dark dark:text-error-dark',
    neutral: 'border-line text-fg-secondary dark:border-line-dark dark:text-fg-secondary-dark',
  };

  return (
    <div role="status" aria-live="polite" aria-atomic="true">
      {content && (
        <p className={`flex items-start gap-2 rounded-lg border px-3 py-2 text-sm ${toneClass[content.tone]}`}>
          {content.icon === 'ok' && <CheckCircle2 className="mt-0.5 w-4 h-4 shrink-0" aria-hidden="true" />}
          {content.icon === 'fail' && <AlertTriangle className="mt-0.5 w-4 h-4 shrink-0" aria-hidden="true" />}
          {content.icon === 'busy' && <Loader className="mt-0.5 w-4 h-4 shrink-0 animate-spin" aria-hidden="true" />}
          <span>{content.text}</span>
        </p>
      )}
    </div>
  );
}

export default ConnectionTestResult;
