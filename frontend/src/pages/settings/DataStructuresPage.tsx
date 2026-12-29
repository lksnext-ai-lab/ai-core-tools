import { useState, useEffect, useMemo } from 'react';
import { useParams, Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import {
  BarChart2,
  Upload,
  ArrowDownToLine,
  Pencil,
  Trash2,
  Bot,
  Layers,
  CornerDownRight,
  ArrowUpRight,
  Users,
  Repeat,
} from 'lucide-react';
import Modal from '../../components/ui/Modal';
import SidePanel from '../../components/ui/SidePanel';
import DataStructureForm from '../../components/forms/DataStructureForm';
import { apiService } from '../../services/api';
import ActionDropdown from '../../components/ui/ActionDropdown';
import { useSettingsCache } from '../../contexts/SettingsCacheContext';
import { useAppRole } from '../../hooks/useAppRole';
import { AppRole } from '../../types/roles';
import ReadOnlyBanner from '../../components/ui/ReadOnlyBanner';
import Alert from '../../components/ui/Alert';
import Table from '../../components/ui/Table';
import ImportModal, { type ConflictMode, type ImportResponse } from '../../components/ui/ImportModal';
import { useConfirm } from '../../contexts/ConfirmContext';
import { useApiMutation } from '../../hooks/useApiMutation';
import { errorMessage } from '../../constants/messages';
import { LoadingState } from '../../components/ui/LoadingState';
import { Spinner } from '../../components/ui/Spinner';
import { Title } from '../../components/ui/Title';
import ButtonApp from '../../components/ui/ButtonApp';
import Badge from '../../components/ui/Badge';
import BackgroundImage from '../../components/ui/BackgroundImage';
import { formatDate as formatYmd } from '../../utils/dateFormat';

interface DataStructureRef {
  id: number;
  name: string;
}

interface DataStructure {
  parser_id: number;
  name: string;
  description: string;
  field_count: number;
  created_at: string;
  used_by_agents: DataStructureRef[];
  referenced_by_parsers: DataStructureRef[];
  references_parsers: DataStructureRef[];
}

type TreeNode = DataStructure & {
  rowKey: string;
  depth: number;
  treeHasChildren: boolean;
  treeColorIndex: number;
  isTreeStart: boolean;
  occurrenceCount: number;
};

const INDENT_CLASSES = ['pl-0', 'pl-6', 'pl-12', 'pl-16', 'pl-20'] as const;
const MAX_INLINE_USAGE_REFS = 3;

const TREE_ACCENT_BARS = [
  'bg-info-strong dark:bg-info-dark',
  'bg-bronze dark:bg-bronze-dark',
  'bg-success dark:bg-success-dark',
  'bg-accent dark:bg-accent-dark',
  'bg-indigo-500 dark:bg-indigo-400',
  'bg-teal-600 dark:bg-teal-400',
] as const;

const USAGE_CHIP_BASE =
  'inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium border max-w-[165px] transition-colors';

const USAGE_CHIP_VARIANTS = {
  agent:
    'bg-info-bg text-info border-info-border dark:bg-info-bg-dark dark:text-info-dark dark:border-info-border-dark',
  agentInteractive:
    'hover:bg-info-border/40 dark:hover:bg-info-border-dark/40',
  parentStructure:
    'bg-bronze-bg-soft text-bronze-strong border-bronze-border dark:bg-bronze-bg-dark dark:text-bronze-strong-dark dark:border-bronze-border-dark',
  parentStructureInteractive:
    'hover:bg-bronze-bg dark:hover:bg-bronze-border-dark/60',
  childStructure:
    'bg-surface-tint text-fg-secondary border-line dark:bg-surface-tint-dark dark:text-fg-secondary-dark dark:border-line-dark',
  childStructureInteractive:
    'hover:bg-surface-hover dark:hover:bg-surface-hover-dark',
} as const;

function DataStructuresPage() {
  const { appId } = useParams();
  const { t } = useTranslation('common');
  const settingsCache = useSettingsCache();
  const { hasMinRole, userRole } = useAppRole(appId);
  const canEdit = hasMinRole(AppRole.ADMINISTRATOR);
  const canNavigateAgents = hasMinRole(AppRole.EDITOR);
  const confirm = useConfirm();
  const mutate = useApiMutation();
  const [dataStructures, setDataStructures] = useState<DataStructure[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [isModalOpen, setIsModalOpen] = useState(false);
  const [editingStructure, setEditingStructure] = useState<any>(null);
  const [usageDetailStructure, setUsageDetailStructure] = useState<DataStructure | null>(null);
  const [hoveredSharedId, setHoveredSharedId] = useState<number | null>(null);
  const [showImportModal, setShowImportModal] = useState(false);
  const [exportingParserId, setExportingParserId] = useState<number | null>(null);

  // Composition tree: root structures (not referenced by any other) first, with the
  // structures they reference nested beneath each parent that uses them. Cycles along
  // the current branch are stopped via `ancestors`, and shared occurrences are counted
  // so the UI can flag reused structures clearly.
  const treeRows = useMemo<TreeNode[]>(() => {
    const byName = (a: DataStructure, b: DataStructure) => a.name.localeCompare(b.name);
    const isInUse = (ds: DataStructure) =>
      ds.used_by_agents.length > 0 || ds.referenced_by_parsers.length > 0;
    const byId = new Map(dataStructures.map((ds) => [ds.parser_id, ds]));
    const placedIds = new Set<number>();

    interface RawTreeNode {
      ds: DataStructure;
      rowKey: string;
      depth: number;
      treeIndex: number;
    }

    const rawRows: RawTreeNode[] = [];
    let treeIndex = 0;

    const visit = (
      ds: DataStructure,
      depth: number,
      currentTree: number,
      ancestors: Set<number>,
      path: string,
    ) => {
      if (ancestors.has(ds.parser_id)) return;
      placedIds.add(ds.parser_id);
      const rowKey = `${currentTree}-${path}`;
      rawRows.push({ ds, rowKey, depth, treeIndex: currentTree });

      const nextAncestors = new Set(ancestors);
      nextAncestors.add(ds.parser_id);

      const children = [...ds.references_parsers]
        .map((ref) => byId.get(ref.id))
        .filter((child): child is DataStructure => child !== undefined)
        .sort(byName);
      for (const child of children) {
        visit(child, depth + 1, currentTree, nextAncestors, `${path}-${child.parser_id}`);
      }
    };

    const roots = dataStructures
      .filter((ds) => ds.referenced_by_parsers.length === 0)
      .sort((a, b) => Number(isInUse(b)) - Number(isInUse(a)) || byName(a, b));
    for (const root of roots) {
      visit(root, 0, treeIndex, new Set(), String(root.parser_id));
      treeIndex += 1;
    }

    // Structures only reachable through reference cycles have no root; start a tree from the first unplaced one
    for (const ds of [...dataStructures].sort(byName)) {
      if (!placedIds.has(ds.parser_id)) {
        visit(ds, 0, treeIndex, new Set(), String(ds.parser_id));
        treeIndex += 1;
      }
    }

    const occurrenceCounts = new Map<number, number>();
    const treeSizes = new Map<number, number>();
    for (const row of rawRows) {
      occurrenceCounts.set(row.ds.parser_id, (occurrenceCounts.get(row.ds.parser_id) ?? 0) + 1);
      treeSizes.set(row.treeIndex, (treeSizes.get(row.treeIndex) ?? 0) + 1);
    }

    const treeColorMap = new Map<number, number>();
    let multiNodeColor = 0;
    for (const row of rawRows) {
      if (!treeColorMap.has(row.treeIndex) && (treeSizes.get(row.treeIndex) ?? 0) > 1) {
        treeColorMap.set(row.treeIndex, multiNodeColor);
        multiNodeColor += 1;
      }
    }

    return rawRows.map((row, index) => ({
      ...row.ds,
      rowKey: row.rowKey,
      depth: row.depth,
      treeHasChildren: (treeSizes.get(row.treeIndex) ?? 0) > 1,
      treeColorIndex: treeColorMap.get(row.treeIndex) ?? 0,
      isTreeStart: index > 0 && row.depth === 0,
      occurrenceCount: occurrenceCounts.get(row.ds.parser_id) ?? 1,
    }));
  }, [dataStructures]);

  // Load data structures from API
  useEffect(() => {
    void loadDataStructures();
  }, [appId]);

  async function loadDataStructures() {
    if (!appId) return;
    try {
      setLoading(true);
      setError(null);
      const response = await apiService.getOutputParsers(Number.parseInt(appId));
      setDataStructures(response);
      settingsCache.setDataStructures(appId, response);
    } catch (err) {
      setError(err instanceof Error ? err.message : t('dataStructuresPage.loadFailed'));
      console.error('Error loading data structures:', err);
    } finally {
      setLoading(false);
    }
  }

  async function forceReloadDataStructures() {
    if (!appId) return;
    
    try {
      setLoading(true);
      setError(null);
      const response = await apiService.getOutputParsers(Number.parseInt(appId));
      setDataStructures(response);
      // Cache the response
      settingsCache.setDataStructures(appId, response);
    } catch (err) {
      setError(err instanceof Error ? err.message : t('dataStructuresPage.loadFailed'));
      console.error('Error loading data structures:', err);
    } finally {
      setLoading(false);
    }
  }

  async function handleDelete(structure: DataStructure) {
    if (!appId) return;

    const ok = await confirm({
      title: t('servicesManager.confirmDeleteTitle', { entity: t('dataStructuresPage.entity') }),
      message: t('dataStructuresPage.confirmDeleteNamed', { name: structure.name }),
      variant: 'danger',
      confirmLabel: t('dataStructuresPage.actions.delete'),
      cancelLabel: t('cancel'),
    });
    if (!ok) return;

    const result = await mutate(
      () => apiService.deleteOutputParser(Number.parseInt(appId), structure.parser_id),
      {
        loading: t('dataStructuresPage.deleting'),
        success: t('dataStructuresPage.deleted'),
        error: (err) => errorMessage(err, t('dataStructuresPage.deleteFailed')),
      },
    );
    if (result === undefined) return;

    const newDataStructures = dataStructures.filter((ds) => ds.parser_id !== structure.parser_id);
    setDataStructures(newDataStructures);
    settingsCache.setDataStructures(appId, newDataStructures);
    if (usageDetailStructure?.parser_id === structure.parser_id) {
      setUsageDetailStructure(null);
    }
  }

  async function handleCreateStructure() {
    if (!appId) return;
    
    try {
      // Load a blank structure with available parsers list
      const blankStructure = await apiService.getOutputParser(Number.parseInt(appId), 0);
      setEditingStructure(blankStructure);
      setIsModalOpen(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : t('dataStructuresPage.loadParserOptionsFailed'));
      console.error('Error loading blank structure:', err);
    }
  }

  async function handleEditStructure(parserId: number) {
    if (!appId) return;
    
    try {
      const structure = await apiService.getOutputParser(Number.parseInt(appId), parserId);
      setEditingStructure(structure);
      setIsModalOpen(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : t('dataStructuresPage.loadDetailsFailed'));
      console.error('Error loading data structure:', err);
    }
  }

  async function handleSaveStructure(data: any) {
    if (!appId) return;

    const isUpdate = Boolean(editingStructure && editingStructure.parser_id !== 0);

    const result = await mutate(
      () =>
        isUpdate
          ? apiService.updateOutputParser(Number.parseInt(appId), editingStructure.parser_id, data)
          : apiService.createOutputParser(Number.parseInt(appId), data),
      {
        loading: isUpdate ? t('dataStructuresPage.updating') : t('dataStructuresPage.creating'),
        success: isUpdate ? t('dataStructuresPage.updated') : t('dataStructuresPage.created'),
        error: (err) => errorMessage(err, t('dataStructuresPage.saveFailed')),
      },
    );
    if (result === undefined) return;

    settingsCache.invalidateDataStructures(appId);
    try {
      await forceReloadDataStructures();
    } catch (err) {
      console.error('Refetch after save failed:', err);
    }
    setIsModalOpen(false);
    setEditingStructure(null);
  }

  function handleCloseModal() {
    setIsModalOpen(false);
    setEditingStructure(null);
  }

  async function handleExport(parserId: number) {
    if (!appId) return;
    setExportingParserId(parserId);

    try {
      const blob = await apiService.exportOutputParser(Number.parseInt(appId), parserId);

      const parser = dataStructures.find((p) => p.parser_id === parserId);
      const parserName = parser?.name || 'output-parser';
      const sanitizedName = parserName.replaceAll(/[^a-z0-9]/gi, '-').toLowerCase();
      const timestamp = new Date().toISOString().split('T')[0];
      const filename = `output-parser-${sanitizedName}-${timestamp}.json`;

      const url = globalThis.URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      globalThis.URL.revokeObjectURL(url);
      a.remove();
      toast.success(t('dataStructuresPage.exported'));
    } catch (err) {
      toast.error(errorMessage(err, t('dataStructuresPage.exportFailed')));
    } finally {
      setExportingParserId(null);
    }
  }

  async function handleImport(
    file: File,
    conflictMode: ConflictMode,
    newName?: string
  ): Promise<ImportResponse> {
    if (!appId) throw new Error(t('dataStructuresPage.appIdNotFound'));
    
    try {
      const result = await apiService.importOutputParser(
        Number.parseInt(appId),
        file,
        conflictMode,
        newName
      );
      
      if (result.success) {
        setShowImportModal(false);
        toast.success(result.message || t('dataStructuresPage.imported'));
        await forceReloadDataStructures();
      }

      return result;
    } catch (err) {
      toast.error(errorMessage(err, t('dataStructuresPage.importFailed')));
      throw err;
    }
  }

  if (loading) {
    return (
      
      <div className="space-y-6">
        {/* Page Header */}
        <div className="flex items-center justify-between">
          <Title variant="titSecundario" titulo={t('dataStructuresPage.title')} subtitulo={t('dataStructuresPage.subtitle')} />
        </div>

        <LoadingState variant="page" message={t('dataStructuresPage.loading')} />
      </div>

    );
  }

  if (error) {
    return (
      <div className="space-y-6">
        {/* Page Header */}
        <div className="flex items-center justify-between">
          <Title variant="titSecundario" titulo={t('dataStructuresPage.title')} subtitulo={t('dataStructuresPage.subtitle')} />
        </div>

        <Alert type="error" message={error} onDismiss={() => loadDataStructures()} />
      </div>
    );
  }

  return (
    
      <div className="p-6">
        {/* Header */}
        <div className="flex justify-between items-center mb-6">
          <div>
            <Title variant="titSecundario" titulo={t('dataStructuresPage.title')} subtitulo={t('dataStructuresPage.subtitle')} />
          </div>
          {canEdit && (
            <div className="flex gap-2">
              <ButtonApp
                label={t('dataStructuresPage.import')}
                onClick={() => setShowImportModal(true)}
                icon={<Upload className="w-4 h-4" />}
                variant="secondary"
                size="medium"
              />
              <ButtonApp
                label={t('dataStructuresPage.createStructure')}
                onClick={handleCreateStructure}
                icon={<span aria-hidden="true">+</span>}
                variant="primary"
                size="medium"
              />
            </div>
          )}
        </div>
        
        {/* Read-only banner for non-admins */}
        {!canEdit && <ReadOnlyBanner userRole={userRole} minRole={AppRole.ADMINISTRATOR} />}

        {/* Data Structures Table */}
        <Table
          data={treeRows}
          stickyEdgeColumns
          keyExtractor={(structure) => structure.rowKey}
          rowClassName={(structure) => {
            const isSharedHighlight =
              hoveredSharedId !== null &&
              structure.occurrenceCount > 1 &&
              structure.parser_id === hoveredSharedId;
            const bgClass = isSharedHighlight
              ? '!bg-bronze-bg-soft dark:!bg-bronze-bg-dark'
              : structure.depth > 0
                ? 'bg-canvas-alt dark:bg-canvas-alt-dark hover:bg-surface-tint dark:hover:bg-surface-tint-dark'
                : 'hover:bg-surface-tint dark:hover:bg-surface-tint-dark';
            const treeGapClass = structure.isTreeStart
              ? 'border-t-[6px] border-t-surface-hover dark:border-t-canvas-dark'
              : '';
            return `${bgClass} ${treeGapClass}`.trim();
          }}
          columns={[
            {
              header: t('dataStructuresPage.columns.name'),
              render: (structure) => (
                <div
                  className={`flex items-center min-w-0 ${INDENT_CLASSES[Math.min(structure.depth, INDENT_CLASSES.length - 1)]}`}
                  onMouseEnter={
                    structure.occurrenceCount > 1
                      ? () => setHoveredSharedId(structure.parser_id)
                      : undefined
                  }
                  onMouseLeave={
                    structure.occurrenceCount > 1
                      ? () => setHoveredSharedId((prev) => (prev === structure.parser_id ? null : prev))
                      : undefined
                  }
                >
                  {structure.treeHasChildren && (
                    <span
                      aria-hidden="true"
                      className={`absolute left-0 top-0 bottom-0 w-[3.5px] ${TREE_ACCENT_BARS[structure.treeColorIndex % TREE_ACCENT_BARS.length]}`}
                    />
                  )}
                  {structure.depth > 0 && (
                    <span aria-hidden="true" className="mr-1.5 shrink-0 text-fg-tertiary dark:text-fg-tertiary-dark select-none">└</span>
                  )}
                  <BackgroundImage icon={BarChart2} iconSize={17} size={34} className="mr-2 shrink-0"/>
                  {canEdit ? (
                    <button
                      type="button"
                      className="text-sm font-medium text-fg dark:text-fg-dark hover:text-bronze dark:hover:text-bronze-dark transition-colors text-left"
                      onClick={() => void handleEditStructure(structure.parser_id)}
                    >
                      {structure.name}
                    </button>
                  ) : (
                    <span className="text-sm font-medium text-fg dark:text-fg-dark">
                      {structure.name}
                    </span>
                  )}
                  {structure.occurrenceCount > 1 && (
                    <span
                      title={t('dataStructuresPage.tree.sharedTooltip', { count: structure.occurrenceCount })}
                      className="ml-2 inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium bg-bronze-bg text-bronze-strong border border-bronze-border dark:bg-bronze-bg-dark dark:text-bronze-strong-dark dark:border-bronze-border-dark shrink-0 cursor-default"
                    >
                      <Repeat className="w-3 h-3" aria-hidden="true" />
                      {t('dataStructuresPage.tree.sharedBadge', { count: structure.occurrenceCount })}
                    </span>
                  )}
                </div>
              )
            },
            {
              header: t('dataStructuresPage.columns.description'),
              render: (structure) => (
                <div className="text-xs text-fg-secondary dark:text-fg-secondary-dark max-w-xs truncate">
                  {structure.description || t('dataStructuresPage.noDescription')}
                </div>
              ),
              className: 'px-6 py-4'
            },
            {
              header: t('dataStructuresPage.columns.fields'),
              render: (structure) => (
                <Badge variant='success' label={t('dataStructuresPage.fieldCount', { count: structure.field_count })} />
              )
            },
            {
              header: t('dataStructuresPage.columns.usage'),
              className: 'px-6 py-3.5 whitespace-normal min-w-[260px] max-w-md',
              render: (structure) => {
                const hasIncomingUsage =
                  structure.used_by_agents.length > 0 || structure.referenced_by_parsers.length > 0;
                const hasOutgoingRefs = structure.references_parsers.length > 0;

                if (!hasIncomingUsage && !hasOutgoingRefs) {
                  return <Badge variant="default" label={t('dataStructuresPage.usage.notUsed')} />;
                }

                const renderUsageRow = (
                  label: string,
                  items: DataStructureRef[],
                  kind: 'agent' | 'parentStructure' | 'childStructure',
                ) => {
                  const visible = items.slice(0, MAX_INLINE_USAGE_REFS);
                  const hiddenCount = items.length - visible.length;
                  const chipColor = USAGE_CHIP_VARIANTS[kind];
                  const interactiveClass =
                    kind === 'agent'
                      ? USAGE_CHIP_VARIANTS.agentInteractive
                      : kind === 'parentStructure'
                        ? USAGE_CHIP_VARIANTS.parentStructureInteractive
                        : USAGE_CHIP_VARIANTS.childStructureInteractive;
                  const Icon =
                    kind === 'agent' ? Bot : kind === 'parentStructure' ? Layers : CornerDownRight;
                  const iconClass =
                    kind === 'childStructure'
                      ? 'w-3 h-3 shrink-0 text-fg-tertiary dark:text-fg-tertiary-dark'
                      : 'w-3 h-3 shrink-0';

                  return (
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="text-[11px] font-medium text-fg-tertiary dark:text-fg-tertiary-dark shrink-0 min-w-[54px]">
                        {label}
                      </span>
                      {visible.map((item) => {
                        const content = (
                          <>
                            <Icon className={iconClass} aria-hidden="true" />
                            <span className="truncate">{item.name}</span>
                          </>
                        );
                        if (kind === 'agent' && canNavigateAgents && appId) {
                          return (
                            <Link
                              key={`agent-${item.id}`}
                              to={`/apps/${appId}/agents/${item.id}`}
                              title={item.name}
                              className={`${USAGE_CHIP_BASE} ${chipColor} ${interactiveClass}`}
                            >
                              {content}
                            </Link>
                          );
                        }
                        if (kind !== 'agent' && canEdit) {
                          return (
                            <button
                              key={`${kind}-${item.id}`}
                              type="button"
                              title={item.name}
                              onClick={() => void handleEditStructure(item.id)}
                              className={`${USAGE_CHIP_BASE} ${chipColor} ${interactiveClass}`}
                            >
                              {content}
                            </button>
                          );
                        }
                        return (
                          <span
                            key={`${kind}-${item.id}`}
                            title={item.name}
                            className={`${USAGE_CHIP_BASE} ${chipColor}`}
                          >
                            {content}
                          </span>
                        );
                      })}
                      {hiddenCount > 0 && (
                        <button
                          type="button"
                          onClick={() => setUsageDetailStructure(structure)}
                          className="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-medium bg-surface-hover text-fg-secondary border border-line hover:bg-surface-ash dark:bg-surface-hover-dark dark:text-fg-secondary-dark dark:border-line-dark transition-colors"
                          aria-label={`${t('dataStructuresPage.usage.viewDetails')}: ${structure.name}`}
                        >
                          {t('dataStructuresPage.usage.moreCount', { count: hiddenCount })}
                        </button>
                      )}
                    </div>
                  );
                };

                return (
                  <div className="flex flex-col gap-1.5 items-start">
                    {!hasIncomingUsage && (
                      <Badge variant="default" label={t('dataStructuresPage.usage.notUsed')} />
                    )}
                    {structure.used_by_agents.length > 0 &&
                      renderUsageRow(
                        t('dataStructuresPage.usage.agentsLabel'),
                        structure.used_by_agents,
                        'agent',
                      )}
                    {structure.referenced_by_parsers.length > 0 &&
                      renderUsageRow(
                        t('dataStructuresPage.usage.usedInLabel'),
                        structure.referenced_by_parsers,
                        'parentStructure',
                      )}
                    {structure.references_parsers.length > 0 &&
                      renderUsageRow(
                        t('dataStructuresPage.usage.usesLabel'),
                        structure.references_parsers,
                        'childStructure',
                      )}
                  </div>
                );
              },
            },
            {
              header: t('dataStructuresPage.columns.created'),
              render: (structure) => structure.created_at ? formatYmd(structure.created_at) : t('dataStructuresPage.notAvailable'),
              className: 'px-6 py-4 whitespace-nowrap text-xs text-fg-secondary dark:text-fg-secondary-dark'
            },
            {
              header: t('dataStructuresPage.columns.actions'),
              sticky: 'right',
              render: (structure) => (
                canEdit ? (
                  <ActionDropdown
                    actions={[
                      {
                        label: t('dataStructuresPage.actions.usedBy'),
                        onClick: () => setUsageDetailStructure(structure),
                        icon: <Users className="w-4 h-4" />,
                      },
                      {
                        label: exportingParserId === structure.parser_id ? t('dataStructuresPage.exporting') : t('dataStructuresPage.export'),
                        onClick: () => { void handleExport(structure.parser_id); },
                        icon: exportingParserId === structure.parser_id ? <Spinner size="sm" tone="current" /> : <ArrowDownToLine className="w-4 h-4" />,
                        variant: 'primary' as const,
                        disabled: exportingParserId === structure.parser_id
                      },
                      {
                        label: t('dataStructuresPage.actions.edit'),
                        onClick: () => { void handleEditStructure(structure.parser_id); },
                        icon: <Pencil className="w-4 h-4" />,
                        variant: 'primary'
                      },
                      {
                        label: t('dataStructuresPage.actions.delete'),
                        onClick: () => { void handleDelete(structure); },
                        icon: <Trash2 className="w-4 h-4" />,
                        variant: 'danger'
                      }
                    ]}
                    size="sm"
                    triggerAriaLabel={t('dataStructuresPage.actions.menuForStructure', { name: structure.name })}
                  />
                ) : (
                  <span className="text-fg-secondary dark:text-fg-secondary-dark text-sm">{t('dataStructuresPage.viewOnly')}</span>
                )
              )
            }
          ]}
          emptyIcon={<BackgroundImage icon={BarChart2} size={64} iconSize={32} />}
          emptyMessage={t('dataStructuresPage.empty.title')}
          emptySubMessage={t('dataStructuresPage.empty.subtitle')}
          loading={loading}
        />

        {!loading && dataStructures.length === 0 && (
          <div className="text-center py-6">
            <ButtonApp
              label={t('dataStructuresPage.createFirstStructure')}
              onClick={handleCreateStructure}
              variant="primary"
              size="medium"
            />
          </div>
        )}

        {/* Info Boxes */}
        <div className="mt-6 space-y-4">
          {/* Main Info */}
          <Alert
            type="info"
            title={t('dataStructuresPage.about.title')}
            message={t('dataStructuresPage.about.message')}
          />

          {/* Examples */}
          <Alert
            type="info"
            title={t('dataStructuresPage.useCases.title')}
            message={(
              <ul className="list-disc list-inside space-y-1">
                <li><strong>{t('dataStructuresPage.useCases.documentAnalysis')}:</strong> {t('dataStructuresPage.useCases.documentAnalysisHelp')}</li>
                <li><strong>{t('dataStructuresPage.useCases.agentResponses')}:</strong> {t('dataStructuresPage.useCases.agentResponsesHelp')}</li>
                <li><strong>{t('dataStructuresPage.useCases.dataValidation')}:</strong> {t('dataStructuresPage.useCases.dataValidationHelp')}</li>
                <li><strong>{t('dataStructuresPage.useCases.apiIntegration')}:</strong> {t('dataStructuresPage.useCases.apiIntegrationHelp')}</li>
                <li><strong>{t('dataStructuresPage.useCases.complexObjects')}:</strong> {t('dataStructuresPage.useCases.complexObjectsHelp')}</li>
              </ul>
            )}
          />
        </div>

        {/* Usage details side panel */}
        {usageDetailStructure && (
          <div className="fixed inset-x-0 bottom-0 top-14 z-30 !mt-0">
            <SidePanel
              open
              side="right"
              onClose={() => setUsageDetailStructure(null)}
              title={t('dataStructuresPage.title')}
              headerActions={
                <Badge variant="default" label={t('dataStructuresPage.usage.panelBadge')} />
              }
              widthClassName="w-[540px] max-w-full"
            >
              <div className="px-2 py-2 space-y-4">
                <div>
                  <h3 className="font-display text-lg font-medium text-fg dark:text-fg-dark">
                    {usageDetailStructure.name}
                  </h3>
                  <p className="mt-1 text-xs text-fg-secondary dark:text-fg-secondary-dark">
                    {t('dataStructuresPage.usage.panelSubtitle', { name: usageDetailStructure.name })}
                  </p>
                </div>

                {(
                  [
                    {
                      key: 'agents',
                      title: t('dataStructuresPage.usage.usedByAgents', {
                        count: usageDetailStructure.used_by_agents.length,
                      }),
                      items: usageDetailStructure.used_by_agents,
                      kind: 'agent' as const,
                    },
                    {
                      key: 'parents',
                      title: t('dataStructuresPage.usage.usedByStructures', {
                        count: usageDetailStructure.referenced_by_parsers.length,
                      }),
                      items: usageDetailStructure.referenced_by_parsers,
                      kind: 'parentStructure' as const,
                    },
                    {
                      key: 'children',
                      title: t('dataStructuresPage.usage.usesStructures', {
                        count: usageDetailStructure.references_parsers.length,
                      }),
                      items: usageDetailStructure.references_parsers,
                      kind: 'childStructure' as const,
                    },
                  ] as const
                )
                  .filter((section) => section.items.length > 0)
                  .map((section) => {
                    const Icon =
                      section.kind === 'agent'
                        ? Bot
                        : section.kind === 'parentStructure'
                          ? Layers
                          : CornerDownRight;
                    return (
                      <div
                        key={section.key}
                        className="rounded-xl border border-line dark:border-line-dark bg-surface dark:bg-surface-dark p-4"
                      >
                        <h4 className="font-display text-[15px] font-medium text-fg dark:text-fg-dark mb-3 flex items-center gap-2">
                          <Icon className="w-4 h-4 text-fg-tertiary dark:text-fg-tertiary-dark" aria-hidden="true" />
                          <span>{section.title}</span>
                        </h4>
                        <ul className="space-y-2">
                          {section.items.map((item) => {
                            if (section.kind === 'agent' && canNavigateAgents && appId) {
                              return (
                                <li key={`panel-agent-${item.id}`}>
                                  <Link
                                    to={`/apps/${appId}/agents/${item.id}`}
                                    className="flex items-center justify-between gap-2 p-2.5 rounded-lg border border-line dark:border-line-dark hover:bg-surface-hover dark:hover:bg-surface-hover-dark transition-colors text-sm font-medium text-fg dark:text-fg-dark"
                                  >
                                    <span className="truncate">{item.name}</span>
                                    <ArrowUpRight className="w-4 h-4 shrink-0 text-fg-tertiary dark:text-fg-tertiary-dark" aria-hidden="true" />
                                  </Link>
                                </li>
                              );
                            }
                            if (section.kind !== 'agent' && canEdit) {
                              return (
                                <li key={`panel-${section.key}-${item.id}`}>
                                  <button
                                    type="button"
                                    onClick={() => {
                                      setUsageDetailStructure(null);
                                      void handleEditStructure(item.id);
                                    }}
                                    className="w-full flex items-center justify-between gap-2 p-2.5 rounded-lg border border-line dark:border-line-dark hover:bg-surface-hover dark:hover:bg-surface-hover-dark transition-colors text-sm font-medium text-fg dark:text-fg-dark text-left"
                                  >
                                    <span className="truncate">{item.name}</span>
                                    <Pencil className="w-3.5 h-3.5 shrink-0 text-fg-tertiary dark:text-fg-tertiary-dark" aria-hidden="true" />
                                  </button>
                                </li>
                              );
                            }
                            return (
                              <li
                                key={`panel-${section.key}-${item.id}`}
                                className="p-2.5 rounded-lg border border-line dark:border-line-dark text-sm font-medium text-fg dark:text-fg-dark truncate"
                              >
                                {item.name}
                              </li>
                            );
                          })}
                        </ul>
                      </div>
                    );
                  })}
                {usageDetailStructure.used_by_agents.length === 0 &&
                  usageDetailStructure.referenced_by_parsers.length === 0 &&
                  usageDetailStructure.references_parsers.length === 0 && (
                    <div className="rounded-xl border border-line dark:border-line-dark bg-surface dark:bg-surface-dark p-4">
                      <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">
                        {t('dataStructuresPage.usage.notUsed')}
                      </p>
                    </div>
                  )}
              </div>
            </SidePanel>
          </div>
        )}

        {/* Create/Edit Modal */}
        <Modal
          isOpen={isModalOpen}
          onClose={handleCloseModal}
          title={editingStructure ? t('dataStructuresPage.editTitle') : t('dataStructuresPage.createTitle')}
          size="xlarge"
        >
          <DataStructureForm
            dataStructure={editingStructure}
            onSubmit={handleSaveStructure}
            onCancel={handleCloseModal}
          />
        </Modal>

        {/* Import Modal */}
        <ImportModal
          isOpen={showImportModal}
          onClose={() => setShowImportModal(false)}
          onImport={handleImport}
          componentType="output_parser"
          componentLabel={t('dataStructuresPage.componentLabel')}
        />
      </div>
    
  );
}

export default DataStructuresPage; 