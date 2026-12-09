import { useEffect, useRef, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { CheckCircle2, Search } from 'lucide-react';
import Alert from '../ui/Alert';
import ButtonApp from '../ui/ButtonApp';
import { FormActions } from '../ui/FormActions';
import { FormField, FormTextArea } from '../ui/FormField';
import { LoadingState } from '../ui/LoadingState';
import { A2AAuthSection } from '../a2a/A2AAuthSection';
import { A2ACardPreviewPanel } from '../a2a/A2ACardPreviewPanel';
import { A2AConnectionMaintenance, type A2AMaintenanceAction } from '../a2a/A2AConnectionMaintenance';
import { A2A_CONFIRM_ORIGIN_ID, A2AOriginConfirm } from '../a2a/A2AOriginConfirm';
import { A2ASendFilesField } from '../a2a/A2ASendFilesField';
import { A2ASkillPicker } from '../a2a/A2ASkillPicker';
import { useA2AConnection } from '../../hooks/useA2AConnection';
import { useA2AConnectionDraft } from '../../hooks/useA2AConnectionDraft';
import { ApiError, apiService } from '../../services/api';
import type { A2AConnectionDetail } from '../../types/a2aConnection';
import {
  FOCUS_ORDER,
  SECRET_FIELD,
  buildAuth,
  buildCreatePayload,
  buildUpdatePayload,
  describeA2AError,
  validateDraft,
  type FocusKey,
} from '../../utils/a2aConnections';

export interface A2AConnectionFormProps {
  readonly appId: number;
  /** Present when editing an existing connection. */
  readonly connectionId?: number;
  /** Called after a successful save. */
  readonly onSaved: () => void;
  readonly onCancel: () => void;
}

const FIELD_IDS: Record<Exclude<FocusKey, 'discover'>, string> = {
  name: 'a2a-name',
  cardUrl: 'a2a-card-url',
  apiKeyName: 'a2a-api-key-name',
  apiKeyValue: 'a2a-api-key-value',
  token: 'a2a-token',
  username: 'a2a-username',
  password: 'a2a-password',
  confirm: A2A_CONFIRM_ORIGIN_ID,
};
const DISCOVER_ERROR_ID = 'a2a-discover-error';

interface ServerError {
  readonly message: string;
  readonly kind: 'save' | 'discover';
  /** Element id to focus instead of the banner (e.g. a secret input that must be typed again). */
  readonly focusId?: string;
}

/** Loads the connection (edit mode) and renders the form once it is available. */
export function A2AConnectionForm({ appId, connectionId, onSaved, onCancel }: Readonly<A2AConnectionFormProps>) {
  const { t } = useTranslation('common');
  const { detail, error, loading } = useA2AConnection(appId, connectionId);

  if (error) {
    return (
      <div className="p-4 space-y-4">
        <Alert type="error" message={error} />
        <div className="flex justify-end">
          <ButtonApp label={t('a2aConnectionsPage.close')} onClick={onCancel} variant="secondary" size="medium" />
        </div>
      </div>
    );
  }
  if (loading) return <LoadingState variant="page" message={t('a2aConnectionForm.loading')} />;
  return <A2AConnectionFormBody appId={appId} initial={detail} onSaved={onSaved} onCancel={onCancel} />;
}

interface BodyProps {
  readonly appId: number;
  readonly initial: A2AConnectionDetail | null;
  readonly onSaved: () => void;
  readonly onCancel: () => void;
}

function focusField(key: FocusKey, discoverButton: HTMLButtonElement | null) {
  if (key === 'discover') discoverButton?.focus();
  else document.getElementById(FIELD_IDS[key])?.focus();
}

function A2AConnectionFormBody({ appId, initial, onSaved, onCancel }: Readonly<BodyProps>) {
  const { t } = useTranslation('common');
  const f = 'a2aConnectionForm';
  const s = useA2AConnectionDraft(initial);
  const { draft, detail, preview } = s;

  const [errors, setErrors] = useState<Partial<Record<FocusKey, string>>>({});
  const [serverError, setServerError] = useState<ServerError | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [discovering, setDiscovering] = useState(false);
  const [action, setAction] = useState<A2AMaintenanceAction | null>(null);
  const serverErrorRef = useRef<HTMLDivElement>(null);
  const discoverRef = useRef<HTMLButtonElement>(null);

  // Bring the failure into view and move focus to it (or to the field it names), so it can't go unnoticed.
  useEffect(() => {
    if (!serverError) return;
    const target = serverError.focusId ? document.getElementById(serverError.focusId) : null;
    (target ?? serverErrorRef.current)?.focus();
  }, [serverError]);

  const busy = isSubmitting || discovering || action !== null;
  let progress = '';
  if (discovering) progress = t(`${f}.discovering`);
  else if (action === 'test') progress = t('a2aConnectionsPage.testing');
  else if (action === 'refresh') progress = t('a2aConnectionsPage.refreshing');

  async function reloadDetail() {
    if (!detail) return;
    try {
      s.setDetail(await apiService.getA2AConnection(appId, detail.id));
    } catch {
      // The typed message already tells the user to retry; the next action reports a real failure.
    }
  }

  function showServerError(err: unknown, kind: ServerError['kind']) {
    if (err instanceof ApiError) {
      if (err.errorCode === 'A2A_RPC_ORIGIN_NOT_CONFIRMED') s.setConfirmRequested(true);
      if (err.errorCode === 'A2A_CONNECTION_CHANGED') void reloadDetail();
    }
    const fallback = t(kind === 'save' ? `${f}.saveFailed` : `${f}.discoverFailed`);
    // On A2A_CREDENTIALS_REQUIRED the secrets must be typed again: focus the secret input, not the banner.
    const secretField =
      err instanceof ApiError && err.errorCode === 'A2A_CREDENTIALS_REQUIRED' ? SECRET_FIELD[draft.scheme] : undefined;
    setServerError({
      message: describeA2AError(err, t, fallback),
      kind,
      focusId: secretField ? FIELD_IDS[secretField] : undefined,
    });
  }

  async function handleDiscover() {
    const found = validateDraft(draft, {
      secretRequired: false,
      needsDiscover: false,
      live: true,
      confirmPending: false,
    });
    if (found.cardUrl) {
      setErrors({ cardUrl: t(`${f}.validation.${found.cardUrl}`) });
      focusField('cardUrl', null);
      return;
    }
    setServerError(null);
    setErrors({});
    setDiscovering(true);
    const keyAtRequest = s.currentKey;
    let ok = false;
    try {
      const result = await apiService.discoverA2AConnection(appId, {
        card_url: draft.cardUrl.trim(),
        auth: buildAuth(draft),
        selected_skill_ids: [...draft.selectedSkills],
      });
      s.applyDiscovery(result.preview, result.warnings, keyAtRequest);
      ok = true;
    } catch (err) {
      showServerError(err, 'discover');
    } finally {
      setDiscovering(false);
      // The button was disabled while discovering: give the focus back (a failure focuses the banner instead).
      if (ok) requestAnimationFrame(() => discoverRef.current?.focus());
    }
  }

  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    setServerError(null);
    const found = validateDraft(draft, {
      secretRequired: s.secretRequired,
      needsDiscover: s.needsDiscover,
      live: s.live,
      confirmPending: s.showConfirm && !s.confirmedOrigin,
    });
    const messages = Object.fromEntries(
      Object.entries(found).map(([key, code]) => [key, t(`${f}.validation.${code}`)]),
    );
    setErrors(messages);
    const first = FOCUS_ORDER.find((key) => found[key]);
    if (first) {
      focusField(first, discoverRef.current);
      return;
    }

    setIsSubmitting(true);
    try {
      if (detail) {
        const body = buildUpdatePayload(detail, draft, {
          cardUrlChanged: s.cardUrlChanged,
          confirmedOrigin: s.confirmedOrigin,
        });
        await apiService.updateA2AConnection(appId, detail.id, body);
      } else {
        await apiService.createA2AConnection(appId, buildCreatePayload(draft, s.confirmedOrigin));
      }
      onSaved();
    } catch (err) {
      showServerError(err, 'save');
    } finally {
      setIsSubmitting(false);
    }
  }

  const nameChanged = detail !== null && draft.name.trim() !== detail.name;

  return (
    <form onSubmit={handleSubmit} className="space-y-6 px-4 pt-3 pb-4" noValidate aria-busy={busy}>
      <p role="status" className="sr-only">
        {progress}
      </p>
      {serverError && (
        <div ref={serverErrorRef} tabIndex={-1} className="scroll-mt-4 rounded-lg outline-none">
          <Alert type="error" title={t(`${f}.errorTitles.${serverError.kind}`)} message={serverError.message} />
        </div>
      )}

      {s.unchecked && s.isEditing && (
        <Alert type="warning" polite title={t(`${f}.unverified.title`)} message={t(`${f}.unverified.message`)} />
      )}

      <div className="space-y-4">
        <FormField
          id={FIELD_IDS.name}
          label={t(`${f}.fields.name`)}
          value={draft.name}
          onChange={(e) => s.patch({ name: e.target.value })}
          maxLength={100}
          required
          error={errors.name}
          helpText={detail ? t(`${f}.fields.nameHelpEdit`, { tool: detail.tool_name }) : t(`${f}.fields.nameHelp`)}
        />
        {nameChanged && detail && (
          <Alert type="warning" polite message={t(`${f}.fields.renameWarning`, { tool: detail.tool_name })} />
        )}

        <div className="space-y-2">
          <FormField
            id={FIELD_IDS.cardUrl}
            label={t(`${f}.fields.cardUrl`)}
            type="url"
            value={draft.cardUrl}
            onChange={(e) => s.patch({ cardUrl: e.target.value })}
            placeholder="https://agent.example.com"
            required
            error={errors.cardUrl}
            helpText={t(`${f}.fields.cardUrlHelp`)}
          />
          <div className="flex flex-wrap items-center gap-3">
            <ButtonApp
              ref={discoverRef}
              label={discovering ? t(`${f}.discovering`) : t(`${f}.discover`)}
              onClick={() => void handleDiscover()}
              disabled={busy}
              loading={discovering}
              variant="secondary"
              size="medium"
              ariaDescribedBy={errors.discover ? DISCOVER_ERROR_ID : undefined}
              icon={<Search className="w-4 h-4" aria-hidden="true" />}
            />
            {s.live && (
              <span className="inline-flex items-center gap-1 text-xs text-success dark:text-success-dark">
                <CheckCircle2 className="w-4 h-4" aria-hidden="true" />
                {t(`${f}.discovered`)}
              </span>
            )}
          </div>
          {errors.discover && (
            <p id={DISCOVER_ERROR_ID} className="text-xs text-error dark:text-error-dark">
              {errors.discover}
            </p>
          )}
        </div>
      </div>

      {preview && (
        <>
          {s.stale && <Alert type="info" polite message={t(`${f}.stalePreview`)} />}
          <A2ACardPreviewPanel preview={preview} warnings={s.warnings} stored={s.fromSnapshot} />
          <A2ASkillPicker
            skills={preview.skills}
            selectedIds={draft.selectedSkills}
            onToggle={s.toggleSkill}
            droppedCount={s.droppedSkills}
          />
        </>
      )}

      {s.showConfirm && (
        <A2AOriginConfirm
          origin={s.confirmOrigin}
          checked={s.confirmChecked}
          error={errors.confirm}
          onChange={s.setConfirmChecked}
        />
      )}

      <A2AAuthSection
        draft={draft}
        storedAuth={s.storedAuth}
        isEditing={s.isEditing}
        reasons={s.reasons}
        secretRequired={s.secretRequired}
        errors={errors}
        onChange={s.patch}
      />

      <FormTextArea
        id="a2a-description-override"
        label={t(`${f}.fields.descriptionOverride`)}
        value={draft.descriptionOverride}
        onChange={(e) => s.patch({ descriptionOverride: e.target.value })}
        maxLength={2000}
        rows={3}
        helpText={t(`${f}.fields.descriptionOverrideHelp`)}
      />

      <A2ASendFilesField
        checked={draft.sendFiles}
        acceptedModes={preview?.accepted_input_modes}
        onChange={(sendFiles) => s.patch({ sendFiles })}
      />

      {detail && (
        <A2AConnectionMaintenance
          appId={appId}
          detail={detail}
          busy={busy}
          onActionChange={setAction}
          onRefreshed={(result) => s.applyStored(result.detail)}
          onChanged={() => void reloadDetail()}
        />
      )}

      <FormActions onCancel={onCancel} isSubmitting={isSubmitting} isEditing={s.isEditing} submitDisabled={busy} />
    </form>
  );
}

export default A2AConnectionForm;
