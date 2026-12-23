import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom'
import { Assets } from '../features/notes/Notebook'
import { Shelf } from '../features/library/Shelf'
import { OpenBook } from './Workbench'
import { Notices, scope, useResource } from '../shared/workspace'

export function RouterRoot() {
  const { data, error } = useResource<string>('/books/workspace/identity')
  if (!data)
    return (
      <main className="empty">
        {error || '正在连接书库…'}
        {error && <button onClick={() => location.reload()}>重新连接</button>}
      </main>
    )
  scope(data)
  return (
    <BrowserRouter>
      <Notices />
      <Routes>
        <Route path="/" element={<Shelf />} />
        <Route path="/books/:bookId/read" element={<OpenBook />} />
        <Route path="/books/:bookId/notes" element={<Assets />} />
        <Route path="/books/:bookId/drafts" element={<Assets drafts />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </BrowserRouter>
  )
}
