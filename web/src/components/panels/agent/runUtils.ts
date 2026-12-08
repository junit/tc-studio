export function executionStatus(
  status: unknown,
  allowRunning = false,
): 'running' | 'success' | 'error' {
  if (status === 'error' || status === 'failed') return 'error'
  return allowRunning && status === 'running' ? 'running' : 'success'
}
