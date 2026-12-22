import { useEffect, useState } from 'react';
import { apiService } from '../services/api';
import type { ToolCatalogItem } from '../core/types';

/**
 * The catalog changes only when silos, skills or the sandbox change: a few minutes of cache per App is plenty.
 * Saving a tool policy does not change it (the policy is not a tool), so nothing invalidates it on save; the cache is
 * emptied on logout (it is per user) and otherwise expires after this TTL.
 */
const STALE_MS = 5 * 60 * 1000;

interface CacheEntry {
  readonly at: number;
  readonly promise: Promise<ToolCatalogItem[]>;
}

const cache = new Map<number, CacheEntry>();

function loadCatalog(appId: number): Promise<ToolCatalogItem[]> {
  const hit = cache.get(appId);
  if (hit && Date.now() - hit.at < STALE_MS) return hit.promise;
  const promise = apiService.getToolCatalog(appId).then((res) => res.tools);
  const entry = { at: Date.now(), promise };
  cache.set(appId, entry);
  // A failed load must not be cached.
  promise.catch(() => { if (cache.get(appId) === entry) cache.delete(appId); });
  return promise;
}

/** Drops the cached catalog (all Apps when `appId` is omitted). Called on logout. */
export function invalidateToolCatalog(appId?: number): void {
  if (appId === undefined) cache.clear();
  else cache.delete(appId);
}

export type ToolCatalogState =
  | { readonly status: 'loading'; readonly tools: readonly ToolCatalogItem[] }
  | { readonly status: 'ready'; readonly tools: readonly ToolCatalogItem[] }
  | { readonly status: 'error'; readonly tools: readonly ToolCatalogItem[] };

const EMPTY: readonly ToolCatalogItem[] = [];

/** Platform and provider tools of an App, loaded once per App (shared cache) and only while `enabled`. */
export function useToolCatalog(appId: number, enabled = true): ToolCatalogState {
  const [state, setState] = useState<{ appId: number; value: ToolCatalogState } | null>(null);

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    loadCatalog(appId)
      .then((tools) => { if (!cancelled) setState({ appId, value: { status: 'ready', tools } }); })
      .catch(() => { if (!cancelled) setState({ appId, value: { status: 'error', tools: EMPTY } }); });
    return () => { cancelled = true; };
  }, [appId, enabled]);

  return state?.appId === appId ? state.value : { status: 'loading', tools: EMPTY };
}
