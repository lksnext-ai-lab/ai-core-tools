import { useTranslation } from 'react-i18next';
import ButtonApp from '../ui/ButtonApp';

export interface InputChannelFormPlaceholderProps {
  readonly mode: 'create' | 'edit';
  readonly onCancel: () => void;
}

/** Stand-in of the provider-driven create/edit form, which replaces it in the next step. */
export function InputChannelFormPlaceholder({ mode, onCancel }: InputChannelFormPlaceholderProps) {
  const { t } = useTranslation('common');
  return (
    <div className="space-y-4">
      <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">
        {mode === 'edit' ? t('inputChannels.form.placeholderEdit') : t('inputChannels.form.placeholderCreate')}
      </p>
      <div className="flex justify-end">
        <ButtonApp label={t('close')} onClick={onCancel} variant="secondary" size="medium" />
      </div>
    </div>
  );
}

export default InputChannelFormPlaceholder;
