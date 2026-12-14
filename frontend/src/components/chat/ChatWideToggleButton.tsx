import { Maximize2, Minimize2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { buttonAppVariantClasses } from '../ui/ButtonApp';

export interface ChatWideToggleButtonProps {
  readonly wide: boolean;
  readonly onToggle: () => void;
}

/** Icon button that expands the chat to the wide view (no sidebar) and brings it back. */
export function ChatWideToggleButton({ wide, onToggle }: ChatWideToggleButtonProps) {
  const { t } = useTranslation('common');
  const label = wide ? t('chatWideView.collapse') : t('chatWideView.expand');
  const Icon = wide ? Minimize2 : Maximize2;

  return (
    <button
      type="button"
      onClick={onToggle}
      title={label}
      aria-label={label}
      aria-pressed={wide}
      className={`inline-flex h-[34px] w-[34px] flex-none cursor-pointer items-center justify-center rounded-md transition-colors ${buttonAppVariantClasses.secondary}`}
    >
      <Icon className="h-[17px] w-[17px]" aria-hidden="true" />
    </button>
  );
}

export default ChatWideToggleButton;
