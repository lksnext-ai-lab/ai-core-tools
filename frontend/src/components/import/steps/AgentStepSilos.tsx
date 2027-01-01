import { useTranslation } from 'react-i18next';
import type { AgentSiloPreview } from '../../../types/import';
import { appSiloNames, fileSiloNames, siloImportState, type SiloImportState } from '../../../utils/agentImportSilos';
import Alert from '../../ui/Alert';
import { Badge, type BadgeVariant } from '../../ui/Badge';
import { FormCheckbox, FormSelect } from '../../ui/FormField';

export interface AgentStepSilosProps {
  /** Every silo of the file, in order. */
  readonly silos: readonly AgentSiloPreview[];
  readonly importBundled: boolean;
  readonly onImportBundledChange: (value: boolean) => void;
  /** Silo of this App chosen for a missing silo, by its position in the file. */
  readonly selection: Readonly<Record<number, number>>;
  readonly onSelectionChange: (index: number, siloId: number | null) => void;
  readonly appSilos: ReadonlyArray<{ readonly silo_id: number; readonly name: string }>;
  readonly appSilosFailed: boolean;
}

const STATE_BADGES: Record<SiloImportState, BadgeVariant> = { bundled: 'info', found: 'success', missing: 'warning' };

/** The silos of an agent export file: what happens to each, and a replacement for the missing ones. */
function AgentStepSilos({
  silos,
  importBundled,
  onImportBundledChange,
  selection,
  onSelectionChange,
  appSilos,
  appSilosFailed,
}: AgentStepSilosProps) {
  const { t } = useTranslation('common');
  const anyBundled = silos.some((silo) => silo.bundled);
  const anyMissing = silos.some((silo) => siloImportState(silo, importBundled) === 'missing');
  const fileNames = fileSiloNames(silos);
  const appNames = appSiloNames(appSilos);

  return (
    <div className="space-y-3">
      {anyBundled && (
        <FormCheckbox
          id="import-bundled-silo"
          label={t('importModal.agentDependencies.importBundledSilos')}
          checked={importBundled}
          onChange={(e) => onImportBundledChange(e.target.checked)}
        />
      )}

      {anyMissing && appSilosFailed && (
        <Alert type="error" message={t('importModal.agentDependencies.silosLoadFailed')} />
      )}

      <ul className="space-y-3">
        {silos.map((silo) => {
          const state = siloImportState(silo, importBundled);
          const nameId = `import-silo-${silo.index}-name`;
          const name = fileNames.get(silo.index) ?? silo.name;
          const warnings = state === 'bundled' ? silo.dependencies.flatMap((item) => item.warnings) : [];
          return (
            <li key={silo.index} className="space-y-1 border-t border-line pt-3 dark:border-line-dark">
              <div className="flex flex-wrap items-center gap-2">
                <span
                  id={nameId}
                  className="text-sm font-medium text-fg [overflow-wrap:anywhere] dark:text-fg-dark"
                >
                  {name}
                </span>
                <Badge label={t(`importModal.agentDependencies.siloState.${state}`)} variant={STATE_BADGES[state]} />
              </div>

              {state === 'bundled' &&
                silo.dependencies
                  .filter((item) => item.bundled)
                  .map((item) => (
                    <p key={item.component_type} className="text-xs text-fg-secondary dark:text-fg-secondary-dark">
                      {t(
                        item.component_type === 'embedding_service'
                          ? 'importModal.agentDependencies.includesEmbeddingService'
                          : 'importModal.agentDependencies.includesOutputParser',
                        { name: item.component_name },
                      )}
                    </p>
                  ))}

              {warnings.length > 0 && (
                <Alert
                  type="warning"
                  polite
                  message={<ul className="list-disc list-inside">{warnings.map((w) => <li key={w}>{w}</li>)}</ul>}
                />
              )}

              {state === 'missing' && (
                <FormSelect
                  id={`import-silo-${silo.index}-select`}
                  label={t('importModal.agentDependencies.replaceSilo', { name })}
                  value={selection[silo.index] ?? ''}
                  onChange={(e) =>
                    onSelectionChange(silo.index, e.target.value ? Number(e.target.value) : null)
                  }
                  options={[
                    { value: '', label: t('importModal.agentDependencies.withoutSilo') },
                    ...appSilos.map((option) => ({ value: option.silo_id, label: appNames.get(option.silo_id) ?? option.name })),
                  ]}
                />
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

export default AgentStepSilos;
