import { useState, useEffect, useCallback, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import { Crown, Check, X, UserPlus, Eye, Pencil } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { adminService } from '../../services/admin';
import type { User, UserListResponse } from '../../services/admin';
import Alert from '../../components/ui/Alert';
import { Badge } from '../../components/ui/Badge';
import { ButtonApp } from '../../components/ui/ButtonApp';
import FormField from '../../components/ui/FormField';
import Table from '../../components/ui/Table';
import TablePagination from '../../components/ui/TablePagination';
import CreateLocalUserModal from '../../components/ui/CreateLocalUserModal';
import { useDeploymentMode } from '../../contexts/DeploymentModeContext';
import { errorMessage } from '../../constants/messages';
import { LoadingState } from '../../components/ui/LoadingState';
import Title from '../../components/ui/Title';
import ButtonLink from '../../components/ui/ButtonLink';
import { formatDate as formatYmd } from '../../utils/dateFormat';
import { useConfirm } from '../../contexts/ConfirmContext';
import { useApiMutation } from '../../hooks/useApiMutation';


interface ResetLinkState {
  readonly token: string;
  readonly expiresAt: string;
}

function UsersPage() {
  const { t } = useTranslation('common');
  const navigate = useNavigate();
  const confirm = useConfirm();
  const mutate = useApiMutation();
  const { authMode, isLoading: modeLoading } = useDeploymentMode();

  // Guard against flicker during the /internal/config fetch.
  const isLocalMode = !modeLoading && authMode === 'local';

  const [users, setUsers] = useState<User[]>([]);
  const [loading, setLoading] = useState(true);
  const [currentPage, setCurrentPage] = useState(1);
  const [totalPages, setTotalPages] = useState(1);
  const [totalUsers, setTotalUsers] = useState(0);
  const [searchQuery, setSearchQuery] = useState('');
  const [submittedSearchQuery, setSubmittedSearchQuery] = useState('');
  const [error, setError] = useState<string | null>(null);

  const [showCreateModal, setShowCreateModal] = useState(false);
  const listRequestIdRef = useRef(0);

  const perPage = 10;

  const loadUsers = useCallback(async () => {
    const requestId = ++listRequestIdRef.current;
    try {
      setLoading(true);
      setError(null);
      const response: UserListResponse = await adminService.getUsers(
        currentPage,
        perPage,
        submittedSearchQuery || undefined,
      );
      if (requestId !== listRequestIdRef.current) return;
      setUsers(response.users);
      setTotalPages(response.total_pages);
      setTotalUsers(response.total);
    } catch (err) {
      if (requestId !== listRequestIdRef.current) return;
      console.error('Failed to load users:', err);
      setError(t('userManagement.loadFailed', { error: errorMessage(err, t('userManagement.unknownError')) }));
    } finally {
      if (requestId === listRequestIdRef.current) setLoading(false);
    }
  }, [currentPage, perPage, submittedSearchQuery, t]);

  useEffect(() => {
    void loadUsers();
    return () => {
      listRequestIdRef.current += 1;
    };
  }, [loadUsers]);

  function handleSearch(e: React.FormEvent) {
    e.preventDefault();
    setCurrentPage(1);
    setSubmittedSearchQuery(searchQuery.trim());
  }

  if (loading && users.length === 0) {
    return (
      <div className="space-y-6">
              {/* Page Header */}
              <div className="flex items-center justify-between">
                <Title variant='titPrincipal' titulo={t('userManagement.title')} subtitulo={t('userManagement.subtitle')}></Title>
              </div>

              <LoadingState variant="page" message={t('userManagement.loading')} />
            </div>
    );
  }

  return (
    <div className="space-y-6">
      {error && <Alert type="error" message={error} onDismiss={() => setError(null)} />}

      <div className="flex items-center justify-between">
        <Title variant='titPrincipal' titulo={t('userManagement.title')} subtitulo={t('userManagement.subtitle')}></Title>

        {isLocalMode && (
          <ButtonApp
            label={t('userManagement.createUser')}
            variant="primary"
            size="medium"
            onClick={() => setShowCreateModal(true)}
            icon={<UserPlus className="w-4 h-4" aria-hidden="true" />}
          />
        )}
      </div>

      <div>
        <form onSubmit={handleSearch} className="flex gap-4">
          <div className="flex-1">
            <FormField
              label={t('userManagement.searchUsers')}
              labelClassName="sr-only"
              id="user-search"
              type="text"
              placeholder={t('userManagement.searchPlaceholder')}
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
            />
          </div>
          <ButtonApp
            type="submit"
            label={t('userManagement.search')}
            variant="primary"
            size="small"
          />
        </form>
      </div>

      <div>
        <div className="py-4">
          <h2 className="font-display text-lg font-normal text-fg dark:text-fg-dark flex items-center">
            {t('userManagement.totalUsers', { count: totalUsers })}
          </h2>
        </div>

        <Table
          data={users}
          stickyEdgeColumns
          keyExtractor={(user) => user.user_id}
          onRowClick={(user, event) => {
            if (event.target instanceof Element && event.target.closest('a, button, input, select, textarea')) return;
            navigate(`/admin/users/${user.user_id}`);
          }}
          columns={[
            {
              header: t('userManagement.user'),
              render: (user) => (
                <div>
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-medium text-fg dark:text-fg-dark">
                      {user.name || t('userManagement.noName')}
                    </span>
                    {user.is_omniadmin && (
                      <span className="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-purple-100 text-purple-800 dark:bg-purple-900/40 dark:text-purple-300">
                        <Crown className="w-3 h-3 mr-1" aria-hidden="true" /> {t('userManagement.omniadmin')}
                      </span>
                    )}
                  </div>
                  <div className="text-sm text-fg-secondary dark:text-fg-secondary-dark">{user.email}</div>
                  <ButtonLink
                    label={t('userManagement.viewDetails')}
                    to={`/admin/users/${user.user_id}`}
                    variant="table"
                    size="small"
                    className="mt-1"
                  />
                </div>
              ),
            },
            {
              header: t('userManagement.role'),
              render: (user) => user.platform_role === 'admin' ? (
                <Badge label={t('userManagement.roleAdmin')} variant="success" icon={<Crown className="w-3 h-3" aria-hidden="true" />} />
              ) : user.platform_role === 'editor' ? (
                <Badge label={t('userManagement.roleEditor')} variant="info" icon={<Pencil className="w-3 h-3" aria-hidden="true" />} />
              ) : (
                <Badge label={t('userManagement.roleViewer')} variant="warning" icon={<Eye className="w-3 h-3" aria-hidden="true" />} />
              ),
            },
            {
              header: t('userManagement.status'),
              render: (user) => user.is_active ? (
                <Badge label={t('userManagement.active')} variant="success" icon={<Check className="w-3 h-3" aria-hidden="true" />} />
              ) : (
                <Badge label={t('userManagement.inactive')} variant="default" icon={<X className="w-3 h-3" aria-hidden="true" />} />
              ),
            },
            {
              header: t('userManagement.apps'),
              accessor: 'owned_apps_count',
              className: 'px-6 py-4 whitespace-nowrap text-xs text-fg-secondary dark:text-fg-secondary-dark',
            },
            {
              header: t('userManagement.apiKeys'),
              accessor: 'api_keys_count',
              className: 'px-6 py-4 whitespace-nowrap text-xs text-fg-secondary dark:text-fg-secondary-dark',
            },
            {
              header: t('userManagement.created'),
              render: (user) => formatYmd(user.created_at),
              className: 'px-6 py-4 whitespace-nowrap text-xs text-fg-secondary dark:text-fg-secondary-dark',
            },
          ]}
          rowClassName=""
          emptyMessage={t('userManagement.noUsersFound')}
          emptySubMessage={submittedSearchQuery ? t('userManagement.adjustSearch') : t('userManagement.noUsersYet')}
        />

        <TablePagination
          page={currentPage}
          totalPages={totalPages}
          onPageChange={setCurrentPage}
        />
      </div>

      {isLocalMode && (
        <CreateLocalUserModal
          isOpen={showCreateModal}
          onClose={() => setShowCreateModal(false)}
          onCreated={loadUsers}
        />
      )}

    </div>
  );
}

export default UsersPage;
