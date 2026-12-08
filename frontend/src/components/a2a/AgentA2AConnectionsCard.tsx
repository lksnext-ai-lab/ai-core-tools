import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Network, Settings } from 'lucide-react';
import { apiService } from '../../services/api';
import type { A2AConnectionListItem } from '../../types/a2aConnection';
import Alert from '../ui/Alert';
import { Badge } from '../ui/Badge';
import BackgroundImage from '../ui/BackgroundImage';
import ButtonApp from '../ui/ButtonApp';
import ButtonCard from '../ui/ButtonCard';
import { CardApp } from '../ui/CardApp';
import { A2AConnectionAvailabilityCell, A2AConnectionStatusCell } from './A2AConnectionCells';

export interface AgentA2AConnectionsCardProps {
  readonly appId: number;
  readonly selectedIds: readonly number[];
  /** Called once with the ids of the connections that exist, so the form can drop stale links. */
  readonly onLoaded: (knownIds: readonly number[]) => void;
  readonly onToggle: (connectionId: number) => void;
  /** Linking is EDITOR+; below that the selection is shown read-only. */
  readonly canEdit: boolean;
  readonly onManage: () => void;
}

/** "Remote agents (A2A)" section of the agent form: pick the connections the agent can call as tools. */
export function AgentA2AConnectionsCard({
  appId,
  selectedIds,
  onToggle,
  onLoaded,
  canEdit,
  onManage,
}: AgentA2AConnectionsCardProps) {
  const { t } = useTranslation('common');
  const [connections, setConnections] = useState<A2AConnectionListItem[] | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    apiService
      .getA2AConnections(appId)
      .then((list) => {
        if (cancelled) return;
        setConnections(list);
        onLoaded(list.map((connection) => connection.id));
      })
      .catch(() => {
        if (!cancelled) {
          setConnections([]);
          setLoadFailed(true);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [appId, onLoaded]);

  if (connections === null) return null;

  const selectedCount = connections.filter((connection) => selectedIds.includes(connection.id)).length;

  return (
    <CardApp
      variant="white"
      icon={Network}
      titulo={t('agentFormPage.advanced.a2aTitle')}
      headerExtra={
        <div className="flex items-center gap-3">
          {selectedCount > 0 && (
            <span className="text-sm text-fg-secondary dark:text-fg-secondary-dark">
              {t('agentFormPage.advanced.a2aSelected', { count: selectedCount })}
            </span>
          )}
          <Badge variant="primary" label={t('agentFormPage.advanced.a2aProtocol')} />
        </div>
      }
    >
      {loadFailed ? (
        <>
          <Alert type="error" message={t('agentFormPage.advanced.a2aLoadFailed')} className="mb-4" />
          <ButtonApp
            label={t('agentFormPage.advanced.manageA2a')}
            onClick={onManage}
            variant="secondary"
            size="medium"
            icon={<Settings className="w-4 h-4" />}
          />
        </>
      ) : connections.length > 0 ? (
        <>
          <Alert
            type="info"
            title={t('agentFormPage.advanced.a2aInfoTitle')}
            message={t('agentFormPage.advanced.a2aInfoMessage')}
            className="mb-4"
          />
          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
            {connections.map((connection) => (
              <ButtonCard
                key={connection.id}
                variant="selectable-check"
                selected={selectedIds.includes(connection.id)}
                disabled={!canEdit}
                ariaLabel={t('agentFormPage.advanced.a2aToggle', { name: connection.name })}
                checkboxLabel={connection.name}
                onClick={() => onToggle(connection.id)}
                className="w-full"
              >
                <div className="mt-2 space-y-2">
                  <A2AConnectionStatusCell connection={connection} />
                  <A2AConnectionAvailabilityCell connection={connection} />
                  <div className="text-xs text-fg-secondary dark:text-fg-secondary-dark">
                    {connection.send_files_enabled
                      ? t('agentFormPage.advanced.a2aCanReceiveFiles')
                      : t('agentFormPage.advanced.a2aNoFiles')}
                  </div>
                </div>
              </ButtonCard>
            ))}
          </div>
          <div className="mt-4">
            <ButtonApp
              label={t('agentFormPage.advanced.manageA2a')}
              onClick={onManage}
              variant="secondary"
              size="medium"
              icon={<Settings className="w-4 h-4" />}
            />
          </div>
        </>
      ) : (
        <div className="text-center py-8">
          <BackgroundImage
            icon={Network}
            size={64}
            rounded="rounded-full"
            className="flex items-center justify-center mx-auto mb-4"
          />
          <h4 className="text-lg font-medium text-fg dark:text-fg-dark mb-2">{t('agentFormPage.advanced.noA2a')}</h4>
          <p className="text-fg-tertiary dark:text-fg-tertiary-dark mb-4">
            {t('agentFormPage.advanced.noA2aDescription')}
          </p>
          <ButtonApp
            label={t('agentFormPage.advanced.configureA2a')}
            onClick={onManage}
            variant="primary"
            size="medium"
            icon={<Settings className="w-4 h-4" />}
          />
        </div>
      )}
    </CardApp>
  );
}

export default AgentA2AConnectionsCard;
