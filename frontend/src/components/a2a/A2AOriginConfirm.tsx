import { useTranslation } from 'react-i18next';
import { FormCheckbox } from '../ui/FormField';

export const A2A_CONFIRM_ORIGIN_ID = 'a2a-confirm-origin';
const ERROR_ID = `${A2A_CONFIRM_ORIGIN_ID}-error`;

export interface A2AOriginConfirmProps {
  /** The origin from the live discovery; empty when there is none yet (Discover first). */
  readonly origin: string;
  readonly checked: boolean;
  readonly error?: string;
  readonly onChange: (checked: boolean) => void;
}

/** The remote agent is served from another origin than the card: the admin must explicitly confirm it. */
export function A2AOriginConfirm({ origin, checked, error, onChange }: Readonly<A2AOriginConfirmProps>) {
  const { t } = useTranslation('common');
  const f = 'a2aConnectionForm.confirm';
  return (
    <div className="rounded-lg border border-bronze-border dark:border-bronze-border-dark bg-bronze-bg dark:bg-bronze-bg-dark p-4 space-y-2">
      <p className="text-sm font-medium text-bronze-strong dark:text-bronze-strong-dark">{t(`${f}.title`)}</p>
      {origin ? (
        <>
          <p className="text-sm text-fg dark:text-fg-dark">{t(`${f}.message`, { origin })}</p>
          <FormCheckbox
            id={A2A_CONFIRM_ORIGIN_ID}
            label={t(`${f}.checkbox`, { origin })}
            checked={checked}
            onChange={(e) => onChange(e.target.checked)}
            ariaInvalid={!!error}
            ariaDescribedBy={error ? ERROR_ID : undefined}
          />
        </>
      ) : (
        <p className="text-sm text-fg dark:text-fg-dark">{t(`${f}.discoverFirst`)}</p>
      )}
      {error && (
        <p id={ERROR_ID} className="text-xs text-error dark:text-error-dark">
          {error}
        </p>
      )}
    </div>
  );
}

export default A2AOriginConfirm;
