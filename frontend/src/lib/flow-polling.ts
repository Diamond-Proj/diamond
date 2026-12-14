/**
 * Follow a backend request that runs a Globus flow on an endpoint.
 *
 * The backend answers 202 `{ status: 'pending', flow_run_id }` when the run is
 * still going (multi-user endpoints can take minutes to start). This polls
 * `pollUrl(flow_run_id)` until the backend returns anything other than 202,
 * and returns that response for the caller to handle like the original.
 */
export const FLOW_POLL_INTERVAL_MS = 3000;
export const FLOW_POLL_TIMEOUT_MS = 10 * 60 * 1000;

export class FlowStillRunningError extends Error {
  constructor() {
    super(
      'The endpoint is still working on it after 10 minutes. Try again in a few minutes.'
    );
    this.name = 'FlowStillRunningError';
  }
}

interface FollowFlowRunOptions {
  intervalMs?: number;
  timeoutMs?: number;
  onPending?: () => void;
}

export async function followFlowRun(
  response: Response,
  pollUrl: (flowRunId: string) => string,
  {
    intervalMs = FLOW_POLL_INTERVAL_MS,
    timeoutMs = FLOW_POLL_TIMEOUT_MS,
    onPending
  }: FollowFlowRunOptions = {}
): Promise<Response> {
  const deadline = Date.now() + timeoutMs;
  let current = response;

  while (current.status === 202) {
    const { flow_run_id: flowRunId } = (await current.json()) as {
      flow_run_id: string;
    };
    onPending?.();
    if (Date.now() >= deadline) {
      throw new FlowStillRunningError();
    }
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
    current = await fetch(pollUrl(flowRunId), { credentials: 'include' });
  }

  return current;
}
