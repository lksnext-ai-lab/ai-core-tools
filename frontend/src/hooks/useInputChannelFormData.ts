import { useEffect, useState } from 'react';
import { apiService } from '../services/api';
import type { InputChannelAgentOption, InputChannelProvider } from '../types/inputChannel';

export interface InputChannelFormData {
  readonly providers: InputChannelProvider[];
  readonly agents: InputChannelAgentOption[];
  readonly loading: boolean;
  readonly failed: boolean;
}

/** Providers and bindable agents the channel form needs, loaded once per App. */
export function useInputChannelFormData(appId: number): InputChannelFormData {
  const [state, setState] = useState<InputChannelFormData>({ providers: [], agents: [], loading: true, failed: false });

  useEffect(() => {
    let cancelled = false;
    Promise.all([apiService.listInputChannelProviders(appId), apiService.listInputChannelAgentOptions(appId)])
      .then(([providers, agents]) => {
        if (!cancelled) setState({ providers, agents, loading: false, failed: false });
      })
      .catch(() => {
        if (!cancelled) setState({ providers: [], agents: [], loading: false, failed: true });
      });
    return () => {
      cancelled = true;
    };
  }, [appId]);

  return state;
}
