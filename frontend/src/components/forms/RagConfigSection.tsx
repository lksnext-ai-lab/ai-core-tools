import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Target, Trash2 } from 'lucide-react';
import type { MetadataOperator, SearchFilterMetadataField } from '../playground/SearchFilters';
import { SYSTEM_METADATA_FIELDS } from '../../constants/agentConstants';
import { randomId } from '../../utils/randomId';
import CardApp from '../ui/CardApp';
import FormField, { FormSelect } from '../ui/FormField';
import ButtonApp from '../ui/ButtonApp';

export type RagSearchType = 'similarity' | 'mmr' | 'similarity_score_threshold';

export interface RagFixedFilter {
  field: string;
  op: MetadataOperator;
  value: unknown;
  _key?: string;
  /** Editor only: a row just added, neither its field nor its operator chosen yet. */
  _blank?: boolean;
}

export interface RagConfigValue {
  rag_k: number;
  rag_search_type: RagSearchType;
  rag_score_threshold: number | null;
  rag_max_retrieval_calls: number | null;
  rag_fixed_filters: RagFixedFilter[];
}

interface RagConfigSectionProps {
  value: RagConfigValue;
  onChange: (patch: Partial<RagConfigValue>) => void;
  metadataFields: SearchFilterMetadataField[];
  loadingMetadata?: boolean;
  /** Names of the attached silos that do not declare a field. */
  silosWithoutField?: (field: string) => string[];
  /** Rows without field or value that blocked a save. */
  incompleteRows?: readonly number[];
  /** Server message of a save rejected because of the fixed filters. */
  error?: string;
}

const MAX_FIXED_FILTERS = 10;

export const FIXED_FILTERS_ERROR_ID = 'rag-fixed-filters-error';

// Shared between the inline field error and the form-level submit guard.
export const SCORE_THRESHOLD_REQUIRED_MSG =
  'A score threshold (0–1) is required for the "Similarity + score threshold" strategy.';

function clampInt(raw: string, min: number, max: number, fallback: number): number {
  const n = Number.parseInt(raw, 10);
  if (Number.isNaN(n)) return fallback;
  return Math.min(max, Math.max(min, n));
}

/** Render a stored filter value for editing: $in arrays become a comma-separated string. */
function filterValueToInput(value: unknown): string {
  if (Array.isArray(value)) return value.join(', ');
  if (value === null || value === undefined) return '';
  return String(value);
}

/** Convert the edited string back to the stored shape ($in → list, others → scalar string). */
function inputToFilterValue(op: MetadataOperator, raw: string): unknown {
  if (op === '$in') {
    return raw.split(',').map((v) => v.trim()).filter(Boolean);
  }
  return raw;
}

/**
 * Per-agent RAG retrieval configuration, shared by all its silos. Only meaningful when the agent has a silo;
 * the caller renders this conditionally. Values are persisted on the Agent and resolved
 * at execution time (caller > agent > system).
 */
