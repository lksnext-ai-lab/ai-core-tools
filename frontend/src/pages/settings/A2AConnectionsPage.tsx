import { useRef, useState } from 'react';
import { useParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Bot, Upload } from 'lucide-react';
import { toast } from 'sonner';
import Modal from '../../components/ui/Modal';
import ActionDropdown from '../../components/ui/ActionDropdown';
import ReadOnlyBanner from '../../components/ui/ReadOnlyBanner';
import Alert from '../../components/ui/Alert';
import Table from '../../components/ui/Table';
import ImportModal from '../../components/ui/ImportModal';
import { Badge } from '../../components/ui/Badge';
import { LoadingState } from '../../components/ui/LoadingState';
import { Title } from '../../components/ui/Title';
import ButtonApp from '../../components/ui/ButtonApp';
import BackgroundImage from '../../components/ui/BackgroundImage';
import A2AConnectionForm from '../../components/forms/A2AConnectionForm';
import { A2AConnectionAvailabilityCell, A2AConnectionStatusCell } from '../../components/a2a/A2AConnectionCells';
import { buildA2AConnectionActions } from '../../components/a2a/a2aConnectionActions';
import { useAppRole } from '../../hooks/useAppRole';
import { useA2AConnections } from '../../hooks/useA2AConnections';
import { AppRole } from '../../types/roles';
import { safeHttpUrl, type FormTarget } from '../../utils/a2aConnections';

