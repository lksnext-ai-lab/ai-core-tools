import { useCallback, useEffect, useRef } from 'react';

/**
 * When to look again for files that are still being delivered. The server spends up to about 30 s on a
 * delivery (60 s without a time budget) and cannot say when it ends.
 */
export const LATE_REFRESH_DELAYS_MS = [5_000, 15_000, 30_000, 60_000] as const;

/**
 * Returns a function that runs `refresh` several times later. A new call replaces the runs still waiting, and
 * leaving the screen drops them (every page draws a new chat for another conversation). `refresh` gets
 * `isMounted`, to ask again after awaiting.
 */
export function useLateRefresh(): (refresh: (isMounted: () => boolean) => void) => void {
  const timers = useRef<ReturnType<typeof setTimeout>[]>([]);
  const mounted = useRef(false);

  const cancel = useCallback(() => {
    timers.current.forEach(clearTimeout);
    timers.current = [];
  }, []);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      cancel();
    };
  }, [cancel]);

  return useCallback(
    (refresh: (isMounted: () => boolean) => void) => {
      // A turn may end after the screen was left.
      if (!mounted.current) return;
      cancel();
      const isMounted = () => mounted.current;
      timers.current = LATE_REFRESH_DELAYS_MS.map((delay) => setTimeout(() => refresh(isMounted), delay));
    },
    [cancel],
  );
}
