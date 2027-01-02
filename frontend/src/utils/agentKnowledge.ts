import { ApiError, type AgentAttachedSilo, type AgentSiloSetting } from '../services/api';
import type { AgentSiloItem } from '../components/forms/AgentSilosCard';
import type { RagFixedFilter } from '../components/forms/RagConfigSection';
import type { SearchFilterMetadataField } from '../components/playground/SearchFilters';
import { distinctSiloNames } from './siloNames';

/** The declared metadata fields of several silos, by name; the first silo that declares a name wins. */
export function mergeMetadataFields(
  lists: ReadonlyArray<readonly SearchFilterMetadataField[] | null | undefined>,
): SearchFilterMetadataField[] {
  const byName = new Map<string, SearchFilterMetadataField>();
  for (const field of lists.flatMap((list) => list ?? [])) {
    if (!byName.has(field.name)) byName.set(field.name, field);
  }
  return [...byName.values()];
}

/** Server errors of an agent save that belong to a section of the Knowledge tab. */
export interface KnowledgeErrors {
  readonly silos?: string;
  readonly filters?: string;
  readonly chatFilters?: string;
}

// The backend starts its message (or the location of a 422 item) with the name of the field it rejects.
const FIELD_SECTIONS: ReadonlyArray<readonly [string, keyof KnowledgeErrors]> = [
  ['silo_ids', 'silos'],
  ['silo_settings', 'silos'],
  ['rag_fixed_filters', 'filters'],
  ['exposed_chat_filters', 'chatFilters'],
];

function validationItemText(item: unknown): string {
  if (!item || typeof item !== 'object') return '';
  const { loc, msg } = item as { loc?: unknown; msg?: unknown };
  return Array.isArray(loc) && typeof msg === 'string' ? `${String(loc[1] ?? '')}: ${msg}` : '';
}

/** The Knowledge tab errors in a failed save, or null when the failure is about something else. */
export function knowledgeErrorsFrom(err: unknown): KnowledgeErrors | null {
  if (!(err instanceof ApiError) || (err.status !== 400 && err.status !== 422)) return null;
  const texts = Array.isArray(err.detail) ? err.detail.map(validationItemText) : [err.message];
  const errors: { -readonly [K in keyof KnowledgeErrors]: string } = {};
  for (const text of texts) {
    const section = FIELD_SECTIONS.find(([field]) => text.startsWith(field))?.[1];
    if (section && !errors[section]) errors[section] = text;
  }
  return Object.keys(errors).length > 0 ? errors : null;
}

const hasNoValue = (value: unknown): boolean =>
  Array.isArray(value) ? value.length === 0 : String(value ?? '').trim() === '';

const toClause = ({ field, op, value }: RagFixedFilter): RagFixedFilter => ({ field, op, value });

/** A row just added and left empty: it is not a filter yet. */
const isUntouchedRow = (filter: RagFixedFilter): boolean => !!filter._blank && hasNoValue(filter.value);

/** Rows of the fixed-filter editor that make a filter, without the editor-only keys. */
export function completeFilters(filters: readonly RagFixedFilter[]): RagFixedFilter[] {
  return filters.filter((f) => f.field && !hasNoValue(f.value)).map(toClause);
}

/** Whether the editor holds something other than the stored filters. */
export function filtersDiffer(filters: readonly RagFixedFilter[], stored: readonly RagFixedFilter[]): boolean {
  const text = (list: readonly RagFixedFilter[]) => JSON.stringify(list.map(toClause));
  return text(filters.filter((f) => !isUntouchedRow(f))) !== text(stored);
}

/**
 * Positions of the rows that block a save: without field or value, so saving would drop them without saying so.
 * A new row left empty is ignored, and a stored row that was not touched goes back as it is.
 */
export function incompleteFilterRows(
  filters: readonly RagFixedFilter[],
  stored: readonly RagFixedFilter[],
): number[] {
  const untouched = (filter: RagFixedFilter) =>
    stored.some(
      (saved) =>
        !!saved._key && saved._key === filter._key &&
        JSON.stringify(toClause(saved)) === JSON.stringify(toClause(filter)),
    );
  return filters.flatMap((filter, index) =>
    (filter.field && !hasNoValue(filter.value)) || isUntouchedRow(filter) || untouched(filter) ? [] : [index],
  );
}

/** The editor rows as they are saved, once none is incomplete. */
export function filtersToSave(filters: readonly RagFixedFilter[]): RagFixedFilter[] {
  return filters.filter((f) => !isUntouchedRow(f)).map(toClause);
}

/** Names of the saved silos of an agent and of the silos of its App, told apart when they repeat. */
export function siloDisplayNames(
  attached: readonly AgentAttachedSilo[],
  options: ReadonlyArray<{ silo_id: number; name: string }>,
): Map<number, string> {
  return distinctSiloNames([...attached, ...options].map((silo) => ({ id: silo.silo_id, name: silo.name })));
}

