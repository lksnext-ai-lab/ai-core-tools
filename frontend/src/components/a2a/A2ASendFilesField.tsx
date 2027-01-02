import { useTranslation } from 'react-i18next';
import Alert from '../ui/Alert';
import { FormCheckbox } from '../ui/FormField';

export interface A2ASendFilesFieldProps {
  readonly checked: boolean;
  /** `null` = the card accepts any type; `[]` = none; `undefined` = no card loaded. */
  readonly acceptedModes: readonly string[] | null | undefined;
  readonly onChange: (checked: boolean) => void;
}

/** Switch to let the model send conversation files to the remote agent (they leave Mattin). */
export function A2ASendFilesField({ checked, acceptedModes, onChange }: Readonly<A2ASendFilesFieldProps>) {
  const { t } = useTranslation('common');
  const f = 'a2aConnectionForm.files';
  const none = Array.isArray(acceptedModes) && acceptedModes.length === 0;
  return (
    <div className="space-y-2">
      <FormCheckbox
        id="a2a-send-files"
        variant="toggle"
        label={t(`${f}.label`)}
        checked={checked}
        onChange={(e) => onChange(e.target.checked)}
        helpText={t(`${f}.help`)}
      />
      {checked && <Alert type="warning" polite title={t(`${f}.privacyTitle`)} message={t(`${f}.privacyNote`)} />}
      {checked && none && <Alert type="warning" polite message={t(`${f}.noAcceptedTypes`)} />}
      {checked && Array.isArray(acceptedModes) && acceptedModes.length > 0 && (
        <p className="text-xs text-fg-secondary dark:text-fg-secondary-dark">
          {t(`${f}.acceptedTypes`, { types: acceptedModes.join(', ') })}
        </p>
      )}
    </div>
  );
}

export default A2ASendFilesField;
