import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { useParams, useNavigate, useLocation, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Settings, FileText, Lightbulb, Zap, Search, Image, Terminal, FolderSearch,  Target, Plus, Tv, MessageSquare, Plug, Wrench, Store } from 'lucide-react';
import { apiService, ApiError, type ScheduledTask } from '../services/api';
import { useApiMutation } from '../hooks/useApiMutation';
import { errorMessage } from '../constants/messages';
import { DEFAULT_AGENT_TEMPERATURE, DEFAULT_PROMPT_TEMPLATE } from '../constants/agentConstants';
import Alert from '../components/ui/Alert';
import AgentMiddlewaresCard, { type AgentMiddlewareOption } from '../components/forms/AgentMiddlewaresCard';
import { Badge,ProviderBadge } from '../components/ui/Badge';
import { TagInput } from '../components/ui/TagInput';
import { Tabs } from '../components/ui/Tabs';
import { ServiceOptionStatus, serviceStatusId } from '../components/ui/ServiceOptionStatus';
import { selectableServiceOptions, serviceOptionLabel, type ServiceOptionLike } from '../utils/serviceLifecycle';
import type { TabItem } from '../components/ui/Tabs';
import { FormCheckbox, FormField, FormSelect, FormTextArea } from '../components/ui/FormField';
import ButtonCard from '../components/ui/ButtonCard';
import RagConfigSection from '../components/forms/RagConfigSection';
import type { RagConfigValue, RagFixedFilter, RagSearchType } from '../components/forms/RagConfigSection';
import ExposedChatFiltersSection from '../components/forms/ExposedChatFiltersSection';
import type { SearchFilterMetadataField } from '../components/playground/SearchFilters';
import type { AgentMCPUsage } from '../core/types';
import type { MarketplaceVisibility, MarketplaceProfileUpdate } from '../types/marketplace';
import { MARKETPLACE_CATEGORIES } from '../types/marketplace';
import { AgentMetricsTab } from '../components/metrics/AgentMetricsTab';
import { AgentA2AConnectionsCard } from '../components/a2a/AgentA2AConnectionsCard';
import { a2aLinkErrorKey, a2aLinkPayload } from '../utils/a2aConnections';
import { AgentA2ASettings } from '../components/forms/AgentA2ASettings';
import type { A2ACardVisibility, AgentA2AFieldErrors, AgentA2AValue } from '../components/forms/AgentA2ASettings';
import { useAppRole } from '../hooks/useAppRole';
import { AppRole } from '../types/roles';
import { randomId } from '../utils/randomId';
import Title from '../components/ui/Title';
import ButtonApp from '../components/ui/ButtonApp';
import { FormActions } from '../components/ui/FormActions';
import BackgroundImage from '../components/ui/BackgroundImage';
import { CardApp } from '../components/ui/CardApp';
import { SegmentedTabs } from '../components/ui/SegmentedTabs';
import { LoadingState } from '../components/ui/LoadingState';
import type { ServiceLifecycleWarning } from '../types/services';
import ServiceLifecycleAlert from '../components/services/ServiceLifecycleAlert';
import { AgentCanvas } from '../components/visual-editor/agent-canvas/AgentCanvas';
import { useConfirm } from '../contexts/ConfirmContext';

type AgentView = 'form' | 'visual';

// Define the Agent types
interface Agent {
  agent_id: number;
  name: string;
  description?: string;
  system_prompt: string;
  prompt_template: string;
  type: string;
  is_tool: boolean;
  has_memory: boolean;
  enable_code_interpreter: boolean;
  lifecycle_warnings?: ServiceLifecycleWarning[];
  skill_router_enabled?: boolean;
  service_id?: number;
  sandbox_service_id?: number;
  silo_id?: number;
  output_parser_id?: number;
  temperature: number;
  tool_ids?: number[];
  mcp_config_ids?: number[];
  a2a_connection_ids?: number[];
  skill_ids?: number[];
  exposed_chat_filters?: string[];
  created_at: string;
  request_count: number;
  marketplace_visibility?: MarketplaceVisibility;
  // A2A (Agent2Agent protocol) exposure
  a2a_enabled?: boolean;
  a2a_card_visibility?: A2ACardVisibility;
  a2a_name_override?: string | null;
  a2a_description_override?: string | null;
  a2a_skill_tags?: string[];
  a2a_examples?: string[];
  a2a_card_url?: string | null;
  a2a_rpc_url?: string | null;
  // OCR-specific fields
  vision_service_id?: number;
  vision_system_prompt?: string;
  text_system_prompt?: string;
  // RAG retrieval config
  rag_k?: number;
  rag_search_type?: RagSearchType;
  rag_score_threshold?: number | null;
  rag_max_retrieval_calls?: number | null;
  rag_fixed_filters?: RagFixedFilter[];
  // Media processing configuration (playground media upload)
  transcription_service_id?: number | null;
  video_ai_service_id?: number | null;
  media_embedding_service_id?: number | null;
  media_forced_language?: string | null;
  media_chunk_min_duration?: number | null;
  media_chunk_max_duration?: number | null;
  media_chunk_overlap?: number | null;
  ai_services: Array<ServiceOptionLike & { supports_video?: boolean }>;
  sandbox_services: ServiceOptionLike[];
  silos: Array<{ silo_id: number; name: string }>;
  output_parsers: Array<{ parser_id: number; name: string }>;
  tools: Array<{ agent_id: number; name: string }>;
  mcp_configs: Array<{ config_id: number; name: string }>;
  skills: Array<{ skill_id: number; name: string; description?: string; is_enabled?: boolean; is_system?: boolean }>;
  middlewares?: AgentMiddlewareOption[];
}

interface AgentFormData {
  name: string;
  description: string;
  system_prompt: string;
  prompt_template: string;
  type: string;
  is_tool: boolean;
  has_memory: boolean;
  enable_code_interpreter: boolean;
  skill_router_enabled: boolean;
  server_tools: string[];
  service_id?: number;
  sandbox_service_id?: number;
  silo_id?: number;
  output_parser_id?: number;
  temperature: number;
  tool_ids: number[];
  mcp_config_ids: number[];
  a2a_connection_ids: number[];
  skill_ids: number[];
  exposed_chat_filters: string[];
  middleware_ids: number[];
  // OCR-specific fields
  vision_service_id?: number;
  vision_system_prompt?: string;
  text_system_prompt?: string;
  // RAG retrieval config
  rag_k: number;
  rag_search_type: RagSearchType;
  rag_score_threshold: number | null;
  rag_max_retrieval_calls: number | null;
  rag_fixed_filters: RagFixedFilter[];
  // Media processing configuration (playground media upload)
  transcription_service_id?: number;
  video_ai_service_id?: number;
  media_embedding_service_id?: number;
  media_forced_language?: string;
  media_chunk_min_duration: number;
  media_chunk_max_duration: number;
  media_chunk_overlap: number;
  // A2A (Agent2Agent protocol) exposure
  a2a_enabled: boolean;
  a2a_card_visibility: A2ACardVisibility;
  a2a_name_override: string | null;
  a2a_description_override: string | null;
  a2a_skill_tags: string[];
  a2a_examples: string[];
}

// Output Parser Field Component
const OutputParserField = ({
  showOutputParser,
  setShowOutputParser,
  formData,
  handleInputChange,
  agent
}: {
  showOutputParser: boolean;
  setShowOutputParser: (value: boolean) => void;
  formData: AgentFormData;
  handleInputChange: (field: keyof AgentFormData, value: any) => void;
  agent: Agent | null;
}) => {
  const { t } = useTranslation('common');
  return (
    <div>
      <FormCheckbox
        id="output_parser_toggle"
        label={t('agentFormPage.outputParser.dataStructure')}
        checked={showOutputParser}
        onChange={(e) => {
          setShowOutputParser(e.target.checked);
          if (!e.target.checked) {
            handleInputChange('output_parser_id', undefined);
          }
        }}
        className="mb-2"
      />

      {showOutputParser && (
        <FormSelect
          label={t('agentFormPage.outputParser.dataStructure')}
          id="output_parser"
          value={formData.output_parser_id || ''}
          onChange={(e) =>
            handleInputChange(
              'output_parser_id',
              e.target.value ? Number.parseInt(e.target.value) : undefined
            )
          }
          options={[
            { value: '', label: t('agentFormPage.outputParser.select') },
            ...(agent?.output_parsers.map((parser) => ({
              value: parser.parser_id,
              label: parser.name,
            })) ?? []),
          ]}
        />
      )}
    </div>
  );
};

/**
 * Pull per-field messages for a2a_* keys out of a FastAPI 422 `detail` array
 * (each item's `loc` looks like `["body", "a2a_name_override"]`). Returns null
 * when the error isn't a 422 with any a2a_* location, so callers can fall back
 * to the generic top-level banner.
 */
function extractA2AFieldErrors(err: unknown): AgentA2AFieldErrors | null {
  if (!(err instanceof ApiError) || err.status !== 422 || !Array.isArray(err.detail)) {
    return null;
  }
  const errors: AgentA2AFieldErrors = {};
  for (const item of err.detail) {
    if (!item || typeof item !== 'object') continue;
    const loc = (item as { loc?: unknown }).loc;
    const msg = (item as { msg?: unknown }).msg;
    if (!Array.isArray(loc) || typeof msg !== 'string') continue;
    const field = loc.find((segment) => typeof segment === 'string' && segment.startsWith('a2a_'));
    if (typeof field !== 'string') continue;
    const key = field as keyof AgentA2AFieldErrors;
    if (!errors[key]) errors[key] = msg;
  }
  return Object.keys(errors).length > 0 ? errors : null;
}

const EMPTY_MARKETPLACE_PROFILE: MarketplaceProfileUpdate = {
  display_name: null,
  short_description: null,
  long_description: null,
  category: null,
  tags: null,
  icon_url: null,
  cover_image_url: null,
  conversation_starters: [],
};

// Serialized editor state; compared against the snapshot to detect unsaved changes.
function serializeEditorState(formData: AgentFormData, marketplaceProfile: MarketplaceProfileUpdate): string {
  return JSON.stringify({ formData, marketplaceProfile });
}

