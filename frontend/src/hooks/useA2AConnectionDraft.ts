import { useState } from 'react';
import type { A2ACardPreview, A2AConnectionDetail } from '../types/a2aConnection';
import {
  authChanged,
  discoveryKey,
  draftFromDetail,
  hasStoredSecret,
  originOf,
  reentryReasons,
  type A2AConnectionDraft,
} from '../utils/a2aConnections';

/**
 * State of the create/edit form plus everything derived from it: whether the preview is live, whether the
 * remote address must be confirmed, and which secrets must be typed again. The rules mirror the backend
 * (`A2AConnectionService.update`): the network is touched, and a secret can only move, when the target is
 * re-discovered (card URL changed, or an unchecked/imported row saved with auth or a confirmed origin).
 */
export function useA2AConnectionDraft(initial: A2AConnectionDetail | null) {
  const [detail, setDetail] = useState(initial);
  const [draft, setDraft] = useState<A2AConnectionDraft>(() => draftFromDetail(initial));
  const [preview, setPreview] = useState<A2ACardPreview | null>(initial?.preview ?? null);
  const [warnings, setWarnings] = useState<string[]>(initial?.warnings ?? []);
  /** The `discoveryKey` the preview was discovered for; null = the stored snapshot. */
  const [liveKey, setLiveKey] = useState<string | null>(null);
  const [confirmChecked, setConfirmChecked] = useState(false);
  const [confirmRequested, setConfirmRequested] = useState(false);
  const [droppedSkills, setDroppedSkills] = useState(0);

  const isEditing = detail !== null;
  const storedAuth = detail?.auth ?? null;
  const currentKey = discoveryKey(draft);
  const live = liveKey === currentKey;
  const cardUrlChanged = detail !== null && draft.cardUrl.trim() !== detail.card_url;
  const unchecked = detail !== null && (detail.card_fetched_at === null || !detail.rpc_url);
  const authDirty = isEditing && authChanged(storedAuth, draft);
  const anySecretTyped = [draft.apiKeyValue, draft.token, draft.password].some((s) => s.touched && s.value !== '');
  const needsDiscover = !isEditing || cardUrlChanged || (unchecked && (authDirty || anySecretTyped));

  // The remote address (only meaningful for a live discovery).
  const rpcOrigin = live ? (preview?.rpc_origin ?? null) : null;
  const storedRpcOrigin = detail?.rpc_origin ?? null;
  const mayRetarget = !isEditing || cardUrlChanged || unchecked;
  const secretAtStake = hasStoredSecret(storedAuth) || anySecretTyped;
  const rpcMoved = rpcOrigin !== null && storedRpcOrigin !== rpcOrigin;
  const rpcUrlMovedUnchecked =
    unchecked && live && preview?.rpc_url != null && preview.rpc_url !== detail?.rpc_url && secretAtStake;
  const requireConfirm =
    rpcOrigin !== null &&
    mayRetarget &&
    (preview?.rpc_origin_differs === true || (isEditing && secretAtStake && rpcMoved) || rpcUrlMovedUnchecked);
  const showConfirm = requireConfirm || confirmRequested;
  const confirmOrigin = rpcOrigin ?? '';
  const confirmedOrigin = showConfirm && confirmChecked ? rpcOrigin : null;

  const reasons = reentryReasons(storedAuth, draft, {
    cardOriginChanged: cardUrlChanged && detail !== null && originOf(draft.cardUrl) !== originOf(detail.card_url),
    rpcOriginChanged: requireConfirm && rpcMoved,
  });
  const secretRequired = isEditing && draft.scheme !== 'none' && reasons.length > 0;

  function patch(changes: Partial<A2AConnectionDraft>) {
    setDraft((prev) => ({ ...prev, ...changes }));
  }

  function toggleSkill(skillId: string) {
    setDraft((prev) => ({
      ...prev,
      selectedSkills: prev.selectedSkills.includes(skillId)
        ? prev.selectedSkills.filter((id) => id !== skillId)
        : [...prev.selectedSkills, skillId],
    }));
  }

  /** A fresh discovery: the preview becomes live and selected skills missing from the card are dropped. */
  function applyDiscovery(result: A2ACardPreview, resultWarnings: string[], keyAtRequest: string) {
    const ids = new Set(result.skills.map((s) => s.id));
    const kept = draft.selectedSkills.filter((id) => ids.has(id));
    setDroppedSkills(draft.selectedSkills.length - kept.length);
    patch({ selectedSkills: kept });
    setPreview(result);
    setWarnings(resultWarnings);
    setLiveKey(keyAtRequest);
    setConfirmChecked(false);
    setConfirmRequested(false);
  }

  /** The stored snapshot replaced by a refresh (selected skills follow what the server kept). */
  function applyStored(next: A2AConnectionDetail) {
    setDetail(next);
    setPreview(next.preview);
    setWarnings(next.warnings);
    setLiveKey(null);
    setDroppedSkills(0);
    patch({ selectedSkills: next.selected_skill_ids });
  }

  return {
    detail,
    setDetail,
    draft,
    patch,
    toggleSkill,
    preview,
    warnings,
    live,
    currentKey,
    isEditing,
    storedAuth,
    cardUrlChanged,
    unchecked,
    needsDiscover,
    showConfirm,
    requireConfirm,
    confirmOrigin,
    confirmedOrigin,
    confirmChecked,
    setConfirmChecked,
    setConfirmRequested,
    droppedSkills,
    reasons,
    secretRequired,
    applyDiscovery,
    applyStored,
    stale: !live && liveKey !== null,
    fromSnapshot: liveKey === null,
  };
}
