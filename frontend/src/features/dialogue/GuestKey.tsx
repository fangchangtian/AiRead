import { useEffect, useRef, useState } from 'react'
import { get, send, notify } from '../../shared/workspace'

type Status = { generation: string | null; seconds: number }
const path = '/reading/key'

export function GuestKey({ generation, change }: {
  generation: string | null
  change: (value: string | null) => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const field = useRef<HTMLInputElement>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [expires, setExpires] = useState(0)
  const revision = useRef(0)
  function update(s: Status) {
    change(s.generation)
    setExpires(Date.now() + s.seconds * 1000)
  }
  useEffect(() => {
    const sync = () => {
      if (busy) return
      const id = ++revision.current
      void get<Status>(path).then(s => {
        if (id === revision.current) update(s)
      }).catch(() => {
        if (id === revision.current) change(null)
      })
    }
    sync()
    window.addEventListener('focus', sync)
    return () => { revision.current++; window.removeEventListener('focus', sync) }
  }, [busy])
  useEffect(() => {
    if (!generation) return
    const timer = window.setTimeout(() => change(null), Math.max(0, expires - Date.now()))
    return () => window.clearTimeout(timer)
  }, [expires, generation, change])

  async function save(remove: boolean) {
    if (busy || !field.current) return
    const key = field.current.value.trim()
    field.current.value = ''
    revision.current++
    setBusy(true)
    setError('')
    try {
      update(await send<Status>(path, remove ? {} : { key }, remove ? 'DELETE' : 'PUT'))
      dialog.current?.close()
      notify(remove ? '已撤销授权' : '已临时保存，首次提问时验证')
    } catch (e) {
      setError((e as Error).message)
    } finally { setBusy(false) }
  }
  return <div className="guest-key">
    <button type="button" onClick={() => { setError(''); dialog.current?.showModal() }}>
      {generation ? '管理 DeepSeek Key · ' + new Date(expires).toLocaleTimeString() + ' 到期' : '设置 DeepSeek Key 开启问答'}
    </button>
    <dialog ref={dialog} aria-label="DeepSeek 授权" onClose={() => { if (field.current) field.current.value = '' }}>
      <form onSubmit={e => { e.preventDefault(); void save(false) }}>
        <h2>使用自己的 DeepSeek Key</h2>
        <p>本服务会接收密钥，按当前访客在服务器内存中保留 30 分钟。同一访客的标签页共享授权，关闭页面不会立即撤销。</p>
        <p>提问会把问题、相关原文、历史和所选笔记发给 DeepSeek V4 Flash。一次提问可能多次调用，费用由你的账户承担。</p>
        <input type="password" aria-label="DeepSeek API Key" ref={field} autoComplete="off" required maxLength={203} placeholder="sk-…" />
        <p>更换或撤销后，旧任务无法再次调用。已发出的请求仍可能计费。</p>
        {error && <p role="alert">{error}</p>}
        <div className="row">
          {generation && <button type="button" disabled={busy} onClick={() => void save(true)}>撤销授权</button>}
          <button type="button" onClick={() => dialog.current?.close()}>关闭</button>
          <button className="primary" disabled={busy}>{generation ? '更换密钥' : '临时保存'}</button>
        </div>
      </form>
    </dialog>
  </div>
}
