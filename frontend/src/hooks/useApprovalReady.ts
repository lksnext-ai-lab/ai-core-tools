import { useCallback, useEffect, useRef, type Dispatch, type RefCallback, type SetStateAction } from 'react';
import { useTranslation } from 'react-i18next';

import type { HitlPendingApproval } from '../types/streaming';

/** Focus `node` only when nothing usable has the focus: never take it from another control. */
function focusIfLost(node: HTMLElement | null) {
  const active = document.activeElement;
  if (!active || active === document.body || !active.isConnected || active.matches(':disabled')) node?.focus();
}

/**
 * An approval card shows while its stream is still running and can only be answered once it ends. Then this says
 * so in the caller's status region and, if the focus was lost, moves it to the card's title.
 * Returns the ref of that title.
 */
export function useApprovalReady(
  isStreaming: boolean,
  approval: HitlPendingApproval | null,
  setStatus: Dispatch<SetStateAction<string>>,
): RefCallback<HTMLHeadingElement> {
  const { t } = useTranslation('common');
  const readyText = t('hitlApproval.ready');
  const pendingId = approval?.status === 'pending' ? approval.approval_id : null;
  const pending = useRef(pendingId);
  pending.current = pendingId;
  const expiresAt = useRef(approval?.expires_at);
  expiresAt.current = approval?.expires_at;
  const ready = useRef<string | null>(null);
  const title = useRef<HTMLHeadingElement | null>(null);
  const wasStreaming = useRef(isStreaming);

  useEffect(() => {
    if (wasStreaming.current === isStreaming) return;
    wasStreaming.current = isStreaming;
    if (isStreaming) {
      ready.current = null;
      // Emptied, so that the same text is announced again for the next approval.
      setStatus((current) => (current === readyText ? '' : current));
    } else if (pending.current && !(Date.parse(expiresAt.current ?? '') <= Date.now())) {
      ready.current = pending.current;
      setStatus(readyText);
      focusIfLost(title.current);
    }
  }, [isStreaming, readyText, setStatus]);

  return useCallback((node: HTMLHeadingElement | null) => {
    title.current = node;
    // The card can be drawn again after it became ready (the playground reloads a new conversation).
    if (node && ready.current !== null && ready.current === pending.current) focusIfLost(node);
  }, []);
}
