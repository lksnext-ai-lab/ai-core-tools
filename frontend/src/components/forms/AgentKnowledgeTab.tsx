import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { SYSTEM_METADATA_FIELDS } from '../../constants/agentConstants';
import { useSiloMetadataFields } from '../../hooks/useSiloMetadataFields';
import type { AgentAttachedSilo } from '../../services/api';
import {
  completeFilters,
  describeSilos,
  filtersDiffer,
  mergeMetadataFields,
  siloDisplayNames,
  type KnowledgeErrors,
} from '../../utils/agentKnowledge';
import Alert from '../ui/Alert';
import ButtonApp from '../ui/ButtonApp';
import AgentSilosCard from './AgentSilosCard';
import ExposedChatFiltersSection from './ExposedChatFiltersSection';
import RagConfigSection, { type RagConfigValue, type RagFixedFilter } from './RagConfigSection';

export interface AgentKnowledgeValue extends RagConfigValue {
  silo_ids: number[];
  /** "Get files from the repository" per silo id; a silo without an entry has it on. */
  silo_get_files: Record<number, boolean>;
  /** "Save files to the repository" per silo id; a silo without an entry has it off. */
  silo_save_files: Record<number, boolean>;
  /** Silos whose "get files" and "save files" switches were used since the form was loaded. */
  silo_get_touched: number[];
  silo_save_touched: number[];
  /** Silos attached in the form since it was loaded, also one removed and added again. */
  silo_added_ids: number[];
  exposed_chat_filters: string[];
}

export interface AgentKnowledgeTabProps {
  readonly appId: number;
  readonly agentId: number;
  readonly toolIds: number[];
  readonly value: AgentKnowledgeValue;
  /** Saved silos of the agent, as loaded. */
  readonly attachedSilos: readonly AgentAttachedSilo[];
  /** Silos of the App. */
  readonly siloOptions: ReadonlyArray<{ silo_id: number; name: string; has_repository?: boolean }>;
  /** Fixed filters stored on the agent. */
  readonly storedFilters: readonly RagFixedFilter[];
  /** Fixed-filter rows without field or value that blocked a save. */
  readonly incompleteRows: readonly number[];
  readonly errors: KnowledgeErrors;
  readonly onChange: (patch: Partial<AgentKnowledgeValue>) => void;
}

