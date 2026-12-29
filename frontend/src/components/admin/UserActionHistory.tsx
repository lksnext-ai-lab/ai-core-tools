import { useCallback, useEffect, useRef, useState } from 'react';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';

import Alert from '../ui/Alert';
import ButtonApp from '../ui/ButtonApp';
import CardApp from '../ui/CardApp';
import { LoadingState } from '../ui/LoadingState';
import { errorMessage } from '../../constants/messages';
import { adminService } from '../../services/admin';
import type { AdminActionLogEntry } from '../../services/admin';
import { formatDateTime } from '../../utils/dateFormat';
import { appRoleLabel, platformRoleLabel } from '../../utils/roleLabels';

type CommonT = TFunction<'common'>;

export const HISTORY_PAGE_SIZE = 20;

function text(value: unknown): string | undefined {
  return typeof value === 'string' && value ? value : undefined;
}

/** One translated sentence per action; people and apps that no longer exist keep their saved email/name. */
export function describeAdminAction(entry: AdminActionLogEntry, t: CommonT): string {
  const deletedUser = t('userDetailPage.history.deletedUser');
  const details = entry.details ?? {};
  const roleLabel = entry.action === 'user.platform_role' ? platformRoleLabel : appRoleLabel;
  const from = text(details.from);
  const to = text(details.to);
  return t(`userDetailPage.history.actions.${entry.action.replace('.', '_')}`, {
    actor: entry.actor_email ?? deletedUser,
    target: entry.target_email ?? deletedUser,
    related: entry.related_email ?? deletedUser,
    app: entry.app_name ?? t('userDetailPage.history.deletedApp'),
    from: from ? roleLabel(from, t) : t('userDetailPage.history.noRole'),
    to: to ? roleLabel(to, t) : t('userDetailPage.history.noRole'),
    key: text(details.key_name) ?? '',
    calls: typeof details.previous_count === 'number' ? details.previous_count : 0,
    defaultValue: entry.action,
  });
}

export interface UserActionHistoryProps {
  readonly userId: number;
  /** Changes whenever the page reloads the user, so actions just done show up. */
  readonly reloadKey: unknown;
}

/** "History" section of the admin user detail page: actions done by, to, or involving the user. */
export function UserActionHistory({ userId, reloadKey }: UserActionHistoryProps) {
  const { t } = useTranslation('common');
  const [items, setItems] = useState<readonly AdminActionLogEntry[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const requestRef = useRef(0);

  const load = useCallback(async (offset: number) => {
    const request = ++requestRef.current;
    setLoading(true);
    setError(null);
    try {
      const page = await adminService.getUserHistory(userId, HISTORY_PAGE_SIZE, offset);
      if (request !== requestRef.current) return;
      setItems((current) => (offset === 0 ? page.items : [...current, ...page.items]));
      setTotal(page.total);
    } catch (err) {
      if (request === requestRef.current) setError(errorMessage(err, t('userDetailPage.history.error')));
    } finally {
      if (request === requestRef.current) setLoading(false);
    }
  }, [t, userId]);

  useEffect(() => {
    void load(0);
  }, [load, reloadKey]);

  const title = t('userDetailPage.history.title');
  return (
    <section aria-label={title}>
      <CardApp className="space-y-4">
        <div className="space-y-1">
          <h2 className="font-display text-xl font-normal text-ink dark:text-ink-dark">{title}</h2>
          <p className="text-sm leading-6 text-fg-secondary dark:text-fg-secondary-dark">{t('userDetailPage.history.description')}</p>
        </div>
        {error && <Alert type="error" message={error} />}
        {items.length === 0 && loading && <LoadingState message={t('userDetailPage.history.loading')} />}
        {items.length === 0 && !loading && !error && (
          <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">{t('userDetailPage.history.empty')}</p>
        )}
        {items.length > 0 && (
          <ol className="divide-y divide-line dark:divide-line-dark">
            {items.map((entry) => {
              const reason = text(entry.details?.reason);
              return (
                <li key={entry.id} className="flex flex-col gap-1 py-3 sm:flex-row sm:items-baseline sm:justify-between sm:gap-4">
                  <div className="min-w-0">
                    <p className="break-words text-sm text-fg dark:text-fg-dark">{describeAdminAction(entry, t)}</p>
                    {reason && (
                      <p className="mt-0.5 break-words text-xs text-fg-secondary dark:text-fg-secondary-dark">
                        {t('userDetailPage.history.reason', { reason })}
                      </p>
                    )}
                  </div>
                  <time dateTime={entry.created_at} className="shrink-0 text-xs text-fg-tertiary dark:text-fg-tertiary-dark">
                    {formatDateTime(entry.created_at)}
                  </time>
                </li>
              );
            })}
          </ol>
        )}
        {items.length > 0 && items.length < total && (
          <ButtonApp
            label={t('userDetailPage.history.loadMore')}
            variant="secondary"
            size="small"
            loading={loading}
            disabled={loading}
            onClick={() => { void load(items.length); }}
          />
        )}
      </CardApp>
    </section>
  );
}

export default UserActionHistory;
