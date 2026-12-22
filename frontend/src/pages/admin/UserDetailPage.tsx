import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode, SubmitEvent } from 'react';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';
import {
  ArrowLeft,
  Ban,
  Link2,
  LockKeyhole,
  RefreshCcw,
  Shield,
  ArrowRightLeft,
  Trash2,
  UserCheck,
  UnlockKeyhole,
} from 'lucide-react';
import Alert from '../../components/ui/Alert';
import Badge from '../../components/ui/Badge';
import ButtonApp from '../../components/ui/ButtonApp';
import ButtonLink from '../../components/ui/ButtonLink';
import CardApp from '../../components/ui/CardApp';
import Modal from '../../components/ui/Modal';
import { Title } from '../../components/ui/Title';
import { MetricsDashboard } from '../../components/metrics/MetricsDashboard';
import BlockAppDialog from '../../components/admin/BlockAppDialog';
import DeleteUserDialog from '../../components/admin/DeleteUserDialog';
import UserActionHistory from '../../components/admin/UserActionHistory';
import OneTimeLinkModal from '../../components/ui/OneTimeLinkModal';
import UserAvatar from '../../components/ui/UserAvatar';
import UserPicker from '../../components/ui/UserPicker';
import { useConfirm } from '../../contexts/ConfirmContext';
import { useDeploymentMode } from '../../contexts/DeploymentModeContext';
import { useUser } from '../../contexts/UserContext';
import { errorMessage } from '../../constants/messages';
import { useApiMutation } from '../../hooks/useApiMutation';
import { useAuthenticatedImage } from '../../hooks/useAuthenticatedImage';
import { appRoleLabel, platformRoleLabel } from '../../utils/roleLabels';
import { FormSelect } from '../../components/ui/FormField';
import { LoadingState } from '../../components/ui/LoadingState';
import Tabs from '../../components/ui/Tabs';
import { ApiError, apiService } from '../../services/api';
import { adminService, OwnedAppsError } from '../../services/admin';
import type { AdminAppOption, AppAccessRole, User, UserDetail } from '../../services/admin';
import { metricsApi } from '../../services/metrics';
import type { BreakdownDimension } from '../../types/metrics';

type DetailState =
  | { readonly userId: number | null; readonly status: 'loading' }
  | { readonly userId: number | null; readonly status: 'not-found' }
  | { readonly userId: number | null; readonly status: 'error'; readonly message: string }
  | { readonly userId: number; readonly status: 'success'; readonly detail: UserDetail };

interface ResetLinkState {
  readonly token: string;
  readonly expiresAt: string;
}

const appAccessRoles: AppAccessRole[] = ['administrator', 'editor', 'viewer'];
const appMetricsDimensions: BreakdownDimension[] = ['agent', 'model', 'channel', 'user', 'provider'];

function isAppAccessRole(role: string): role is AppAccessRole {
  return role === 'administrator' || role === 'editor' || role === 'viewer';
}

function getAllowedAppRoles(platformRole: string | null | undefined): AppAccessRole[] {
  return platformRole === 'viewer' ? ['viewer'] : appAccessRoles;
}

export interface SectionCardProps {
  readonly title: string;
  readonly description?: string;
  readonly children: ReactNode;
}

function resultMessage(data: unknown): string | undefined {
  if (typeof data === 'object' && data !== null && 'message' in data && typeof data.message === 'string') {
    return data.message;
  }
  return undefined;
}

type CommonT = TFunction<'common'>;

function formatDate(value: string | null | undefined, t: CommonT): string {
  if (!value) return t('userDetailPage.unavailable');
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? t('userDetailPage.unavailable') : date.toLocaleString();
}

// Pending-action labels: some translations already end with an ellipsis, so normalise to exactly one.
function stripEllipsis(label: string): string {
  return label.replace(/(\.\.\.|…)$/, '');
}

function withEllipsis(label: string): string {
  return `${stripEllipsis(label)}…`;
}

function collaborationStatusLabel(status: string, t: CommonT): string {
  return t(`collaborationPage.status.${status.toLowerCase()}`, { defaultValue: status });
}

const ADMIN_CHANGE_REVERSIBLE_MS = 24 * 60 * 60 * 1000;

// Moment (local time) after which a promotion becomes permanent: now + 24 h.
function adminPromotionDeadline(): string {
  return new Date(Date.now() + ADMIN_CHANGE_REVERSIBLE_MS).toLocaleString();
}

// Deadline computed from the server-side change timestamp; null once the window has closed.
function reversibleUntil(changedAt: string | null): string | null {
  if (!changedAt) return null;
  const changed = new Date(changedAt).getTime();
  if (Number.isNaN(changed)) return null;
  const until = changed + ADMIN_CHANGE_REVERSIBLE_MS;
  return until > Date.now() ? new Date(until).toLocaleString() : null;
}

function unavailable(value: string | null | undefined, t: CommonT): string {
  return value ?? t('userDetailPage.unavailable');
}

function appLabel(appName: string | null, appId: number, t: CommonT): string {
  return appName || t('userDetailPage.appFallback', { id: appId });
}

interface AppAvailabilityBadgeProps {
  readonly isBlocked: boolean;
  readonly isFrozen: boolean;
  readonly blockedLabel: string;
  readonly frozenLabel: string;
}

function AppAvailabilityBadge({
  isBlocked,
  isFrozen,
  blockedLabel,
  frozenLabel,
}: AppAvailabilityBadgeProps) {
  const { t } = useTranslation('common');
  let label = t('userDetailPage.availability.available');
  let variant: 'warning' | 'success' = 'success';

  if (isBlocked) {
    label = blockedLabel;
    variant = 'warning';
  } else if (isFrozen) {
    label = frozenLabel;
    variant = 'warning';
  }

  return <Badge label={label} variant={variant} />;
}

interface ApiKeyStatusBadgeProps {
  readonly apiKey: UserDetail['api_keys'][number];
  readonly blockedLabel: string;
}

function ApiKeyStatusBadge({ apiKey, blockedLabel }: ApiKeyStatusBadgeProps) {
  const { t } = useTranslation('common');
  let label = t('userManagement.inactive');
  let variant: 'warning' | 'success' | 'default' = 'default';

  if (apiKey.app_is_admin_blocked) {
    label = blockedLabel;
    variant = 'warning';
  } else if (apiKey.is_active) {
    label = t('userManagement.active');
    variant = 'success';
  }

  return <Badge label={label} variant={variant} />;
}

interface ApiKeyActionsCellProps {
  readonly apiKey: UserDetail['api_keys'][number];
  readonly pendingAction: string | null;
  readonly keysPausedLabel: string;
  readonly onSetAPIKeyStatus: ApiKeysSectionProps['onSetAPIKeyStatus'];
}

function ApiKeyActionsCell({
  apiKey,
  pendingAction,
  keysPausedLabel,
  onSetAPIKeyStatus,
}: ApiKeyActionsCellProps) {
  const { t } = useTranslation('common');
  if (apiKey.app_is_admin_blocked) {
    return <span className="text-xs text-fg-tertiary dark:text-fg-tertiary-dark">{keysPausedLabel}</span>;
  }
  if (!apiKey.permissions.can_manage_api_keys) {
    return <span className="text-fg-tertiary dark:text-fg-tertiary-dark">{t('userDetailPage.unavailable')}</span>;
  }

  const actionLabel = t(apiKey.is_active ? 'userDetailPage.apiKeys.deactivate' : 'userDetailPage.apiKeys.reactivate');
  return (
    <ButtonApp
      type="button"
      onClick={() => { void onSetAPIKeyStatus(apiKey.key_id, apiKey.name, !apiKey.is_active); }}
      disabled={pendingAction !== null}
      ariaLabel={t(apiKey.is_active ? 'userDetailPage.apiKeys.deactivateAria' : 'userDetailPage.apiKeys.reactivateAria', { name: apiKey.name })}
      label={actionLabel}
      variant={apiKey.is_active ? 'danger' : 'secondary'}
      size="small"
    />
  );
}

function AdminAppMetricsModal({
  appId,
  appName,
  onClose,
}: {
  readonly appId: number;
  readonly appName: string;
  readonly onClose: () => void;
}) {
  const { t } = useTranslation('common');
  const api = useMemo(() => metricsApi.adminApp(appId), [appId]);
  return (
    <Modal isOpen onClose={onClose} title={t('userDetailPage.metricsModal.title', { app: appName })} size="xlarge">
      <MetricsDashboard
        api={api}
        dimensions={appMetricsDimensions}
        title={t('userDetailPage.metricsModal.dashboardTitle', { id: appId })}
        description={t('userDetailPage.metricsModal.description')}
      />
    </Modal>
  );
}