function RagConfigSection({
  value,
  onChange,
  metadataFields,
  loadingMetadata = false,
  silosWithoutField,
  incompleteRows = [],
  error,
}: Readonly<RagConfigSectionProps>) {
  const { t } = useTranslation('common');
  const fieldOptions = [...new Set([...SYSTEM_METADATA_FIELDS, ...metadataFields.map((f) => f.name)])];
  const filters = value.rag_fixed_filters;
  const searchTypes: Array<{ value: RagSearchType; label: string }> = [
    { value: 'similarity', label: t('agentFormPage.ragConfig.searchTypes.similarity') },
    { value: 'mmr', label: t('agentFormPage.ragConfig.searchTypes.mmr') },
    { value: 'similarity_score_threshold', label: t('agentFormPage.ragConfig.searchTypes.similarityScoreThreshold') },
  ];
  const operators: Array<{ value: MetadataOperator; label: string }> = [
    { value: '$eq', label: t('agentFormPage.ragConfig.operators.equals') },
    { value: '$ne', label: t('agentFormPage.ragConfig.operators.notEquals') },
    { value: '$gt', label: t('agentFormPage.ragConfig.operators.greaterThan') },
    { value: '$gte', label: t('agentFormPage.ragConfig.operators.greaterThanOrEqual') },
    { value: '$lt', label: t('agentFormPage.ragConfig.operators.lessThan') },
    { value: '$lte', label: t('agentFormPage.ragConfig.operators.lessThanOrEqual') },
    { value: '$in', label: t('agentFormPage.ragConfig.operators.in') },
  ];
  const thresholdMissing =
    value.rag_search_type === 'similarity_score_threshold' && value.rag_score_threshold == null;

  // Local text buffer for the decimal threshold: lets the user type "0,6"/"0." freely
  // (comma normalized to dot) without the controlled-number-input swallowing keystrokes.
  const [thresholdText, setThresholdText] = useState(
    value.rag_score_threshold == null ? '' : String(value.rag_score_threshold),
  );

  // Re-sync the buffer when the value changes from outside (agent load, strategy switch).
  useEffect(() => {
    const parsed = thresholdText.trim() === '' ? null : Number.parseFloat(thresholdText.replace(',', '.'));
    const normalized = Number.isFinite(parsed as number) ? parsed : null;
    if ((value.rag_score_threshold ?? null) !== normalized) {
      setThresholdText(value.rag_score_threshold == null ? '' : String(value.rag_score_threshold));
    }
  }, [value.rag_score_threshold]);

  const handleThresholdChange = (raw: string) => {
    setThresholdText(raw);
    const n = Number.parseFloat(raw.replace(',', '.'));
    onChange({ rag_score_threshold: Number.isFinite(n) ? n : null });
  };

  const handleThresholdBlur = () => {
    if (value.rag_score_threshold == null) return;
    const clamped = Math.min(1, Math.max(0, value.rag_score_threshold));
    if (clamped !== value.rag_score_threshold) onChange({ rag_score_threshold: clamped });
    setThresholdText(String(clamped));
  };

  // The server names the field it rejects; without one, every row is suspect.
  const rejectedField = error?.match(/field '([^']+)'/)?.[1];
  const rejected = (field: string) =>
    !!error && (field === rejectedField || !filters.some((f) => f.field === rejectedField));

  const [announcement, setAnnouncement] = useState('');
  /** Control to focus once the rows have re-rendered: a row position, or `add`. */
  const [pendingFocus, setPendingFocus] = useState<number | 'add' | null>(null);
  const removeButtons = useRef<(HTMLButtonElement | null)[]>([]);
  const addButton = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (pendingFocus === null) return;
    (pendingFocus === 'add' ? addButton.current : removeButtons.current[pendingFocus])?.focus();
    setPendingFocus(null);
  }, [pendingFocus, filters]);

  const updateFilter = (index: number, patch: Partial<RagFixedFilter>) => {
    onChange({
      rag_fixed_filters: filters.map((f, i) => {
        if (i !== index) return f;
        const chosen = 'field' in patch || 'op' in patch ? { _blank: false } : {};
        return { ...f, ...patch, ...chosen };
      }),
    });
  };

  const addFilter = () => {
    if (filters.length >= MAX_FIXED_FILTERS) return;
    onChange({
      rag_fixed_filters: [
        ...filters,
        { _key: randomId(), _blank: true, field: fieldOptions[0] ?? '', op: '$eq', value: '' },
      ],
    });
  };

  const removeFilter = (index: number) => {
    const left = filters.length - 1;
    setAnnouncement(t('agentFormPage.ragConfig.filterRemoved', { row: index + 1 }));
    setPendingFocus(left === 0 ? 'add' : Math.min(index, left - 1));
    onChange({ rag_fixed_filters: filters.filter((_, i) => i !== index) });
  };

  return (
    <CardApp
      icon={Target}
      titulo={t('agentFormPage.ragConfig.title')}
      subtitulo={t('agentFormPage.ragConfig.subtitle')}
    >
     
      <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
        <div>
          <FormField
            label={t('agentFormPage.ragConfig.documentsToRetrieve')}
            id="rag_k"
            type="number"
            min={1}
            max={100}
            value={value.rag_k}
            helpText={t('agentFormPage.ragConfig.documentsToRetrieveHelp')}
            onChange={(e) => onChange({ rag_k: clampInt(e.target.value, 1, 100, value.rag_k) })}
          />
        </div>

        <div>
          <FormField
            label={t('agentFormPage.ragConfig.maxRetrievalCalls')}
            id="rag_max_retrieval_calls"
            type="number"
            min={1}
            max={20}
            value={value.rag_max_retrieval_calls ?? ''}
            placeholder={t('agentFormPage.ragConfig.unlimited')}
            helpText={t('agentFormPage.ragConfig.maxRetrievalCallsHelp')}
            onChange={(e) =>
              onChange({
                rag_max_retrieval_calls: e.target.value ? clampInt(e.target.value, 1, 20, 4) : null,
              })
            }
          />
        </div>

        <FormSelect
          label={t('agentFormPage.ragConfig.searchStrategy')}
            id="rag_search_type"
            value={value.rag_search_type}
          options={searchTypes}
            onChange={(e) => onChange({ rag_search_type: e.target.value as RagSearchType })}
        />

        {value.rag_search_type === 'similarity_score_threshold' && (
          <div>
            <FormField
              label={t('agentFormPage.ragConfig.scoreThreshold')}
              id="rag_score_threshold"
              type="text"
              inputMode="decimal"
              required
              value={thresholdText}
              placeholder="0.75"
              error={thresholdMissing ? t('agentFormPage.ragConfig.scoreThresholdRequired') : undefined}
              helpText={thresholdMissing ? undefined : t('agentFormPage.ragConfig.scoreThresholdHelp')}
              onChange={(e) => handleThresholdChange(e.target.value)}
              onBlur={handleThresholdBlur}
            />
          </div>
        )}
      </div>

      {/* Fixed filters — always-applied scoping the caller cannot loosen */}
      <div id="rag-fixed-filters" className="mt-8">
        <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
          <div>
            <h4 className="text-sm font-semibold text-fg dark:text-fg-dark">{t('agentFormPage.ragConfig.fixedMetadataFilters')}</h4>
            <p className="text-xs text-fg-secondary dark:text-fg-secondary-dark">{t('agentFormPage.ragConfig.fixedMetadataFiltersHelp')}</p>
          </div>
          <ButtonApp
            ref={addButton}
            label={t('agentFormPage.ragConfig.addFilter')}
            type="button"
            onClick={addFilter}
            disabled={filters.length >= MAX_FIXED_FILTERS}
            variant="primary"
            size="medium"
            ariaDescribedBy={error ? FIXED_FILTERS_ERROR_ID : undefined}
          />
        </div>

        {error && (
          <p id={FIXED_FILTERS_ERROR_ID} tabIndex={-1} className="mb-3 text-sm text-error dark:text-error-dark">
            {error}
          </p>
        )}

        <p role="status" className="sr-only">{announcement}</p>

        {loadingMetadata && <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">{t('agentFormPage.ragConfig.loadingMetadataFields')}</p>}

        {filters.length > 0 && (
          <div className="space-y-2">
            {filters.map((filter, index) => {
              const missingIn = silosWithoutField?.(filter.field) ?? [];
              const missingId = `rag-filter-undeclared-${index}`;
              const describedBy = [missingIn.length > 0 ? missingId : '', error ? FIXED_FILTERS_ERROR_ID : '']
                .filter(Boolean)
                .join(' ');
              return (
              <div
                key={filter._key ?? `${filter.field}-${index}`}
                className="grid grid-cols-1 items-start gap-2 sm:grid-cols-12"
              >
                <FormSelect
                  id={`rag-filter-field-${index}`}
                  label={t('agentFormPage.ragConfig.filterField', { row: index + 1 })}
                  labelClassName="sr-only"
                  value={filter.field}
                  className="sm:col-span-4"
                  ariaInvalid={rejected(filter.field) || undefined}
                  ariaDescribedBy={describedBy || undefined}
                  options={[
                    ...(!fieldOptions.includes(filter.field) && filter.field
                      ? [{ value: filter.field, label: filter.field }]
                      : []),
                    ...fieldOptions.map((name) => ({ value: name, label: name })),
                  ]}
                  onChange={(e) => updateFilter(index, { field: e.target.value })}
                />

                <FormSelect
                  id={`rag-filter-operator-${index}`}
                  label={t('agentFormPage.ragConfig.filterOperator', { row: index + 1 })}
                  labelClassName="sr-only"
                  value={filter.op}
                  className="sm:col-span-3"
                  options={operators}
                  onChange={(e) => {
                    const op = e.target.value as MetadataOperator;
                    updateFilter(index, { op, value: inputToFilterValue(op, filterValueToInput(filter.value)) });
                  }}
                />

                <FormField
                  id={`rag-filter-value-${index}`}
                  type="text"
                  ariaLabel={t('agentFormPage.ragConfig.filterValue', { row: index + 1 })}
                  value={filterValueToInput(filter.value)}
                  placeholder={filter.op === '$in'
                    ? t('agentFormPage.ragConfig.valuesAnyPlaceholder')
                    : t('agentFormPage.ragConfig.valuePlaceholder')}
                  className="sm:col-span-4"
                  inputClassName="text-sm"
                  ariaInvalid={rejected(filter.field) || undefined}
                  ariaDescribedBy={rejected(filter.field) ? FIXED_FILTERS_ERROR_ID : undefined}
                  error={incompleteRows.includes(index) ? t('agentFormPage.validation.filterIncomplete') : undefined}
                  onChange={(e) => updateFilter(index, { value: inputToFilterValue(filter.op, e.target.value) })}
                />

                <button
                  ref={(element) => {
                    removeButtons.current[index] = element;
                  }}
                  type="button"
                  onClick={() => removeFilter(index)}
                  title={t('agentFormPage.ragConfig.removeFilter')}
                  aria-label={t('agentFormPage.ragConfig.removeFilterRow', { row: index + 1 })}
                  className="flex justify-center justify-self-end sm:col-span-1 sm:justify-self-auto text-red-600 hover:text-red-800 transition-colors p-2 rounded focus:outline-none focus:ring-2 focus:ring-red-500"
                >
                  <Trash2 className="w-4 h-4" />
                </button>

                {missingIn.length > 0 && (
                  <p id={missingId} className="flex items-start gap-1 text-xs sm:col-span-12 text-bronze dark:text-bronze-dark">
                    <AlertTriangle className="mt-0.5 h-3 w-3 shrink-0" aria-hidden="true" />
                    {t('agentFormPage.ragConfig.fieldNotDeclared', { field: filter.field, silos: missingIn.join(', ') })}
                  </p>
                )}
              </div>
              );
            })}
          </div>
        )}
      </div>
    </CardApp>
  );
}

export default RagConfigSection;
