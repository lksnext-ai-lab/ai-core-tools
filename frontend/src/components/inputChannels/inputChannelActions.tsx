import type { TFunction } from 'i18next';
import { Pencil, Power, PowerOff, Trash2, Zap } from 'lucide-react';
import { Spinner } from '../ui/Spinner';
import type { ActionItem } from '../ui/ActionDropdown';
import type { InputChannel, InputChannelBusyState } from '../../types/inputChannel';

interface ActionsContext {
  readonly t: TFunction;
  /** False while the server kill switch is off: enabling and testing are refused by the backend. */
  readonly serverEnabled: boolean;
  readonly busy: InputChannelBusyState | null;
  readonly onEdit: (channel: InputChannel) => void;
  readonly onToggle: (channel: InputChannel) => void;
  readonly onTest: (channel: InputChannel) => void;
  readonly onDelete: (channel: InputChannel) => void;
}

/** Row menu of an administrator. A channel of an unknown provider can only be disabled or deleted. */
export function buildInputChannelActions(channel: InputChannel, ctx: ActionsContext): ActionItem[] {
  const { t, busy } = ctx;
  const rowBusy = busy?.id === channel.id;
  const testing = rowBusy && busy.action === 'test';
  const supported = channel.provider_supported;
  return [
    {
      label: t('inputChannels.actions.edit'),
      onClick: () => ctx.onEdit(channel),
      icon: <Pencil className="w-4 h-4" />,
      variant: 'primary',
      disabled: rowBusy || !supported,
    },
    {
      label: testing ? t('inputChannels.testing') : t('inputChannels.actions.test'),
      onClick: () => ctx.onTest(channel),
      icon: testing ? <Spinner size="sm" tone="current" /> : <Zap className="w-4 h-4" />,
      disabled: rowBusy || !supported || !ctx.serverEnabled,
    },
    {
      label: channel.enabled ? t('inputChannels.actions.disable') : t('inputChannels.actions.enable'),
      onClick: () => ctx.onToggle(channel),
      icon: channel.enabled ? <PowerOff className="w-4 h-4" /> : <Power className="w-4 h-4" />,
      disabled: rowBusy || (!channel.enabled && (!supported || !ctx.serverEnabled)),
    },
    {
      label: t('inputChannels.actions.delete'),
      onClick: () => ctx.onDelete(channel),
      icon: <Trash2 className="w-4 h-4" />,
      variant: 'danger',
      disabled: rowBusy,
    },
  ];
}
