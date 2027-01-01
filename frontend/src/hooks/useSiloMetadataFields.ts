import { useCallback, useEffect, useRef, useState } from 'react';
import { apiService } from '../services/api';
import type { SearchFilterMetadataField } from '../components/playground/SearchFilters';

export interface SiloMetadataFields {
  /** Declared fields per silo id. A silo is absent while loading, and if it could not be read. */
  readonly bySilo: ReadonlyMap<number, readonly SearchFilterMetadataField[]>;
  readonly loading: boolean;
  /** Silos whose fields could not be read. */
  readonly failed: readonly number[];
  /** Reads the failed silos again. */
  readonly retry: () => void;
}

/**
 * Declared metadata fields of each of `siloIds`. Those in `known` (the saved silos of the agent, which come with
 * the agent itself) are not requested again; the others are read once each.
 */
export function useSiloMetadataFields(
  appId: number,
  siloIds: readonly number[],
  known: ReadonlyMap<number, readonly SearchFilterMetadataField[]>,
): SiloMetadataFields {
  // null: the silo could not be read.
  const [fetched, setFetched] = useState<ReadonlyMap<number, readonly SearchFilterMetadataField[] | null>>(new Map());
  const requested = useRef(new Set<number>());

  const read = useCallback(
    async (siloId: number): Promise<void> => {
      let fields: readonly SearchFilterMetadataField[] | null = null;
      try {
        const silo = await apiService.getSilo(appId, siloId);
        fields = silo?.metadata_fields ?? [];
      } catch {
        fields = null;
      }
      setFetched((previous) => new Map(previous).set(siloId, fields));
    },
    [appId],
  );

  useEffect(() => {
    for (const siloId of siloIds) {
      if (known.has(siloId) || requested.current.has(siloId)) continue;
      requested.current.add(siloId);
      void read(siloId);
    }
  }, [siloIds, known, read]);

  const bySilo = new Map<number, readonly SearchFilterMetadataField[]>();
  const failed: number[] = [];
  let loading = false;
  for (const siloId of siloIds) {
    const fields = known.get(siloId) ?? fetched.get(siloId);
    if (fields) bySilo.set(siloId, fields);
    else if (fields === undefined) loading = true;
    else failed.push(siloId);
  }
  const retry = () => failed.forEach((siloId) => void read(siloId));
  return { bySilo, loading, failed, retry };
}
