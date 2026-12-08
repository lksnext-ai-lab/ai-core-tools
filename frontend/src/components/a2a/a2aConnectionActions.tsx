import type { TFunction } from 'i18next';
import { ArrowDownToLine, Pencil, RefreshCw, Trash2, Zap } from 'lucide-react';
import { Spinner } from '../ui/Spinner';
import type { ActionItem } from '../ui/ActionDropdown';
import type { A2AConnectionListItem } from '../../types/a2aConnection';
import { canExportConnection, type A2ARowAction } from '../../utils/a2aConnections';

interface ActionsContext {
  readonly t: TFunction;
  readonly role: string;
  readonly canEdit: boolean;
  readonly busy: { readonly id: number; readonly action: A2ARowAction } | null;
  readonly onExport: (c: A2AConnectionListItem) => void;
  readonly onTest: (c: A2AConnectionListItem) => void;
  readonly onRefresh: (c: A2AConnectionListItem) => void;
  readonly onEdit: (c: A2AConnectionListItem) => void;
  readonly onDelete: (c: A2AConnectionListItem) => void;
}

/** Row menu: Export is VIEWER-level only for connections without credentials; the rest is ADMINISTRATOR. */
export function buildA2AConnectionActions(connection: A2AConnectionListItem, ctx: ActionsContext): ActionItem[] {
  const { t, busy } = ctx;
  const isBusy = (action: A2ARowAction) => busy?.id === connection.id && busy.action === action;
  const rowBusy = busy?.id === connection.id;
  const exportAllowed = canExportConnection(ctx.role, connection.auth_scheme);

  const exportAction: ActionItem = {
    label: isBusy('export')
      ? t('a2aConnectionsPage.exporting')
      : exportAllowed
        ? t('a2aConnectionsPage.export')
        : t('a2aConnectionsPage.exportAdminOnlyLabel'),
    onClick: () => ctx.onExport(connection),
    icon: isBusy('export') ? <Spinner size="sm" tone="current" /> : <ArrowDownToLine className="w-4 h-4" />,
    disabled: rowBusy || !exportAllowed,
    variant: 'primary',
  };
  if (!ctx.canEdit) return [exportAction];

  return [
    exportAction,
    {
      label: isBusy('test') ? t('a2aConnectionsPage.testing') : t('a2aConnectionsPage.test'),
      onClick: () => ctx.onTest(connection),
      icon: isBusy('test') ? <Spinner size="sm" tone="current" /> : <Zap className="w-4 h-4" />,
      disabled: rowBusy,
    },
    {
      label: isBusy('refresh') ? t('a2aConnectionsPage.refreshing') : t('a2aConnectionsPage.refresh'),
      onClick: () => ctx.onRefresh(connection),
      icon: isBusy('refresh') ? <Spinner size="sm" tone="current" /> : <RefreshCw className="w-4 h-4" />,
      disabled: rowBusy,
    },
    {
      label: t('a2aConnectionsPage.edit'),
      onClick: () => ctx.onEdit(connection),
      icon: <Pencil className="w-4 h-4" />,
      variant: 'primary',
    },
    {
      label: t('a2aConnectionsPage.delete'),
      onClick: () => ctx.onDelete(connection),
      icon: <Trash2 className="w-4 h-4" />,
      variant: 'danger',
    },
  ];
}