function SectionCard({ title, description, children }: SectionCardProps) {
  return (
    <section aria-label={title}>
      <CardApp className="space-y-4">
        <div className="space-y-1">
          <h2 className="font-display text-xl font-normal text-ink dark:text-ink-dark">{title}</h2>
          {description && <p className="text-sm leading-6 text-fg-secondary dark:text-fg-secondary-dark">{description}</p>}
        </div>
        {children}
      </CardApp>
    </section>
  );
}

const labelClass = 'text-xs font-medium uppercase tracking-wide text-fg-tertiary dark:text-fg-tertiary-dark';
const valueClass = 'mt-1 break-words text-sm font-medium text-fg dark:text-fg-dark';

type DetailIdentity = UserDetail['identity'];
type DetailFallbackState = Exclude<DetailState, { readonly status: 'success' }>;

function BackToUsersLink() {
  const { t } = useTranslation('common');
  return (
    <ButtonLink
      label={t('userDetailPage.backToUsers')}
      to="/admin/users"
      variant="muted"
      size="small"
      icon={<ArrowLeft className="h-4 w-4" aria-hidden="true" />}
    />
  );
}

function DetailFallback({ state, onRetry }: { readonly state: DetailFallbackState; readonly onRetry: () => void }) {
  const { t } = useTranslation('common');
  if (state.status === 'loading') {
    return (
      <div className="mx-auto max-w-5xl space-y-5">
        <BackToUsersLink />
        <LoadingState variant="page" message={t('userDetailPage.loading')} />
      </div>
    );
  }

  if (state.status === 'not-found') {
    return (
      <div className="mx-auto max-w-5xl space-y-5">
        <BackToUsersLink />
        <CardApp className="space-y-2">
          <h1 className="font-display text-xl font-normal text-ink dark:text-ink-dark">{t('userDetailPage.notFoundTitle')}</h1>
          <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">
            {t('userDetailPage.notFoundMessage')}
          </p>
        </CardApp>
      </div>
    );
  }

  return (
    <div className="mx-auto max-w-5xl space-y-5">
      <BackToUsersLink />
      <CardApp>
        <Alert type="error" title={t('userDetailPage.loadErrorTitle')} message={state.message} />
        <ButtonApp type="button" onClick={onRetry} label={t('userDetailPage.tryAgain')} variant="secondary" size="small" className="mt-4" />
      </CardApp>
    </div>
  );
}

interface AppAdminActionsProps {
  readonly appId: number;
  readonly appName: string | null;
  readonly isBlocked: boolean;
  readonly canBlock: boolean;
  readonly canDelete: boolean;
  readonly disabled: boolean;
  readonly onToggleBlock: (appId: number, appName: string | null, blocked: boolean) => void;
  readonly onDelete: (appId: number, appName: string | null) => void;
  readonly canTransfer?: boolean;
  readonly onTransfer?: (appId: number, appName: string | null) => void;
}

function AppAdminActions({
  appId,
  appName,
  isBlocked,
  canBlock,
  canDelete,
  disabled,
  onToggleBlock,
  onDelete,
  canTransfer = false,
  onTransfer,
}: AppAdminActionsProps) {
  const { t } = useTranslation('common');
  if (!canBlock && !canDelete && !canTransfer) return null;
  return (
    <div className="relative z-20 mt-4 flex flex-wrap items-center gap-2 border-t border-line pt-3 dark:border-line-dark">
      {canTransfer && onTransfer && (
        <ButtonApp
          type="button"
          onClick={() => onTransfer(appId, appName)}
          label={t('adminAppManagement.transferApp')}
          variant="secondary"
          size="small"
          icon={<ArrowRightLeft className="h-4 w-4" aria-hidden="true" />}
          disabled={disabled}
        />
      )}
      {canBlock && (
        <ButtonApp
          type="button"
          onClick={() => onToggleBlock(appId, appName, !isBlocked)}
          label={t(isBlocked ? 'adminAppManagement.unblock' : 'adminAppManagement.block')}
          variant={isBlocked ? 'secondary' : 'danger'}
          size="small"
          icon={isBlocked
            ? <UnlockKeyhole className="h-4 w-4" aria-hidden="true" />
            : <LockKeyhole className="h-4 w-4" aria-hidden="true" />}
          disabled={disabled}
        />
      )}
      {canDelete && (
        <ButtonApp
          type="button"
          onClick={() => onDelete(appId, appName)}
          label={t('adminAppManagement.delete')}
          variant="danger"
          size="small"
          icon={<Trash2 className="h-4 w-4" aria-hidden="true" />}
          disabled={disabled}
        />
      )}
    </div>
  );
}

function OwnedAppsSection({
  apps,
  pendingAction,
  onOpenMetrics,
  onToggleBlock,
  onDelete,
  onTransfer,
}: {
  readonly apps: UserDetail['owned_apps'];
  readonly pendingAction: string | null;
  readonly onOpenMetrics: (appId: number, appName: string | null) => void;
  readonly onToggleBlock: AppAdminActionsProps['onToggleBlock'];
  readonly onDelete: AppAdminActionsProps['onDelete'];
  readonly onTransfer: NonNullable<AppAdminActionsProps['onTransfer']>;
}) {
  const { t } = useTranslation('common');
  return (
    <SectionCard
      title={t('userDetailPage.ownedApps.title', { count: apps.length })}
      description={t('userDetailPage.ownedApps.description')}
    >
      {apps.length === 0 ? (
        <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">{t('userDetailPage.ownedApps.empty')}</p>
      ) : (
        <ul className="grid grid-cols-1 gap-3 md:grid-cols-2">
          {apps.map((app) => (
            <li key={app.app_id} className="group relative cursor-pointer rounded-md border border-line bg-surface p-4 transition-colors hover:border-accent hover:bg-surface-hover dark:border-line-dark dark:bg-surface-dark dark:hover:bg-surface-hover-dark">
              <button
                type="button"
                onClick={() => onOpenMetrics(app.app_id, app.name)}
                aria-label={t('userDetailPage.ownedApps.viewMetrics', { app: appLabel(app.name, app.app_id, t) })}
                className="absolute inset-0 z-10 cursor-pointer rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus dark:focus-visible:ring-focus-dark focus-visible:ring-inset"
              />
              <h3 className="font-display text-base font-medium text-ink group-hover:underline dark:text-ink-dark">{unavailable(app.name, t)}</h3>
              <dl className="mt-3 grid grid-cols-2 gap-3">
                <div><dt className={labelClass}>{t('userDetailPage.ownedApps.appId')}</dt><dd className={valueClass}>{app.app_id}</dd></div>
                <div>
                  <dt className={labelClass}>{t('userDetailPage.ownedApps.availability')}</dt>
                  <dd className="mt-1">
                    <AppAvailabilityBadge
                      isBlocked={app.is_admin_blocked}
                      isFrozen={app.is_frozen}
                      blockedLabel={t('adminAppManagement.blocked')}
                      frozenLabel={t('userDetailPage.availability.pausedByPlan')}
                    />
                  </dd>
                </div>
              </dl>
              {app.is_admin_blocked && (
                <div className="mt-3 space-y-1 text-xs leading-5 text-bronze-strong dark:text-bronze-strong-dark">
                  {app.block_reason && <p className="break-words">{t('adminAppManagement.blockedReason', { reason: app.block_reason })}</p>}
                  {app.blocked_at && <p>{t('adminAppManagement.blockedSince', { date: formatDate(app.blocked_at, t) })}</p>}
                  <p>{t('adminAppManagement.blockedDescription')}</p>
                </div>
              )}
              {app.is_frozen && (
                <p className="mt-3 text-xs leading-5 text-bronze-strong dark:text-bronze-strong-dark">
                  {t('userDetailPage.ownedApps.frozenNotice')}
                </p>
              )}
              <AppAdminActions
                appId={app.app_id}
                appName={app.name}
                isBlocked={app.is_admin_blocked}
                canBlock={app.permissions.can_block}
                canDelete={app.permissions.can_delete_app}
                canTransfer={app.permissions.can_transfer}
                disabled={pendingAction !== null}
                onToggleBlock={onToggleBlock}
                onDelete={onDelete}
                onTransfer={onTransfer}
              />
            </li>
          ))}
        </ul>
      )}
    </SectionCard>
  );
}

