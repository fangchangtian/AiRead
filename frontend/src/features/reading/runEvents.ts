import type { RunEvent, RunStatus } from './types.ts'

export function isTerminal(status: string): status is Exclude<RunStatus, 'queued' | 'running'> {
  return ['completed', 'failed', 'timed_out', 'cancelled'].includes(status)
}

export function advanceCursor(current: number, runId: string, event: RunEvent) {
  return event.run_id === runId && Number.isSafeInteger(event.sequence) && event.sequence > current
    ? event.sequence
    : current
}
