import type { AgentSiloPreview } from '../types/import';
import { distinctSiloNames } from './siloNames';

/** What the import does with a silo of the file, unless the user picks another one for a missing silo. */
export type SiloImportState = 'bundled' | 'found' | 'missing';

export function siloImportState(silo: AgentSiloPreview, importBundled: boolean): SiloImportState {
  if (silo.bundled && importBundled) return 'bundled';
  return silo.resolved_id == null ? 'missing' : 'found';
}

/** The `silo_selection` to send: the choices made for silos that are still missing. */
export function siloSelectionPayload(
  silos: readonly AgentSiloPreview[],
  importBundled: boolean,
  selection: Readonly<Record<number, number>>,
): Array<{ index: number; siloId: number }> {
  return silos
    .filter((silo) => siloImportState(silo, importBundled) === 'missing' && selection[silo.index])
    .map((silo) => ({ index: silo.index, siloId: selection[silo.index] }));
}

/** Names of the silos of the file by their `index`; those sharing a name get their position, `Docs (#2)`. */
export function fileSiloNames(silos: readonly AgentSiloPreview[]): Map<number, string> {
  const byPosition = distinctSiloNames(silos.map((silo) => ({ id: silo.index + 1, name: silo.name })));
  return new Map([...byPosition].map(([position, name]) => [position - 1, name]));
}

/** Names of the silos of the App by id, told apart when they repeat. */
export function appSiloNames(silos: ReadonlyArray<{ readonly silo_id: number; readonly name: string }>) {
  return distinctSiloNames(silos.map((silo) => ({ id: silo.silo_id, name: silo.name })));
}
