import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { ApiError, apiService } from '../services/api';
import { useConfirm } from '../contexts/ConfirmContext';
import { useApiMutation } from './useApiMutation';
import { errorMessage } from '../constants/messages';
import type { ConflictMode, ImportResponse } from '../components/ui/ImportModal';
import type { A2AConnectionListItem } from '../types/a2aConnection';
import { canExportConnection, isRowHint, type A2ARowAction, type RowHint } from '../utils/a2aConnections';
import { downloadBlob } from '../utils/download';

interface BusyState {
  readonly id: number;
  readonly action: A2ARowAction;
}

/** List state and row actions of the "Remote agents (A2A)" settings page. */
export function useA2AConnections(appId: string | undefined, role: string) {
  const { t } = useTranslation('common');
  const confirm = useConfirm();
  const mutate = useApiMutation();
  const numericAppId = appId ? Number.parseInt(appId, 10) : undefined;

  const [connections, setConnections] = useState<A2AConnectionListItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [clientDisabled, setClientDisabled] = useState(false);
  const [busy, setBusy] = useState<BusyState | null>(null);
  const [rowHints, setRowHints] = useState<Record<number, RowHint>>({});
  const requestId = useRef(0);

  const load = useCallback(async () => {
    if (numericAppId === undefined) return;
    const mine = ++requestId.current;
    try {
      setError(null);
      const response = await apiService.getA2AConnections(numericAppId);
      if (mine !== requestId.current) return;
      setConnections(response);
      setClientDisabled(false);
      // Keep the hints of the rows that still exist: the server list does not know them.
      const ids = new Set(response.map((c) => c.id));
      setRowHints((prev) => Object.fromEntries(Object.entries(prev).filter(([id]) => ids.has(Number(id)))));
    } catch (err) {
      if (mine !== requestId.current) return;
      if (err instanceof ApiError && err.errorCode === 'A2A_CLIENT_DISABLED') {
        setClientDisabled(true);
        setConnections([]);
      } else {
        setError(errorMessage(err, t('a2aConnectionsPage.loadFailed')));
      }
    } finally {
      if (mine === requestId.current) setLoading(false);
    }
  }, [numericAppId, t]);

  useEffect(() => {
    setLoading(true);
    void load();
    return () => {
      // Invalidate an in-flight request when the App changes or the page unmounts.
      requestId.current++;
    };
  }, [load]);

  function setHint(id: number, hint: RowHint | null) {
    setRowHints((prev) => {
      const next = { ...prev };
      if (hint) next[id] = hint;
      else delete next[id];
      return next;
    });
  }

  /** Shows the feedback for an API failure of a row action; `toastId` replaces a loading toast. */
  function handleActionError(err: unknown, fallback: string, connectionId?: number, toastId?: string | number) {
    const opts = toastId === undefined ? undefined : { id: toastId };
    if (err instanceof ApiError) {
      switch (err.errorCode) {
        case 'A2A_RATE_LIMITED':
          toast.error(
            err.retryAfterSeconds === undefined
              ? t('a2aConnectionsPage.errors.rateLimited')
              : t('a2aConnectionsPage.errors.rateLimitedRetry', { count: err.retryAfterSeconds }),
            opts,
          );
          return;
        case 'A2A_CONNECTION_CHANGED':
          toast.error(t('a2aConnectionsPage.errors.connectionChanged'), opts);
          void load();
          return;
        case 'A2A_CLIENT_DISABLED':
          setClientDisabled(true);
          if (toastId !== undefined) toast.dismiss(toastId);
          return;
        case 'A2A_NOT_VERIFIED':
        case 'A2A_RPC_ORIGIN_NOT_CONFIRMED':
          if (connectionId !== undefined) setHint(connectionId, err.errorCode);
          toast.error(t(`a2aConnectionsPage.hints.${err.errorCode}`), opts);
          return;
        default:
          break;
      }
    }
    toast.error(errorMessage(err, fallback), opts);
  }

  async function test(connection: A2AConnectionListItem) {
    if (numericAppId === undefined) return;
    setBusy({ id: connection.id, action: 'test' });
    setHint(connection.id, null);
    const toastId = toast.loading(t('a2aConnectionsPage.testing'));
    try {
      const result = await apiService.testA2AConnection(numericAppId, connection.id);
      if (result.status === 'ok') {
        toast.success(t('a2aConnectionsPage.testOk'), { id: toastId });
      } else if (isRowHint(result.error_code)) {
        setHint(connection.id, result.error_code);
        toast.error(t(`a2aConnectionsPage.hints.${result.error_code}`), { id: toastId });
      } else {
        toast.error(t('a2aConnectionsPage.testFailed'), { id: toastId });
      }
      await load();
    } catch (err) {
      handleActionError(err, t('a2aConnectionsPage.testFailed'), connection.id, toastId);
    } finally {
      setBusy(null);
    }
  }

  async function refresh(connection: A2AConnectionListItem) {
    if (numericAppId === undefined) return;
    setBusy({ id: connection.id, action: 'refresh' });
    setHint(connection.id, null);
    const toastId = toast.loading(t('a2aConnectionsPage.refreshing'));
    try {
      const result = await apiService.refreshA2AConnection(numericAppId, connection.id);
      if (result.diff.rpc_origin_now_differs) {
        setHint(connection.id, 'A2A_RPC_ORIGIN_NOT_CONFIRMED');
        toast.warning(t('a2aConnectionsPage.hints.A2A_RPC_ORIGIN_NOT_CONFIRMED'), { id: toastId });
      } else if (result.diff.has_changes) {
        toast.info(t('a2aConnectionsPage.refreshChanged'), { id: toastId });
      } else {
        toast.success(t('a2aConnectionsPage.refreshed'), { id: toastId });
      }
      await load();
    } catch (err) {
      handleActionError(err, t('a2aConnectionsPage.refreshFailed'), connection.id, toastId);
    } finally {
      setBusy(null);
    }
  }

  /** Returns true when the connection was deleted. */
  async function remove(connection: A2AConnectionListItem): Promise<boolean> {
    if (numericAppId === undefined) return false;
    let agentNames: string[] = [];
    let usageKnown = true;
    try {
      const usage = await apiService.getA2AConnectionUsage(numericAppId, connection.id);
      agentNames = usage.agents.map((a) => a.name);
    } catch (err) {
      usageKnown = false;
      handleActionError(err, t('a2aConnectionsPage.usageFailed'), connection.id);
    }

    const ok = await confirm({
      title: t('servicesManager.confirmDeleteTitle', { entity: t('a2aConnectionsPage.entity') }),
      message: (
        <div className="space-y-2">
          <p>{t('a2aConnectionsPage.confirmDeleteNamed', { name: connection.name })}</p>
          {!usageKnown && <p>{t('a2aConnectionsPage.usageUnknown')}</p>}
          {usageKnown && agentNames.length > 0 && (
            <>
              <p>{t('a2aConnectionsPage.usedByAgents', { count: agentNames.length })}</p>
              <ul className="list-disc list-inside text-left">
                {agentNames.map((name, index) => (
                  <li key={`${index}-${name}`}>{name}</li>
                ))}
              </ul>
            </>
          )}
          {usageKnown && agentNames.length === 0 && <p>{t('a2aConnectionsPage.notUsed')}</p>}
        </div>
      ),
      variant: 'danger',
      confirmLabel: t('delete'),
      cancelLabel: t('cancel'),
    });
    if (!ok) return false;

    const result = await mutate(() => apiService.deleteA2AConnection(numericAppId, connection.id), {
      loading: t('a2aConnectionsPage.deleting'),
      success: t('a2aConnectionsPage.deleted'),
      error: (err) => {
        if (err instanceof ApiError && err.errorCode === 'A2A_CLIENT_DISABLED') setClientDisabled(true);
        if (err instanceof ApiError && err.errorCode === 'A2A_CONNECTION_CHANGED') {
          void load();
          return t('a2aConnectionsPage.errors.connectionChanged');
        }
        return errorMessage(err, t('a2aConnectionsPage.deleteFailed'));
      },
    });
    if (result === undefined) return false;
    await load();
    return true;
  }

  async function exportConnection(connection: A2AConnectionListItem) {
    if (numericAppId === undefined) return;
    if (!canExportConnection(role, connection.auth_scheme)) {
      toast.error(t('a2aConnectionsPage.exportAdminOnly'));
      return;
    }
    setBusy({ id: connection.id, action: 'export' });
    try {
      const blob = await apiService.exportA2AConnection(numericAppId, connection.id);
      const sanitized = connection.name.replaceAll(/[^a-z0-9]/gi, '-').toLowerCase();
      const timestamp = new Date().toISOString().split('T')[0];
      downloadBlob(blob, `a2a-connection-${sanitized}-${timestamp}.json`);
      toast.success(t('a2aConnectionsPage.exportSuccess'), { duration: 7000 });
    } catch (err) {
      if (err instanceof ApiError && err.status === 403) {
        toast.error(t('a2aConnectionsPage.exportAdminOnly'));
      } else {
        handleActionError(err, t('a2aConnectionsPage.exportFailed'), connection.id);
      }
    } finally {
      setBusy(null);
    }
  }

  /** Same contract as MCPConfigsPage: one error toast, then the modal shows the thrown error too. */
  async function importConnection(file: File, conflictMode: ConflictMode, newName?: string): Promise<ImportResponse> {
    if (numericAppId === undefined) throw new Error(t('a2aConnectionsPage.appIdNotFound'));
    try {
      const result = await apiService.importA2AConnection(numericAppId, file, conflictMode, newName);
      if (result.success) {
        let message = result.message || t('a2aConnectionsPage.imported');
        if (result.summary?.warnings && result.summary.warnings.length > 0) {
          message += '. ' + result.summary.warnings.join('. ');
        }
        toast.success(message, { duration: 7000 });
        await load();
      }
      return result;
    } catch (err) {
      if (err instanceof ApiError && err.errorCode === 'A2A_CLIENT_DISABLED') setClientDisabled(true);
      toast.error(errorMessage(err, t('a2aConnectionsPage.importFailed')));
      throw err;
    }
  }

  return {
    connections,
    loading,
    error,
    clientDisabled,
    busy,
    rowHints,
    load,
    test,
    refresh,
    remove,
    exportConnection,
    importConnection,
  };
}
