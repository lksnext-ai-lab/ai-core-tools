import { useCallback, useRef } from 'react';
import { useTranslation } from 'react-i18next';

import { useLateRefresh } from './useLateRefresh';
import { StreamingChatError } from './useStreamingChat';

/** Time the status region stays empty before it is written, so that a repeated text is announced again. */
export const ANNOUNCE_DELAY_MS = 100;

export interface LateFilesOptions<F> {
  /** The files on screen. */
  readonly files: readonly F[];
  readonly listFiles: (conversationId: number) => Promise<{ files?: readonly F[] }>;
  readonly setFiles: (files: readonly F[]) => void;
  /** The status region that says how many files appeared. */
  readonly setStatus: (text: string) => void;
}

export interface LateFiles {
  /** List the files again later: a paused run answered before delivering them. */
  readonly refreshLater: (conversationId: number | null) => void;
  /** The same for a turn whose stream failed after the run paused. */
  readonly refreshAfterFailure: (conversationId: number | null, error: unknown) => void;
}

/** The files of a conversation that are delivered after its turn ended. */
export function useLateFiles<F extends { readonly file_id: string }>(options: LateFilesOptions<F>): LateFiles {
  const { t } = useTranslation('common');
  const schedule = useLateRefresh();
  const latest = useRef({ ...options, t });
  latest.current = { ...options, t };

  const announce = useCallback((count: number) => {
    latest.current.setStatus('');
    setTimeout(() => latest.current.setStatus(latest.current.t('hitlApproval.newFiles', { count })), ANNOUNCE_DELAY_MS);
  }, []);

  const refreshLater = useCallback(
    (conversationId: number | null) => {
      if (!conversationId) return;
      const refresh = async (isMounted: () => boolean) => {
        try {
          const response = await latest.current.listFiles(conversationId);
          if (!isMounted()) return;
          const files = response.files ?? [];
          const known = new Set(latest.current.files.map((file) => file.file_id));
          const added = files.filter((file) => !known.has(file.file_id)).length;
          latest.current.setFiles(files);
          if (added > 0) announce(added);
        } catch {
          // Non-critical: the next run, or opening the conversation again, lists them.
        }
      };
      schedule((isMounted) => void refresh(isMounted));
    },
    [schedule, announce],
  );

  const refreshAfterFailure = useCallback(
    (conversationId: number | null, error: unknown) => {
      if (error instanceof StreamingChatError && error.filesPending) refreshLater(conversationId);
    },
    [refreshLater],
  );

  return { refreshLater, refreshAfterFailure };
}
