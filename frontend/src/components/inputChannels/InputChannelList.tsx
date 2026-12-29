import { useTranslation } from 'react-i18next';
import { MessageSquareShare } from 'lucide-react';
import Table, { type TableColumn } from '../ui/Table';
import ActionDropdown from '../ui/ActionDropdown';
import BackgroundImage from '../ui/BackgroundImage';
import { Badge } from '../ui/Badge';
import type { InputChannel, InputChannelBusyState } from '../../types/inputChannel';
import { relativeTime } from '../../utils/relativeTime';
import { isRuntimeErrorCode, isWarningCode } from '../../utils/inputChannels';
import { buildInputChannelActions } from './inputChannelActions';

export interface InputChannelListProps {
  readonly channels: InputChannel[];
  /** Write actions (edit, enable, test, delete) are shown only when true (ADMINISTRATOR or above). */
  readonly canEdit: boolean;
  /** False while the server kill switch is off. */
  readonly serverEnabled: boolean;
  readonly busy: InputChannelBusyState | null;
  readonly onEdit: (channel: InputChannel) => void;
  readonly onToggle: (channel: InputChannel) => void;
  readonly onTest: (channel: InputChannel) => void;
  readonly onDelete: (channel: InputChannel) => void;
}

function ProviderCell({ channel }: Readonly<{ channel: InputChannel }>) {
  const { t } = useTranslation('common');
  if (!channel.provider_supported) {
    return <Badge label={t('inputChannels.unsupported')} variant="warning" />;
  }
  return <span className="text-sm text-fg dark:text-fg-dark">{channel.provider_name}</span>;
}

function LastErrorCell({ channel }: Readonly<{ channel: InputChannel }>) {
  const { t, i18n } = useTranslation('common');
  if (!channel.last_error_code) {
    return <span className="text-sm text-fg-tertiary dark:text-fg-tertiary-dark">{t('inputChannels.noError')}</span>;
  }
  const when = relativeTime(channel.last_error_at, i18n.language);
  return (
    <div className="space-y-1">
      <div className="text-sm text-error dark:text-error-dark">
        {isRuntimeErrorCode(channel.last_error_code)
          ? t(`inputChannels.errors.${channel.last_error_code}`)
          : t('inputChannels.errors.UNKNOWN')}
      </div>
      {when && <div className="text-xs text-fg-secondary dark:text-fg-secondary-dark">{when}</div>}
    </div>
  );
}

function NoticesCell({ channel }: Readonly<{ channel: InputChannel }>) {
  const { t } = useTranslation('common');
  const notices: string[] = [];
  if (channel.warning_code) {
    notices.push(
      isWarningCode(channel.warning_code)
        ? t(`inputChannels.warnings.${channel.warning_code}`)
        : t('inputChannels.warnings.UNKNOWN'),
    );
  }
  if (channel.messaging_endpoint_url === null) notices.push(t('inputChannels.publicUrlMissing.short'));
  if (notices.length === 0) {
    return <span className="text-sm text-fg-tertiary dark:text-fg-tertiary-dark">{t('inputChannels.noNotices')}</span>;
  }
  return (
    <ul className="space-y-1">
      {notices.map((notice) => (
        <li key={notice} className="text-xs text-bronze dark:text-bronze-dark">
          {notice}
        </li>
      ))}
    </ul>
  );
}

/** Table of the input channels of an App. Plain text only; no provider is named here. */
export function InputChannelList({ channels, canEdit, serverEnabled, busy, onEdit, onToggle, onTest, onDelete }: InputChannelListProps) {
  const { t, i18n } = useTranslation('common');

  const columns: TableColumn<InputChannel>[] = [
    {
      header: t('inputChannels.columns.name'),
      render: (channel) => (
        <div className="flex items-center">
          <BackgroundImage icon={MessageSquareShare} size={34} iconSize={17} variant="marron" className="mr-2" />
          <div className="text-sm font-medium text-fg dark:text-fg-dark">{channel.name}</div>
        </div>
      ),
    },
    { header: t('inputChannels.columns.provider'), render: (channel) => <ProviderCell channel={channel} /> },
    {
      header: t('inputChannels.columns.agent'),
      render: (channel) => (
        <span className="text-sm text-fg dark:text-fg-dark">
          {channel.agent_name ?? <span className="italic text-fg-tertiary dark:text-fg-tertiary-dark">{t('inputChannels.agentUnknown')}</span>}
        </span>
      ),
    },
    {
      header: t('inputChannels.columns.status'),
      render: (channel) => (
        <Badge
          label={channel.enabled ? t('inputChannels.status.enabled') : t('inputChannels.status.disabled')}
          variant={channel.enabled ? 'success' : 'default'}
        />
      ),
    },
    {
      header: t('inputChannels.columns.lastEvent'),
      render: (channel) => (
        <span className="text-sm text-fg dark:text-fg-dark">
          {relativeTime(channel.last_event_at, i18n.language) ?? t('inputChannels.never')}
        </span>
      ),
    },
    { header: t('inputChannels.columns.lastError'), render: (channel) => <LastErrorCell channel={channel} /> },
    { header: t('inputChannels.columns.notices'), render: (channel) => <NoticesCell channel={channel} /> },
  ];

  if (canEdit) {
    columns.push({
      header: t('inputChannels.columns.actions'),
      sticky: 'right',
      className: 'relative',
      render: (channel) => (
        <ActionDropdown
          actions={buildInputChannelActions(channel, { t, serverEnabled, busy, onEdit, onToggle, onTest, onDelete })}
          triggerText={t('inputChannels.columns.actions')}
          size="sm"
          triggerAriaLabel={t('inputChannels.actions.menuForChannel', { name: channel.name })}
        />
      ),
    });
  }

  return (
    <Table
      data={channels}
      stickyEdgeColumns
      keyExtractor={(channel) => channel.id.toString()}
      columns={columns}
      emptyIcon={<BackgroundImage icon={MessageSquareShare} size={64} iconSize={32} />}
      emptyMessage={t('inputChannels.empty.title')}
      emptySubMessage={t('inputChannels.empty.subtitle')}
    />
  );
}

export default InputChannelList;
