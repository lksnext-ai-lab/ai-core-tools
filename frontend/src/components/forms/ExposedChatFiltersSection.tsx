import { useEffect, useState } from 'react';
import { Filter } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { apiService } from '../../services/api';
import CardApp from '../ui/CardApp';
import Alert from '../ui/Alert';
import ButtonCard from '../ui/ButtonCard';

interface ChatFilterField {
  name: string;
  type: string;
  description?: string;
}

export const CHAT_FILTERS_ERROR_ID = 'exposed-chat-filters-error';

export interface ExposedChatFiltersSectionProps {
  readonly appId: number;
  readonly agentId: number;
  readonly toolIds: number[];
  readonly siloIds: readonly number[];
  readonly value: string[];
  readonly onChange: (fields: string[]) => void;
  /** Server message of a save rejected because of the chat filters. */
  readonly error?: string;
}

/**
 * Designer-facing picker: choose which metadata fields — declared across this agent's
 * currently-selected subagents (tool_ids) and/or its own silos — are exposed as
 * end-user chat-time dropdown filters. Candidates are recomputed live as the form's
 * tool/silo selection changes, even before the agent is saved (agentId may be 0/new).
 * A selected field that is no longer a candidate stays listed, so it can be unticked.
 * Renders nothing when there is nothing to expose nor to untick.
 */
function ExposedChatFiltersSection({
  appId,
  agentId,
  toolIds,
  siloIds,
  value,
  onChange,
  error,
}: ExposedChatFiltersSectionProps) {
  const { t } = useTranslation('common');
  const [fields, setFields] = useState<ChatFilterField[]>([]);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState(false);
  /** The selection `fields` was read for. */
  const [loadedFor, setLoadedFor] = useState<string | null>(null);
  /** Unavailable fields unticked since the last load: they stay listed, so the focus is not lost. */
  const [unticked, setUnticked] = useState<readonly string[]>([]);

  // Sorted: reordering the silos does not change the candidate fields.
  const siloKey = [...siloIds].sort((a, b) => a - b).join(',');
  const selectionKey = `${toolIds.join(',')}|${siloKey}`;
  const hasCandidates = toolIds.length > 0 || siloIds.length > 0;

  useEffect(() => {
    setUnticked([]);
    if (!hasCandidates) {
      setFields([]);
      setLoadError(false);
      return;
    }

    let cancelled = false;
    setLoading(true);
    setLoadError(false);
    apiService
      .getAvailableChatFilterFields(appId, agentId, toolIds, siloKey ? siloKey.split(',').map(Number) : [])
      .then((response) => {
        if (cancelled) return;
        setFields(response.fields ?? []);
        setLoadedFor(`${toolIds.join(',')}|${siloKey}`);
      })
      .catch((err: unknown) => {
        console.error('Failed to load available chat filter fields', err);
        if (!cancelled) {
          setFields([]);
          setLoadError(true);
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [appId, agentId, toolIds, siloKey, hasCandidates]);

  if (!hasCandidates && value.length === 0 && unticked.length === 0 && !error) return null;

  const known = !hasCandidates || loadedFor === selectionKey;
  const unavailable: ChatFilterField[] = known
    ? [...new Set([...value, ...unticked])]
        .filter((name) => !fields.some((field) => field.name === name))
        .map((name) => ({ name, type: '', description: t('agentFormPage.chatFilters.unavailable') }))
    : [];
  const listed = [...fields, ...unavailable];

  // The server names the fields it rejects (and then lists the valid ones, which don't count); without names,
  // every selected one is suspect.
  const rejectedPart = error?.split('Available fields')[0];
  const rejected = (name: string) =>
    !!rejectedPart &&
    value.includes(name) &&
    (rejectedPart.includes(`'${name}'`) || !value.some((f) => rejectedPart.includes(`'${f}'`)));

  const toggleField = (name: string) => {
    if (value.includes(name) && unavailable.some((field) => field.name === name)) {
      setUnticked((previous) => [...new Set([...previous, name])]);
    }
    onChange(value.includes(name) ? value.filter((f) => f !== name) : [...value, name]);
  };

  return (
    <CardApp
      id="exposed-chat-filters"
      icon={Filter}
      titulo={t('agentFormPage.chatFilters.title')}
      subtitulo={t('agentFormPage.chatFilters.description')}
    >

      {error && (
        <p id={CHAT_FILTERS_ERROR_ID} tabIndex={-1} className="mb-3 text-sm text-error dark:text-error-dark">
          {error}
        </p>
      )}

      {loading && <p className="text-sm text-fg dark:text-fg-dark">{t('agentFormPage.chatFilters.loading')}</p>}

      {!loading && loadError && (
        <Alert type="error" message={t('agentFormPage.chatFilters.loadFailed')} />
      )}

      {!loading && !loadError && listed.length === 0 && (
        <p className="text-sm text-fg dark:text-fg-dark">
          {t('agentFormPage.chatFilters.empty')}
        </p>
      )}

      {!loading && !loadError && listed.length > 0 && (
        <div
          role="group"
          aria-label={t('agentFormPage.chatFilters.title')}
          aria-describedby={error ? CHAT_FILTERS_ERROR_ID : undefined}
          className="grid grid-cols-1 md:grid-cols-2 gap-3"
        >
          {listed.map((field) => (
            <ButtonCard
              key={field.name}
              variant="selectable-check"
              selected={value.includes(field.name)}
              ariaLabel={field.name}
              checkboxLabel={field.name}
              checkboxHelpText={field.description}
              ariaInvalid={rejected(field.name) || undefined}
              onClick={() => toggleField(field.name)}
            />
          ))}
        </div>
      )}
    </CardApp>
  );
}

export default ExposedChatFiltersSection;
