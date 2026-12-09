import { useTranslation } from 'react-i18next';
import { Badge } from '../ui/Badge';
import type { A2AConnectionListItem } from '../../types/a2aConnection';
import { isUnusableReason, relativeTime, type RowHint } from '../../utils/a2aConnections';

interface StatusCellProps {
  readonly connection: A2AConnectionListItem;
  readonly hint?: RowHint;
}

/** Verification badge, relative time and the "what to do next" hint. Plain text only. */
export function A2AConnectionStatusCell({ connection, hint }: StatusCellProps) {
  const { t, i18n } = useTranslation('common');
  const status = connection.last_verification_status;
  let badge = <Badge label={t('a2aConnectionsPage.status.unverified')} variant="default" />;
  if (status === 'ok') badge = <Badge label={t('a2aConnectionsPage.status.ok')} variant="success" />;
  else if (status === 'error') badge = <Badge label={t('a2aConnectionsPage.status.error')} variant="error" />;
  const when = relativeTime(connection.last_verified_at, i18n.language);
  return (
    <div className="space-y-1">
      {badge}
      {when && <div className="text-xs text-fg-secondary dark:text-fg-secondary-dark">{when}</div>}
      {hint && <div className="text-xs text-bronze dark:text-bronze-dark">{t(`a2aConnectionsPage.hints.${hint}`)}</div>}
    </div>
  );
}

export function A2AConnectionAvailabilityCell({ connection }: Readonly<{ connection: A2AConnectionListItem }>) {
  const { t } = useTranslation('common');
  if (connection.usable) return <Badge label={t('a2aConnectionsPage.usable')} variant="success" />;
  return (
    <div className="space-y-1">
      <Badge label={t('a2aConnectionsPage.unusable')} variant="warning" />
      <div className="text-xs text-fg-secondary dark:text-fg-secondary-dark">
        {isUnusableReason(connection.unusable_reason)
          ? t(`a2aConnectionsPage.unusableReasons.${connection.unusable_reason}`)
          : t('a2aConnectionsPage.unusableReasons.UNKNOWN')}
      </div>
    </div>
  );
}
