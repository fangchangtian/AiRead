import { get, requestKey, send } from '../../shared/workspace'
export const labels = {
  queued: '排队中',
  running: '处理中',
  cancelling: '取消中',
  finalizing: '交付中',
  succeeded: '已完成',
  stopped: '达到限制',
  failed: '失败',
  cancelled: '已取消',
  timed_out: '超时',
}
export type Snapshot = {
  task_id: string
  status: keyof typeof labels
  error_code?: string
  queue_blocked?: boolean
  can_recheck?: boolean
  stopped?: { reason: string; usage: { total_tokens: number | null } }
  result?: { usage?: { total_tokens: number | null } }
}
export const active = (s: string) => ['queued', 'running', 'cancelling', 'finalizing'].includes(s)
export async function submit(task_type: string, input: unknown, key = requestKey()) {
  const post = () => send<{ task_id: string }>('/tasks', { task_type, input }, 'POST', key)
  try {
    return await post()
  } catch (e) {
    if ((e as { status: number }).status === 0) return post()
    throw e
  }
}
export const snapshot = (id: string) => get<Snapshot>('/tasks/' + id)
