import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { ApiError, apiService } from '../services/api';
import { useConfirm } from '../contexts/ConfirmContext';
import { useApiMutation } from './useApiMutation';
import { errorMessage } from '../constants/messages';
import type { InputChannel, InputChannelBusyState } from '../types/inputChannel';
import { describeInputChannelError, describeTestStatus } from '../utils/inputChannels';

/** List state and row actions of the "Input channels" settings page. */
export function useInputChannels(appId: string | undefined) {
  const { t } = useTranslation('common');
  const confirm = useConfirm();
  const mutate = useApiMutation();
  const numericAppId = appId ? Number.parseInt(appId, 10) : undefined;

  const [channels, setChannels] = useState<InputChannel[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [enabled, setEnabled] = useState(true);
  const [processingAvailable, setProcessingAvailable] = useState(true);
  const [busy, setBusy] = useState<InputChannelBusyState | null>(null);
  const requestId = useRef(0);

  const load = useCallback(async () => {
    if (numericAppId === undefined) return;
    const mine = ++requestId.current;
    try {
      setError(null);
      const response = await apiService.listInputChannels(numericAppId);
      if (mine !== requestId.current) return;
      setChannels(response.items);
      setEnabled(response.enabled);
      setProcessingAvailable(response.processing_available);
    } catch (err) {
      if (mine !== requestId.current) return;
      setError(errorMessage(err, t('inputChannels.loadFailed')));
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

  /** Message of an API failure, plus the state side effects some codes call for. */
  const failureMessage = useCallback(
    (err: unknown, fallback: string): string => {
      if (err instanceof ApiError) {
        if (err.errorCode === 'INPUT_CHANNELS_DISABLED') setEnabled(false);
        if (err.errorCode === 'INPUT_CHANNEL_NOT_FOUND' || err.errorCode === 'INPUT_CHANNEL_CHANGED') void load();
      }
      return describeInputChannelError(err, t, fallback);
    },
    [load, t],
  );

  async function setChannelEnabled(channel: InputChannel, next: boolean) {
    if (numericAppId === undefined) return;
    setBusy({ id: channel.id, action: 'toggle' });
    try {
      await apiService.updateInputChannel(numericAppId, channel.id, { enabled: next });
      toast.success(next ? t('inputChannels.enabledToast') : t('inputChannels.disabledToast'));
      await load();
    } catch (err) {
      toast.error(failureMessage(err, t('inputChannels.updateFailed')));
    } finally {
      setBusy(null);
    }
  }

  async function test(channel: InputChannel) {
    if (numericAppId === undefined) return;
    setBusy({ id: channel.id, action: 'test' });
    const toastId = toast.loading(t('inputChannels.testing'));
    try {
      const result = await apiService.testInputChannel(numericAppId, channel.id);
      if (result.status === 'ok') {
        toast.success(describeTestStatus(result.status, t), { id: toastId });
      } else {
        toast.error(describeTestStatus(result.status, t), { id: toastId });
      }
    } catch (err) {
      toast.error(failureMessage(err, t('inputChannels.testFailed')), { id: toastId });
    } finally {
      setBusy(null);
    }
  }

  /** Returns true when the channel was deleted. */
  async function remove(channel: InputChannel): Promise<boolean> {
    if (numericAppId === undefined) return false;
    const ok = await confirm({
      title: t('servicesManager.confirmDeleteTitle', { entity: t('inputChannels.entity') }),
      message: t('inputChannels.confirmDelete', { name: channel.name }),
      variant: 'danger',
      confirmLabel: t('delete'),
      cancelLabel: t('cancel'),
    });
    if (!ok) return false;

    const result = await mutate(() => apiService.deleteInputChannel(numericAppId, channel.id), {
      loading: t('inputChannels.deleting'),
      success: t('inputChannels.deleted'),
      error: (err) => failureMessage(err, t('inputChannels.deleteFailed')),
    });
    // A 204 resolves to null; undefined means the request failed.
    if (result === undefined) return false;
    await load();
    return true;
  }

  /** Reload after a failed load: shows the loading state again instead of the stale empty list. */
  const retry = useCallback(async () => {
    setLoading(true);
    await load();
  }, [load]);

  return { channels, loading, error, enabled, processingAvailable, busy, load, retry, setChannelEnabled, test, remove };
}
