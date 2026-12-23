type Envelope<T> = { data: T; code: string; message: string; request_id: string }

const wrongEndpoint = '请求未到达 AI Read 后端。请核对前端 API_TARGET 和后端 APP_PORT。'

function isEnvelope(value: unknown): value is Envelope<unknown> {
  if (!value || typeof value !== 'object') return false
  const body = value as Partial<Envelope<unknown>>
  return typeof body.code === 'string' && typeof body.message === 'string'
    && typeof body.request_id === 'string' && 'data' in body
}

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly code?: string,
    readonly requestId?: string,
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

export async function apiFetch(path: string, init?: RequestInit): Promise<Response> {
  if (path === '/books/workspace/identity') init = { ...init, headers: { 'X-Reader-Bootstrap': '1' } }
  let response: Response
  try {
    response = await fetch('/api/v1' + path, { credentials: 'same-origin', cache: 'no-store', ...init })
  } catch (error) {
    if (init?.signal?.aborted) throw error
    throw new ApiError('连接中断，请检查网络后重试。', 0)
  }
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null)
    if (!isEnvelope(body)) throw new ApiError(wrongEndpoint, response.status, 'API_INVALID_RESPONSE')
    throw new ApiError(
      body.message,
      response.status,
      body.code,
      body.request_id || response.headers.get('X-Request-Id') || undefined,
    )
  }
  return response
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await apiFetch(path, init)
  const body: unknown = await response.json().catch(() => null)
  if (!isEnvelope(body)) throw new ApiError(wrongEndpoint, response.status, 'API_INVALID_RESPONSE')
  return body.data as T
}

export async function requestText(path: string, signal?: AbortSignal): Promise<string> {
  return (await apiFetch(path, { signal })).text()
}

export function jsonPost(body: unknown, headers?: Record<string, string>): RequestInit {
  return {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...headers },
    body: JSON.stringify(body),
  }
}