interface AppMembershipsSectionProps {
  readonly identity: DetailIdentity;
  readonly onOpenMetrics: (appId: number, appName: string | null) => void;
  readonly collaborations: UserDetail['collaborations'];
  readonly pendingAction: string | null;
  readonly adminAppsError: string | null;
  readonly adminAppsCount: number;
  readonly selectableApps: AdminAppOption[];
  readonly allowedAppRoles: AppAccessRole[];
  readonly selectedAppId: string;
  readonly selectedGrantRole: AppAccessRole;
  readonly onSelectedAppIdChange: (appId: string) => void;
  readonly onSelectedAppRoleChange: (role: AppAccessRole) => void;
  readonly onGrantAccess: (event: SubmitEvent<HTMLFormElement>) => Promise<void>;
  readonly onSetAppRole: (appId: number, role: AppAccessRole) => Promise<void>;
  readonly onRemoveAppAccess: (appId: number, appName: string | null) => Promise<void>;
  readonly onToggleBlock: AppAdminActionsProps['onToggleBlock'];
  readonly onDeleteApp: AppAdminActionsProps['onDelete'];
}

function AppMembershipsSection({
  identity,
  onOpenMetrics,
  collaborations,
  pendingAction,
  adminAppsError,
  adminAppsCount,
  selectableApps,
  allowedAppRoles,
  selectedAppId,
  selectedGrantRole,
  onSelectedAppIdChange,
  onSelectedAppRoleChange,
  onGrantAccess,
  onSetAppRole,
  onRemoveAppAccess,
  onToggleBlock,
  onDeleteApp,
}: AppMembershipsSectionProps) {
  const { t } = useTranslation('common');
  return (
    <SectionCard
      title={t('userDetailPage.memberships.title', { count: collaborations.length })}
      description={t('userDetailPage.memberships.description')}
    >
      {identity.platform_role === 'viewer' && (
        <Alert
          type="warning"
          title={t('userDetailPage.memberships.viewerAlertTitle')}
          message={t('userDetailPage.memberships.viewerAlertMessage')}
          className="mb-4"
        />
      )}
      <form onSubmit={(event) => { void onGrantAccess(event); }} className="mb-5 flex flex-wrap items-end gap-3 rounded-md bg-canvas-alt p-4 dark:bg-canvas-alt-dark">
            <FormSelect
              label={t('userDetailPage.memberships.appField')}
              id="grant-app-access-app"
              value={selectedAppId}
              onChange={(event) => onSelectedAppIdChange(event.target.value)}
              disabled={pendingAction !== null || selectableApps.length === 0}
              className="min-w-48 flex-1"
              options={[
                { value: '', label: t('userDetailPage.memberships.selectApp') },
                ...selectableApps.map((app) => {
                  const appName = app.name || t('userDetailPage.appOptionFallback', { id: app.app_id });
                  return {
                    value: app.app_id,
                    label: t('userDetailPage.appWithId', { name: appName, id: app.app_id }),
                  };
                }),
              ]}
            />
            <FormSelect
              label={t('userDetailPage.memberships.roleField')}
              id="grant-app-access-role"
              value={selectedGrantRole}
              onChange={(event) => {
                if (isAppAccessRole(event.target.value)) onSelectedAppRoleChange(event.target.value);
              }}
              disabled={pendingAction !== null}
              options={allowedAppRoles.map((role) => ({ value: role, label: appRoleLabel(role, t) }))}
            />
            <ButtonApp
              type="submit"
              label={t('userDetailPage.memberships.grantAccess')}
              variant="primary"
              size="small"
              disabled={pendingAction !== null || selectedAppId === ''}
            />
            {adminAppsError && <p className="w-full text-sm text-error dark:text-error-dark" role="alert">{adminAppsError}</p>}
            {!adminAppsError && adminAppsCount === 0 && (
              <p className="w-full text-sm text-fg-secondary dark:text-fg-secondary-dark">{t('userDetailPage.memberships.noApps')}</p>
            )}
            {!adminAppsError && adminAppsCount > 0 && selectableApps.length === 0 && (
              <p className="w-full text-sm text-fg-secondary dark:text-fg-secondary-dark">{t('userDetailPage.memberships.allAppsAssigned')}</p>
            )}
      </form>
      {collaborations.length === 0 ? (
        <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">{t('userDetailPage.memberships.empty')}</p>
      ) : (
        <ul className="grid grid-cols-1 gap-3 md:grid-cols-2">
          {collaborations.map((membership) => (
            <li key={membership.collaboration_id} className="group relative cursor-pointer rounded-md border border-line bg-surface p-4 transition-colors hover:border-accent hover:bg-surface-hover dark:border-line-dark dark:bg-surface-dark dark:hover:bg-surface-hover-dark">
              <button
                type="button"
                onClick={() => onOpenMetrics(membership.app_id, membership.app_name)}
                aria-label={t('userDetailPage.ownedApps.viewMetrics', { app: appLabel(membership.app_name, membership.app_id, t) })}
                className="absolute inset-0 z-10 cursor-pointer rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus dark:focus-visible:ring-focus-dark focus-visible:ring-inset"
              />
              <h3 className="font-display text-base font-medium text-ink group-hover:underline dark:text-ink-dark">{unavailable(membership.app_name, t)}</h3>
              <dl className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div><dt className={labelClass}>{t('userDetailPage.memberships.appId')}</dt><dd className={valueClass}>{membership.app_id}</dd></div>
                <div><dt className={labelClass}>{t('userDetailPage.memberships.collaborationRole')}</dt><dd className={valueClass}>{appRoleLabel(membership.role, t)}</dd></div>
                <div><dt className={labelClass}>{t('userDetailPage.memberships.status')}</dt><dd className="mt-1"><Badge label={collaborationStatusLabel(membership.status, t)} variant={membership.status === 'accepted' ? 'success' : 'warning'} /></dd></div>
                <div>
                  <dt className={labelClass}>{t('userDetailPage.memberships.memberAccess')}</dt>
                  <dd className="mt-1">
                    <AppAvailabilityBadge
                      isBlocked={membership.app_is_admin_blocked}
                      isFrozen={membership.is_frozen}
                      blockedLabel={t('adminAppManagement.blocked')}
                      frozenLabel={t('userDetailPage.availability.pausedByAppPlan')}
                    />
                  </dd>
                </div>
                <div><dt className={labelClass}>{t('userDetailPage.memberships.invited')}</dt><dd className={valueClass}>{formatDate(membership.invited_at, t)}</dd></div>
                <div><dt className={labelClass}>{t('userDetailPage.memberships.accepted')}</dt><dd className={valueClass}>{formatDate(membership.accepted_at, t)}</dd></div>
              </dl>
              {membership.is_frozen && (
                <p className="mt-3 text-xs leading-5 text-bronze-strong dark:text-bronze-strong-dark">
                  {t('userDetailPage.memberships.frozenNotice')}
                </p>
              )}
              {membership.app_is_admin_blocked && (
                <p className="mt-3 text-xs leading-5 text-bronze-strong dark:text-bronze-strong-dark">
                  {t('adminAppManagement.blockedDescription')}
                </p>
              )}
              {membership.role === 'administrator' && reversibleUntil(membership.role_granted_at) && (
                <p role="status" className="mt-3 rounded-md border border-bronze-border bg-bronze-bg p-2 text-sm text-bronze dark:border-bronze-border-dark dark:bg-bronze-bg-dark dark:text-bronze-dark">
                  {t('adminAppManagement.adminPromotionNotice', { until: reversibleUntil(membership.role_granted_at) })}
                </p>
              )}
                <AppAdminActions
                  appId={membership.app_id}
                  appName={membership.app_name}
                  isBlocked={membership.app_is_admin_blocked}
                canBlock={membership.permissions.can_block}
                canDelete={membership.permissions.can_delete_app}
                  disabled={pendingAction !== null}
                  onToggleBlock={onToggleBlock}
                  onDelete={onDeleteApp}
                />
              {(membership.permissions.can_grant || membership.permissions.can_revoke) && (
              <>
                <div className="relative z-20 mt-4 flex flex-wrap items-center gap-2 border-t border-line pt-3 dark:border-line-dark">
                  {membership.permissions.can_grant && (
                  <label className="text-sm text-fg-secondary dark:text-fg-secondary-dark">
                    <span className="mr-2">{t('userDetailPage.memberships.setRole')}</span>
                    <select
                      aria-label={t('userDetailPage.memberships.roleFor', { app: appLabel(membership.app_name, membership.app_id, t) })}
                      value={membership.role}
                      onChange={(event) => {
                        if (isAppAccessRole(event.target.value) && allowedAppRoles.includes(event.target.value)) {
                          void onSetAppRole(membership.app_id, event.target.value);
                        }
                      }}
                      disabled={pendingAction !== null}
                      className="ml-2 rounded-md border border-line-strong bg-surface px-2 py-1 text-sm text-fg focus:outline-none focus-visible:ring-2 focus-visible:ring-focus dark:border-line-strong-dark dark:bg-surface-dark dark:text-fg-dark dark:focus-visible:ring-focus-dark"
                    >
                      {(!isAppAccessRole(membership.role) || !allowedAppRoles.includes(membership.role)) && (
                        <option value={membership.role}>{t('userDetailPage.memberships.legacyRole', { role: appRoleLabel(membership.role, t) })}</option>
                      )}
                      {allowedAppRoles.map((role) => (
                        <option key={role} value={role}>{appRoleLabel(role, t)}</option>
                      ))}
                    </select>
                  </label>
                  )}
                  {membership.permissions.can_revoke && (
                  <ButtonApp
                    type="button"
                    onClick={() => { void onRemoveAppAccess(membership.app_id, membership.app_name); }}
                    label={t('userDetailPage.memberships.removeAccess')}
                    variant="danger"
                    size="small"
                    disabled={pendingAction !== null}
                  />
                  )}
                </div>
                </>
              )}
            </li>
          ))}
        </ul>
      )}
    </SectionCard>
  );
}

