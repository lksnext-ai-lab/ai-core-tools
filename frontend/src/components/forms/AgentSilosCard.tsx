import { useEffect, useRef, useState } from 'react';
import { ArrowDown, ArrowUp, Database, Trash2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import ButtonApp from '../ui/ButtonApp';
import CardApp from '../ui/CardApp';
import { FormCheckbox, FormSelect } from '../ui/FormField';

export interface AgentSiloItem {
  readonly siloId: number;
  readonly name: string;
  readonly hasRepository: boolean;
  readonly canGetFiles: boolean;
  readonly canSaveFiles: boolean;
}

export interface AgentSilosCardProps {
  /** Attached silos, in order. */
  readonly silos: readonly AgentSiloItem[];
  /** Silos of the App that are not attached yet. */
  readonly available: ReadonlyArray<{ readonly silo_id: number; readonly name: string }>;
  readonly onAdd: (siloId: number) => void;
  readonly onRemove: (siloId: number) => void;
  readonly onMove: (siloId: number, offset: -1 | 1) => void;
  readonly onCanGetFilesChange: (siloId: number, value: boolean) => void;
  readonly onCanSaveFilesChange: (siloId: number, value: boolean) => void;
  /** Server message of a save rejected because of the silos. */
  readonly error?: string;
}

export const AGENT_SILOS_ERROR_ID = 'agent-silos-error';
const ADD_SELECT_ID = 'agent-silo-add';
const SAVE_WARNING_ID = 'agent-silos-save-files-warning';

type SiloAction = 'up' | 'down' | 'remove';

/** The ordered list of the silos of an agent: add, remove, reorder and the per-silo tools. */
function AgentSilosCard({
  silos,
  available,
  onAdd,
  onRemove,
  onMove,
  onCanGetFilesChange,
  onCanSaveFilesChange,
  error,
}: AgentSilosCardProps) {
  const { t } = useTranslation('common');
  const [choice, setChoice] = useState('');
  const [announcement, setAnnouncement] = useState('');
  /** Control to focus once the list has re-rendered: `add` or `<siloId>:<action>`. */
  const [pendingFocus, setPendingFocus] = useState<string | null>(null);
  const buttons = useRef(new Map<string, HTMLButtonElement>());
  const hasRepositorySilo = silos.some((silo) => silo.hasRepository);

  useEffect(() => {
    if (!pendingFocus) return;
    const target = pendingFocus === 'add' ? document.getElementById(ADD_SELECT_ID) : buttons.current.get(pendingFocus);
    target?.focus();
    setPendingFocus(null);
  }, [pendingFocus, silos]);

  const buttonRef = (siloId: number, action: SiloAction) => (element: HTMLButtonElement | null) => {
    if (element) buttons.current.set(`${siloId}:${action}`, element);
    else buttons.current.delete(`${siloId}:${action}`);
  };

  const add = () => {
    const silo = available.find((option) => String(option.silo_id) === choice);
    if (!silo) return;
    setChoice('');
    setAnnouncement(
      t('agentFormPage.knowledge.added', { name: silo.name, position: silos.length + 1, total: silos.length + 1 }),
    );
    // The button is disabled again: go back to the select, or to the new silo when there is nothing left to add.
    setPendingFocus(available.length > 1 ? 'add' : `${silo.silo_id}:remove`);
    onAdd(silo.silo_id);
  };

  const remove = (index: number) => {
    const silo = silos[index];
    const neighbour = silos[index + 1] ?? silos[index - 1];
    setAnnouncement(t('agentFormPage.knowledge.removed', { name: silo.name }));
    setPendingFocus(neighbour ? `${neighbour.siloId}:remove` : 'add');
    onRemove(silo.siloId);
  };

  const move = (index: number, offset: -1 | 1) => {
    const silo = silos[index];
    const target = index + offset;
    setAnnouncement(
      t('agentFormPage.knowledge.moved', { name: silo.name, position: target + 1, total: silos.length }),
    );
    // At either end the button used becomes disabled: keep the focus on the same silo.
    let action: SiloAction = offset < 0 ? 'up' : 'down';
    if (target === 0) action = 'down';
    else if (target === silos.length - 1) action = 'up';
    setPendingFocus(`${silo.siloId}:${action}`);
    onMove(silo.siloId, offset);
  };

  return (
    <CardApp
      icon={Database}
      titulo={t('agentFormPage.knowledge.title')}
      subtitulo={t('agentFormPage.knowledge.help')}
    >
      <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
        <FormSelect
          id={ADD_SELECT_ID}
          label={t('agentFormPage.knowledge.addLabel')}
          className="min-w-0 flex-1"
          value={choice}
          onChange={(e) => setChoice(e.target.value)}
          disabled={available.length === 0}
          ariaDescribedBy={error ? AGENT_SILOS_ERROR_ID : undefined}
          ariaInvalid={!!error}
          options={[
            { value: '', label: t('agentFormPage.knowledge.selectSilo') },
            ...available.map((silo) => ({ value: silo.silo_id, label: silo.name })),
          ]}
        />
        <ButtonApp
          label={t('agentFormPage.knowledge.add')}
          variant="secondary"
          size="control"
          onClick={add}
          disabled={!choice}
        />
      </div>

      {error && (
        <p id={AGENT_SILOS_ERROR_ID} tabIndex={-1} className="mt-2 text-sm text-error dark:text-error-dark">
          {error}
        </p>
      )}

      <p role="status" aria-live="polite" className="sr-only">{announcement}</p>

      {/* Once for the card, before the switches it describes. Not a help text: a warning needs more contrast. */}
      {hasRepositorySilo && (
        <p id={SAVE_WARNING_ID} className="mt-4 text-xs text-bronze dark:text-bronze-dark">
          {t('agentFormPage.knowledge.saveFilesWarning')}
        </p>
      )}

      {silos.length === 0 ? (
        <p className="mt-4 text-sm text-fg-secondary dark:text-fg-secondary-dark">
          {t('agentFormPage.knowledge.empty')}
        </p>
      ) : (
        <ol id="agent-silos-list" className={`${hasRepositorySilo ? 'mt-2' : 'mt-4'} space-y-2`}>
          {silos.map((silo, index) => {
            const nameId = `agent-silo-${silo.siloId}-name`;
            return (
              <li
                key={silo.siloId}
                className="rounded-lg border border-line bg-surface p-3 dark:border-line-dark dark:bg-surface-dark"
              >
                <div role="group" aria-labelledby={nameId}>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="min-w-0 text-sm font-medium text-fg [overflow-wrap:anywhere] dark:text-fg-dark">
                      <span aria-hidden="true" className="mr-2 tabular-nums text-fg-secondary dark:text-fg-secondary-dark">
                        {index + 1}.
                      </span>
                      <span id={nameId}>{silo.name}</span>
                    </span>
                    <span className="ml-auto flex shrink-0 gap-1">
                      <ButtonApp
                        ref={buttonRef(silo.siloId, 'up')}
                        label=""
                        ariaLabel={t('agentFormPage.middlewares.moveUp', { name: silo.name })}
                        icon={<ArrowUp className="h-4 w-4" aria-hidden="true" />}
                        variant="muted"
                        size="compact"
                        disabled={index === 0}
                        onClick={() => move(index, -1)}
                      />
                      <ButtonApp
                        ref={buttonRef(silo.siloId, 'down')}
                        label=""
                        ariaLabel={t('agentFormPage.middlewares.moveDown', { name: silo.name })}
                        icon={<ArrowDown className="h-4 w-4" aria-hidden="true" />}
                        variant="muted"
                        size="compact"
                        disabled={index === silos.length - 1}
                        onClick={() => move(index, 1)}
                      />
                      <ButtonApp
                        ref={buttonRef(silo.siloId, 'remove')}
                        label=""
                        ariaLabel={t('agentFormPage.knowledge.remove', { name: silo.name })}
                        icon={<Trash2 className="h-4 w-4" aria-hidden="true" />}
                        variant="danger"
                        size="compact"
                        onClick={() => remove(index)}
                      />
                    </span>
                  </div>

                  {silo.hasRepository && (
                    <div className="mt-2 space-y-2">
                      <FormCheckbox
                        variant="toggle"
                        id={`agent-silo-${silo.siloId}-get-files`}
                        label={t('agentFormPage.knowledge.getFiles')}
                        checked={silo.canGetFiles}
                        ariaLabelledBy={nameId}
                        onChange={(e) => onCanGetFilesChange(silo.siloId, e.target.checked)}
                      />
                      <FormCheckbox
                        variant="toggle"
                        id={`agent-silo-${silo.siloId}-save-files`}
                        label={t('agentFormPage.knowledge.saveFiles')}
                        checked={silo.canSaveFiles}
                        ariaLabelledBy={nameId}
                        ariaDescribedBy={SAVE_WARNING_ID}
                        onChange={(e) => onCanSaveFilesChange(silo.siloId, e.target.checked)}
                      />
                    </div>
                  )}
                </div>
              </li>
            );
          })}
        </ol>
      )}
    </CardApp>
  );
}

export default AgentSilosCard;
