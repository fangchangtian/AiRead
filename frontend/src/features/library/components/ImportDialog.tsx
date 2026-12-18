import { useEffect, useRef, useState, type FormEvent } from 'react'
import { ErrorNotice } from '../../../shared/ui/ErrorNotice'

export function ImportDialog({ busy, onClose, onImport }: {
  busy: boolean
  onClose: () => void
  onImport: (file: File, title: string, author: string) => Promise<unknown>
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [file, setFile] = useState<File>()
  const [error, setError] = useState<unknown>()

  useEffect(() => {
    const element = dialog.current
    element?.showModal()
    return () => element?.close()
  }, [])

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    setError(undefined)
    if (!file || !/\.(txt|md|markdown|pdf)$/i.test(file.name)) {
      setError(new Error('请选择 TXT、Markdown 或 PDF 文件。'))
      return
    }
    if (!file.size || file.size > 10 * 1024 * 1024) {
      setError(new Error('请选择非空且不超过 10 MiB 的文件。'))
      return
    }
    try {
      await onImport(file, String(form.get('title') || ''), String(form.get('author') || ''))
      onClose()
    } catch (problem) {
      setError(problem)
    }
  }

  return (
    <dialog ref={dialog} className="import-dialog" aria-labelledby="import-title" onCancel={event => {
      event.preventDefault()
      onClose()
    }}>
      <div className="dialog-head">
        <h2 id="import-title">导入书籍</h2>
        <button className="icon-button" type="button" aria-label="关闭导入" onClick={onClose}>×</button>
      </div>
      <form className="import-form" onSubmit={submit}>
        <label className="file-field">
          <span>{file?.name || '选择本地文件'}</span>
          <small>TXT、Markdown 或 PDF · 最大 10 MiB</small>
          <input type="file" aria-label="选择文档" accept=".txt,.md,.markdown,.pdf" required
            disabled={busy} onChange={event => setFile(event.target.files?.[0])} />
        </label>
        <label>书名 <input name="title" maxLength={200} placeholder="默认使用文件名" disabled={busy} /></label>
        <label>作者 <input name="author" maxLength={100} placeholder="选填" disabled={busy} /></label>
        {error instanceof Error && <ErrorNotice error={error} />}
        <div className="dialog-actions">
          <button className="button button-quiet" type="button" onClick={onClose}>取消</button>
          <button className="button button-primary" type="submit" disabled={busy}>{busy ? '正在上传…' : '导入书架'}</button>
        </div>
      </form>
    </dialog>
  )
}
