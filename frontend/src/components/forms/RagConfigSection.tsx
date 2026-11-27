import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Target, Trash2 } from 'lucide-react';
import type { MetadataOperator, SearchFilterMetadataField } from '../playground/SearchFilters';
import { randomId } from '../../utils/randomId';
import CardApp from '../ui/CardApp';
import FormField, { FormSelect } from '../ui/FormField';
import ButtonApp from '../ui/ButtonApp';
import RerankSelector from '../services/RerankSelector';
import type { RerankServiceOptions } from '../../types/services';
import { RERANK_TOP_N_DEFAULT } from '../../utils/rerankSelection';

export type RagSearchType = 'similarity' | 'mmr' | 'similarity_score_threshold';
// Atomic search methods only. Combining dense + bm25 (what used to be the single
// value "hybrid") is now expressed by selecting both — the pipeline fuses them via
// Reciprocal Rank Fusion.
export type RagSearchMethod = 'dense' | 'bm25';

export interface RagConfigValue {
  rag_k: number;
  rag_search_type: RagSearchType;
  rag_score_threshold: number | null;
  rag_max_retrieval_calls: number | null;
  rag_search_method: RagSearchMethod[];
  rag_rerank_enabled: boolean;
  /** null = inherit the app default, then the platform default. */
  rag_rerank_service_id: number | null;
  /** null = the runtime default (30). Candidates reranked = max(rag_k, top N). */
  rag_rerank_top_n: number | null;
}

interface RagConfigSectionProps {
  value: RagConfigValue;
  onChange: (patch: Partial<RagConfigValue>) => void;
  metadataFields: SearchFilterMetadataField[];
  loadingMetadata?: boolean;
  /** Rerank services selectable by the agent; null while loading or when loading failed. */
  rerankOptions?: RerankServiceOptions | null;
  /** The agent's saved rerank service: a retired one stays visible (marked) for this agent only. */
  savedRerankServiceId?: number | null;
}

const SEARCH_TYPES: Array<{ value: RagSearchType; label: string }> = [
  { value: 'similarity', label: 'Similarity (default)' },
  { value: 'mmr', label: 'MMR — diverse results' },
  { value: 'similarity_score_threshold', label: 'Similarity + score threshold' },
];

// Shared between the inline field error and the form-level submit guard.
export const SCORE_THRESHOLD_REQUIRED_MSG =
  'A score threshold (0–1) is required for the "Similarity + score threshold" strategy.';

function clampInt(raw: string, min: number, max: number, fallback: number): number {
  const n = Number.parseInt(raw, 10);
  if (Number.isNaN(n)) return fallback;
  return Math.min(max, Math.max(min, n));
}

/**
 * Per-agent RAG retrieval configuration. Always rendered — the tuning knobs (k, search
 * method/type, strategy) can be pre-configured before a silo is assigned. Values are
 * persisted on the Agent and resolved at execution time (caller > agent > system).
 */