function ScheduledTaskReference({ appId, agentId }: { appId: number; agentId: number }) {
  const { t } = useTranslation('common');
  const [tasks, setTasks] = useState<ScheduledTask[]>([]);
  useEffect(() => { void apiService.getScheduledTasks(appId, agentId).then(setTasks).catch(() => undefined); }, [appId, agentId]);
  return <section className="mb-6 rounded-md border border-line bg-surface dark:border-line-dark dark:bg-surface-dark p-6 "><div className="flex flex-wrap items-center justify-between gap-3"><div><h3 className="font-display text-2xl font-normal tracking-[-0.02em] text-ink dark:text-ink-dark">{t('agentFormPage.scheduledTasks.title')}</h3><p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">{t('agentFormPage.scheduledTasks.description')}</p></div>
    <ButtonApp
      type="button"
      onClick={() => globalThis.location.assign(`/apps/${appId}/scheduled-tasks/new`)}
      variant="primary"
      label={t('agentFormPage.scheduledTasks.create')}
    ></ButtonApp>
    
    </div>{tasks.length > 0 && <div className="mt-4 space-y-2">{tasks.map((task) => <a key={task.id} href={`/apps/${appId}/scheduled-tasks/${task.id}`} className="flex items-center justify-between rounded-md bg-surface dark:bg-surface-dark border border-line dark:border-btCard-border-dark px-3 py-2 text-sm"><span>{task.name}</span><span className="text-fg-tertiary dark:text-fg-tertiary-dark">{t(task.status === 'active' ? 'agentFormPage.scheduledTasks.active' : 'agentFormPage.scheduledTasks.paused')}</span></a>)}</div>}</section>;
}

/** Fields validated before saving: the tab each lives in and the id of its control. */
const AGENT_FIELDS = {
  name: { tab: 'basic', id: 'name' },
  prompt_template: { tab: 'prompts', id: 'prompt_template' },
  service_id: { tab: 'configuration', id: 'ai_service' },
  rag_score_threshold: { tab: 'configuration', id: 'rag_score_threshold' },
  media_embedding_service_id: { tab: 'configuration', id: 'media_embedding_service' },
} as const;
type AgentFieldKey = keyof typeof AGENT_FIELDS;
/** Field -> message. Insertion order follows tab order, then visual order within the tab. */
type AgentFieldErrors = Partial<Record<AgentFieldKey, string>>;

