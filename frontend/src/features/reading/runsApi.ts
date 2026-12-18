import { apiFetch, jsonPost, request } from '../../shared/api/http'
import { readSse } from '../../shared/api/sse'
import type { PendingQuestion, Run, RunEvent } from './types'

const runPath = (id: string) => '/runs/' + encodeURIComponent(id)

export function submitRun(pending: PendingQuestion, signal?: AbortSignal) {
  const { session_id, turn_id, question, key, reading_anchor } = pending
  return request<Run>('/runs', {
    ...jsonPost({ session_id, turn_id, question, reading_anchor }, { 'Idempotency-Key': key }),
    signal,
  })
}

export function getRun(id: string, signal?: AbortSignal) {
  return request<Run>(runPath(id), { signal })
}

export function cancelRun(id: string, signal?: AbortSignal) {
  return request<Run>(runPath(id) + '/cancel', { method: 'POST', signal })
}

export function getRunEvents(id: string, after: number, signal?: AbortSignal) {
  return request<{ events: RunEvent[]; next_after: number }>(
    runPath(id) + '/events?after=' + after, { signal },
  )
}

export async function subscribeRun(
  id: string, after: number, signal: AbortSignal, onEvent: (event: RunEvent) => boolean,
) {
  const response = await apiFetch(runPath(id) + '/events/stream', {
    headers: { Accept: 'text/event-stream', 'Last-Event-ID': String(after) },
    signal,
  })
  if (response.status === 204) return
  if (!response.body || !response.headers.get('Content-Type')?.includes('text/event-stream')) {
    throw new Error('服务未返回问答事件流。')
  }
  await readSse(response.body, frame => onEvent(JSON.parse(frame.data) as RunEvent))
}
