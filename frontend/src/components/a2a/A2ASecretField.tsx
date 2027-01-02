import { useRef } from 'react';
import { useTranslation } from 'react-i18next';
import ButtonApp from '../ui/ButtonApp';
import { FormField } from '../ui/FormField';
import { nextSecretValue, secretDisplay, type SecretDraft } from '../../utils/a2aConnections';

export interface A2ASecretFieldProps {
  readonly id: string;
  readonly label: string;
  readonly state: SecretDraft;
  /** The stored secret as the backend masks it ("" = none stored). */
  readonly mask: string;
  /** The secret must be typed (again) before saving: the mask is hidden and never sent. */
  readonly required: boolean;
  readonly error?: string;
  readonly onChange: (next: SecretDraft) => void;
}

/** Password input for a stored secret: shows the mask, keeps it unless the user types or clears it. */
export function A2ASecretField({ id, label, state, mask, required, error, onChange }: Readonly<A2ASecretFieldProps>) {
  const { t } = useTranslation('common');
  const inputRef = useRef<HTMLInputElement>(null);
  const showsMask = mask !== '' && !state.touched && !required;
  const cleared = state.touched && state.value === '' && mask !== '' && !required;
  let help: string | undefined;
  if (required) help = t('a2aConnectionForm.auth.secretReentry');
  else if (cleared) help = t('a2aConnectionForm.auth.secretCleared');
  else if (showsMask) help = t('a2aConnectionForm.auth.secretKept');

  return (
    <div className="space-y-2">
      <FormField
        ref={inputRef}
        id={id}
        label={label}
        type="password"
        autoComplete="new-password"
        value={secretDisplay(state.value, state.touched, mask, required)}
        onFocus={(e) => {
          if (showsMask) e.target.select();
        }}
        onChange={(e) =>
          onChange({ value: nextSecretValue(e.target.value, state.touched || required, mask), touched: true })
        }
        error={error}
        ariaRequired={required}
        required={required}
        helpText={help}
        helpTextAriaLive="polite"
      />
      {showsMask && (
        <ButtonApp
          label={t('a2aConnectionForm.auth.clearSecret')}
          ariaLabel={t('a2aConnectionForm.auth.clearSecretFor', { field: label })}
          variant="secondary"
          size="small"
          onClick={() => {
            onChange({ value: '', touched: true });
            inputRef.current?.focus();
          }}
        />
      )}
    </div>
  );
}

export default A2ASecretField;
