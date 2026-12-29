import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { apiService } from '../../services/api';
import { useConfirm } from '../../contexts/ConfirmContext';
import Alert from '../../components/ui/Alert';
import { ButtonApp } from '../../components/ui/ButtonApp';
import CardApp from '../../components/ui/CardApp';
import { FormField } from '../../components/ui/FormField';

type PlatformUser = Awaited<ReturnType<typeof apiService.searchPlatformUsers>>[number];

interface AppOwnershipOfferSectionProps {
  readonly appId: number;
  readonly appName: string;
}

const MIN_SEARCH_LENGTH = 2;
const SEARCH_DEBOUNCE_MS = 300;

function AppOwnershipOfferSection({ appId, appName }: AppOwnershipOfferSectionProps) {
  const { t } = useTranslation('common');
  const confirm = useConfirm();
  const [query, setQuery] = useState('');
  const [results, setResults] = useState<PlatformUser[]>([]);
  const [recipient, setRecipient] = useState<PlatformUser | null>(null);
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<{ type: 'success' | 'error'; text: string } | null>(null);

  useEffect(() => {
    const trimmed = query.trim();
    if (trimmed.length < MIN_SEARCH_LENGTH) {
      setResults([]);
      return;
    }
    const timer = setTimeout(async () => {
      try {
        setResults(await apiService.searchPlatformUsers(trimmed));
      } catch {
        setResults([]);
      }
    }, SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [query]);

  const handleSelectRecipient = (user: PlatformUser) => {
    setRecipient(user);
    setQuery('');
    setResults([]);
    setFeedback(null);
  };

  const errorMessage = (err: unknown) =>
    err instanceof Error && err.message ? err.message : t('appSettingsPage.ownershipError');

  const handleOffer = async () => {
    if (!recipient) return;
    const confirmed = await confirm({
      title: t('appSettingsPage.ownershipOfferConfirmTitle'),
      message: t('appSettingsPage.ownershipOfferConfirmMessage', { name: recipient.name, app: appName }),
      confirmLabel: t('appSettingsPage.ownershipOfferConfirm'),
      variant: 'danger',
      requiredText: appName,
    });
    if (!confirmed) return;

    setBusy(true);
    setFeedback(null);
    try {
      await apiService.offerAppOwnership(appId, recipient.user_id);
      setRecipient(null);
      setFeedback({ type: 'success', text: t('appSettingsPage.ownershipOfferSent', { name: recipient.name }) });
    } catch (err) {
      setFeedback({ type: 'error', text: errorMessage(err) });
    } finally {
      setBusy(false);
    }
  };

  const handleCancelOffer = async () => {
    const confirmed = await confirm({
      title: t('appSettingsPage.ownershipCancelConfirmTitle'),
      message: t('appSettingsPage.ownershipCancelConfirmMessage', { app: appName }),
      confirmLabel: t('appSettingsPage.ownershipCancelConfirm'),
      variant: 'danger',
    });
    if (!confirmed) return;

    setBusy(true);
    setFeedback(null);
    try {
      await apiService.cancelAppOwnershipOffer(appId);
      setFeedback({ type: 'success', text: t('appSettingsPage.ownershipCancelled') });
    } catch (err) {
      setFeedback({ type: 'error', text: errorMessage(err) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <CardApp
      variant="white"
      titulo={t('appSettingsPage.ownershipTitle')}
      subtitulo={t('appSettingsPage.ownershipDescription')}
    >
      <div className="space-y-4">
        {feedback && <Alert type={feedback.type} message={feedback.text} />}

        <FormField
          id="ownership-recipient-search"
          label={t('appSettingsPage.ownershipSearchLabel')}
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder={t('appSettingsPage.ownershipSearchPlaceholder')}
          disabled={busy}
        />

        {results.length > 0 && (
          <ul className="border border-line dark:border-line-dark rounded-md divide-y divide-line dark:divide-line-dark">
            {results.map((user) => (
              <li key={user.user_id}>
                <button
                  type="button"
                  onClick={() => handleSelectRecipient(user)}
                  className="w-full text-left px-3 py-2 hover:bg-surface-hover dark:hover:bg-surface-hover-dark"
                >
                  <span className="block text-sm font-medium text-fg dark:text-fg-dark">{user.name}</span>
                  <span className="block text-xs text-fg-secondary dark:text-fg-secondary-dark">{user.email}</span>
                </button>
              </li>
            ))}
          </ul>
        )}

        {recipient && (
          <p className="text-sm text-fg dark:text-fg-dark">
            {t('appSettingsPage.ownershipSelected', { name: recipient.name, email: recipient.email })}
          </p>
        )}

        <div className="flex flex-wrap gap-3">
          <ButtonApp
            label={t('appSettingsPage.ownershipOffer')}
            onClick={handleOffer}
            disabled={!recipient || busy}
            loading={busy}
          />
          <ButtonApp
            label={t('appSettingsPage.ownershipCancelOffer')}
            onClick={handleCancelOffer}
            disabled={busy}
          />
        </div>
      </div>
    </CardApp>
  );
}

export default AppOwnershipOfferSection;
