import { useTranslation } from 'react-i18next';
import Alert from '../ui/Alert';
import { Badge } from '../ui/Badge';
import { FormCheckbox } from '../ui/FormField';
import type { A2ACardSkill } from '../../types/a2aConnection';

export interface A2ASkillPickerProps {
  readonly skills: readonly A2ACardSkill[];
  readonly selectedIds: readonly string[];
  readonly onToggle: (skillId: string) => void;
  /** Selected skills that the new card no longer has (removed from the selection). */
  readonly droppedCount: number;
}

/** Optional subset of the remote skills to describe to the model (none selected = all). */
export function A2ASkillPicker({ skills, selectedIds, onToggle, droppedCount }: Readonly<A2ASkillPickerProps>) {
  const { t } = useTranslation('common');
  const p = 'a2aConnectionForm.preview';
  return (
    <fieldset className="space-y-2">
      <legend className="text-sm font-medium text-fg dark:text-fg-dark">{t(`${p}.skills`)}</legend>
      {droppedCount > 0 && (
        <Alert type="info" polite message={t('a2aConnectionForm.skillsDropped', { count: droppedCount })} />
      )}
      {skills.length === 0 ? (
        <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">{t(`${p}.noSkills`)}</p>
      ) : (
        <>
          <p className="text-xs text-fg-secondary dark:text-fg-secondary-dark">{t(`${p}.skillsHelp`)}</p>
          <ul className="space-y-2">
            {skills.map((skill, index) => (
              <li key={`skill-${index}`} className="rounded-md border border-line dark:border-line-dark p-2">
                {/* Ids come from the position, never from the remote skill id. */}
                <FormCheckbox
                  id={`a2a-skill-${index}`}
                  label={skill.name || skill.id}
                  checked={selectedIds.includes(skill.id)}
                  onChange={() => onToggle(skill.id)}
                  helpText={skill.description || undefined}
                />
                <div className="mt-1 ml-6 text-xs text-fg-secondary dark:text-fg-secondary-dark space-y-1">
                  <div>
                    {t(`${p}.skillId`)}: <code>{skill.id}</code>
                  </div>
                  {skill.tags.length > 0 && (
                    <ul className="flex flex-wrap gap-1" aria-label={t(`${p}.tags`)}>
                      {skill.tags.map((tag, tagIndex) => (
                        <li key={`tag-${tagIndex}`}>
                          <Badge label={tag} variant="default" />
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              </li>
            ))}
          </ul>
        </>
      )}
    </fieldset>
  );
}

export default A2ASkillPicker;