function A2AConnectionsPage() {
  const { appId } = useParams();
  const numericAppId = appId ? Number.parseInt(appId, 10) : undefined;
  const { t } = useTranslation('common');
  const { hasMinRole, userRole } = useAppRole(appId);
  const canEdit = hasMinRole(AppRole.ADMINISTRATOR);
  const state = useA2AConnections(appId, userRole);
  const { connections, loading, error, clientDisabled, busy, rowHints } = state;
  const [showImportModal, setShowImportModal] = useState(false);
  const [formTarget, setFormTarget] = useState<FormTarget | null>(null);
  const headingRef = useRef<HTMLDivElement>(null);

  async function handleDelete(connection: (typeof connections)[number]) {
    const deleted = await state.remove(connection);
    // The row (and its menu trigger) is gone: keep keyboard focus on the page.
    if (deleted) headingRef.current?.focus();
  }

  const header = (
    <Title
      variant="titSecundario"
      titulo={t('a2aConnectionsPage.title')}
      subtitulo={t('a2aConnectionsPage.subtitle')}
    />
  );

  if (loading) {
    return (
      <div className="p-6 space-y-6">
        {header}
        <LoadingState variant="page" message={t('a2aConnectionsPage.loading')} />
      </div>
    );
  }

  if (error) {
    return (
      <div className="p-6">
        {header}
        <Alert
          type="error"
          message={error}
          onDismiss={() => void state.load()}
          dismissLabel={t('a2aConnectionsPage.retry')}
        />
      </div>
    );
  }

  return (
    <div className="p-6">
      <div className="flex justify-between items-center mb-6">
        <div ref={headingRef} tabIndex={-1} className="outline-none">
          {header}
        </div>
        {canEdit && (
          <div className="flex gap-2">
            <ButtonApp
              label={t('a2aConnectionsPage.import')}
              onClick={() => setShowImportModal(true)}
              icon={<Upload className="w-4 h-4" aria-hidden="true" />}
              variant="secondary"
              size="medium"
            />
            <ButtonApp
              label={t('a2aConnectionsPage.addConnection')}
              onClick={() => setFormTarget({ mode: 'create' })}
              icon={<span aria-hidden="true">+</span>}
              variant="primary"
              size="medium"
            />
          </div>
        )}
      </div>

      {clientDisabled && (
        <Alert
          type="warning"
          title={t('a2aConnectionsPage.disabled.title')}
          message={t('a2aConnectionsPage.disabled.message')}
          className="mb-4"
        />
      )}

      {!canEdit && <ReadOnlyBanner userRole={userRole} minRole={AppRole.ADMINISTRATOR} />}

      {canEdit && (
        <Alert
          type="warning"
          title={t('a2aConnectionsPage.security.title')}
          message={t('a2aConnectionsPage.security.message')}
          polite
          className="mb-4"
        />
      )}

      <Table
        data={connections}
        stickyEdgeColumns
        keyExtractor={(connection) => connection.id.toString()}
        columns={[
          {
            header: t('a2aConnectionsPage.columns.name'),
            render: (connection) => {
              const link = safeHttpUrl(connection.card_url);
              return (
                <div className="flex items-center">
                  <BackgroundImage icon={Bot} size={34} iconSize={17} variant="marron" className="mr-2" />
                  <div className="min-w-0">
                    <div className="text-sm font-medium text-fg dark:text-fg-dark">{connection.name}</div>
                    <code className="text-xs text-fg-secondary dark:text-fg-secondary-dark">
                      {connection.tool_name}
                    </code>
                    {link && (
                      <div className="text-xs truncate max-w-xs">
                        <a
                          href={link}
                          target="_blank"
                          rel="noopener noreferrer"
                          title={link}
                          className="text-info dark:text-info-dark underline"
                        >
                          {link}
                          <span className="sr-only"> ({t('a2aConnectionsPage.opensInNewTab')})</span>
                        </a>
                      </div>
                    )}
                  </div>
                </div>
              );
            },
          },
          {
            header: t('a2aConnectionsPage.columns.remoteAgent'),
            render: (connection) => (
              <span className="text-sm text-fg dark:text-fg-dark">
                {connection.remote_name || (
                  <span className="text-fg-tertiary dark:text-fg-tertiary-dark italic">
                    {t('a2aConnectionsPage.noRemoteName')}
                  </span>
                )}
              </span>
            ),
          },
          {
            header: t('a2aConnectionsPage.columns.verification'),
            render: (connection) => <A2AConnectionStatusCell connection={connection} hint={rowHints[connection.id]} />,
          },
          {
            header: t('a2aConnectionsPage.columns.availability'),
            render: (connection) => <A2AConnectionAvailabilityCell connection={connection} />,
          },
          {
            header: t('a2aConnectionsPage.columns.usedBy'),
            render: (connection) => (
              <span className="text-sm text-fg dark:text-fg-dark">
                {t('a2aConnectionsPage.usedByCount', {
                  count: connection.used_by_count,
                })}
              </span>
            ),
          },
          {
            header: t('a2aConnectionsPage.columns.files'),
            render: (connection) => (
              <Badge
                label={
                  connection.send_files_enabled
                    ? t('a2aConnectionsPage.filesEnabled')
                    : t('a2aConnectionsPage.filesDisabled')
                }
                variant={connection.send_files_enabled ? 'info' : 'default'}
              />
            ),
          },
          {
            header: t('a2aConnectionsPage.columns.actions'),
            sticky: 'right',
            className: 'relative',
            render: (connection) => (
              <ActionDropdown
                actions={buildA2AConnectionActions(connection, {
                  t,
                  role: userRole,
                  canEdit,
                  busy,
                  onExport: (c) => void state.exportConnection(c),
                  onTest: (c) => void state.test(c),
                  onRefresh: (c) => void state.refresh(c),
                  onEdit: (c) => setFormTarget({ mode: 'edit', id: c.id }),
                  onDelete: (c) => void handleDelete(c),
                })}
                triggerText={t('a2aConnectionsPage.columns.actions')}
                size="sm"
                triggerAriaLabel={t('a2aConnectionsPage.actions.menuForConnection', { name: connection.name })}
              />
            ),
          },
        ]}
        emptyIcon={<BackgroundImage icon={Bot} size={64} iconSize={32} />}
        emptyMessage={t('a2aConnectionsPage.empty.title')}
        emptySubMessage={t('a2aConnectionsPage.empty.subtitle')}
      />

      {connections.length === 0 && canEdit && (
        <div className="text-center py-6">
          <ButtonApp
            label={t('a2aConnectionsPage.addFirstConnection')}
            onClick={() => setFormTarget({ mode: 'create' })}
            variant="primary"
            size="medium"
          />
        </div>
      )}

      <Alert
        type="info"
        title={t('a2aConnectionsPage.about.title')}
        className="mt-6"
        message={t('a2aConnectionsPage.about.description')}
      />

      <Modal
        isOpen={formTarget !== null}
        onClose={() => setFormTarget(null)}
        title={formTarget?.mode === 'edit' ? t('a2aConnectionsPage.editTitle') : t('a2aConnectionsPage.createTitle')}
        size="xlarge"
      >
        {formTarget && numericAppId !== undefined && (
          <A2AConnectionForm
            key={formTarget.mode === 'edit' ? `edit-${formTarget.id}` : 'create'}
            appId={numericAppId}
            connectionId={formTarget.mode === 'edit' ? formTarget.id : undefined}
            onSaved={() => {
              toast.success(
                formTarget.mode === 'edit' ? t('a2aConnectionsPage.updated') : t('a2aConnectionsPage.created'),
              );
              setFormTarget(null);
              void state.load();
            }}
            onCancel={() => setFormTarget(null)}
          />
        )}
      </Modal>

      <ImportModal
        isOpen={showImportModal}
        onClose={() => setShowImportModal(false)}
        onImport={async (file, mode, newName) => {
          const result = await state.importConnection(file, mode, newName);
          if (result.success) setShowImportModal(false);
          return result;
        }}
        componentType="a2a_connection"
        componentLabel={t('a2aConnectionsPage.componentLabel')}
      />
    </div>
  );
}

export default A2AConnectionsPage;
