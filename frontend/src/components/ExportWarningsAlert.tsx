import { useTranslation } from 'react-i18next';
import Alert from './ui/Alert';

export interface ExportWarningsAlertProps {
  readonly warnings: readonly string[];
  readonly onDismiss: () => void;
}

/** What the last export left out. */
function ExportWarningsAlert({ warnings, onDismiss }: ExportWarningsAlertProps) {
  const { t } = useTranslation('common');
  if (warnings.length === 0) return null;
  return (
    <Alert
      type="warning"
      title={t('exportWarnings.title')}
      onDismiss={onDismiss}
      message={
        <ul className="list-disc space-y-1 pl-4">
          {warnings.map((warning, index) => (
            <li key={`${index}:${warning}`}>{warning}</li>
          ))}
        </ul>
      }
    />
  );
}

export default ExportWarningsAlert;
