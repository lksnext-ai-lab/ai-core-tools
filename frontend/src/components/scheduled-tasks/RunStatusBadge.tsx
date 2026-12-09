import { useTranslation } from 'react-i18next';
import Badge, { type BadgeVariant } from '../ui/Badge';
import { runStatus } from './format';

const STATUS_VARIANT: Record<string, BadgeVariant> = {
  succeeded: 'success',
  failed: 'error',
  running: 'info',
  queued: 'default',
};

export function RunStatusBadge({ status, label }: Readonly<{ status?: string | null; label?: string }>) {
  const { t } = useTranslation('common');
  const statusInfo = runStatus(status);
  const translatedLabel = label ?? t(`scheduledTaskDetailPage.runStatus.${status ?? 'queued'}`, { defaultValue: statusInfo.label });
  return <Badge label={translatedLabel} variant={STATUS_VARIANT[status ?? ''] ?? 'default'} />;
}