/** Everything about the knowledge of an agent: silos, search settings, fixed filters and chat filters. */
function AgentKnowledgeTab({
  appId,
  agentId,
  toolIds,
  value,
  attachedSilos,
  siloOptions,
  storedFilters,
  incompleteRows,
  errors,
  onChange,
}: AgentKnowledgeTabProps) {
  const { t } = useTranslation('common');
  const savedFields = useMemo(
    () => new Map(attachedSilos.map((silo) => [silo.silo_id, silo.metadata_definition?.fields ?? []])),
    [attachedSilos],
  );
  const { bySilo, loading, failed, retry } = useSiloMetadataFields(appId, value.silo_ids, savedFields);
  const names = siloDisplayNames(attachedSilos, siloOptions);
  const silos = describeSilos(
    value.silo_ids, value.silo_get_files, value.silo_save_files, attachedSilos, siloOptions,
  );
  const hasSilos = silos.length > 0;
  const silosWithFiles = silos.filter((silo) => silo.hasRepository && silo.canGetFiles);
  const filtersLimitSearchOnly = silosWithFiles.length > 0 && completeFilters(value.rag_fixed_filters).length > 0;
  // Without silos the stored filters are saved, whatever the editor holds.
  const editsNotSaved = !hasSilos && filtersDiffer(value.rag_fixed_filters, storedFilters);
  const thresholdStrategy = value.rag_search_type === 'similarity_score_threshold';

  // Without silos there is nothing to search, unless something still has to be completed, fixed or read. Once
  // shown for that reason the settings stay, so they don't vanish under the cursor.
  const needsSettings = thresholdStrategy || editsNotSaved || !!errors.filters;
  const [pinned, setPinned] = useState(false);
  if (!hasSilos && needsSettings && !pinned) setPinned(true);

  /** Names of the attached silos that do not declare `field`; a silo whose fields are unknown is not named. */
  const silosWithoutField = (field: string): string[] =>
    SYSTEM_METADATA_FIELDS.includes(field)
      ? []
      : silos
          .filter((silo) => bySilo.get(silo.siloId)?.every((declared) => declared.name !== field))
          .map((silo) => silo.name);

  const undeclaredNotes = [...new Set(value.rag_fixed_filters.map((filter) => filter.field))].flatMap((field) => {
    const missing = silosWithoutField(field);
    return missing.length > 0
      ? [t('agentFormPage.ragConfig.fieldNotDeclared', { field, silos: missing.join(', ') })]
      : [];
  });

  const [retried, setRetried] = useState(false);
  const retryFields = () => {
    setRetried(true);
    void retry();
  };

  useEffect(() => {
    if (!retried || failed.length > 0) return;
    // The button is gone with the message: don't leave the focus nowhere.
    if (document.activeElement === document.body) {
      document.querySelector<HTMLElement>('#rag-fixed-filters button:not(:disabled)')?.focus();
    }
    setRetried(false);
  }, [retried, failed.length]);

  return (
    <div className="space-y-6">
      <AgentSilosCard
        silos={silos}
        available={siloOptions
          .filter((silo) => !value.silo_ids.includes(silo.silo_id))
          .map((silo) => ({ silo_id: silo.silo_id, name: names.get(silo.silo_id) ?? silo.name }))}
        error={errors.silos}
        onAdd={(siloId) => {
          // Attached again means a new attachment: its settings go back to their defaults.
          const getFiles = { ...value.silo_get_files };
          delete getFiles[siloId];
          const saveFiles = { ...value.silo_save_files };
          delete saveFiles[siloId];
          onChange({
            silo_ids: [...value.silo_ids, siloId],
            silo_get_files: getFiles,
            silo_save_files: saveFiles,
            silo_added_ids: [...value.silo_added_ids, siloId],
          });
        }}
        onRemove={(siloId) => onChange({ silo_ids: value.silo_ids.filter((id) => id !== siloId) })}
        onMove={(siloId, offset) => {
          const ids = [...value.silo_ids];
          const index = ids.indexOf(siloId);
          [ids[index], ids[index + offset]] = [ids[index + offset], ids[index]];
          onChange({ silo_ids: ids });
        }}
        onCanGetFilesChange={(siloId, canGetFiles) =>
          onChange({
            silo_get_files: { ...value.silo_get_files, [siloId]: canGetFiles },
            silo_get_touched: [...value.silo_get_touched, siloId],
          })
        }
        onCanSaveFilesChange={(siloId, canSaveFiles) =>
          onChange({
            silo_save_files: { ...value.silo_save_files, [siloId]: canSaveFiles },
            silo_save_touched: [...value.silo_save_touched, siloId],
          })
        }
      />

      {/* Always mounted, so that what appears in it is announced. */}
      <div role="status" className="space-y-3 empty:!mt-0">
        {filtersLimitSearchOnly && (
          <Alert
            type="warning"
            silent
            message={t('agentFormPage.knowledge.fixedFiltersWarning', {
              silos: silosWithFiles.map((silo) => silo.name).join(', '),
            })}
          />
        )}
        {editsNotSaved && (
          <Alert type="warning" silent message={t('agentFormPage.knowledge.unsavedFilters')} />
        )}
        {failed.length > 0 && (
          <Alert
            type="warning"
            silent
            message={(
              <>
                {t('agentFormPage.knowledge.fieldsLoadFailed', {
                  silos: failed.map((id) => names.get(id) ?? `#${id}`).join(', '),
                })}
                <span className="mt-2 block">
                  <ButtonApp
                    label={t('serviceUsage.retry')}
                    variant="secondary"
                    size="compact"
                    onClick={retryFields}
                  />
                </span>
              </>
            )}
          />
        )}
      </div>

      {!hasSilos && !editsNotSaved && storedFilters.length > 0 && (
        <Alert
          type="info"
          message={t('agentFormPage.knowledge.storedFilters', { count: storedFilters.length })}
        />
      )}

      {/* The messages of the settings below, for screen readers: this region outlives them. */}
      <p role="status" className="sr-only !mt-0">
        {[loading ? t('agentFormPage.ragConfig.loadingMetadataFields') : '', ...undeclaredNotes]
          .filter(Boolean)
          .join(' ')}
      </p>

      {(hasSilos || needsSettings || pinned) && (
        <RagConfigSection
          value={value}
          onChange={onChange}
          metadataFields={mergeMetadataFields(value.silo_ids.map((id) => bySilo.get(id)))}
          loadingMetadata={loading}
          silosWithoutField={silosWithoutField}
          incompleteRows={incompleteRows}
          error={errors.filters}
        />
      )}

      {/* Not gated on silos: an orchestrator often has none and offers the filters of the agents it calls. */}
      <ExposedChatFiltersSection
        appId={appId}
        agentId={agentId}
        toolIds={toolIds}
        siloIds={value.silo_ids}
        value={value.exposed_chat_filters}
        onChange={(fields) => onChange({ exposed_chat_filters: fields })}
        error={errors.chatFilters}
      />
    </div>
  );
}

export default AgentKnowledgeTab;
