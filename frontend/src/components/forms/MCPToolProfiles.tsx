import { useEffect, useId, useRef, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { useConfirm } from '../../contexts/ConfirmContext';
import { ApiError, apiService, type McpToolProfile, type McpToolProfileInput } from '../../services/api';
import Alert from '../ui/Alert';
import ButtonApp from '../ui/ButtonApp';
import { FormField } from '../ui/FormField';
import { McpCatalogToolPicker } from './AgentMcpToolPolicyEditor';

export interface MCPToolProfilesProps {
  readonly appId: number;
  readonly configId: number;
}

interface ProfileDraft extends McpToolProfileInput {
  readonly profileId?: number;
}

type ProfileButton = 'add' | `edit-${number}` | `delete-${number}`;

export function MCPToolProfiles({ appId, configId }: MCPToolProfilesProps) {
  const { t } = useTranslation('common');
  const text = (key: string) => t(`mcpConfigsPage.profiles.${key}`);
  const headingId = useId();
  const nameId = useId();
  const toolsHintId = useId();
  const nameLabel = text('name');
  const nameInput = useRef<HTMLInputElement>(null);
  const buttons = useRef(new Map<ProfileButton, HTMLButtonElement>());
  const returnFocus = useRef<ProfileButton | 'name' | null>(null);
  const confirm = useConfirm();
  const mounted = useRef(false);
  const [attempt, setAttempt] = useState(0);
  const [result, setResult] = useState<McpToolProfile[] | 'loading' | 'failed'>('loading');
  const [draft, setDraft] = useState<ProfileDraft | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const editing = draft !== null;

  useEffect(() => {
    if (busy || returnFocus.current === null) return;
    const target = returnFocus.current;
    const frame = requestAnimationFrame(() => {
      returnFocus.current = null;
      if (target === 'name') nameInput.current?.focus();
      else (buttons.current.get(target) ?? buttons.current.get('add'))?.focus();
    });
    return () => cancelAnimationFrame(frame);
  }, [busy, editing]);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    let active = true;
    async function load() {
      try {
        const profiles = await apiService.getMCPToolProfiles(appId, configId);
        if (active) setResult(profiles.filter(profile => profile.config_id === configId));
      } catch {
        if (active) setResult('failed');
      }
    }
    void load();
    return () => { active = false; };
  }, [appId, configId, attempt]);

  const profiles = typeof result === 'string' ? [] : result;

  function trackButton(key: ProfileButton, button: HTMLButtonElement | null) {
    if (button) buttons.current.set(key, button);
    else buttons.current.delete(key);
  }

  async function handleSave(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!draft || busy) return;
    const name = draft.name.trim();
    if (!name) return;
    setError(null);
    if (profiles.some(profile => profile.name === name && profile.profile_id !== draft.profileId)) {
      setError('duplicate');
      return;
    }

  returnFocus.current = 'name';
    setBusy(true);
    try {
      if (draft.profileId !== undefined) {
        const current = await apiService.getMCPToolProfile(appId, configId, draft.profileId);
        if (!mounted.current) return;
        const confirmed = await confirm({
          title: text('confirmEditTitle'),
          message: t('mcpConfigsPage.profiles.confirmEdit', { count: current.usage_count }),
          confirmLabel: text('save'),
          variant: 'warning',
        });
        if (!confirmed || !mounted.current) return;
      }
      const saved = await apiService.saveMCPToolProfile(appId, configId, { name, tools: draft.tools }, draft.profileId);
      returnFocus.current = `edit-${saved.profile_id}`;
      setResult([...profiles.filter(profile => profile.profile_id !== saved.profile_id), saved]);
      setDraft(null);
    } catch (err) {
      let key = 'saveFailed';
      if (err instanceof ApiError && err.status === 400) key = 'catalogMismatch';
      if (err instanceof ApiError && err.status === 409 && err.detail === 'A profile with this name already exists on the connection') {
        key = 'duplicate';
      }
      setError(key);
    } finally {
      setBusy(false);
    }
  }

  async function handleDelete(profile: McpToolProfile) {
    if (busy) return;
    returnFocus.current = `delete-${profile.profile_id}`;
    setError(null);
    setBusy(true);
    try {
      const confirmed = await confirm({
        title: text('delete'),
        message: t('mcpConfigsPage.profiles.confirmDelete', { name: profile.name }),
        confirmLabel: t('delete'),
        variant: 'danger',
      });
      if (!confirmed || !mounted.current) return;
      await apiService.deleteMCPToolProfile(appId, configId, profile.profile_id);
      returnFocus.current = 'add';
      setResult(profiles.filter(item => item.profile_id !== profile.profile_id));
    } catch (err) {
      setError(err instanceof ApiError && err.status === 409 ? 'inUse' : 'deleteFailed');
    } finally {
      setBusy(false);
    }
  }

  return (
    <section aria-labelledby={headingId} className="space-y-3 border-t border-line pt-4 dark:border-line-dark">
      <h3 id={headingId} className="text-sm font-semibold text-fg dark:text-fg-dark">{text('title')}</h3>
      {error && <Alert type="error" message={text(error)} />}
      {result === 'loading' && <Alert type="info" message={t('agentFormPage.advanced.mcpPolicy.profileLoading')} />}
      {result === 'failed' && (
        <>
          <Alert type="error" message={t('agentFormPage.advanced.mcpPolicy.profileFailed')} />
          <ButtonApp type="button" variant="secondary" size="small" label={t('agentFormPage.advanced.mcpPolicy.profileRetry')}
            onClick={() => {
              setResult('loading');
              setAttempt(value => value + 1);
            }} />
        </>
      )}
      {typeof result !== 'string' && !draft && (
        <>
          {profiles.length === 0 && <Alert type="info" message={t('agentFormPage.advanced.mcpPolicy.profileEmpty')} />}
          {profiles.length > 0 && (
            <ul className="space-y-2">
              {profiles.map(profile => (
                <li key={profile.profile_id} className="flex flex-wrap items-center justify-between gap-2">
                  <span className="min-w-0 break-all text-sm text-fg dark:text-fg-dark">{profile.name}</span>
                  <div className="flex flex-wrap gap-2">
                    <ButtonApp type="button" variant="secondary" size="small" label={t('edit')} disabled={busy}
                      ref={button => trackButton(`edit-${profile.profile_id}`, button)}
                      ariaLabel={t('mcpConfigsPage.profiles.editNamed', { name: profile.name })}
                      onClick={() => {
                        returnFocus.current = 'name';
                        setError(null);
                        setDraft({ name: profile.name, tools: profile.tools, profileId: profile.profile_id });
                      }} />
                    <ButtonApp type="button" variant="danger" size="small" label={t('delete')} disabled={busy}
                      ref={button => trackButton(`delete-${profile.profile_id}`, button)}
                      ariaLabel={t('mcpConfigsPage.profiles.deleteNamed', { name: profile.name })}
                      onClick={() => void handleDelete(profile)} />
                  </div>
                </li>
              ))}
            </ul>
          )}
          <ButtonApp type="button" variant="secondary" size="small" label={text('add')} disabled={busy}
            ref={button => trackButton('add', button)}
            onClick={() => {
              returnFocus.current = 'name';
              setError(null);
              setDraft({ name: '', tools: [] });
            }} />
        </>
      )}
      {draft && (
        <form onSubmit={handleSave} className="space-y-3">
          <fieldset disabled={busy} className="min-w-0 space-y-3">
            <FormField ref={nameInput} id={nameId} label={nameLabel} ariaLabel={nameLabel} value={draft.name} required maxLength={100}
              onChange={event => setDraft({ ...draft, name: event.target.value })} />
            <McpCatalogToolPicker appId={appId} configId={configId} tools={draft.tools}
              onChange={tools => setDraft({ ...draft, tools })} />
            {!draft.tools.length && (
              <p id={toolsHintId} className="text-sm text-fg-secondary dark:text-fg-secondary-dark">
                {text('toolsRequired')}
              </p>
            )}
          </fieldset>
          <div className="flex flex-wrap gap-2">
            <ButtonApp type="submit" size="small" label={text('save')} loading={busy}
              disabled={busy || !draft.name.trim() || !draft.tools.length}
              ariaDescribedBy={draft.tools.length ? undefined : toolsHintId} />
            <ButtonApp type="button" variant="secondary" size="small" label={t('cancel')} disabled={busy}
              onClick={() => {
                returnFocus.current = draft.profileId === undefined ? 'add' : `edit-${draft.profileId}`;
                setDraft(null);
                setError(null);
              }} />
          </div>
        </form>
      )}
    </section>
  );
}