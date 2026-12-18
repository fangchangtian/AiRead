import { ApiError } from '../api/http'

export function ErrorNotice({ error, retry }: { error: unknown; retry?: () => void }) {
  return (
    <div className="notice notice-error" role="alert">
      <span>{error instanceof Error ? error.message : '请求失败，请重试。'}</span>
      {error instanceof ApiError && error.requestId && <small>请求 ID {error.requestId}</small>}
      {retry && <button className="button button-quiet" type="button" onClick={retry}>重试</button>}
    </div>
  )
}