function RagConfigSection({
  value,
  onChange,
  metadataFields,
  loadingMetadata = false,
  rerankOptions = null,
  savedRerankServiceId = null,
}: Readonly<RagConfigSectionProps>) {
  const { t } = useTranslation('common');
  const fieldOptions = [...SYSTEM_FIELDS, ...metadataFields.map((f) => f.name)];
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
    searchTypeApplies && value.rag_search_type === 'similarity_score_threshold' && value.rag_score_threshold == null;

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

  // Local text buffer for the decimal rerank similarity threshold, mirroring rag_score_threshold's
  // comma-decimal handling above.
  const [rerankThresholdText, setRerankThresholdText] = useState(
    value.rag_rerank_similarity_threshold == null ? '' : String(value.rag_rerank_similarity_threshold),
  );

  useEffect(() => {
    const parsed =
      rerankThresholdText.trim() === '' ? null : Number.parseFloat(rerankThresholdText.replace(',', '.'));
    const normalized = Number.isFinite(parsed as number) ? parsed : null;
    if ((value.rag_rerank_similarity_threshold ?? null) !== normalized) {
      setRerankThresholdText(
        value.rag_rerank_similarity_threshold == null ? '' : String(value.rag_rerank_similarity_threshold),
      );
    }
  }, [value.rag_rerank_similarity_threshold]);

  const handleRerankThresholdChange = (raw: string) => {
    setRerankThresholdText(raw);
    const n = Number.parseFloat(raw.replace(',', '.'));
    onChange({ rag_rerank_similarity_threshold: Number.isFinite(n) ? n : null });
  };

  // Search Type only governs the dense component of retrieval; BM25 ignores it.
  const searchTypeApplies = value.rag_search_method.includes('dense');

  const toggleSearchMethod = (method: RagSearchMethod, checked: boolean) => {
    const next = checked
      ? [...value.rag_search_method, method]
      : value.rag_search_method.filter((m) => m !== method);
    // At least one method must remain selected.
    if (next.length > 0) onChange({ rag_search_method: next });
  };

  const addFilter = () => {
    if (filters.length >= MAX_FIXED_FILTERS) return;
    onChange({
      rag_fixed_filters: [
        ...filters,
        { _key: randomId(), field: fieldOptions[0] ?? '', op: '$eq', value: '' },
      ],
    });
  };

  const removeFilter = (index: number) => {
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

        {searchTypeApplies && (
        <>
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
        </>
        )}
      </div>

      {/* Search method (methods can combine, hybrid) and the optional rerank second stage */}
      <div className="mt-8 grid grid-cols-1 md:grid-cols-2 gap-6">
        <fieldset>
          <legend className="block text-sm font-medium text-fg dark:text-fg-dark mb-2">
            {t('agentFormPage.ragConfig.searchMethod')}
          </legend>
          <div className="space-y-2">
            {SEARCH_METHODS.map((m) => {
              const checked = value.rag_search_method.includes(m.value);
              const isLastChecked = checked && value.rag_search_method.length === 1;
              return (
                <div key={m.value}>
                  <label htmlFor={`rag_search_method_${m.value}`} className="flex items-center gap-2">
                    <input
                      id={`rag_search_method_${m.value}`}
                      type="checkbox"
                      checked={checked}
                      disabled={isLastChecked}
                      onChange={(e) => toggleSearchMethod(m.value, e.target.checked)}
                      className="h-4 w-4 rounded border-gray-300 text-blue-600 focus:ring-blue-500"
                    />
                    <span className="text-sm text-gray-700">{m.label}</span>
                  </label>

                  {/* Search Type only governs the dense component of retrieval, so it's nested
                      under the Dense checkbox instead of shown as an unrelated top-level field. */}
                  {m.value === 'dense' && checked && (
                    <div className="ml-6 mt-2 pl-3 border-l-2 border-gray-100 space-y-2">
                      <div className="flex items-center gap-2">
                        <label htmlFor="rag_search_type" className="text-xs text-gray-500 whitespace-nowrap">
                          Search type
                        </label>
                        <select
                          id="rag_search_type"
                          value={value.rag_search_type}
                          onChange={(e) => onChange({ rag_search_type: e.target.value as RagSearchType })}
                          className="flex-1 px-2 py-1.5 text-xs border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-blue-500"
                        >
                          {SEARCH_TYPES.map((t) => (
                            <option key={t.value} value={t.value}>
                              {t.label}
                            </option>
                          ))}
                        </select>
                      </div>

                      {value.rag_search_type === 'similarity_score_threshold' && (
                        <div>
                          <label htmlFor="rag_score_threshold" className="flex items-center text-xs text-gray-600 mb-1">
                            Score threshold
                            <span className="text-red-500 ml-1" aria-hidden="true">*</span>
                            <span className="sr-only"> (required)</span>
                          </label>
                          <input
                            id="rag_score_threshold"
                            type="text"
                            inputMode="decimal"
                            required
                            value={thresholdText}
                            placeholder="0.75"
                            aria-invalid={thresholdMissing}
                            aria-describedby="rag_score_threshold_help"
                            onChange={(e) => handleThresholdChange(e.target.value)}
                            onBlur={handleThresholdBlur}
                            className={`w-full px-2 py-1.5 text-xs border rounded-lg focus:ring-2 transition-all duration-200 ${
                              thresholdMissing
                                ? 'border-red-300 focus:ring-red-500 focus:border-red-500'
                                : 'border-gray-300 focus:ring-blue-500 focus:border-blue-500'
                            }`}
                          />
                          {thresholdMissing ? (
                            <p id="rag_score_threshold_help" role="alert" className="text-xs text-red-600 mt-1">
                              Required for the threshold strategy (0–1).
                            </p>
                          ) : (
                            <p id="rag_score_threshold_help" className="text-xs text-gray-500 mt-1">
                              Minimum relevance score, 0–1. Lower returns more, higher is stricter.
                            </p>
                          )}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
          <p className="text-xs text-gray-500 mt-1">
            How the knowledge base is searched. Select both for hybrid retrieval (dense + lexical, fused via RRF).
          </p>
        </div>

        <div>
          <RerankSelector
            idPrefix="rag_rerank"
            value={{
              enabled: value.rag_rerank_enabled,
              serviceId: value.rag_rerank_service_id,
              topN: value.rag_rerank_top_n ?? RERANK_TOP_N_DEFAULT,
            }}
            onChange={(patch) =>
              onChange({
                ...(patch.enabled !== undefined ? { rag_rerank_enabled: patch.enabled } : {}),
                ...(patch.serviceId !== undefined ? { rag_rerank_service_id: patch.serviceId } : {}),
                ...(patch.topN !== undefined ? { rag_rerank_top_n: patch.topN } : {}),
              })
            }
            options={rerankOptions}
            savedServiceId={savedRerankServiceId}
            helpText={t('rerankControls.help')}
          />
        </div>
      </div>

      {/* Fixed filters — always-applied scoping the caller cannot loosen */}
      <div className="mt-8">
        <div className="flex items-center justify-between mb-3">
          <div>
            <h4 className="text-sm font-semibold text-fg dark:text-fg-dark">{t('agentFormPage.ragConfig.fixedMetadataFilters')}</h4>
            <p className="text-xs text-fg-secondary dark:text-fg-secondary-dark">{t('agentFormPage.ragConfig.fixedMetadataFiltersHelp')}</p>
          </div>
          <ButtonApp
            label={t('agentFormPage.ragConfig.addFilter')}
            type="button"
            onClick={addFilter}
            disabled={filters.length >= MAX_FIXED_FILTERS}
            variant="primary"
            size="medium"
          />
        </div>

        {(value.rag_strategy?.includes('rerank') || value.rag_strategy?.includes('cross_encoder_rerank')) && (
          <div>
            <label htmlFor="rag_rerank_top_n" className="block text-sm font-medium text-gray-700 mb-2">
              Rerank top N
            </label>
            <input
              id="rag_rerank_top_n"
              type="number"
              min={1}
              max={50}
              value={value.rag_rerank_top_n ?? ''}
              placeholder="5"
              onChange={(e) =>
                onChange({
                  rag_rerank_top_n: e.target.value ? clampInt(e.target.value, 1, 50, 5) : null,
                })
              }
              className="w-full px-4 py-3 border border-gray-300 rounded-xl focus:ring-2 focus:ring-blue-500 focus:border-blue-500 transition-all duration-200"
            />
            <p className="text-xs text-gray-500 mt-1">Documents kept after reranking (1–50). Empty uses the server default.</p>
          </div>
        )}

        {value.rag_strategy?.includes('rerank') && (
          <div>
            <label htmlFor="rag_rerank_similarity_threshold" className="block text-sm font-medium text-gray-700 mb-2">
              Rerank similarity threshold
            </label>
            <input
              id="rag_rerank_similarity_threshold"
              type="text"
              inputMode="decimal"
              value={rerankThresholdText}
              placeholder="0.75"
              aria-describedby="rag_rerank_similarity_threshold_help"
              onChange={(e) => handleRerankThresholdChange(e.target.value)}
              onBlur={handleRerankThresholdBlur}
              className="w-full px-4 py-3 border border-gray-300 rounded-xl focus:ring-2 focus:ring-blue-500 focus:border-blue-500 transition-all duration-200"
            />
            <p id="rag_rerank_similarity_threshold_help" className="text-xs text-gray-500 mt-1">
              Optional minimum similarity score, 0–1, applied after reranking.
            </p>
          </div>
        )}
      </div>
    </CardApp>
  );
}

export default RagConfigSection;
