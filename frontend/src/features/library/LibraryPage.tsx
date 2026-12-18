import { useState } from 'react'
import { useWorkspace } from '../../app/workspaceContext'
import { ErrorNotice } from '../../shared/ui/ErrorNotice'
import { BookList } from './components/BookList'
import { ImportDialog } from './components/ImportDialog'
import type { Book } from './types'

export function LibraryPage() {
  const { books, loading, error, refresh, imports } = useWorkspace()
  const [operationError, setOperationError] = useState<unknown>()
  const [importOpen, setImportOpen] = useState(false)
  function closeImport() {
    if (imports.busy.includes('upload')) {
      imports.cancelUpload()
      void refresh()
    }
    setImportOpen(false)
  }

  async function retry(book: Book) {
    setOperationError(undefined)
    try {
      await imports.retry(book)
    } catch (problem) {
      setOperationError(problem)
    }
  }

  return (
    <section className="page-width library">
      <div className="library-head">
        <h1>我的书架</h1>
        <button className="button button-primary" onClick={() => setImportOpen(true)}><span aria-hidden="true">＋</span> 导入书籍</button>
      </div>
      {loading && !books.length && <p className="empty-note" role="status">正在加载书架…</p>}
      {error instanceof Error && <ErrorNotice error={error} retry={() => void refresh()} />}
      {operationError instanceof Error && <ErrorNotice error={operationError} />}
      {imports.pollError && <p className="notice" role="status">暂时无法刷新导入进度，正在重试。</p>}
      {!loading && !error && !books.length && (
        <div className="empty-state">
          <span className="empty-book" aria-hidden="true">¶</span>
          <h2>书架还是空的</h2>
          <p>从一本你想读的书开始。</p>
        </div>
      )}
      {books.length > 0 && <BookList books={books} jobs={imports.jobs} busy={imports.busy} retry={book => void retry(book)} />}
      {importOpen && <ImportDialog busy={imports.busy.includes('upload')} onClose={closeImport} onImport={imports.importFile} />}
    </section>
  )
}
