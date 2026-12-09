import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { apiService } from '../services/api';
import type { A2AConnectionDetail } from '../types/a2aConnection';
import { describeA2AError } from '../utils/a2aConnections';

interface LoadState {
  readonly key: string;
  readonly detail: A2AConnectionDetail | null;
  readonly error: string | null;
}

/** Loads one connection for the edit form. `connectionId` undefined = create mode (nothing to load). */
export function useA2AConnection(appId: number, connectionId: number | undefined) {
  const { t } = useTranslation('common');
  const key = `${appId}:${connectionId ?? ''}`;
  const [state, setState] = useState<LoadState | null>(null);

  useEffect(() => {
    if (connectionId === undefined) return;
    let cancelled = false;
    apiService
      .getA2AConnection(appId, connectionId)
      .then((detail) => {
        if (!cancelled) setState({ key, detail, error: null });
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setState({ key, detail: null, error: describeA2AError(err, t, t('a2aConnectionForm.loadFailed')) });
        }
      });
    return () => {
      cancelled = true;
    };
  }, [appId, connectionId, key, t]);

  const current = state?.key === key ? state : null;
  return {
    detail: current?.detail ?? null,
    error: current?.error ?? null,
    loading: connectionId !== undefined && current === null,
  };
}
