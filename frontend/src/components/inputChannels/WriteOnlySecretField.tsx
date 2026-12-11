import { useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { CheckCircle2, CircleDashed } from 'lucide-react';
import ButtonApp from '../ui/ButtonApp';
import { FormField } from '../ui/FormField';
import type { SecretControl } from './providers/types';

export interface WriteOnlySecretFieldProps {
  readonly label: string;
  readonly secret: SecretControl;
  readonly error?: string;
  readonly disabled?: boolean;
  readonly helpText?: string;
}

/**
 * Input of a secret the server never returns. It shows "configured" / "not configured" and, for a stored secret,
 * a "replace" button; the input is uncontrolled (its value is read from the ref on submit and never kept in state)
 * and is only mounted while a new secret is being typed, so nothing is ever pre-filled.
 */
export function WriteOnlySecretField({ label, secret, error, disabled = false, helpText }: Readonly<WriteOnlySecretFieldProps>) {
  const { t } = useTranslation('common');
  const id = secret.id;
  const replaceRef = useRef<HTMLButtonElement>(null);
  const focusTarget = useRef<'input' | 'replace' | null>(null);
  const showInput = !secret.hasStored || secret.replacing || secret.required;
  const canKeep = secret.hasStored && secret.replacing && !secret.required;

  // Password managers: the input is not a login credential. Attributes FormField cannot pass.
  useEffect(() => {
    const input = secret.inputRef.current;
    input?.setAttribute('data-1p-ignore', 'true');
    input?.setAttribute('data-bwignore', 'true');
  });

  useEffect(() => {
    if (focusTarget.current === 'input') secret.inputRef.current?.focus();
    else if (focusTarget.current === 'replace') replaceRef.current?.focus();
    focusTarget.current = null;
  });

  let help = helpText;
  if (secret.reentry) help = t('inputChannels.secret.reentry');
  else if (secret.hasStored && secret.replacing) help = t('inputChannels.secret.replaceHelp');

  return (
    <div className="space-y-2" role="group" aria-labelledby={`${id}-group`}>
      <p id={`${id}-group`} className="text-sm font-medium text-fg dark:text-fg-dark">
        {label}
        {secret.required && (
          <span className="text-error dark:text-error-dark ml-1" aria-hidden="true">
            *
          </span>
        )}
      </p>
      <p className="flex items-center gap-1.5 text-sm text-fg-secondary dark:text-fg-secondary-dark">
        {secret.hasStored ? (
          <CheckCircle2 className="w-4 h-4 text-success dark:text-success-dark" aria-hidden="true" />
        ) : (
          <CircleDashed className="w-4 h-4" aria-hidden="true" />
        )}
        {secret.hasStored ? t('inputChannels.secret.configured') : t('inputChannels.secret.notConfigured')}
      </p>

      {showInput ? (
        <div className="space-y-2">
          <FormField
            ref={secret.inputRef}
            id={id}
            label={secret.hasStored ? t('inputChannels.secret.newFor', { field: label }) : label}
            labelClassName="sr-only"
            type="password"
            name={`ic-provider-secret-${secret.name}`}
            autoComplete="off"
            data-form-type="other"
            data-lpignore="true"
            required={secret.required}
            ariaRequired={secret.required}
            disabled={disabled}
            error={error}
            helpText={help}
            helpTextAriaLive="polite"
          />
          {canKeep && (
            <ButtonApp
              label={t('inputChannels.secret.keep')}
              ariaLabel={t('inputChannels.secret.keepFor', { field: label })}
              variant="secondary"
              size="small"
              disabled={disabled}
              onClick={() => {
                if (secret.inputRef.current) secret.inputRef.current.value = '';
                focusTarget.current = 'replace';
                secret.onReplacingChange(false);
              }}
            />
          )}
        </div>
      ) : (
        <ButtonApp
          ref={replaceRef}
          label={t('inputChannels.secret.replace')}
          ariaLabel={t('inputChannels.secret.replaceFor', { field: label })}
          variant="secondary"
          size="small"
          disabled={disabled}
          onClick={() => {
            focusTarget.current = 'input';
            secret.onReplacingChange(true);
          }}
        />
      )}
    </div>
  );
}

export default WriteOnlySecretField;
