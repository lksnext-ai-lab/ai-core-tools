import { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { CheckCircle2, RefreshCw } from 'lucide-react';
import Alert from '../ui/Alert';
import ButtonApp from '../ui/ButtonApp';
import { apiService, ApiError } from '../../services/api';
import type { A2AConnectionDetail, A2ARefreshDiff, A2ARefreshResponse, A2ATestResult } from '../../types/a2aConnection';
import { describeA2AError, isA2AErrorCode } from '../../utils/a2aConnections';

export type A2AMaintenanceAction = 'test' | 'refresh';

export interface A2AConnectionMaintenanceProps {
  readonly appId: number;
  readonly detail: A2AConnectionDetail;
  /** The action in flight anywhere in the form (they exclude each other). */
  readonly busy: boolean;
  readonly onActionChange: (action: A2AMaintenanceAction | null) => void;
  readonly onRefreshed: (result: A2ARefreshResponse) => void;
  /** The backend says someone else changed the connection: reload it. */
  readonly onChanged: () => void;
}

function RefreshDiff({ diff }: Readonly<{ diff: A2ARefreshDiff }>) {
  const { t } = useTranslation('common');
  const f = 'a2aConnectionForm.refresh';
  return (
    <Alert
      type={diff.has_changes ? 'warning' : 'success'}
      polite
      title={t(`${f}.title`)}
      message={
        diff.has_changes ? (
          <ul className="list-disc list-inside">
            {diff.rpc_url_changed && <li>{t(`${f}.rpcUrlChanged`)}</li>}
            {diff.rpc_origin_now_differs && <li>{t(`${f}.rpcOriginNowDiffers`)}</li>}
            {diff.removed_selected_skills.length > 0 && (
              <li>
                {t(`${f}.removedSkills`, {
                  count: diff.removed_selected_skills.length,
                  skills: diff.removed_selected_skills.join(', '),
                })}
              </li>
            )}
            {diff.security_changed && <li>{t(`${f}.securityChanged`)}</li>}
            {diff.input_modes_changed && <li>{t(`${f}.inputModesChanged`)}</li>}
          </ul>
        ) : (
          t(`${f}.noChanges`)
        )
      }
    />
  );
}

/** Test and Refresh of a saved connection. Results and failures are shown inline, next to the buttons. */
export function A2AConnectionMaintenance({
  appId,
  detail,
  busy,
  onActionChange,
  onRefreshed,
  onChanged,
}: Readonly<A2AConnectionMaintenanceProps>) {
  const { t } = useTranslation('common');
  const f = 'a2aConnectionForm';
  const testRef = useRef<HTMLButtonElement>(null);
  const refreshRef = useRef<HTMLButtonElement>(null);
  const [testResult, setTestResult] = useState<A2ATestResult | null>(null);
  const [diff, setDiff] = useState<A2ARefreshDiff | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [running, setRunning] = useState<A2AMaintenanceAction | null>(null);

  async function run(action: A2AMaintenanceAction) {
    setTestResult(null);
    setDiff(null);
    setFailure(null);
    setRunning(action);
    onActionChange(action);
    try {
      if (action === 'test') {
        setTestResult(await apiService.testA2AConnection(appId, detail.id));
      } else {
        const result = await apiService.refreshA2AConnection(appId, detail.id);
        onRefreshed(result);
        setDiff(result.diff);
      }
    } catch (err) {
      if (err instanceof ApiError && err.errorCode === 'A2A_CONNECTION_CHANGED') onChanged();
      setFailure(describeA2AError(err, t, t(`${f}.actions.${action === 'test' ? 'testFailed' : 'refreshFailed'}`)));
    } finally {
      setRunning(null);
      onActionChange(null);
      // The button was disabled while running: give the focus back to it.
      requestAnimationFrame(() => (action === 'test' ? testRef : refreshRef).current?.focus());
    }
  }

  return (
    <section aria-labelledby="a2a-maintenance-title" className="space-y-3">
      <h3 id="a2a-maintenance-title" className="text-sm font-semibold text-fg dark:text-fg-dark">
        {t(`${f}.actions.title`)}
      </h3>
      <div className="flex flex-wrap gap-2">
        <ButtonApp
          ref={testRef}
          label={running === 'test' ? t('a2aConnectionsPage.testing') : t('a2aConnectionsPage.test')}
          onClick={() => void run('test')}
          disabled={busy}
          loading={running === 'test'}
          variant="secondary"
          size="medium"
          icon={<CheckCircle2 className="w-4 h-4" aria-hidden="true" />}
        />
        <ButtonApp
          ref={refreshRef}
          label={running === 'refresh' ? t('a2aConnectionsPage.refreshing') : t('a2aConnectionsPage.refresh')}
          onClick={() => void run('refresh')}
          disabled={busy}
          loading={running === 'refresh'}
          variant="secondary"
          size="medium"
          icon={<RefreshCw className="w-4 h-4" aria-hidden="true" />}
        />
      </div>
      <div className="space-y-2">
        {testResult?.status === 'ok' && <Alert type="success" polite message={t('a2aConnectionsPage.testOk')} />}
        {testResult?.status === 'error' && (
          <Alert
            type="error"
            message={
              isA2AErrorCode(testResult.error_code ?? undefined)
                ? t(`a2aErrors.${testResult.error_code}`)
                : t('a2aConnectionsPage.testFailed')
            }
          />
        )}
        {failure && <Alert type="error" message={failure} />}
        {diff && <RefreshDiff diff={diff} />}
      </div>
    </section>
  );
}

export default A2AConnectionMaintenance;
