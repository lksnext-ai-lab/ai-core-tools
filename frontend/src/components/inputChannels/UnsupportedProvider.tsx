import { useTranslation } from 'react-i18next';
import Alert from '../ui/Alert';

/** Shown instead of a provider's fields when this version has no form for the channel's provider. */
export function UnsupportedProvider() {
  const { t } = useTranslation('common');
  return (
    <Alert
      type="warning"
      polite
      title={t('inputChannels.unsupportedProvider.title')}
      message={t('inputChannels.unsupportedProvider.message')}
    />
  );
}

export default UnsupportedProvider;
