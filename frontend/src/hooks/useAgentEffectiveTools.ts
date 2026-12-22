import { useEffect, useState } from 'react';
import { apiService } from '../services/api';
import type { EffectiveToolsResponse } from '../core/types';

export interface AgentEffectiveToolsState {
  /** `idle`: nothing to load. `loading`: first load, or revalidating (then `data` still holds the previous result). */
  readonly status: 'idle' | 'loading' | 'ready' | 'error';
  readonly data: EffectiveToolsResponse | null;
}

interface Loaded {
  readonly key: string;
  readonly data: EffectiveToolsResponse | null;
  readonly failed: boolean;
}

/**
 * Effective tools of the SAVED agent (the endpoint reads the stored agent, not the form). Reloads only when the agent
 * or the saved policy changes (`savedPolicyId`), never on unsaved edits. Keeps the previous result while revalidating
 * and ignores responses of requests that are no longer current.
 */
export function useAgentEffectiveTools(
  appId: number | undefined,
  agentId: number | undefined,
  enabled: boolean,
  savedPolicyId: number | null = null,
): AgentEffectiveToolsState {
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const active = enabled && !!appId && !!agentId;
  const key = active ? `${appId}:${agentId}:${savedPolicyId ?? ''}` : null;

  useEffect(() => {
    if (!key || !appId || !agentId) return;
    let cancelled = false;
    apiService.getAgentEffectiveTools(appId, agentId)
      .then((data) => { if (!cancelled) setLoaded({ key, data, failed: false }); })
      .catch(() => { if (!cancelled) setLoaded({ key, data: null, failed: true }); });
    return () => { cancelled = true; };
  }, [key, appId, agentId]);

  if (!key) return { status: 'idle', data: null };
  if (loaded?.key === key) return { status: loaded.failed ? 'error' : 'ready', data: loaded.data };
  // Another key (or none) loaded before: keep showing its data only if it belongs to the same agent.
  const sameAgent = loaded && loaded.key.startsWith(`${appId}:${agentId}:`);
  return { status: 'loading', data: sameAgent ? loaded.data : null };
}