function AgentFormPage() {
  const { t } = useTranslation('common');
  const { appId, agentId } = useParams();
  const navigate = useNavigate();
  const location = useLocation();
  const returnTo = (location.state as { returnTo?: string } | null)?.returnTo;
  const mutate = useApiMutation();
  const { hasMinRole } = useAppRole(appId);
  const canEdit = hasMinRole(AppRole.EDITOR);
  const canCreateShared = hasMinRole(AppRole.ADMINISTRATOR);
  const confirm = useConfirm();
  const [searchParams, setSearchParams] = useSearchParams();
  const [agent, setAgent] = useState<Agent | null>(null);
  /** Linked A2A connection ids the backend knows; the baseline for "did the user change the selection". */
  const [a2aBaselineIds, setA2aBaselineIds] = useState<number[]>([]);
  const [a2aCardUrl, setA2aCardUrl] = useState<string | null>(null);
  const [a2aRpcUrl, setA2aRpcUrl] = useState<string | null>(null);
  const [a2aFieldErrors, setA2aFieldErrors] = useState<AgentA2AFieldErrors>({});
  const [loading, setLoading] = useState(true);
  const [mcpUsage, setMcpUsage] = useState<AgentMCPUsage | null>(null);
  const [showMcpWarning, setShowMcpWarning] = useState(false);
  const [activeTab, setActiveTab] = useState<string>('basic');

  const starterRefs = useRef<(HTMLInputElement | null)[]>([]);

  // Helper function to render the "No AI Services" warning banner
  const renderNoAIServicesWarning = (isOcrAgent: boolean) => {
    const message = isOcrAgent
      ? t('agentFormPage.noAiServices.ocrMessage')
      : t('agentFormPage.noAiServices.agentMessage');

    return (
      <Alert
        type="warning"
        title={t('agentFormPage.noAiServices.title')}
        className="mb-6"
        message={(
          <>
            {message}
            <span className="mt-3 block">
              <ButtonApp
                label={t('agentFormPage.noAiServices.configure')}
                variant="secondary"
                size="small"
                icon={<Settings className="w-4 h-4" />}
                onClick={() => navigate(`/apps/${appId}/settings/ai-services`)}
              />
            </span>
          </>
        )}
      />
    );
  };
  const [saving, setSaving] = useState(false);
  /** Load / server errors (not field validation) — banner at the top of the page. */
  const [error, setError] = useState<string | null>(null);
  // JSON of formData as loaded from (or last saved to) the backend; used to detect unsaved changes.
  const [snapshot, setSnapshot] = useState<string | null>(null);
  const errorBannerRef = useRef<HTMLDivElement>(null);
  /** Field validation shows only after the first save attempt; from then on it updates live. */
  const [submitAttempted, setSubmitAttempted] = useState(false);
  /** Field to focus once its tab has rendered (fields of other tabs aren't in the DOM). */
  const [pendingFocusField, setPendingFocusField] = useState<AgentFieldKey | null>(null);

  // Bring the error banner into view and move focus to it, so it can't go unnoticed.
  useEffect(() => {
    if (error) errorBannerRef.current?.focus();
  }, [error]);

  useEffect(() => {
    if (!pendingFocusField) return;
    document.getElementById(AGENT_FIELDS[pendingFocusField].id)?.focus();
    setPendingFocusField(null);
  }, [pendingFocusField, activeTab]);
  const [formData, setFormData] = useState<AgentFormData>({
    name: '',
    description: '',
    system_prompt: '',
    prompt_template: DEFAULT_PROMPT_TEMPLATE,
    type: 'agent',
    is_tool: false,
    has_memory: false,
    enable_code_interpreter: false,
    skill_router_enabled: false,
    server_tools: [],
    temperature: DEFAULT_AGENT_TEMPERATURE,
    tool_ids: [],
    mcp_config_ids: [],
    a2a_connection_ids: [],
    skill_ids: [],
    exposed_chat_filters: [],
    middleware_ids: [],
    rag_k: 10,
    rag_search_type: 'similarity',
    rag_score_threshold: null,
    rag_max_retrieval_calls: 4,
    rag_fixed_filters: [],
    media_embedding_service_id: undefined,
    media_chunk_min_duration: 30,
    media_chunk_max_duration: 120,
    media_chunk_overlap: 5,
    a2a_enabled: false,
    a2a_card_visibility: 'public',
    a2a_name_override: null,
    a2a_description_override: null,
    a2a_skill_tags: [],
    a2a_examples: [],
  });
  const [showOutputParser, setShowOutputParser] = useState(false);
  const [siloMetadataFields, setSiloMetadataFields] = useState<SearchFilterMetadataField[]>([]);
  const [loadingSiloMetadata, setLoadingSiloMetadata] = useState(false);
  const [embeddingServices, setEmbeddingServices] = useState<ServiceOptionLike[]>([]);

  // Marketplace state
  const [showMarketplace, setShowMarketplace] = useState(false);
  const [marketplaceVisibility, setMarketplaceVisibility] = useState<MarketplaceVisibility>('unpublished');
  const [marketplaceProfile, setMarketplaceProfile] = useState<MarketplaceProfileUpdate>(EMPTY_MARKETPLACE_PROFILE);

  // Load agent data when component mounts
  useEffect(() => {
    if (appId && agentId) {
      void loadAgentData();
    } else {
      setLoading(false);
    }
  }, [appId, agentId]);

  // Load the app's embedding services to populate the media embedding selector.
  useEffect(() => {
    if (!appId) return;
    let cancelled = false;
    apiService
      .getEmbeddingServices(Number.parseInt(appId))
      .then((services) => {
        if (cancelled) return;
        const list = Array.isArray(services) ? services : [];
        setEmbeddingServices(
          list.map((s: ServiceOptionLike) => ({
            service_id: s.service_id,
            name: s.name,
            lifecycle_status: s.lifecycle_status,
            end_of_service_at: s.end_of_service_at,
            deprecation_notice: s.deprecation_notice,
          }))
        );
      })
      .catch((err) => {
        console.error('Error loading embedding services:', err);
        setEmbeddingServices([]);
      });
    return () => {
      cancelled = true;
    };
  }, [appId]);

  // Load the selected silo's metadata fields to power the fixed-filter editor.
  useEffect(() => {
    const siloId = formData.silo_id;
    if (!appId || !siloId) {
      setSiloMetadataFields([]);
      return;
    }
    let cancelled = false;
    setLoadingSiloMetadata(true);
    apiService
      .getSilo(Number.parseInt(appId), siloId)
      .then((silo) => {
        if (!cancelled) setSiloMetadataFields(silo?.metadata_fields ?? []);
      })
      .catch(() => {
        if (!cancelled) setSiloMetadataFields([]);
      })
      .finally(() => {
        if (!cancelled) setLoadingSiloMetadata(false);
      });
    return () => {
      cancelled = true;
    };
  }, [appId, formData.silo_id]);

  // Reloads the agent and its marketplace profile. Returns false when the reload failed.
  async function loadAgentData(): Promise<boolean> {
    if (!appId || !agentId) return false;

    try {
      setLoading(true);
      setError(null);
      const response = await apiService.getAgent(Number.parseInt(appId), Number.parseInt(agentId));
      setAgent(response);
      setA2aBaselineIds(response.a2a_connection_ids || []);

      // Initialize form data
      const loadedFormData: AgentFormData = {
        name: response.name || '',
        description: response.description || '',
        system_prompt: response.system_prompt || '',
        prompt_template: response.prompt_template || DEFAULT_PROMPT_TEMPLATE,
        type: response.type || 'agent',
        is_tool: response.is_tool || false,
        has_memory: response.has_memory || false,
        enable_code_interpreter: response.enable_code_interpreter || false,
        skill_router_enabled: response.skill_router_enabled || false,
        server_tools: response.server_tools || [],
        service_id: response.service_id || undefined,
        sandbox_service_id: response.sandbox_service_id || undefined,
        silo_id: response.silo_id || undefined,
        output_parser_id: response.output_parser_id || undefined,
        temperature: response.temperature ?? DEFAULT_AGENT_TEMPERATURE,
        tool_ids: response.tool_ids || [],
        mcp_config_ids: response.mcp_config_ids || [],
        a2a_connection_ids: response.a2a_connection_ids || [],
        skill_ids: response.skill_ids || [],
        exposed_chat_filters: response.exposed_chat_filters || [],
        middleware_ids: response.middleware_ids || [],
        // OCR-specific fields
        vision_service_id: response.vision_service_id || undefined,
        vision_system_prompt: response.vision_system_prompt || '',
        text_system_prompt: response.text_system_prompt || '',
        // RAG retrieval config
        rag_k: response.rag_k ?? 10,
        rag_search_type: response.rag_search_type ?? 'similarity',
        rag_score_threshold: response.rag_score_threshold ?? null,
        // Null means unlimited retrieval calls, so it is kept as is (not coerced to a number).
        rag_max_retrieval_calls: response.rag_max_retrieval_calls ?? null,
        rag_fixed_filters: (response.rag_fixed_filters ?? []).map((f) => ({
          ...f,
          _key: randomId(),
        })),
        // Media processing configuration
        transcription_service_id: response.transcription_service_id || undefined,
        video_ai_service_id: response.video_ai_service_id || undefined,
        media_embedding_service_id: response.media_embedding_service_id || undefined,
        media_forced_language: response.media_forced_language || '',
        media_chunk_min_duration: response.media_chunk_min_duration ?? 30,
        media_chunk_max_duration: response.media_chunk_max_duration ?? 120,
        media_chunk_overlap: response.media_chunk_overlap ?? 5,
        // A2A (Agent2Agent protocol) exposure
        a2a_enabled: response.a2a_enabled ?? false,
        a2a_card_visibility: response.a2a_card_visibility ?? 'public',
        a2a_name_override: response.a2a_name_override ?? null,
        a2a_description_override: response.a2a_description_override ?? null,
        a2a_skill_tags: response.a2a_skill_tags ?? [],
        a2a_examples: response.a2a_examples ?? [],
      };
      setFormData(loadedFormData);
      setA2aCardUrl(response.a2a_card_url ?? null);
      setA2aRpcUrl(response.a2a_rpc_url ?? null);

      // Set output parser toggle based on whether agent has an output parser
      setShowOutputParser(!!response.output_parser_id);

      // Load MCP usage and marketplace profile for existing agents
      let loadedProfile: MarketplaceProfileUpdate = EMPTY_MARKETPLACE_PROFILE;
      if (Number.parseInt(agentId) !== 0) {
        try {
          const usage = await apiService.getAgentMCPUsage(Number.parseInt(appId), Number.parseInt(agentId));
          setMcpUsage(usage);
        } catch (usageErr) {
          console.error('Error loading MCP usage:', usageErr);
        }

        try {
          const profile = await apiService.getAgentMarketplaceProfile(Number.parseInt(appId), Number.parseInt(agentId));
          loadedProfile = {
            display_name: profile.display_name || null,
            short_description: profile.short_description || null,
            long_description: profile.long_description || null,
            category: profile.category || null,
            tags: profile.tags || null,
            icon_url: profile.icon_url || null,
            cover_image_url: profile.cover_image_url || null,
            conversation_starters: profile.conversation_starters?.map(s => s.prompt) || [],
          };
        } catch {
          // Profile may not exist yet — fall back to the empty profile
        }

        // Marketplace visibility comes from agent detail
        if (response.marketplace_visibility) {
          setMarketplaceVisibility(response.marketplace_visibility as MarketplaceVisibility);
          setShowMarketplace(response.marketplace_visibility !== 'unpublished');
        }
      }

      setMarketplaceProfile(loadedProfile);
      setSnapshot(serializeEditorState(loadedFormData, loadedProfile));
      return true;
    } catch (err) {
      setError(err instanceof Error ? err.message : t('agentFormPage.errors.loadFailed'));
      console.error('Error loading agent data:', err);
      return false;
    } finally {
      setLoading(false);
    }
  }

  const handleInputChange = (field: keyof AgentFormData, value: any) => {
    setFormData(prev => ({
      ...prev,
      [field]: value
    }));
  };

  const handleToolToggle = (toolId: number) => {
    setFormData(prev => ({
      ...prev,
      tool_ids: prev.tool_ids.includes(toolId)
        ? prev.tool_ids.filter(id => id !== toolId)
        : [...prev.tool_ids, toolId]
    }));
  };

  /** Once the connection list is known, ids that no longer exist are dropped from the form and the baseline. */
  const handleA2AConnectionsLoaded = useCallback((knownIds: readonly number[]) => {
    const keep = (ids: number[]) => (ids.every((id) => knownIds.includes(id)) ? ids : ids.filter((id) => knownIds.includes(id)));
    setA2aBaselineIds(keep);
    setFormData((prev) => ({ ...prev, a2a_connection_ids: keep(prev.a2a_connection_ids) }));
  }, []);

  const handleA2AConnectionToggle = (connectionId: number) => {
    setFormData(prev => ({
      ...prev,
      a2a_connection_ids: prev.a2a_connection_ids.includes(connectionId)
        ? prev.a2a_connection_ids.filter(id => id !== connectionId)
        : [...prev.a2a_connection_ids, connectionId]
    }));
  };

  const handleMCPToggle = (configId: number) => {
    setFormData(prev => ({
      ...prev,
      mcp_config_ids: prev.mcp_config_ids.includes(configId)
        ? prev.mcp_config_ids.filter(id => id !== configId)
        : [...prev.mcp_config_ids, configId]
    }));
  };

  const handleSkillToggle = (skillId: number) => {
    setFormData(prev => ({
      ...prev,
      skill_ids: prev.skill_ids.includes(skillId)
        ? prev.skill_ids.filter(id => id !== skillId)
        : [...prev.skill_ids, skillId]
    }));
  };

  const handleA2AChange = useCallback((patch: Partial<AgentA2AValue>) => {
    setFormData(prev => ({ ...prev, ...patch }));
  }, []);

  // Marketplace handlers
  const handleVisibilityChange = useCallback(async (visibility: MarketplaceVisibility) => {
    if (!appId || !agentId || Number.parseInt(agentId) === 0) return;
    const previous = marketplaceVisibility;
    setMarketplaceVisibility(visibility);
    setShowMarketplace(visibility !== 'unpublished');
    try {
      await apiService.updateAgentMarketplaceVisibility(
        Number.parseInt(appId),
        Number.parseInt(agentId),
        visibility,
      );
    } catch (err) {
      // Revert to previous value on failure to avoid UI/server desync
      setMarketplaceVisibility(previous);
      setShowMarketplace(previous !== 'unpublished');
      console.error('Error updating marketplace visibility:', err);
      setError(err instanceof Error ? err.message : t('agentFormPage.errors.visibilityUpdateFailed'));
    }
  }, [appId, agentId, marketplaceVisibility, t]);

  const handleMarketplaceProfileChange = useCallback(
    (field: keyof MarketplaceProfileUpdate, value: string | string[] | null) => {
      setMarketplaceProfile(prev => ({ ...prev, [field]: value }));
    },
    [],
  );

  const handleSaveMarketplaceProfile = useCallback(async () => {
    if (!appId || !agentId || Number.parseInt(agentId) === 0) return;

    const profileToSave: MarketplaceProfileUpdate = {
      display_name: marketplaceProfile.display_name,
      short_description: marketplaceProfile.short_description,
      long_description: marketplaceProfile.long_description,
      category: marketplaceProfile.category,
      tags: marketplaceProfile.tags,
      icon_url: marketplaceProfile.icon_url,
      cover_image_url: marketplaceProfile.cover_image_url,
      conversation_starters: (
        marketplaceProfile.conversation_starters ?? []
      )
        .map((starter) => starter.trim())
        .filter((starter) => starter.length > 0),
    };

    const saved = await mutate(
      () =>
        apiService.updateAgentMarketplaceProfile(
          Number.parseInt(appId),
          Number.parseInt(agentId),
          profileToSave,
        ),
      {
        loading: t('agentFormPage.marketplace.savingProfile'),
        success: t('agentFormPage.marketplace.profileSaved'),
        error: (err) => errorMessage(err, t('agentFormPage.marketplace.profileSaveFailed')),
      },
    );

    if (saved === undefined) return;

    setMarketplaceProfile({
      display_name: saved.display_name || null,
      short_description: saved.short_description || null,
      long_description: saved.long_description || null,
      category: saved.category || null,
      tags: saved.tags || null,
      icon_url: saved.icon_url || null,
      cover_image_url: saved.cover_image_url || null,
      conversation_starters: saved.conversation_starters?.map(s => s.prompt) || [],
    });
  }, [appId, agentId, marketplaceProfile, mutate, t]);

  /** All field errors at once, each on its field (tab order). */
  const validateAgent = (): AgentFieldErrors => {
    const errors: AgentFieldErrors = {};
    // Same as the `required` on the field, but checked even when its tab isn't open.
    if (!formData.name.trim()) errors.name = t('agentFormPage.validation.nameRequired');
    // The template is formatted with the user message; without {question} the message is lost.
    if (!formData.prompt_template.includes(DEFAULT_PROMPT_TEMPLATE)) {
      errors.prompt_template = t('agentFormPage.validation.promptTemplateQuestion');
    }
    // Same as the `required` AI service select, which only regular (non-OCR) agents show.
    if (formData.type !== 'ocr_agent' && !formData.service_id) {
      errors.service_id = t('agentFormPage.validation.aiServiceRequired');
    }
    // Mirror the backend invariant: a threshold strategy needs a threshold value.
    if (formData.rag_search_type === 'similarity_score_threshold' && formData.rag_score_threshold == null) {
      errors.rag_score_threshold = t('agentFormPage.validation.scoreThresholdRequired');
    }
    // Mirror the backend invariant: conversational agents keep uploaded documents in a
    // per-conversation temp silo, which needs an embedding service.
    if (formData.has_memory && !formData.media_embedding_service_id) {
      errors.media_embedding_service_id = t('agentFormPage.validation.mediaEmbeddingRequired');
    }
    return errors;
  };

  const validationErrors = validateAgent();
  const fieldErrors: AgentFieldErrors = submitAttempted ? validationErrors : {};
  const errorFields = Object.keys(fieldErrors) as AgentFieldKey[];

  /** Switch to the field's tab and focus it once the tab has rendered. */
  const goToField = (field: AgentFieldKey) => {
    setActiveTab(AGENT_FIELDS[field].tab);
    setPendingFocusField(field);
  };

  // Saves the agent. Returns true on success. Navigates away unless `stay` is set, in which
  // case the agent is reloaded so the form matches what the backend stored, and the result
  // is whether that reload succeeded.
  async function submitAgent(options?: { stay?: boolean }): Promise<boolean> {
    if (!appId || !agentId) return false;

    const hasSilo = !!formData.silo_id;
    const usesThreshold = formData.rag_search_type === 'similarity_score_threshold';

    setSubmitAttempted(true);
    const firstInvalid = (Object.keys(validationErrors) as AgentFieldKey[])[0];
    if (firstInvalid) {
      // Take the user to the first field to fix, in its tab.
      goToField(firstInvalid);
      return false;
    }

    // Drop incomplete filter rows and the editor-only _key; clear the threshold unless the
    // threshold strategy is selected so we never persist a dead value.
    const cleanedFilters: RagFixedFilter[] = formData.rag_fixed_filters
      .filter((f) => f.field && (Array.isArray(f.value) ? f.value.length > 0 : String(f.value ?? '').trim() !== ''))
      .map(({ _key, ...rest }) => rest);

    // The A2A tab is disabled for new agents, so only existing agents send these
    // fields; a2a_card_visibility must never be sent as null (422 on the backend).
    const isExistingAgent = Number.parseInt(agentId) !== 0;
    const a2aFields = isExistingAgent
      ? {
          a2a_enabled: formData.a2a_enabled,
          a2a_card_visibility: formData.a2a_card_visibility,
          a2a_name_override: formData.a2a_name_override,
          a2a_description_override: formData.a2a_description_override,
          a2a_skill_tags: formData.a2a_skill_tags,
          a2a_examples: formData.a2a_examples.map((example) => example.trim()).filter((example) => example.length > 0),
        }
      : {};

    const submitData = {
      name: formData.name,
      description: formData.description,
      system_prompt: formData.system_prompt,
      prompt_template: formData.prompt_template,
      type: formData.type,
      is_tool: formData.is_tool,
      has_memory: formData.has_memory,
      enable_code_interpreter: formData.enable_code_interpreter,
      skill_router_enabled: formData.skill_router_enabled,
      server_tools: formData.server_tools,
      service_id: formData.service_id,
      sandbox_service_id: formData.enable_code_interpreter ? formData.sandbox_service_id : undefined,
      silo_id: formData.silo_id,
      output_parser_id: formData.output_parser_id,
      temperature: formData.temperature,
      tool_ids: formData.tool_ids,
      mcp_config_ids: formData.mcp_config_ids,
      // Omitted = unchanged on the backend: only send the links when the user edited the selection.
      ...a2aLinkPayload(a2aBaselineIds, formData.a2a_connection_ids),
      skill_ids: formData.skill_ids,
      exposed_chat_filters: formData.exposed_chat_filters,
      middleware_ids: formData.middleware_ids,
      // OCR-specific fields
      vision_service_id: formData.vision_service_id,
      vision_system_prompt: formData.vision_system_prompt,
      text_system_prompt: formData.text_system_prompt,
      // RAG retrieval config (full-replace; only meaningful with a silo)
      rag_k: formData.rag_k,
      rag_search_type: formData.rag_search_type,
      rag_score_threshold: usesThreshold ? formData.rag_score_threshold : null,
      rag_max_retrieval_calls: formData.rag_max_retrieval_calls,
      rag_fixed_filters: hasSilo ? cleanedFilters : [],
      // Media processing configuration
      transcription_service_id: formData.transcription_service_id,
      video_ai_service_id: formData.video_ai_service_id,
      media_embedding_service_id: formData.media_embedding_service_id,
      media_forced_language: formData.media_forced_language || undefined,
      media_chunk_min_duration: formData.media_chunk_min_duration,
      media_chunk_max_duration: formData.media_chunk_max_duration,
      media_chunk_overlap: formData.media_chunk_overlap,
      app_id: Number.parseInt(appId),
      ...a2aFields,
    };

    const isNew = Number.parseInt(agentId) === 0;

    // Save the marketplace profile first, but only once the form is valid, and
    // wait for it so it never races with the agent save below.
    await handleSaveMarketplaceProfile();

    setError(null);
    setA2aFieldErrors({});
    setSaving(true);

    // Created once so both the toast (via `mutate`) and our own error inspection
    // below observe the same settled promise instead of issuing the request twice.
    const submitPromise = isNew
      ? apiService.createAgent(Number.parseInt(appId), 0, submitData)
      : apiService.updateAgent(Number.parseInt(appId), Number.parseInt(agentId), submitData);

    const result = await mutate(() => submitPromise, {
      loading: isNew ? t('agentFormPage.saving.creating') : t('agentFormPage.saving.updating'),
      success: isNew ? t('agentFormPage.saving.created') : t('agentFormPage.saving.updated'),
      error: (err) => {
        const key = a2aLinkErrorKey(err);
        return key ? t(key) : errorMessage(err, t('agentFormPage.saving.failed'));
      },
    });
    setSaving(false);

    if (result !== undefined) {
      if (options?.stay) {
        return loadAgentData();
      }
      navigate(returnTo || `/apps/${appId}/agents`);
      return true;
    }

    try {
      await submitPromise;
    } catch (err) {
      const a2aErrors = extractA2AFieldErrors(err);
      if (a2aErrors) {
        setActiveTab('a2a');
        setA2aFieldErrors(a2aErrors);
      }
      // Keep the existing top-level banner in addition to the per-field messages.
      const linkErrorKey = a2aLinkErrorKey(err);
      setError(linkErrorKey ? t(linkErrorKey) : errorMessage(err, t('agentFormPage.saving.failed')));
    }
    return false;
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    await submitAgent();
  };

  const isNewAgent = Number.parseInt(agentId || '0') === 0;
  // The visual editor is the default (and needs a saved agent, so a new agent always shows the form).
  const view: AgentView = !isNewAgent && searchParams.get('view') !== 'form' ? 'visual' : 'form';
  const isDirty = useMemo(
    () => snapshot !== null && serializeEditorState(formData, marketplaceProfile) !== snapshot,
    [formData, marketplaceProfile, snapshot],
  );

  // Every visual -> form switch (toggle, the inspector's "Open full editor" link, browser Back)
  // reloads, so the form shows what the canvas saved instead of the mount-time snapshot.
  const previousViewRef = useRef<AgentView>(view);
  useEffect(() => {
    const previousView = previousViewRef.current;
    previousViewRef.current = view;
    if (previousView !== 'visual' || view !== 'form') return;
    void (async () => {
      // A failed reload leaves the form's fields stale, so go back to the canvas instead of offering Save.
      if (!(await loadAgentData())) {
        setSearchParams({ view: 'visual' }, { replace: true, state: location.state });
      }
    })();
  }, [view]);

  // Keeps location.state (returnTo) so the link back to the list survives the toggle.
  // `form` must be explicit now that visual is the default when the param is absent.
  const changeView = (next: AgentView) => {
    setSearchParams(next === 'form' ? { view: 'form' } : {}, { state: location.state });
  };

  // Canvas saves don't reload the form, so refresh only what the header shows
  // (agent name and lifecycle warnings). The form itself reloads when switching back.
  const refreshAgentHeader = useCallback(() => {
    if (!appId || !agentId) return;
    apiService
      .getAgent(Number.parseInt(appId), Number.parseInt(agentId))
      .then(setAgent)
      .catch((err) => console.error('Error refreshing agent data:', err));
  }, [appId, agentId]);

  const handleViewChange = async (next: AgentView) => {
    if (next === view) return;

    if (next === 'visual') {
      if (isDirty) {
        // Closing the dialog without choosing keeps the form and its edits.
        let dismissed = false;
        const saveFirst = await confirm({
          title: t('agentFormPage.unsaved.title'),
          message: t('agentFormPage.unsaved.message'),
          confirmLabel: t('agentFormPage.unsaved.save'),
          cancelLabel: t('agentFormPage.unsaved.discard'),
          onDismiss: () => {
            dismissed = true;
          },
        });
        if (dismissed) return;
        if (saveFirst) {
          const saved = await submitAgent({ stay: true });
          if (!saved) return;
        } else if (!(await loadAgentData())) {
          return;
        }
      }
      changeView('visual');
      return;
    }

    // The view effect reloads the agent once the form is shown.
    changeView('form');
  };

  const viewOptions: ReadonlyArray<{ id: AgentView; label: string }> = [
    { id: 'form', label: t('agentFormPage.view.form') },
    { id: 'visual', label: t('agentFormPage.view.visual') },
  ];

  if (loading) {
    return (
      <LoadingState variant="page" message={t('agentFormPage.loading')} />
    );
  }

  const pageTitle = formData.type === 'ocr_agent'
    ? t('agentFormPage.title.ocr')
    : isNewAgent ? t('agentFormPage.title.create') : t('agentFormPage.title.edit');
  const pageDescription = formData.type === 'ocr_agent'
    ? t('agentFormPage.description.ocr')
    : isNewAgent
      ? t('agentFormPage.description.create')
      : t('agentFormPage.description.edit', { name: agent?.name ?? '' });
  let submitButtonLabel: string;
  if (saving) {
    submitButtonLabel = t('agentFormPage.saving.inProgress');
  } else if (isNewAgent) {
    submitButtonLabel = t('agentFormPage.saving.create');
  } else {
    submitButtonLabel = t('agentFormPage.saving.saveChanges');
  }

  // Per-tab error counter (spec): "Configuración (2)" while that tab has fields to fix.
  const tabErrorCount = (tabId: string) =>
    errorFields.filter((field) => AGENT_FIELDS[field].tab === tabId).length;
  const tabLabel = (tabId: string, label: string) => {
    const count = tabErrorCount(tabId);
    return count > 0 ? `${label} (${count})` : label;
  };

  const tabs: TabItem[] = [
    { id: 'basic', label: tabLabel('basic', t('agentFormPage.tabs.basic')) },
    { id: 'prompts', label: tabLabel('prompts', t('agentFormPage.tabs.prompts')) },
    { id: 'configuration', label: tabLabel('configuration', t('agentFormPage.tabs.configuration')) },
    { id: 'advanced', label: t('agentFormPage.tabs.advanced') },
    { id: 'marketplace', label: t('agentFormPage.tabs.marketplace') },
    {
      id: 'a2a',
      label: 'A2A',
      disabled: isNewAgent,
      disabledReason: isNewAgent ? t('agentFormPage.tabs.saveBeforeA2a') : undefined,
    },
    ...(!isNewAgent ? [{ id: 'metrics', label: t('agentFormPage.tabs.metrics') }] : []),
  ];

  const videoServiceOptions = agent?.ai_services?.filter((service) => service.supports_video);

  return (
    <div className="min-h-screen px-6">
      {/* The visual editor uses the full width; the form keeps the centred column. */}
      <div className={view === 'visual' ? 'mx-auto' : 'max-w-4xl mx-auto'}>
        {/* Page Header */}
        <div className="flex items-center justify-between mb-8">
          <Title
            titulo={pageTitle}
            subtitulo={pageDescription}
            variant="titPrincipal"
            subtitleMarginBottom={0}
          />
          {!isNewAgent && (
            <div className="w-56 shrink-0">
              <SegmentedTabs
                tabs={viewOptions}
                activeTab={view}
                onChange={(next) => { if (!saving) void handleViewChange(next); }}
                ariaLabel={t('agentFormPage.view.label')}
              />
            </div>
          )}
        </div>

        {agent && (
          <ServiceLifecycleAlert warnings={agent.lifecycle_warnings} variant="full" className="mb-6" />
        )}

        {/* Load / server error */}
        {error && (
          <div ref={errorBannerRef} tabIndex={-1} className="mb-6 scroll-mt-4 rounded-lg outline-none">
            <Alert
              type="error"
              title={t('agentFormPage.errors.title')}
              message={error}
              onDismiss={() => setError(null)}
            />
          </div>
        )}

        {/* Validation summary: with 2+ errors, or when the field isn't on screen (threshold
            without a silo hides the RAG section). Each item opens its tab and focuses the field. */}
        {(errorFields.length >= 2 || (fieldErrors.rag_score_threshold && !formData.silo_id)) && (
          <Alert
            type="error"
            title={t('agentFormPage.validation.summaryTitle', { count: errorFields.length })}
            className="mb-6"
            message={(
              <ul className="list-disc space-y-1 pl-4">
                {errorFields.map((field) => (
                  <li key={field}>
                    <button
                      type="button"
                      onClick={() => goToField(field)}
                      className="text-left underline underline-offset-2"
                    >
                      {fieldErrors[field]}
                    </button>
                  </li>
                ))}
              </ul>
            )}
          />
        )}

        {/* Agent Form, or the visual editor. The canvas sits outside the <form> so Enter in its inputs cannot submit the agent. */}
        {view === 'visual' ? (
          <div className="h-[calc(100vh-19rem)] min-h-[32rem]">
            <AgentCanvas
              key={`${appId}:${agentId}`}
              appId={Number(appId)}
              agentId={Number(agentId)}
              canEdit={canEdit}
              canCreateShared={canCreateShared}
              onSaved={refreshAgentHeader}
            />
          </div>
        ) : (
          <form onSubmit={handleSubmit} className="space-y-6">
            {/* Tab Navigation */}
            <Tabs
              tabs={tabs}
              activeTab={activeTab}
              onChange={setActiveTab}
            />
            {!isNewAgent && agent && <ScheduledTaskReference appId={Number.parseInt(appId ?? '0')} agentId={agent.agent_id} />}

          {/* TAB 1: BASIC */}
          {activeTab === 'basic' && (
            <section className="">
              <div className="grid grid-cols-1 gap-y-5">
                <div className="w-full">
                <FormField
                  label={t('agentFormPage.fields.name')}
                  id="name"
                  value={formData.name}
                  onChange={(e) => handleInputChange('name', e.target.value)}
                  required
                  error={fieldErrors.name}
                  placeholder={t('agentFormPage.fields.namePlaceholder')}
                  className="mb-4"
                />

                <FormSelect
                  label={t('agentFormPage.fields.agentType')}
                  id="type"
                  value={formData.type}
                  onChange={(e) => handleInputChange('type', e.target.value)}
                  options={[
                    { value: 'agent', label: t('agentFormPage.fields.aiAgent') },
                    { value: 'ocr_agent', label: t('agentFormPage.fields.ocrAgent') },
                  ]}
                  className="mb-4"
                />

                <FormField
                  label={t('agentFormPage.fields.description')}
                  id="description"
                  value={formData.description}
                  onChange={(e) => handleInputChange('description', e.target.value)}
                  placeholder={t('agentFormPage.fields.descriptionPlaceholder')}
                  className="md:col-span-2"
                />
              </div>
              </div>
            </section>
          )}

          {/* TAB 2: PROMPTS */}
          {activeTab === 'prompts' && (
            <CardApp variant="white" icon={MessageSquare} titulo={t('agentFormPage.prompts.title')}>
              <div className="space-y-6">
                <FormTextArea
                  label={t('agentFormPage.prompts.systemPrompt')}
                  id="system_prompt"
                  value={formData.system_prompt}
                  onChange={(e) => handleInputChange('system_prompt', e.target.value)}
                  rows={4}
                  placeholder={t('agentFormPage.prompts.systemPromptPlaceholder')}
                />

                <div>
                  <FormTextArea
                    label={t('agentFormPage.prompts.template')}
                    id="prompt_template"
                    value={formData.prompt_template}
                    onChange={(e) => handleInputChange('prompt_template', e.target.value)}
                    rows={4}
                    error={fieldErrors.prompt_template}
                    placeholder={t('agentFormPage.prompts.templatePlaceholder')}
                  />
                  <p className="text-xs text-fg-tertiary dark:text-fg-tertiary-dark mt-2 flex items-center gap-1"><Lightbulb className="w-3 h-3" /> {t('agentFormPage.prompts.templateHint', { question: '{question}' })}</p>
                </div>
              </div>
            </CardApp>
          )}

          {/* TAB 3: CONFIGURATION */}
          {activeTab === 'configuration' && (
            <div className="space-y-6">
              {/* Configuration for regular agents */}
              {formData.type !== 'ocr_agent' && (
                <>
                  <CardApp variant="white" icon={Settings} titulo={t('agentFormPage.configuration.title')}>
                    {/* No AI Services Warning */}
                    {agent?.ai_services.length === 0 && renderNoAIServicesWarning(false)}

                    <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
                      <div>
                        <FormSelect
                          label={t('agentFormPage.configuration.aiService')}
                          id="ai_service"
                          ariaDescribedBy={serviceStatusId(agent?.ai_services, formData.service_id, "ai_service")}
                          value={formData.service_id || ''}
                          onChange={(e) => handleInputChange('service_id', e.target.value ? Number.parseInt(e.target.value) : undefined)}
                          required
                          error={fieldErrors.service_id}
                          options={[
                            { value: '', label: t('agentFormPage.configuration.selectAiService') },
                            ...selectableServiceOptions(agent?.ai_services, agent?.service_id).map((service) => ({
                              value: service.service_id,
                              label: serviceOptionLabel(service),
                            })),
                          ]}
                        />
                        <ServiceOptionStatus selectId="ai_service" options={agent?.ai_services} selectedId={formData.service_id} />
                      </div>

                      <div>
                        <FormSelect
                          label={t('agentFormPage.configuration.knowledgeBase')}
                          id="silo"
                          value={formData.silo_id || ''}
                          onChange={(e) => handleInputChange('silo_id', e.target.value ? Number.parseInt(e.target.value) : undefined)}
                          options={[
                            { value: '', label: t('agentFormPage.configuration.selectKnowledgeBase') },
                            ...(agent?.silos.map((silo) => ({
                              value: silo.silo_id,
                              label: silo.name,
                            })) ?? []),
                          ]}
                        />
                      </div>

                      <div>
                        <label htmlFor="temperature" className="block text-sm font-medium text-fg-secondary dark:text-fg-secondary-dark mb-2">
                          {t('agentFormPage.configuration.temperature')}
                        </label>
                        <div className="flex items-center space-x-4">
                          <input
                            type="range"
                            id="temperature"
                            min="0"
                            max="2"
                            step="0.1"
                            value={formData.temperature}
                            onChange={(e) => handleInputChange('temperature', Number.parseFloat(e.target.value))}
                            className="flex-1 h-2 bg-line dark:bg-line-dark rounded-lg appearance-none accent-accent cursor-pointer"
                          />
                          <span className="text-sm font-medium text-fg-tertiary dark:text-fg-tertiary-dark w-12">
                            {formData.temperature.toFixed(1)}
                          </span>
                        </div>
                        <p className="text-xs text-fg-tertiary dark:text-fg-tertiary-dark mt-1">
                          {t('agentFormPage.configuration.temperatureHelp')}
                        </p>
                      </div>

                      <div>
                        <OutputParserField
                          showOutputParser={showOutputParser}
                          setShowOutputParser={setShowOutputParser}
                          formData={formData}
                          handleInputChange={handleInputChange}
                          agent={agent}
                        />
                      </div>

                      <OutputParserField
                        showOutputParser={showOutputParser}
                        setShowOutputParser={setShowOutputParser}
                        formData={formData}
                        handleInputChange={handleInputChange}
                        agent={agent}
                      />
                    </div>
                  </CardApp>

                  {/* RAG retrieval config — only meaningful when a silo is selected */}
                  {formData.silo_id && (
                    <RagConfigSection
                      value={{
                        rag_k: formData.rag_k,
                        rag_search_type: formData.rag_search_type,
                        rag_score_threshold: formData.rag_score_threshold,
                        rag_max_retrieval_calls: formData.rag_max_retrieval_calls,
                        rag_fixed_filters: formData.rag_fixed_filters,
                      }}
                      onChange={(patch: Partial<RagConfigValue>) =>
                        setFormData((prev) => ({ ...prev, ...patch }))
                      }
                      metadataFields={siloMetadataFields}
                      loadingMetadata={loadingSiloMetadata}
                    />
                  )}

                  {/* Agent Capabilities Card */}
                  <CardApp variant="white" icon={Zap} titulo={t('agentFormPage.capabilities.title')}>
                    {/* MCP Warning Dialog */}
                    {showMcpWarning && mcpUsage && mcpUsage.mcp_servers.length > 0 && (
                      <Alert
                        type="warning"
                        title={t('agentFormPage.capabilities.mcpWarningTitle', { count: mcpUsage.mcp_servers.length })}
                        className="mb-6"
                        message={(
                          <>
                            <span className="mb-2 block">
                              {t('agentFormPage.capabilities.mcpWarningMessage')}
                            </span>
                            <ul className="list-disc list-inside mb-3">
                              {mcpUsage.mcp_servers.map(s => (
                                <li key={s.server_id}>{s.server_name}</li>
                              ))}
                            </ul>
                            <span className="flex space-x-3">
                              <ButtonApp
                                label={t('agentFormPage.capabilities.unmarkTool')}
                                variant="primary"
                                size="control"
                                onClick={() => {
                                  handleInputChange('is_tool', false);
                                  setShowMcpWarning(false);
                                }}
                              />
                              <ButtonApp
                                label={t('agentFormPage.cancel')}
                                variant="secondary"
                                size="control"
                                onClick={() => setShowMcpWarning(false)}
                              />
                            </span>
                          </>
                        )}
                      />
                    )}

                    <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
                      <ButtonCard
                        variant="selectable-check"
                        selected={formData.is_tool}
                        ariaLabel={t('agentFormPage.capabilities.toggle', { item: t('agentFormPage.capabilities.toolAgent') })}
                        checkboxLabel={t('agentFormPage.capabilities.toolAgent')}
                        checkboxHelpText={t('agentFormPage.capabilities.toolAgentHelp')}
                        onClick={() => {
                          if (formData.is_tool && mcpUsage && mcpUsage.mcp_servers.length > 0) {
                            setShowMcpWarning(true);
                          } else {
                            handleInputChange('is_tool', !formData.is_tool);
                          }
                        }}
                      >
                        {mcpUsage && mcpUsage.mcp_servers.length > 0 && formData.is_tool && (
                          <p className="ml-7 mt-1 text-xs text-fg-tertiary dark:text-fg-tertiary-dark">
                            {t('agentFormPage.capabilities.usedInMcpServers', { count: mcpUsage.mcp_servers.length })}
                          </p>
                        )}
                      </ButtonCard>

                      <ButtonCard
                        variant="selectable-check"
                        selected={formData.has_memory}
                        ariaLabel={t('agentFormPage.capabilities.toggle', { item: t('agentFormPage.capabilities.conversational') })}
                        checkboxLabel={t('agentFormPage.capabilities.conversational')}
                        checkboxHelpText={t('agentFormPage.capabilities.conversationalHelp')}
                        onClick={() => handleInputChange('has_memory', !formData.has_memory)}
                      />

                      <ButtonCard
                        variant="selectable-check"
                        selected={formData.enable_code_interpreter}
                        ariaLabel={t('agentFormPage.capabilities.toggle', { item: t('agentFormPage.capabilities.codeInterpreter') })}
                        checkboxLabel={t('agentFormPage.capabilities.codeInterpreter')}
                        checkboxHelpText={t('agentFormPage.capabilities.codeInterpreterHelp')}
                        onClick={() => handleInputChange('enable_code_interpreter', !formData.enable_code_interpreter)}
                      />

                      <ButtonCard
                        variant="selectable-check"
                        selected={formData.skill_router_enabled}
                        ariaLabel={t('agentFormPage.capabilities.toggle', { item: t('agentFormPage.capabilities.skillRouter') })}
                        checkboxLabel={t('agentFormPage.capabilities.skillRouter')}
                        checkboxHelpText={t('agentFormPage.capabilities.skillRouterHelp')}
                        onClick={() => handleInputChange('skill_router_enabled', !formData.skill_router_enabled)}
                      />

                      {formData.enable_code_interpreter && (
                        <div className="md:col-span-2">
                          <FormSelect
                            label={t('agentFormPage.capabilities.sandboxService')}
                            id="sandbox_service"
                            ariaDescribedBy={serviceStatusId(agent?.sandbox_services, formData.sandbox_service_id, 'sandbox_service')}
                            value={formData.sandbox_service_id || ''}
                            onChange={(e) => handleInputChange('sandbox_service_id', e.target.value ? Number.parseInt(e.target.value) : undefined)}
                            options={[
                              { value: '', label: t('agentFormPage.capabilities.useDefaultSandbox') },
                              ...selectableServiceOptions(agent?.sandbox_services, agent?.sandbox_service_id).map((service) => ({
                                value: service.service_id,
                                label: serviceOptionLabel(service),
                              })),
                            ]}
                            helpText={t('agentFormPage.capabilities.sandboxHelp')}
                          />
                          <ServiceOptionStatus selectId="sandbox_service" options={agent?.sandbox_services} selectedId={formData.sandbox_service_id} />
                        </div>
                      )}
                    </div>

                    {/* Provider-side Tools */}
                    <div className="mt-6 pt-6 border-t border-line dark:border-btCard-border-dark">
                      <div className="mb-3">
                        <h4 className="text-sm font-semibold text-fg dark:text-fg-dark">{t('agentFormPage.providerTools.title')}</h4>
                        <p className="text-xs text-fg-tertiary dark:text-fg-tertiary-dark mt-0.5">
                          {t('agentFormPage.providerTools.description')}
                        </p>
                      </div>
                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                        {[
                          {
                            id: 'web_search',
                            icon: <Search className="w-4 h-4" />,
                            label: t('agentFormPage.providerTools.webSearch'),
                            description: t('agentFormPage.providerTools.webSearchDescription'),
                            providers: ['OpenAI', 'Anthropic', 'Google', 'Azure'],
                          },
                          {
                            id: 'image_generation',
                            icon: <Image className="w-4 h-4" />,
                            label: t('agentFormPage.providerTools.imageGeneration'),
                            description: t('agentFormPage.providerTools.imageGenerationDescription'),
                            providers: ['OpenAI', 'Azure'],
                          },
                          {
                            id: 'code_interpreter',
                            icon: <Terminal className="w-4 h-4" />,
                            label: t('agentFormPage.capabilities.codeInterpreter'),
                            description: t('agentFormPage.providerTools.codeInterpreterDescription'),
                            providers: ['OpenAI', 'Anthropic', 'Azure'],
                          },
                          {
                            id: 'file_search',
                            icon: <FolderSearch className="w-4 h-4" />,
                            label: t('agentFormPage.providerTools.fileSearch'),
                            description: t('agentFormPage.providerTools.fileSearchDescription'),
                            providers: ['OpenAI', 'Azure'],
                          },
                        ].map((tool) => {
                          const active = formData.server_tools.includes(tool.id);
                          const toggle = () => handleInputChange(
                            'server_tools',
                            active
                              ? formData.server_tools.filter(t => t !== tool.id)
                              : [...formData.server_tools, tool.id]
                          );
                          return (
                            <ButtonCard
                              key={tool.id}
                              variant="selectable"
                              selected={active}
                              ariaLabel={t('agentFormPage.capabilities.toggle', { item: tool.label })}
                              onClick={toggle}
                            >
                              <div className="flex items-center gap-2 mb-1">
                                <span className="text-base">{tool.icon}</span>
                                <span className={`text-sm font-medium ${active ? 'text-fg-primary dark:text-fg-primary-dark' : 'text-fg-tertiary dark:text-fg-tertiary-dark'}`}>
                                  {tool.label}
                                </span>
                                {active && (
                                  <span className="ml-auto text-xs font-medium bg-fg dark:bg-fg-dark text-ink-on dark:text-ink-on-dark shadow-sm px-1.5 py-0.5 rounded-full">{t('agentFormPage.providerTools.on')}</span>
                                )}
                              </div>
                              <p className="text-xs text-fg-tertiary dark:text-fg-tertiary-dark mb-2">{tool.description}</p>
                              <div className="flex flex-wrap gap-1">
                                {tool.providers.map(p => (
                                  <ProviderBadge key={p} provider={p} />
                                ))}
                              </div>
                            </ButtonCard>
                          );
                        })}
                      </div>
                      <Alert
                        type="warning"
                        title={t('agentFormPage.providerTools.compatibilityTitle')}
                        className="my-1"
                        message={t('agentFormPage.providerTools.compatibilityMessage')}
                      />
                    </div>
                  </CardApp>

                  {/* Media Processing Card */}
                  <CardApp
                    icon={Tv}
                    titulo={t('agentFormPage.media.title')}
                    subtitulo={t('agentFormPage.media.description')}
                  >
                    <div className="mb-6">
                      <FormSelect
                        label={t('agentFormPage.media.embeddingService')}
                        id="media_embedding_service"
                        ariaDescribedBy={serviceStatusId(embeddingServices, formData.media_embedding_service_id, "media_embedding_service")}
                        required={formData.has_memory}
                        value={formData.media_embedding_service_id || ''}
                        onChange={(e) => handleInputChange('media_embedding_service_id', e.target.value ? Number.parseInt(e.target.value) : undefined)}
                        options={[
                          { value: '', label: t('agentFormPage.media.noTemporaryKnowledgeBase') },
                          ...selectableServiceOptions(embeddingServices, agent?.media_embedding_service_id).map((service) => ({
                            value: service.service_id,
                            label: serviceOptionLabel(service),
                          })),
                        ]}
                        helpText={t('agentFormPage.media.embeddingServiceHelp')}
                        error={fieldErrors.media_embedding_service_id}
                      />
                      <ServiceOptionStatus selectId="media_embedding_service" options={embeddingServices} selectedId={formData.media_embedding_service_id} />
                    </div>

                    <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
                      <div>
                        <FormSelect
                          label={t('agentFormPage.media.transcriptionService')}
                          id="transcription_service"
                          ariaDescribedBy={serviceStatusId(agent?.ai_services, formData.transcription_service_id, "transcription_service")}
                          value={formData.transcription_service_id || ''}
                          onChange={(e) => handleInputChange('transcription_service_id', e.target.value ? Number.parseInt(e.target.value) : undefined)}
                          options={[
                            { value: '', label: t('agentFormPage.media.selectTranscriptionService') },
                            ...selectableServiceOptions(agent?.ai_services, agent?.transcription_service_id).map((service) => ({
                              value: service.service_id,
                              label: serviceOptionLabel(service),
                            })),
                          ]}
                          helpText={t('agentFormPage.media.transcriptionHelp')}
                        />
                        <ServiceOptionStatus selectId="transcription_service" options={agent?.ai_services} selectedId={formData.transcription_service_id} />
                      </div>

                      <div>
                        <FormSelect
                          label={t('agentFormPage.media.videoAnalysisService')}
                          id="video_ai_service"
                          ariaDescribedBy={serviceStatusId(videoServiceOptions, formData.video_ai_service_id, "video_ai_service")}
                          value={formData.video_ai_service_id || ''}
                          onChange={(e) => handleInputChange('video_ai_service_id', e.target.value ? Number.parseInt(e.target.value) : undefined)}
                          options={[
                            { value: '', label: t('agentFormPage.media.audioOnly') },
                            ...selectableServiceOptions(videoServiceOptions, agent?.video_ai_service_id).map((service) => ({
                              value: service.service_id,
                              label: serviceOptionLabel(service),
                            })),
                          ]}
                          helpText={t('agentFormPage.media.videoAnalysisHelp')}
                        />
                        <ServiceOptionStatus selectId="video_ai_service" options={videoServiceOptions} selectedId={formData.video_ai_service_id} />
                      </div>

                      <div>
                        <FormSelect
                          label={t('agentFormPage.media.language')}
                          id="media_forced_language"
                          value={formData.media_forced_language || ''}
                          onChange={(e) => handleInputChange('media_forced_language', e.target.value || undefined)}
                          options={[
                            { value: '', label: t('agentFormPage.media.autoDetect') },
                            { value: 'es', label: t('agentFormPage.media.languages.spanish') },
                            { value: 'en', label: t('agentFormPage.media.languages.english') },
                            { value: 'eu', label: t('agentFormPage.media.languages.basque') },
                            { value: 'fr', label: t('agentFormPage.media.languages.french') },
                          ]}
                        />
                      </div>
                    </div>

                    <div className="grid grid-cols-1 md:grid-cols-3 gap-6 mt-6">
                      <FormField
                        label={t('agentFormPage.media.minChunk')}
                        id="media_chunk_min_duration"
                        type="number"
                        min={10}
                        max={60}
                        value={formData.media_chunk_min_duration}
                        onChange={(e) => handleInputChange('media_chunk_min_duration', Number.parseInt(e.target.value) || 30)}
                      />
                      <FormField
                        label={t('agentFormPage.media.maxChunk')}
                        id="media_chunk_max_duration"
                        type="number"
                        min={60}
                        max={300}
                        value={formData.media_chunk_max_duration}
                        onChange={(e) => handleInputChange('media_chunk_max_duration', Number.parseInt(e.target.value) || 120)}
                      />
                      <FormField
                        label={t('agentFormPage.media.overlap')}
                        id="media_chunk_overlap"
                        type="number"
                        min={0}
                        max={20}
                        value={formData.media_chunk_overlap}
                        onChange={(e) => handleInputChange('media_chunk_overlap', Number.parseInt(e.target.value) || 5)}
                      />
                    </div>
                  </CardApp>
                </>
              )}
              {/* Configuration for OCR agents */}
              {formData.type === 'ocr_agent' && (
                <CardApp titulo={t('agentFormPage.ocr.title')} icon={FileText}>
                  
                  {/* Agent Capabilities Card for OCR agents — Tool Agent checkbox */}
                  <CardApp variant="canvas" icon={Zap} titulo={t('agentFormPage.capabilities.title')} className="p-6">
                    <div className="space-y-4">
                      <ButtonCard
                        variant="selectable-check"
                        selected={formData.is_tool}
                        ariaLabel={t('agentFormPage.capabilities.toggle', { item: t('agentFormPage.capabilities.toolAgent') })}
                        checkboxLabel={t('agentFormPage.capabilities.toolAgent')}
                        checkboxHelpText={t('agentFormPage.ocr.toolAgentHelp')}
                        onClick={() => {
                          if (formData.is_tool && mcpUsage && mcpUsage.mcp_servers.length > 0) {
                            setShowMcpWarning(true);
                          } else {
                            handleInputChange('is_tool', !formData.is_tool);
                          }
                        }}
                        className="w-full"
                      >
                        {mcpUsage && mcpUsage.mcp_servers.length > 0 && formData.is_tool && (
                          <p className="ml-7 mt-1 text-xs text-fg-tertiary dark:text-fg-tertiary-dark">
                            {t('agentFormPage.capabilities.usedInMcpServers', { count: mcpUsage.mcp_servers.length })}
                          </p>
                        )}
                      </ButtonCard>
                    </div>
                  </CardApp>

                  {/* No AI Services Warning */}
                  {agent?.ai_services.length === 0 && renderNoAIServicesWarning(true)}

                  <div className="space-y-6">
                    <div>
                      <FormSelect
                        label={t('agentFormPage.ocr.visionModel')}
                        id="vision_service"
                        ariaDescribedBy={serviceStatusId(agent?.ai_services, formData.vision_service_id, "vision_service")}
                        value={formData.vision_service_id || ''}
                        onChange={(e) => handleInputChange('vision_service_id', e.target.value ? Number.parseInt(e.target.value) : undefined)}
                        options={[
                          { value: '', label: t('agentFormPage.ocr.selectVisionModel') },
                          ...selectableServiceOptions(agent?.ai_services, agent?.vision_service_id).map((service) => ({
                            value: service.service_id,
                            label: serviceOptionLabel(service),
                          })),
                        ]}
                      />
                      <ServiceOptionStatus selectId="vision_service" options={agent?.ai_services} selectedId={formData.vision_service_id} />
                    </div>

                    <div>
                      <FormTextArea
                        label={t('agentFormPage.ocr.visionPrompt')}
                        id="vision_system_prompt"
                        value={formData.vision_system_prompt || ''}
                        onChange={(e) => handleInputChange('vision_system_prompt', e.target.value)}
                        rows={2}
                        placeholder={t('agentFormPage.ocr.visionPromptPlaceholder')}
                      />
                    </div>

                    <div>
                      <FormSelect
                        label={t('agentFormPage.ocr.textModel')}
                        id="text_service"
                        ariaDescribedBy={serviceStatusId(agent?.ai_services, formData.service_id, "text_service")}
                        value={formData.service_id || ''}
                        onChange={(e) => handleInputChange('service_id', e.target.value ? Number.parseInt(e.target.value) : undefined)}
                        options={[
                          { value: '', label: t('agentFormPage.ocr.selectTextModel') },
                          ...selectableServiceOptions(agent?.ai_services, agent?.service_id).map((service) => ({
                            value: service.service_id,
                            label: serviceOptionLabel(service),
                          })),
                        ]}
                      />
                      <ServiceOptionStatus selectId="text_service" options={agent?.ai_services} selectedId={formData.service_id} />
                    </div>

                    <div>
                      <FormTextArea
                        label={t('agentFormPage.ocr.textPrompt')}
                        id="text_system_prompt"
                        value={formData.text_system_prompt || ''}
                        onChange={(e) => handleInputChange('text_system_prompt', e.target.value)}
                        rows={2}
                        placeholder={t('agentFormPage.ocr.textPromptPlaceholder')}
                      />
                    </div>

                    <OutputParserField
                      showOutputParser={showOutputParser}
                      setShowOutputParser={setShowOutputParser}
                      formData={formData}
                      handleInputChange={handleInputChange}
                      agent={agent}
                    />
                  </div>
                </CardApp>
              )}
            </div>
          )}

          {/* TAB 4: ADVANCED */}
          {activeTab === 'advanced' && (
            <div className="space-y-6">
              {/* Tools Card - Only for regular agents */}
              {agent && agent.tools.length > 0 && formData.type !== 'ocr_agent' && (
                <CardApp
                  icon={Wrench}
                  titulo={t('agentFormPage.advanced.availableTools')}
                  headerExtra={formData.tool_ids.length > 0 && (
                      <span className="text-sm text-fg-secondary dark:text-fg-secondary-dark">
                        {t('agentFormPage.advanced.toolsSelected', { count: formData.tool_ids.length })}
                      </span>
                  )}
                >
                  <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
                    {agent.tools.map((tool) => {
                      const selected = formData.tool_ids.includes(tool.agent_id);
                      return (
                        <ButtonCard
                          key={tool.agent_id}
                          variant="selectable-check"
                          selected={selected}
                          ariaLabel={t('agentFormPage.capabilities.toggle', { item: tool.name })}
                          checkboxLabel={tool.name}
                          onClick={() => handleToolToggle(tool.agent_id)}
                          className="w-full"
                        />
                      );
                    })}
                  </div>
                </CardApp>
              )}

              {/* Chat filters — designer picks which metadata fields end users can filter on.
                  Mounted unconditionally (not gated behind silo_id): an orchestrator commonly
                  has no own silo and delegates entirely to subagents' silos via tool_ids. */}
              <ExposedChatFiltersSection
                appId={Number.parseInt(appId ?? '0')}
                agentId={Number.parseInt(agentId ?? '0')}
                toolIds={formData.tool_ids}
                siloId={formData.silo_id}
                value={formData.exposed_chat_filters}
                onChange={(fields) => handleInputChange('exposed_chat_filters', fields)}
              />

              {/* MCP Configs Card - Only for regular agents */}
              {agent?.mcp_configs && formData.type !== 'ocr_agent' && (
                <CardApp
                  variant="white"
                  icon={Plug}
                  titulo={t('agentFormPage.advanced.mcpServers')}
                  headerExtra={(
                    <div className="flex items-center gap-3">
                      {formData.mcp_config_ids.length > 0 && (
                        <span className="text-sm text-fg-secondary dark:text-fg-secondary-dark">
                          {t('agentFormPage.advanced.mcpServersSelected', { count: formData.mcp_config_ids.length })}
                        </span>
                      )}
                      <Badge variant="primary" label={t('agentFormPage.advanced.mcpProtocol')} />
                    </div>
                  )}
                >
                  {agent.mcp_configs.length > 0 ? (
                    <>
                      <Alert
                        type="info"
                        title={t('agentFormPage.advanced.mcpInfoTitle')}
                        message={t('agentFormPage.advanced.mcpInfoMessage')}
                        className="mb-4"
                      />
                      
                      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
                        {agent.mcp_configs.map((mcp) => (
                          <ButtonCard
                            key={mcp.config_id}
                            variant="selectable-check"
                            selected={formData.mcp_config_ids.includes(mcp.config_id)}
                            ariaLabel={`Toggle ${mcp.name}`}
                            checkboxLabel={mcp.name}
                            onClick={() => handleMCPToggle(mcp.config_id)}
                            className="w-full"
                          />
                        ))}
                      </div>
                    </>
                  ) : (
                    <div className="text-center py-8">
                      <BackgroundImage icon={Plug} size={64} rounded="rounded-full" className=' flex items-center justify-center mx-auto mb-4'/>
                      <h4 className="text-lg font-medium text-fg dark:text-fg-dark mb-2">{t('agentFormPage.advanced.noMcpServers')}</h4>
                      <p className="text-fg-tertiary dark:text-fg-tertiary-dark mb-4">
                        {t('agentFormPage.advanced.noMcpServersDescription')}
                      </p>
                      <ButtonApp
                        label={t('agentFormPage.advanced.configureMcpServers')}
                        onClick={() => navigate(`/apps/${appId}/settings/mcp-configs`)}
                        variant="primary"
                        size="medium"
                        icon={<Settings className="w-4 h-4" />}
                      />
                    </div>
                  )}
                </CardApp>
              )}

              {/* Remote agents (A2A) Card - Only for regular agents */}
              {formData.type !== 'ocr_agent' && (
                <AgentA2AConnectionsCard
                  appId={Number.parseInt(appId ?? '0')}
                  selectedIds={formData.a2a_connection_ids}
                  onToggle={handleA2AConnectionToggle}
                  onLoaded={handleA2AConnectionsLoaded}
                  canEdit={canEditA2A}
                  onManage={() => navigate(`/apps/${appId}/settings/a2a-connections`)}
                />
              )}

              {/* Middlewares Card - Only for regular agents */}
              {agent?.middlewares && formData.type !== 'ocr_agent' && (
                <AgentMiddlewaresCard
                  middlewares={agent.middlewares}
                  selectedIds={formData.middleware_ids}
                  hasMemory={formData.has_memory}
                  onChange={(ids) => setFormData((prev) => ({ ...prev, middleware_ids: ids }))}
                  onRequireMemory={() => setFormData((prev) => ({ ...prev, has_memory: true }))}
                  onManage={() => navigate(`/apps/${appId}/middlewares`)}
                />
              )}

              {/* Skills Card - Only for regular agents */}
              {agent?.skills && formData.type !== 'ocr_agent' && (
                <CardApp
                  icon={Target}
                  titulo={t('agentFormPage.advanced.skills')}
                  subtitulo={t('agentFormPage.advanced.skillsDescription')}
                >
                  {agent.skills.length > 0 ? (
                    <>
                      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
                        {agent.skills.map((skill) => {
                          const selected = formData.skill_ids.includes(skill.skill_id);
                          const checkboxHelpText = [
                            skill.description,
                            skill.is_system ? t('agentFormPage.advanced.systemSkill') : undefined,
                            skill.is_enabled === false ? t('agentFormPage.advanced.disabledSkillHelp') : undefined,
                          ].filter(Boolean).join(' ') || undefined;
                          return (
                            <ButtonCard
                              key={skill.skill_id}
                              onClick={() => handleSkillToggle(skill.skill_id)}
                              ariaLabel={t('agentFormPage.capabilities.toggle', { item: skill.name })}
                              variant="selectable-check"
                              selected={selected}
                              checkboxLabel={skill.name}
                              checkboxHelpText={checkboxHelpText}
                              className="w-full"
                            >
                              {skill.is_system && (
                                <Badge label={t('agentFormPage.advanced.system')} variant="info" className="mt-2 self-start" />
                              )}
                              {skill.is_enabled === false && (
                                <Badge
                                  label={t('agentFormPage.advanced.disabledSkillBadge')}
                                  variant="warning"
                                  icon={<AlertTriangle className="w-3 h-3" aria-hidden="true" />}
                                  className="mt-2 self-start"
                                />
                              )}
                            </ButtonCard>
                          );
                        })}
                      </div>

                      {formData.skill_ids.length > 0 && (
                        <div className="mt-4 rounded-md border border-line bg-surface-hover p-4 dark:border-line-dark dark:bg-surface-hover-dark">
                          <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">
                            {t('agentFormPage.advanced.skillsSelected', { count: formData.skill_ids.length })}{' '}
                            {t('agentFormPage.advanced.skillActivationPrefix')}{' '}
                            <code className="rounded bg-surface-ash px-1 dark:bg-surface-dark">load_skill</code>{' '}
                            {t('agentFormPage.advanced.skillActivationSuffix')}
                          </p>
                        </div>
                      )}
                    </>
                  ) : (
                    <div className="text-center py-8">
                      <BackgroundImage icon={Target} size={64} rounded="rounded-full" className=' flex items-center justify-center mx-auto mb-4'/>
                      <h4 className="text-lg font-medium text-fg dark:text-fg-dark mb-2">{t('agentFormPage.advanced.noSkills')}</h4>
                      <p className="text-fg-tertiary dark:text-fg-tertiary-dark mb-4">
                        {t('agentFormPage.advanced.noSkillsDescription')}
                      </p>
                      <ButtonApp
                        label={t('agentFormPage.advanced.manageSkills')}
                        onClick={() => navigate(`/apps/${appId}/skills`)}
                        variant="primary"
                        size="medium"
                        icon={<Target className="w-4 h-4" />}
                      />
                    </div>
                  )}
                </CardApp>
              )}
            </div>
          )}

          {/* TAB 5: MARKETPLACE */}
          {activeTab === 'marketplace' && (
            <CardApp icon={Store} titulo={t('agentFormPage.marketplace.title')}>
              {/* New agent: prompt user to save first */}
              {isNewAgent ? (
                <Alert
                  type="info"
                  title={t('agentFormPage.marketplace.agentNotSaved')}
                  className="mb-8"
                  message={t('agentFormPage.marketplace.saveFirstMessage')}
                />
              ) : (
              <>
              {/* Visibility Control */}
              <div className="mb-6">
                <div className="flex items-center gap-4">
                  <FormSelect
                    label={t('agentFormPage.marketplace.visibility')}
                    id="marketplace-visibility"
                    value={marketplaceVisibility}
                    onChange={(e) => handleVisibilityChange(e.target.value as MarketplaceVisibility)}
                    disabled={formData.is_tool}
                    options={[
                      { value: 'unpublished', label: t('agentFormPage.marketplace.unpublished') },
                      { value: 'private', label: t('agentFormPage.marketplace.private') },
                      { value: 'public', label: t('agentFormPage.marketplace.public') },
                    ]}
                    className="w-fit"
                    
                  />
                  {formData.is_tool && (
                    <span className="text-xs text-fg-tertiary dark:text-fg-tertiary-dark ml-2">{t('agentFormPage.marketplace.toolCannotPublish')}</span>
                  )}
                </div>
              </div>
              {/* Profile Metadata (expandable) */}
              {showMarketplace && (
                <div className="space-y-6">
                  <FormField
                    label={t('agentFormPage.marketplace.displayName')}
                    id="marketplace-display-name"
                    value={marketplaceProfile.display_name ?? ''}
                    onChange={(e) => handleMarketplaceProfileChange('display_name', e.target.value)}
                    maxLength={255}
                    placeholder={t('agentFormPage.marketplace.displayNamePlaceholder')}
                  />
                  <FormTextArea
                    label={t('agentFormPage.marketplace.shortDescription')}
                    id="marketplace-short-description"
                    value={marketplaceProfile.short_description ?? ''}
                    onChange={(e) => handleMarketplaceProfileChange('short_description', e.target.value)}
                    maxLength={200}
                    rows={2}
                    helpText={t('agentFormPage.marketplace.charactersCount', { count: marketplaceProfile.short_description?.length ?? 0, max: 200 })}
                  />
                  <FormTextArea
                    label={t('agentFormPage.marketplace.longDescription')}
                    id="marketplace-long-description"
                    value={marketplaceProfile.long_description ?? ''}
                    onChange={(e) => handleMarketplaceProfileChange('long_description', e.target.value)}
                    rows={4}
                    placeholder={t('agentFormPage.marketplace.markdownPlaceholder')}
                  />
                  <FormSelect
                    label={t('agentFormPage.marketplace.category')}
                    id="marketplace-category"
                    value={marketplaceProfile.category ?? ''}
                    onChange={(e) => handleMarketplaceProfileChange('category', e.target.value)}
                    options={[
                      { value: '', label: t('agentFormPage.marketplace.selectCategory') },
                      ...MARKETPLACE_CATEGORIES.map((category) => ({
                        value: category,
                        label: t(`agentFormPage.marketplace.categories.${category.replace(/\s/g, '')}`, { defaultValue: category }),
                      })),
                    ]}
                  />
                  <div>
                    <label htmlFor="marketplace-tags" className="block text-sm font-medium text-fg dark:text-fg-dark mb-2">{t('agentFormPage.marketplace.tags')}</label>
                    <TagInput
                      id="marketplace-tags"
                      tags={marketplaceProfile.tags ?? []}
                      onChange={(tags) => handleMarketplaceProfileChange('tags', tags)}
                      maxTags={5}
                      placeholder={t('agentFormPage.marketplace.tagsPlaceholder')}
                    />
                  </div>
                    <FormField
                      label={t('agentFormPage.marketplace.iconUrl')}
                      id="marketplace-icon-url"
                      value={marketplaceProfile.icon_url ?? ''}
                      onChange={(e) => handleMarketplaceProfileChange('icon_url', e.target.value)}
                      placeholder="https://..."
                    />
                    {marketplaceProfile.icon_url && (
                      <img
                        src={marketplaceProfile.icon_url}
                        alt={t('agentFormPage.marketplace.iconPreview')}
                        className="mt-2 w-10 h-10 rounded"
                        onError={(e) => (e.currentTarget.style.display = 'none')}
                      />
                    )}
                    <FormField
                      label={t('agentFormPage.marketplace.coverImageUrl')}
                      id="marketplace-cover-image-url"
                      value={marketplaceProfile.cover_image_url ?? ''}
                      onChange={(e) => handleMarketplaceProfileChange('cover_image_url', e.target.value)}
                      placeholder="https://..."
                    />
                    {marketplaceProfile.cover_image_url && (
                      <img
                        src={marketplaceProfile.cover_image_url}
                        alt={t('agentFormPage.marketplace.coverPreview')}
                        className="mt-2 w-32 h-16 rounded object-cover"
                        onError={(e) => (e.currentTarget.style.display = 'none')}
                      />
                    )}
                   <div>
                     <label className="block text-sm font-medium text-fg-secondary dark:text-fg-secondary-dark mb-3">{t('agentFormPage.marketplace.conversationStarters')}</label>
                     <p className="text-xs text-fg-tertiary dark:text-fg-tertiary-dark mb-4">
                       {t('agentFormPage.marketplace.conversationStartersDescription')}
                     </p>
                     <div className="space-y-3">
                       {marketplaceProfile.conversation_starters?.map((starter, idx) => (
                         <div key={idx} className="flex items-center gap-2">
                           <FormField
                             ref={(el) => {
                               starterRefs.current[idx] = el;
                             }}
                             label={t('agentFormPage.marketplace.conversationStarterLabel', { number: idx + 1 })}
                             id={`marketplace-conversation-starter-${idx}`}
                             value={starter}
                             onChange={(e) => {
                               const newStarters = [...(marketplaceProfile.conversation_starters || [])];
                               newStarters[idx] = e.target.value;
                               handleMarketplaceProfileChange('conversation_starters', newStarters);
                             }}
                             className="flex-1"
                             labelClassName="sr-only"
                             inputClassName="px-4 py-2"
                             placeholder={t('agentFormPage.marketplace.starterPlaceholder')}
                           />
                           <button
                             type="button"
                             aria-label={t('agentFormPage.marketplace.removeStarter')}
                             onClick={() => {
                               const newStarters = marketplaceProfile.conversation_starters?.filter((_, i) => i !== idx) || [];
                               handleMarketplaceProfileChange('conversation_starters', newStarters);
                             }}
                             className="p-2 text-red-500 hover:bg-red-50 rounded-lg transition-colors"
                           >
                             <span className="text-xs font-bold">✕</span>
                           </button>
                         </div>
                       ))}
                       <ButtonApp
                         label={t('agentFormPage.marketplace.addStarter')}
                         onClick={() => {
                           const newStarters = [...(marketplaceProfile.conversation_starters || []), ''];
                           handleMarketplaceProfileChange('conversation_starters', newStarters);
                           requestAnimationFrame(() => {
                             starterRefs.current[newStarters.length - 1]?.focus();
                           });
                         }}
                         variant="secondary"
                         size="medium"
                         icon={<Plus className="w-4 h-4" />}
                       />
                     </div>
                   </div>
                </div>
              )}
              </>
              )}
            </CardApp>
          )}

          {activeTab === 'a2a' && !isNewAgent && (
            <AgentA2ASettings
              appId={Number.parseInt(appId ?? '0')}
              value={{
                a2a_enabled: formData.a2a_enabled,
                a2a_card_visibility: formData.a2a_card_visibility,
                a2a_name_override: formData.a2a_name_override,
                a2a_description_override: formData.a2a_description_override,
                a2a_skill_tags: formData.a2a_skill_tags,
                a2a_examples: formData.a2a_examples,
              }}
              onChange={handleA2AChange}
              cardUrl={a2aCardUrl}
              rpcUrl={a2aRpcUrl}
              disabled={!canEdit}
              fieldErrors={a2aFieldErrors}
            />
          )}

          {activeTab === 'metrics' && !isNewAgent && (
            <div>
              <AgentMetricsTab
                appId={Number(appId)}
                agentId={Number(agentId)}
              />
            </div>
          )}

          {/* Form Actions */}
          <FormActions
            onCancel={() => navigate(`/apps/${appId}/agents`)}
            isSubmitting={saving}
            submitLabel={submitButtonLabel}
            containerClassName="mt-8 pt-6"
          />
        </form>
        )}
      </div>
    </div>
  );
}

export default AgentFormPage;
