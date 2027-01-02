import { Navigate, useParams } from 'react-router-dom';

/**
 * Legacy result URLs (/runs/:runId, /conversation — also sent in output
 * notifications) now open the task's results view with the run selected.
 */
export default function ScheduledTaskRunPage() {
  const { appId, taskId, runId } = useParams();
  const query = runId ? `?run=${encodeURIComponent(runId)}` : '';
  return <Navigate replace to={`/apps/${appId}/scheduled-tasks/${taskId}${query}`} />;
}
