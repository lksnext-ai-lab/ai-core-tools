import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Copy } from 'lucide-react';
import ButtonApp from '../ui/ButtonApp';
import { FormField } from '../ui/FormField';

export interface MessagingEndpointFieldProps {
  readonly id: string;
  /** `null` when the server has no public base URL configured. */
  readonly url: string | null;
}

type CopyState = 'idle' | 'copied' | 'failed';

const RESET_MS = 4000;

/** Read-only messaging endpoint URL with a copy button; the result of copying is announced (`aria-live`). */
export function MessagingEndpointField({ id, url }: Readonly<MessagingEndpointFieldProps>) {
  const { t } = useTranslation('common');
  const [copy, setCopy] = useState<CopyState>('idle');
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(
    () => () => {
      if (timer.current) clearTimeout(timer.current);
    },
    [],
  );

  async function handleCopy() {
    if (!url) return;
    let next: CopyState = 'copied';
    try {
      await navigator.clipboard.writeText(url);
    } catch {
      next = 'failed';
    }
    setCopy(next);
    if (timer.current) clearTimeout(timer.current);
    timer.current = setTimeout(() => setCopy('idle'), RESET_MS);
  }

  if (!url) {
    return (
      <div className="space-y-1">
        <p className="text-sm font-medium text-fg dark:text-fg-dark">{t('inputChannels.endpoint.label')}</p>
        <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">{t('inputChannels.endpoint.unavailable')}</p>
      </div>
    );
  }

  return (
    <div className="space-y-1">
      <div className="flex items-end gap-2">
        <FormField
          className="flex-1 min-w-0"
          id={id}
          label={t('inputChannels.endpoint.label')}
          value={url}
          readOnly
          onFocus={(e) => e.target.select()}
          inputClassName="font-mono"
          helpText={t('inputChannels.endpoint.help')}
        />
        <ButtonApp
          label={t('inputChannels.endpoint.copy')}
          ariaLabel={t('inputChannels.endpoint.copyAria')}
          icon={copy === 'copied' ? <Check className="w-4 h-4" aria-hidden="true" /> : <Copy className="w-4 h-4" aria-hidden="true" />}
          variant="secondary"
          size="medium"
          className="mb-5"
          onClick={() => void handleCopy()}
        />
      </div>
      <p aria-live="polite" role="status" className="min-h-4 text-xs text-fg-secondary dark:text-fg-secondary-dark">
        {copy === 'copied' && t('inputChannels.endpoint.copied')}
        {copy === 'failed' && t('inputChannels.endpoint.copyFailed')}
      </p>
    </div>
  );
}

export default MessagingEndpointField;