interface ApiKeysSectionProps {
  readonly apiKeys: UserDetail['api_keys'];
  readonly pendingAction: string | null;
  readonly onSetAPIKeyStatus: (keyId: number, keyName: string, isActive: boolean) => Promise<void>;
}

function ApiKeysSection({ apiKeys, pendingAction, onSetAPIKeyStatus }: ApiKeysSectionProps) {
  const { t } = useTranslation('common');
  return (
    <SectionCard
      title={t('userDetailPage.apiKeys.title', { count: apiKeys.length })}
      description={t('userDetailPage.apiKeys.description')}
    >
      {apiKeys.length === 0 ? (
        <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">{t('userDetailPage.apiKeys.empty')}</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="min-w-full divide-y divide-gray-200 dark:divide-slate-700">
            <thead className="bg-canvas-alt dark:bg-canvas-alt-dark">
              <tr>
                {(['name', 'keyId', 'app', 'status', 'created', 'lastUsed', 'actions'] as const).map((column) => t(`userDetailPage.apiKeys.columns.${column}`)).map((heading) => (
                  <th key={heading} scope="col" className="px-3 py-2 text-left text-xs font-semibold uppercase tracking-wide text-fg-tertiary dark:text-fg-tertiary-dark">{heading}</th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-line dark:divide-line-dark">
              {apiKeys.map((key) => (
                <tr key={key.key_id}>
                  <td className="px-3 py-3 text-sm font-medium text-fg dark:text-fg-dark">{key.name}</td>
                  <td className="px-3 py-3 text-sm text-fg-secondary dark:text-fg-secondary-dark">{key.key_id}</td>
                  <td className="px-3 py-3 text-sm text-fg-secondary dark:text-fg-secondary-dark">{t('userDetailPage.appWithId', { name: unavailable(key.app_name, t), id: key.app_id })}</td>
                  <td className="px-3 py-3 text-sm">
                    <ApiKeyStatusBadge apiKey={key} blockedLabel={t('adminAppManagement.blocked')} />
                  </td>
                  <td className="px-3 py-3 text-sm text-fg-secondary dark:text-fg-secondary-dark">{formatDate(key.created_at, t)}</td>
                  <td className="px-3 py-3 text-sm text-fg-secondary dark:text-fg-secondary-dark">{key.last_used_at ? formatDate(key.last_used_at, t) : t('userDetailPage.apiKeys.neverUsed')}</td>
                  <td className="px-3 py-3 text-sm">
                    <ApiKeyActionsCell
                      apiKey={key}
                      pendingAction={pendingAction}
                      keysPausedLabel={t('adminAppManagement.keysPaused')}
                      onSetAPIKeyStatus={onSetAPIKeyStatus}
                    />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </SectionCard>
  );
}

interface EditAccountSectionProps {
  readonly identity: DetailIdentity;
  readonly isProtected: boolean;
  readonly isLocalMode: boolean;
  readonly canResetQuota: boolean;
  readonly ownedAppCount: number;
  readonly pendingAction: string | null;
  readonly onSetPlatformRole: (role: 'viewer' | 'editor' | 'admin') => Promise<void>;
  readonly onDeactivate: () => Promise<void>;
  readonly onActivate: () => Promise<void>;
  readonly onResetLink: () => Promise<void>;
  readonly onResetQuota: () => Promise<void>;
  readonly onDelete: () => Promise<void>;
}

function PlatformRoleControl({
  identity,
  pendingAction,
  onSetPlatformRole,
}: Pick<EditAccountSectionProps, 'identity' | 'pendingAction' | 'onSetPlatformRole'>) {
  const { t } = useTranslation('common');
  const platformReversibleUntil = identity.platform_role === 'admin'
    ? reversibleUntil(identity.platform_role_changed_at)
    : null;
  return (
    <section aria-labelledby="platform-role-actions">
      <CardApp variant="canvas" className="space-y-3">
        <h3 id="platform-role-actions" className="font-display text-base font-medium text-fg dark:text-fg-dark">{t('userDetailPage.account.platformRole.title')}</h3>
        <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">
          {t('userDetailPage.account.platformRole.current')} <span className="font-medium text-fg dark:text-fg-dark">{identity.platform_role ? platformRoleLabel(identity.platform_role, t) : t('userDetailPage.unavailable')}</span>
        </p>
        {platformReversibleUntil && (
          <p role="status" className="rounded-md border border-bronze-border bg-bronze-bg p-2 text-sm text-bronze dark:border-bronze-border-dark dark:bg-bronze-bg-dark dark:text-bronze-dark">
            {t('adminAppManagement.adminPromotionNotice', { until: platformReversibleUntil })}
          </p>
        )}
        <p className="text-sm leading-5 text-fg-secondary dark:text-fg-secondary-dark">
          {t('userDetailPage.account.platformRole.help')}
        </p>
        <div className="flex flex-wrap gap-2">
          {(['viewer', 'editor', 'admin'] as const).map((role) => (
            <ButtonApp
              key={role}
              type="button"
              onClick={() => { void onSetPlatformRole(role); }}
              disabled={pendingAction !== null || identity.platform_role === role}
              label={pendingAction === t('userDetailPage.actions.updatingRole')
                ? t('userDetailPage.account.platformRole.updating')
                : t('userDetailPage.account.platformRole.setRole', { role: platformRoleLabel(role, t) })}
              variant="secondary"
              size="small"
              icon={<Shield className="h-4 w-4" aria-hidden="true" />}
            />
          ))}
        </div>
      </CardApp>
    </section>
  );
}

function SignInAccessControl({
  identity,
  pendingAction,
  onDeactivate,
  onActivate,
}: Pick<EditAccountSectionProps, 'identity' | 'pendingAction' | 'onDeactivate' | 'onActivate'>) {
  const { t } = useTranslation('common');
  return (
    <section aria-labelledby="account-status-actions">
      <CardApp variant="canvas" className="space-y-3">
        <h3 id="account-status-actions" className="font-display text-base font-medium text-fg dark:text-fg-dark">{t('userDetailPage.account.signIn.title')}</h3>
        <p className="text-sm leading-5 text-fg-secondary dark:text-fg-secondary-dark">
          {t('userDetailPage.account.signIn.description')}
        </p>
        <div className="flex flex-wrap gap-2">
        {identity.is_active ? (
          <ButtonApp
            type="button"
            onClick={() => { void onDeactivate(); }}
            disabled={pendingAction !== null}
            label={pendingAction === t('userManagement.deactivatingUser') ? t('userManagement.deactivating') : t('userManagement.deactivate')}
            variant="danger"
            size="small"
            icon={<Ban className="h-4 w-4" aria-hidden="true" />}
          />
        ) : (
          <ButtonApp
            type="button"
            onClick={() => { void onActivate(); }}
            disabled={pendingAction !== null}
            label={pendingAction === t('userManagement.activatingUser') ? t('userManagement.activating') : t('userManagement.activate')}
            variant="primary"
            size="small"
            icon={<UserCheck className="h-4 w-4" aria-hidden="true" />}
          />
        )}
        </div>
      </CardApp>
    </section>
  );
}

function PasswordAssistanceControl({
  pendingAction,
  onResetLink,
}: Pick<EditAccountSectionProps, 'pendingAction' | 'onResetLink'>) {
  const { t } = useTranslation('common');
  return (
    <section aria-labelledby="password-reset-actions">
      <CardApp variant="canvas" className="space-y-3">
        <h3 id="password-reset-actions" className="font-display text-base font-medium text-fg dark:text-fg-dark">{t('userDetailPage.account.password.title')}</h3>
        <p className="text-sm leading-5 text-fg-secondary dark:text-fg-secondary-dark">
          {t('userDetailPage.account.password.description')}
        </p>
        <ButtonApp
          type="button"
          onClick={() => { void onResetLink(); }}
          disabled={pendingAction !== null}
          label={pendingAction === t('userDetailPage.actions.generatingResetLink')
            ? t('userDetailPage.account.password.generating')
            : t('userDetailPage.account.password.generate')}
          variant="secondary"
          size="small"
          icon={<Link2 className="h-4 w-4" aria-hidden="true" />}
        />
      </CardApp>
    </section>
  );
}

function MarketplaceQuotaControl({
  pendingAction,
  onResetQuota,
}: Pick<EditAccountSectionProps, 'pendingAction' | 'onResetQuota'>) {
  const { t } = useTranslation('common');
  return (
    <section aria-labelledby="marketplace-quota-actions">
      <CardApp variant="canvas" className="space-y-3">
        <h3 id="marketplace-quota-actions" className="font-display text-base font-medium text-fg dark:text-fg-dark">{t('userDetailPage.account.quota.title')}</h3>
        <p className="text-sm leading-5 text-fg-secondary dark:text-fg-secondary-dark">
          {t('userDetailPage.account.quota.description')}
        </p>
        <ButtonApp
          type="button"
          onClick={() => { void onResetQuota(); }}
          disabled={pendingAction !== null}
          label={pendingAction === t('userManagement.resettingQuota')
            ? t('userDetailPage.account.quota.resetting')
            : t('userDetailPage.account.quota.reset')}
          variant="secondary"
          size="small"
          icon={<RefreshCcw className="h-4 w-4" aria-hidden="true" />}
        />
      </CardApp>
    </section>
  );
}

function DeleteAccountControl({
  ownedAppCount,
  pendingAction,
  onDelete,
}: Pick<EditAccountSectionProps, 'ownedAppCount' | 'pendingAction' | 'onDelete'>) {
  const { t } = useTranslation('common');
  return (
    <section aria-labelledby="delete-user-action">
      <CardApp variant="white" className="space-y-3 border-error dark:border-error-dark">
        <h3 id="delete-user-action" className="font-display text-base font-medium text-error dark:text-error-dark">{t('userDetailPage.account.delete.title')}</h3>
        <p className="text-sm leading-5 text-fg-secondary dark:text-fg-secondary-dark">
          {t('userDetailPage.account.delete.description')}
        </p>
        <ButtonApp
          type="button"
          onClick={() => { void onDelete(); }}
          disabled={pendingAction !== null}
          label={pendingAction === t('userManagement.deletingUser')
            ? t('userDetailPage.account.delete.deleting')
            : t('userDetailPage.account.delete.button')}
          variant="dangerSolid"
          size="small"
          icon={<Trash2 className="h-4 w-4" aria-hidden="true" />}
        />
        {ownedAppCount > 0 && <p className="text-sm font-medium text-error dark:text-error-dark">{t('userDetailPage.account.delete.ownsApps', { count: ownedAppCount })}</p>}
      </CardApp>
    </section>
  );
}

function EditAccountSection({
  identity,
  isProtected,
  isLocalMode,
  canResetQuota,
  ownedAppCount,
  pendingAction,
  onSetPlatformRole,
  onDeactivate,
  onActivate,
  onResetLink,
  onResetQuota,
  onDelete,
}: EditAccountSectionProps) {
  const { t } = useTranslation('common');
  return (
    <SectionCard
      title={t('userDetailPage.account.title')}
      description={t('userDetailPage.account.description')}
    >
      <div className="space-y-6">
        {identity.permissions.can_change_platform_role && (
          <PlatformRoleControl identity={identity} pendingAction={pendingAction} onSetPlatformRole={onSetPlatformRole} />
        )}
        {!isProtected && (
          <>
            {/* Same server-side rule as deleting the user (24 h window between admins). */}
            {identity.permissions.can_delete_user && (
              <SignInAccessControl identity={identity} pendingAction={pendingAction} onDeactivate={onDeactivate} onActivate={onActivate} />
            )}
            {isLocalMode && identity.auth_method === 'local' && (
              <PasswordAssistanceControl pendingAction={pendingAction} onResetLink={onResetLink} />
            )}
            {canResetQuota && <MarketplaceQuotaControl pendingAction={pendingAction} onResetQuota={onResetQuota} />}
          </>
        )}
        {identity.permissions.can_delete_user && (
          <DeleteAccountControl ownedAppCount={ownedAppCount} pendingAction={pendingAction} onDelete={onDelete} />
        )}
        {pendingAction && <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">{withEllipsis(pendingAction)}</p>}
      </div>
    </SectionCard>
  );
}

function UserHeader({ identity, displayName }: { readonly identity: DetailIdentity; readonly displayName: string }) {
  const { t } = useTranslation('common');
  const avatarUrl = useAuthenticatedImage(
    identity.user_id,
    identity.avatar_updated_at,
    (version) => apiService.getUserAvatar(identity.user_id, version),
  );
  return (
    <header>
      <CardApp variant="canvas" className="overflow-hidden p-6">
        <div className="flex flex-col gap-5 sm:flex-row sm:items-center sm:justify-between">
          <div className="flex min-w-0 items-center gap-4">
            <UserAvatar name={identity.name} email={identity.email} src={avatarUrl} size={56} />
            <div className="min-w-0">
              <p className="mb-1 text-xs font-medium uppercase tracking-wide text-fg-tertiary dark:text-fg-tertiary-dark">{t('userDetailPage.header.platformUser')}</p>
              <Title
                titulo={displayName}
                subtitulo={unavailable(identity.email, t)}
                variant="titSecundario"
                titleMarginBottom={2}
                subtitleMarginBottom={0}
              />
              <p className="mt-2 text-xs text-fg-tertiary dark:text-fg-tertiary-dark">{t('userDetailPage.header.userId', { id: identity.user_id })}</p>
            </div>
          </div>
          <div className="flex flex-wrap gap-2 sm:justify-end">
            <Badge label={t(identity.is_active ? 'userDetailPage.header.accountActive' : 'userDetailPage.header.accountInactive')} variant={identity.is_active ? 'success' : 'default'} />
            {identity.is_omniadmin && <Badge label={t('userManagement.omniadmin')} variant="secondary" />}
          </div>
        </div>
      </CardApp>
    </header>
  );
}

function UserSummaryCards({ detail }: { readonly detail: UserDetail }) {
  const { t } = useTranslation('common');
  return (
    <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
      {[
        { label: t('userDetailPage.summary.ownedApps'), value: detail.owned_apps.length, detail: t('userDetailPage.summary.ownedAppsDetail') },
        { label: t('userDetailPage.summary.memberships'), value: detail.collaborations.length, detail: t('userDetailPage.summary.membershipsDetail') },
        { label: t('userDetailPage.summary.apiKeys'), value: detail.api_keys.length, detail: t('userDetailPage.summary.apiKeysDetail') },
        {
          label: t('userDetailPage.summary.llmCalls'),
          value: detail.usage?.call_count ?? 0,
          detail: t('userDetailPage.summary.since', { date: formatDate(detail.usage?.billing_period_start, t) }),
        },
      ].map((item) => (
        <CardApp key={item.label} className="p-4">
          <p className="text-sm font-medium text-fg-secondary dark:text-fg-secondary-dark">{item.label}</p>
          <p className="mt-2 font-display text-3xl font-normal tracking-tight text-ink dark:text-ink-dark">{item.value}</p>
          <p className="mt-1 text-xs text-fg-tertiary dark:text-fg-tertiary-dark">{item.detail}</p>
        </CardApp>
      ))}
    </div>
  );
}

function IdentitySection({ identity }: { readonly identity: DetailIdentity }) {
  const { t } = useTranslation('common');
  return (
    <SectionCard
      title={t('userDetailPage.identity.title')}
      description={t('userDetailPage.identity.description')}
    >
      <dl className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
        <div><dt className={labelClass}>{t('userDetailPage.identity.userId')}</dt><dd className={valueClass}>{identity.user_id}</dd></div>
        <div><dt className={labelClass}>{t('userDetailPage.identity.name')}</dt><dd className={valueClass}>{unavailable(identity.name, t)}</dd></div>
        <div><dt className={labelClass}>{t('userDetailPage.identity.email')}</dt><dd className={valueClass}>{unavailable(identity.email, t)}</dd></div>
        <div><dt className={labelClass}>{t('userDetailPage.identity.created')}</dt><dd className={valueClass}>{formatDate(identity.created_at, t)}</dd></div>
        <div><dt className={labelClass}>{t('userDetailPage.identity.authMethod')}</dt><dd className={valueClass}>{unavailable(identity.auth_method, t)}</dd></div>
        <div>
          <dt className={labelClass}>{t('userDetailPage.identity.emailVerification')}</dt>
          <dd className={valueClass}>{t(identity.email_verified ? 'userDetailPage.identity.verified' : 'userDetailPage.identity.notVerified')}</dd>
        </div>
      </dl>
    </SectionCard>
  );
}

function deriveAccessState(detail: UserDetail, adminApps: AdminAppOption[], selectedAppRole: AppAccessRole) {
  const memberAppIds = new Set(
    detail.collaborations
      .filter((membership) => membership.role !== 'owner' && membership.status === 'accepted')
      .map((membership) => membership.app_id),
  );
  const ownedAppIds = new Set(detail.owned_apps.map((app) => app.app_id));
  const grantableAppIds = new Set(detail.grantable_app_ids);
  const allowedAppRoles = getAllowedAppRoles(detail.identity.platform_role);
  return {
    hasPausedAccess: detail.owned_apps.some((app) => app.is_frozen) || detail.collaborations.some((membership) => membership.is_frozen),
    selectableApps: adminApps.filter((app) => grantableAppIds.has(app.app_id) && !memberAppIds.has(app.app_id) && !ownedAppIds.has(app.app_id)),
    allowedAppRoles,
    selectedGrantRole: allowedAppRoles.includes(selectedAppRole) ? selectedAppRole : 'viewer',
  };
}

function buildDeleteDialogUser(identity: DetailIdentity, source: UserDetail, t: CommonT): User {
  return {
    user_id: identity.user_id,
    email: identity.email ?? t('userDetailPage.unavailable'),
    name: identity.name ?? undefined,
    created_at: identity.created_at ?? '',
    owned_apps_count: source.owned_apps.length,
    api_keys_count: source.api_keys.length,
    is_active: identity.is_active,
    is_omniadmin: identity.is_omniadmin,
  };
}

type UserDetailTab = 'details' | 'history';

// DOM ids of the tab buttons (Tabs uses the tab id as the element id), unique on the page.
const USER_DETAIL_TAB_IDS: Record<UserDetailTab, string> = {
  details: 'user-detail-tab-details',
  history: 'user-detail-tab-history',
};

function UserDetailPage() {
  const { userId: routeUserId } = useParams<{ userId: string }>();
  const { t } = useTranslation('common');
  const parsedUserId = Number(routeUserId);
  const userId = Number.isSafeInteger(parsedUserId) && parsedUserId > 0 ? parsedUserId : null;
  const confirm = useConfirm();
  const mutate = useApiMutation();
  const navigate = useNavigate();
  const { user: currentUser } = useUser();
  const { authMode, isLoading: modeLoading } = useDeploymentMode();
  const isLocalMode = !modeLoading && authMode === 'local';

  const [detailState, setDetailState] = useState<DetailState | null>(null);
  const [pendingAction, setPendingAction] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionSuccess, setActionSuccess] = useState<string | null>(null);
  const [resetLinkState, setResetLinkState] = useState<ResetLinkState | null>(null);
  const [deleteDialogUser, setDeleteDialogUser] = useState<User | null>(null);
  const [transferApp, setTransferApp] = useState<{ readonly id: number; readonly name: string | null } | null>(null);
  const [blockApp, setBlockApp] = useState<{ readonly id: number; readonly name: string | null } | null>(null);
  // Tab in the URL (?tab=history) so a reload or a shared link opens the same tab.
  const [searchParams, setSearchParams] = useSearchParams();
  const pageTab: UserDetailTab = searchParams.get('tab') === 'history' ? 'history' : 'details';
  const [transferRecipient, setTransferRecipient] = useState<User | null>(null);
  const [adminApps, setAdminApps] = useState<AdminAppOption[]>([]);
  const [adminAppsError, setAdminAppsError] = useState<string | null>(null);
  const [selectedAppId, setSelectedAppId] = useState('');
  const [selectedAppRole, setSelectedAppRole] = useState<AppAccessRole>('editor');
  const [selectedMetricsApp, setSelectedMetricsApp] = useState<AdminAppOption | null>(null);
  const requestIdRef = useRef(0);
  const actionLockRef = useRef(false);
  const routeUserIdRef = useRef(userId);
  routeUserIdRef.current = userId;

  const loadDetail = useCallback(async (requestedUserId = userId): Promise<boolean> => {
    if (requestedUserId === null) {
      setDetailState({ userId: null, status: 'not-found' });
      return false;
    }
    if (routeUserIdRef.current !== requestedUserId) return false;

    const requestId = ++requestIdRef.current;
    setDetailState({ userId: requestedUserId, status: 'loading' });
    try {
      const detail = await adminService.getUser(requestedUserId);
      if (requestId !== requestIdRef.current || routeUserIdRef.current !== requestedUserId) return false;
      setDetailState({ userId: requestedUserId, status: 'success', detail });
      return true;
    } catch (error: unknown) {
      if (requestId !== requestIdRef.current || routeUserIdRef.current !== requestedUserId) return false;
      if (error instanceof ApiError && error.status === 404) {
        setDetailState({ userId: requestedUserId, status: 'not-found' });
      } else {
        setDetailState({
          userId: requestedUserId,
          status: 'error',
          message: errorMessage(error, t('userDetailPage.loadErrorFallback')),
        });
      }
      return false;
    }
  }, [userId, t]);

  const refreshDetail = useCallback(async (targetUserId: number): Promise<UserDetail | null> => {
    if (routeUserIdRef.current !== targetUserId) return null;
    try {
      const latestDetail = await adminService.getUser(targetUserId);
      if (routeUserIdRef.current !== targetUserId) return null;
      setDetailState({ userId: targetUserId, status: 'success', detail: latestDetail });
      return latestDetail;
    } catch (error: unknown) {
      if (routeUserIdRef.current === targetUserId) {
        setActionError(t('userDetailPage.actions.refreshFailed', { error: errorMessage(error, t('userManagement.unknownError')) }));
      }
      return null;
    }
  }, [t]);

  useEffect(() => {
    setSelectedMetricsApp(null);
    setResetLinkState(null);
    setDeleteDialogUser(null);
    setActionError(null);
    setActionSuccess(null);
    if (userId === null) {
      setDetailState({ userId: null, status: 'not-found' });
      return;
    }
    void loadDetail();
    return () => {
      requestIdRef.current += 1;
    };
  }, [loadDetail, userId]);

  useEffect(() => {
    let active = true;
    void adminService.getApps()
      .then((apps) => {
        if (active) setAdminApps(apps);
      })
      .catch((error: unknown) => {
        if (active) setAdminAppsError(errorMessage(error, t('userDetailPage.loadAppsFailed')));
      });
    return () => {
      active = false;
    };
  }, [t]);

  const openAppMetrics = useCallback((appId: number, appName: string | null) => {
    setSelectedMetricsApp({ app_id: appId, name: appName });
  }, []);

  const visibleState: DetailState =
    detailState?.userId === userId ? detailState : { userId, status: userId === null ? 'not-found' : 'loading' };
  const detail = visibleState.status === 'success' ? visibleState.detail : null;
  const identity = detail?.identity;
  const isSelf = identity !== undefined && currentUser?.user_id === identity.user_id;
  const isProtectedTarget = identity?.is_omniadmin === true;
  const isProtected = isSelf || isProtectedTarget;
  const displayName = identity?.name || identity?.email || t('userDetailPage.defaultDisplayName');
  const ownedAppCount = detail?.owned_apps.length ?? 0;

  async function runMutation(
    targetUserId: number,
    action: string,
    operation: () => Promise<unknown>,
    successFallback: string,
    confirmOptions?: Parameters<typeof confirm>[0],
  ): Promise<void> {
    if (actionLockRef.current) return;
    actionLockRef.current = true;
    setPendingAction(action);
    setActionError(null);
    setActionSuccess(null);

    try {
      if (confirmOptions && !(await confirm(confirmOptions))) return;
      if (routeUserIdRef.current !== targetUserId) return;
      const result = await mutate(operation, {
        loading: withEllipsis(action),
        success: (data) => resultMessage(data) || successFallback,
        error: (error) => {
          const message = errorMessage(error, t('userDetailPage.actions.failed', { action: stripEllipsis(action) }));
          if (routeUserIdRef.current === targetUserId) setActionError(message);
          return message;
        },
      });
      if (!result) return;

      if (routeUserIdRef.current !== targetUserId) return;
      const refreshed = await refreshDetail(targetUserId);
      if (refreshed && routeUserIdRef.current === targetUserId) setActionSuccess(resultMessage(result) || successFallback);
    } finally {
      actionLockRef.current = false;
      setPendingAction(null);
    }
  }

  async function handleSetPlatformRole(role: 'viewer' | 'editor' | 'admin'): Promise<void> {
    if (!identity) return;
    const roleLabel = platformRoleLabel(role, t);
    const downgradeWarning = role === 'viewer' && ownedAppCount > 0;
    const changeRoleMessage = t('userManagement.changeRoleMessage', { name: displayName, role: roleLabel });
    let message = changeRoleMessage;
    if (downgradeWarning) {
      message = t('userManagement.roleDowngradeWithApps', {
        name: displayName,
        count: ownedAppCount,
        appLabel: t(ownedAppCount === 1 ? 'userManagement.appSingular' : 'userManagement.appPlural'),
      });
    } else if (role === 'admin') {
      message = `${changeRoleMessage}\n\n${t('adminAppManagement.adminPromotionWarning', { until: adminPromotionDeadline() })}`;
    }
    await runMutation(
      identity.user_id,
      t('userDetailPage.actions.updatingRole'),
      () => adminService.setPlatformRole(identity.user_id, role),
      t('userDetailPage.success.roleUpdated'),
      {
        title: t('userManagement.setRoleTitle', { role: roleLabel }),
        message,
        variant: downgradeWarning ? 'warning' : undefined,
        confirmLabel: t('userManagement.confirm'),
      },
    );
  }

  async function handleGrantAppAccess(event: SubmitEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    if (!identity || !selectedAppId) return;
    const role = identity.platform_role === 'viewer' ? 'viewer' : selectedAppRole;
    await runMutation(
      identity.user_id,
      t('userDetailPage.actions.grantingAccess'),
      () => adminService.setUserAppRole(identity.user_id, Number(selectedAppId), role),
      t('userDetailPage.success.accessGranted'),
      role === 'administrator'
        ? {
            title: t('userDetailPage.confirm.grantAdminTitle'),
            message: t('adminAppManagement.adminPromotionWarning', { until: adminPromotionDeadline() }),
            confirmLabel: t('userManagement.confirm'),
          }
        : undefined,
    );
  }

  async function handleSetAppRole(appId: number, role: AppAccessRole): Promise<void> {
    if (!identity) return;
    await runMutation(
      identity.user_id,
      t('userDetailPage.actions.updatingAppRole'),
      () => adminService.setUserAppRole(identity.user_id, appId, role),
      t('userDetailPage.success.appRoleUpdated'),
      role === 'administrator'
        ? {
            title: t('userDetailPage.confirm.makeAppAdminTitle'),
            message: t('adminAppManagement.adminPromotionWarning', { until: adminPromotionDeadline() }),
            confirmLabel: t('userManagement.confirm'),
          }
        : undefined,
    );
  }

  async function handleRemoveAppAccess(appId: number, appName: string | null): Promise<void> {
    if (!identity) return;
    const targetAppLabel = appLabel(appName, appId, t);
    await runMutation(
      identity.user_id,
      t('userDetailPage.actions.removingAccess'),
      () => adminService.removeUserAppAccess(identity.user_id, appId),
      t('userDetailPage.success.accessRemoved'),
      {
        title: t('userDetailPage.confirm.removeAccessTitle'),
        message: t('userDetailPage.confirm.removeAccessMessage', { name: displayName, app: targetAppLabel }),
        variant: 'warning',
        confirmLabel: t('userDetailPage.memberships.removeAccess'),
      },
    );
  }

  async function handleToggleAppBlock(
    appId: number,
    appName: string | null,
    blocked: boolean,
  ): Promise<void> {
    if (!identity) return;
    if (blocked) {
      // Blocking needs a reason: the dialog asks for it, then handleConfirmBlockApp runs the block.
      setBlockApp({ id: appId, name: appName });
      return;
    }
    await runMutation(
      identity.user_id,
      t('adminAppManagement.unblocking'),
      () => adminService.setAppBlocked(appId, false),
      t('adminAppManagement.unblockedSuccess'),
    );
  }

  async function handleConfirmBlockApp(reason: string): Promise<void> {
    if (!identity || !blockApp) return;
    const appId = blockApp.id;
    setBlockApp(null);
    await runMutation(
      identity.user_id,
      t('adminAppManagement.blocking'),
      () => adminService.setAppBlocked(appId, true, reason),
      t('adminAppManagement.blockedSuccess'),
    );
  }

  function handleOpenTransferApp(appId: number, appName: string | null): void {
    setTransferRecipient(null);
    setTransferApp({ id: appId, name: appName });
  }

  async function handleConfirmTransferApp(): Promise<void> {
    if (!identity || !transferApp || !transferRecipient) return;
    const { id: appId, name: appName } = transferApp;
    const newOwner = transferRecipient;
    const targetApp = appLabel(appName, appId, t);
    setTransferApp(null);
    setTransferRecipient(null);
    await runMutation(
      identity.user_id,
      t('adminAppManagement.transferring'),
      () => adminService.transferAppOwner(appId, newOwner.user_id),
      t('adminAppManagement.transferSuccess'),
      {
        title: t('adminAppManagement.transferConfirmTitle'),
        message: t('adminAppManagement.transferConfirmMessage', { app: targetApp, user: newOwner.email }),
        variant: 'warning',
        confirmLabel: t('adminAppManagement.transferApp'),
        requiredText: targetApp,
      },
    );
  }

  async function handleDeleteApp(appId: number, appName: string | null): Promise<void> {
    if (!identity) return;
    const targetApp = appLabel(appName, appId, t);
    await runMutation(
      identity.user_id,
      t('adminAppManagement.deleting'),
      () => adminService.deleteApp(appId),
      t('adminAppManagement.deletedSuccess'),
      {
        title: t('adminAppManagement.deleteConfirmTitle'),
        message: t('adminAppManagement.deleteConfirmMessage', { app: targetApp }),
        variant: 'danger',
        confirmLabel: t('adminAppManagement.delete'),
        requiredText: targetApp,
      },
    );
  }

  async function handleSetAPIKeyStatus(keyId: number, keyName: string, isActive: boolean): Promise<void> {
    if (!identity) return;
    await runMutation(
      identity.user_id,
      t(isActive ? 'userDetailPage.actions.reactivatingKey' : 'userDetailPage.actions.deactivatingKey'),
      () => adminService.setUserAPIKeyStatus(identity.user_id, keyId, isActive),
      t(isActive ? 'userDetailPage.success.keyReactivated' : 'userDetailPage.success.keyDeactivated'),
      isActive ? undefined : {
        title: t('userDetailPage.confirm.deactivateKeyTitle'),
        message: t('userDetailPage.confirm.deactivateKeyMessage', { name: keyName }),
        variant: 'warning',
        confirmLabel: t('userDetailPage.confirm.deactivateKey'),
      },
    );
  }

  async function handleDeactivate(): Promise<void> {
    if (!identity) return;
    await runMutation(
      identity.user_id,
      t('userManagement.deactivatingUser'),
      () => adminService.deactivateUser(identity.user_id),
      t('userManagement.userDeactivated'),
      {
        title: t('userManagement.deactivateTitle'),
        message: t('userManagement.deactivateMessage', { name: displayName }),
        variant: 'warning',
        confirmLabel: t('userManagement.deactivate'),
      },
    );
  }

  async function handleActivate(): Promise<void> {
    if (!identity) return;
    await runMutation(
      identity.user_id,
      t('userManagement.activatingUser'),
      () => adminService.activateUser(identity.user_id),
      t('userManagement.userActivated'),
    );
  }

  async function handleResetQuota(): Promise<void> {
    if (!identity) return;
    await runMutation(
      identity.user_id,
      t('userManagement.resettingQuota'),
      () => adminService.resetUserMarketplaceQuota(identity.user_id),
      t('userDetailPage.success.quotaReset'),
      {
        title: t('userManagement.resetQuotaTitle'),
        message: t('userManagement.resetQuotaMessage', { name: displayName }),
        variant: 'warning',
        confirmLabel: t('userManagement.resetQuota'),
      },
    );
  }

  async function handleResetLink(): Promise<void> {
    if (!identity || actionLockRef.current) return;
    const targetUserId = identity.user_id;
    actionLockRef.current = true;
    setPendingAction(t('userDetailPage.actions.generatingResetLink'));
    setActionError(null);
    setActionSuccess(null);
    try {
      const result = await adminService.issueResetLink(targetUserId);
      if (routeUserIdRef.current !== targetUserId) return;
      setResetLinkState({ token: result.set_password_token, expiresAt: result.expires_at });
      setActionSuccess(t('userDetailPage.success.resetLinkGenerated'));
      await refreshDetail(targetUserId);
    } catch (error: unknown) {
      if (routeUserIdRef.current === targetUserId) {
        setActionError(t('userManagement.resetLinkFailed', { error: errorMessage(error, t('userManagement.unknownError')) }));
      }
    } finally {
      actionLockRef.current = false;
      setPendingAction(null);
    }
  }

  function toDeleteDialogUser(source: UserDetail): User {
    if (!identity) {
      throw new Error('A loaded user is required to open the delete dialog.');
    }
    return buildDeleteDialogUser(identity, source, t);
  }

  async function handleDelete(): Promise<void> {
    if (!identity || !detail || actionLockRef.current) return;
    const targetUserId = identity.user_id;
    if (ownedAppCount > 0) {
      setDeleteDialogUser(toDeleteDialogUser(detail));
      return;
    }

    actionLockRef.current = true;
    setPendingAction(t('userManagement.deletingUser'));
    setActionError(null);
    setActionSuccess(null);
    try {
      const ok = await confirm({
        title: t('userManagement.deleteTitle'),
        message: t('userManagement.deleteMessage', { name: displayName }),
        variant: 'danger',
        confirmLabel: t('userManagement.delete'),
      });
      if (!ok || routeUserIdRef.current !== targetUserId) return;

      try {
        const result = await adminService.deleteUser(targetUserId);
        if (routeUserIdRef.current !== targetUserId) return;
        void mutate(() => Promise.resolve(result), {
          loading: withEllipsis(t('userManagement.deletingUser')),
          success: (data) => data.message,
          error: (error) => errorMessage(error, t('userManagement.deleteFailed')),
        });
        navigate('/admin/users');
      } catch (error: unknown) {
        if (error instanceof OwnedAppsError) {
          const latestDetail = await refreshDetail(targetUserId);
          if (latestDetail && routeUserIdRef.current === targetUserId) {
            setDeleteDialogUser(toDeleteDialogUser(latestDetail));
          }
        } else {
          if (routeUserIdRef.current !== targetUserId) return;
          setActionError(errorMessage(error, t('userManagement.deleteFailed')));
          void mutate(() => Promise.reject(error), {
            loading: withEllipsis(t('userManagement.deletingUser')),
            success: t('userManagement.userDeleted'),
            error: (cause) => errorMessage(cause, t('userManagement.deleteFailed')),
          });
        }
      }
    } finally {
      actionLockRef.current = false;
      setPendingAction(null);
    }
  }

  if (visibleState.status !== 'success') {
    return <DetailFallback state={visibleState} onRetry={() => { void loadDetail(); }} />;
  }

  if (!detail || !identity) return null;

  const access = deriveAccessState(detail, adminApps, selectedAppRole);
  const { allowedAppRoles, selectedGrantRole } = access;

  return (
    <div className="mx-auto max-w-6xl space-y-6">
      <BackToUsersLink />

      <UserHeader identity={identity} displayName={displayName} />

      <div role="status" aria-live="polite" className="sr-only">
        {pendingAction ? t('userDetailPage.actions.inProgress', { action: stripEllipsis(pendingAction) }) : actionSuccess ?? ''}
      </div>
      {actionError && <Alert type="error" title={t('userDetailPage.actions.failedTitle')} message={actionError} />}
      {actionSuccess && (
        <div aria-hidden="true">
          <Alert type="success" title={t('userDetailPage.actions.completedTitle')} message={actionSuccess} />
        </div>
      )}

      <UserSummaryCards detail={detail} />

      {access.hasPausedAccess && (
        <Alert
          type="info"
          title={t('userDetailPage.pausedAlert.title')}
          message={t('userDetailPage.pausedAlert.message')}
        />
      )}

      <Tabs
        tabs={[
          { id: USER_DETAIL_TAB_IDS.details, label: t('userDetailPage.tabs.details') },
          { id: USER_DETAIL_TAB_IDS.history, label: t('userDetailPage.history.title') },
        ]}
        activeTab={USER_DETAIL_TAB_IDS[pageTab]}
        onChange={(id) => {
          setSearchParams((current) => {
            const next = new URLSearchParams(current);
            if (id === USER_DETAIL_TAB_IDS.history) next.set('tab', 'history');
            else next.delete('tab');
            return next;
          }, { replace: true });
        }}
      />

      {pageTab === 'history' ? (
        <div role="tabpanel" id={`${USER_DETAIL_TAB_IDS.history}-panel`} aria-labelledby={USER_DETAIL_TAB_IDS.history}>
          <UserActionHistory userId={identity.user_id} reloadKey={detail} />
        </div>
      ) : (
        <div role="tabpanel" id={`${USER_DETAIL_TAB_IDS.details}-panel`} aria-labelledby={USER_DETAIL_TAB_IDS.details} className="space-y-6">
          <IdentitySection identity={identity} />

          <OwnedAppsSection
            apps={detail.owned_apps}
            pendingAction={pendingAction}
            onOpenMetrics={openAppMetrics}
            onToggleBlock={(appId, appName, blocked) => { void handleToggleAppBlock(appId, appName, blocked); }}
            onDelete={(appId, appName) => { void handleDeleteApp(appId, appName); }}
            onTransfer={handleOpenTransferApp}
          />

          <BlockAppDialog
            appLabel={blockApp ? appLabel(blockApp.name, blockApp.id, t) : null}
            onCancel={() => setBlockApp(null)}
            onConfirm={(reason) => { void handleConfirmBlockApp(reason); }}
          />

          <Modal
            isOpen={transferApp !== null}
            onClose={() => { setTransferApp(null); setTransferRecipient(null); }}
            title={t('adminAppManagement.transferModalTitle')}
            size="medium"
          >
            <div className="space-y-4">
              <p className="text-sm text-fg-secondary dark:text-fg-secondary-dark">
                {t('adminAppManagement.transferModalDescription', { app: appLabel(transferApp?.name ?? null, transferApp?.id ?? 0, t) })}
              </p>
              <UserPicker
                inputId="app-transfer-user-picker"
                label={t('adminAppManagement.transferRecipientLabel')}
                value={transferRecipient}
                onSelect={setTransferRecipient}
                onClear={() => setTransferRecipient(null)}
                excludeUserId={identity.user_id}
              />
              <div className="flex justify-end gap-2">
                <button
                  type="button"
                  onClick={() => { setTransferApp(null); setTransferRecipient(null); }}
                  className="px-4 py-2 text-sm rounded-md border border-line dark:border-line-dark text-fg dark:text-fg-dark"
                >
                  {t('cancel')}
                </button>
                <button
                  type="button"
                  onClick={() => { void handleConfirmTransferApp(); }}
                  disabled={!transferRecipient}
                  className="px-4 py-2 text-sm rounded-md bg-accent text-ink-on disabled:opacity-50"
                >
                  {t('adminAppManagement.transferApp')}
                </button>
              </div>
            </div>
          </Modal>

          <AppMembershipsSection
            identity={identity}
            onOpenMetrics={openAppMetrics}
            collaborations={detail.collaborations}
            pendingAction={pendingAction}
            adminAppsError={adminAppsError}
            adminAppsCount={adminApps.length}
            selectableApps={access.selectableApps}
            allowedAppRoles={allowedAppRoles}
            selectedAppId={selectedAppId}
            selectedGrantRole={selectedGrantRole}
            onSelectedAppIdChange={setSelectedAppId}
            onSelectedAppRoleChange={setSelectedAppRole}
            onGrantAccess={handleGrantAppAccess}
            onSetAppRole={handleSetAppRole}
            onRemoveAppAccess={handleRemoveAppAccess}
            onToggleBlock={(appId, appName, blocked) => { void handleToggleAppBlock(appId, appName, blocked); }}
            onDeleteApp={(appId, appName) => { void handleDeleteApp(appId, appName); }}
          />

          <ApiKeysSection
            apiKeys={detail.api_keys}
            pendingAction={pendingAction}
            onSetAPIKeyStatus={handleSetAPIKeyStatus}
          />

          <EditAccountSection
            identity={identity}
            isProtected={isProtected}
            isLocalMode={isLocalMode}
            canResetQuota={Boolean(currentUser?.is_omniadmin)}
            ownedAppCount={ownedAppCount}
            pendingAction={pendingAction}
            onSetPlatformRole={handleSetPlatformRole}
            onDeactivate={handleDeactivate}
            onActivate={handleActivate}
            onResetLink={handleResetLink}
            onResetQuota={handleResetQuota}
            onDelete={handleDelete}
          />
        </div>
      )}

      {resetLinkState && (
        <OneTimeLinkModal
          isOpen
          onClose={() => setResetLinkState(null)}
          token={resetLinkState.token}
          expiresAt={resetLinkState.expiresAt}
          title={t('userManagement.passwordResetLinkTitle')}
        />
      )}
      {selectedMetricsApp && (
        <AdminAppMetricsModal
          appId={selectedMetricsApp.app_id}
          appName={appLabel(selectedMetricsApp.name, selectedMetricsApp.app_id, t)}
          onClose={() => setSelectedMetricsApp(null)}
        />
      )}
      {deleteDialogUser && (
        <DeleteUserDialog
          isOpen
          targetUser={deleteDialogUser}
          onClose={() => setDeleteDialogUser(null)}
          onDeleted={() => {
            setDeleteDialogUser(null);
            navigate('/admin/users');
          }}
        />
      )}
    </div>
  );
}

export default UserDetailPage;
