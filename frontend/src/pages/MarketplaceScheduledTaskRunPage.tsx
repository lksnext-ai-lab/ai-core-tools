import { Navigate, useParams } from 'react-router-dom';

/** Legacy marketplace result URLs (/runs/:runId, /conversation) open the task's results view. */
export default function MarketplaceScheduledTaskRunPage() {
  const { taskId, runId } = useParams();
  const query = runId ? `?run=${encodeURIComponent(runId)}` : '';
  return <Navigate replace to={`/marketplace/scheduled-tasks/${taskId}${query}`} />;
}