/** The attached silos in order, as the form shows and saves them. "Get files" is on unless turned off, "save files" off. */
export function describeSilos(
  siloIds: readonly number[],
  getFiles: Readonly<Record<number, boolean>>,
  saveFiles: Readonly<Record<number, boolean>>,
  attached: readonly AgentAttachedSilo[],
  options: ReadonlyArray<{ silo_id: number; name: string; has_repository?: boolean }>,
): AgentSiloItem[] {
  const names = siloDisplayNames(attached, options);
  return siloIds.map((siloId) => {
    const saved = attached.find((silo) => silo.silo_id === siloId);
    const option = options.find((silo) => silo.silo_id === siloId);
    return {
      siloId,
      name: names.get(siloId) || `#${siloId}`,
      hasRepository: saved?.has_repository ?? option?.has_repository ?? false,
      canGetFiles: getFiles[siloId] ?? true,
      canSaveFiles: saveFiles[siloId] ?? false,
    };
  });
}

/** The knowledge fields of an agent save. A field left out keeps its value on the server. */
export interface KnowledgePayload {
  readonly silo_ids?: number[];
  readonly silo_settings?: AgentSiloSetting[];
  readonly rag_fixed_filters?: RagFixedFilter[];
}

export interface KnowledgeEdit {
  /** The attached silos, as the form shows them. */
  readonly silos: readonly AgentSiloItem[];
  /** Silos attached in the form since it was loaded, also one removed and added again. */
  readonly addedSiloIds: readonly number[];
  /** Rows of the fixed-filter editor. */
  readonly filters: readonly RagFixedFilter[];
  /** What the agent had when the form was loaded. */
  readonly loadedSiloIds: readonly number[];
  readonly loadedSilos: readonly AgentAttachedSilo[];
  readonly storedFilters: readonly RagFixedFilter[];
  /**
   * Silos whose switches were used in the form, given only after a save failed: its response may have been lost,
   * so what was loaded no longer says what the server has.
   */
  readonly unconfirmed?: { readonly getFiles: readonly number[]; readonly saveFiles: readonly number[] };
}

/**
 * A new agent sends everything. An existing one sends only what was changed in the form: it may be older than
 * what the server has now, and must not undo it.
 */
export function knowledgePayload(isNew: boolean, edit: KnowledgeEdit): KnowledgePayload {
  const siloIds = edit.silos.map((silo) => silo.siloId);
  // Without silos the editor is not saved: the stored filters may be what restricts access.
  // After a failed save, filters put back as they were loaded may not be what the server has.
  const filtersChanged = siloIds.length > 0 && (
    filtersDiffer(edit.filters, edit.storedFilters) || (!!edit.unconfirmed && edit.filters !== edit.storedFilters)
  );
  const filters = filtersChanged ? filtersToSave(edit.filters) : edit.storedFilters.map(toClause);
  const listChanged =
    siloIds.length !== edit.loadedSiloIds.length || siloIds.some((id, index) => id !== edit.loadedSiloIds[index]);
  // The server refuses changed filters that come without the silos. A silo added before a failed save may be
  // attached on the server although the list looks as it was loaded.
  const sendSilos = listChanged || filtersChanged || (!!edit.unconfirmed && edit.addedSiloIds.length > 0);
  const settings = edit.silos.filter((silo) => silo.hasRepository).flatMap((silo): AgentSiloSetting[] => {
    const loaded = edit.loadedSilos.find((saved) => saved.silo_id === silo.siloId);
    // A silo removed and added again keeps its stored row on the server: send both settings as the form shows them.
    const attachedInForm = isNew || edit.addedSiloIds.includes(silo.siloId);
    // After a failed save a switch that was used goes again, and only that one: its value is the user's choice.
    const usedGet = !!edit.unconfirmed?.getFiles.includes(silo.siloId);
    const usedSave = !!edit.unconfirmed?.saveFiles.includes(silo.siloId);
    const sendGet = attachedInForm || loaded?.can_get_files !== silo.canGetFiles || usedGet
      // Sending the list attaches again a silo that someone detached meanwhile, with the setting on.
      || (sendSilos && !silo.canGetFiles);
    // Write access: only what was set in this form, never a loaded value that may have been turned off meanwhile.
    const sendSave = attachedInForm || (loaded?.can_save_files ?? false) !== silo.canSaveFiles
      || usedSave;
    if (!sendGet && !sendSave) return [];
    return [{
      silo_id: silo.siloId,
      ...(sendGet && { can_get_files: silo.canGetFiles }),
      ...(sendSave && { can_save_files: silo.canSaveFiles }),
    }];
  });

  if (isNew) return { silo_ids: siloIds, silo_settings: settings, rag_fixed_filters: filters };

  return {
    ...(sendSilos && { silo_ids: siloIds }),
    ...(settings.length > 0 && { silo_settings: settings }),
    ...(filtersChanged && { rag_fixed_filters: filters }),
  };
}
