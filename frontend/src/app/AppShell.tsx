import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, Outlet, useLocation, useMatch } from 'react-router-dom'
import { listBooks } from '../features/library/booksApi'
import { useBookImport } from '../features/library/hooks/useBookImport'
import type { Book } from '../features/library/types'
import type { Session } from '../features/reading/types'
import { WorkspaceSidebar } from './WorkspaceSidebar'
import type { Workspace } from './workspaceContext'

export function AppShell() {
  const location = useLocation()
  const bookId = useMatch('/books/:bookId/read')?.params.bookId
  const onLibrary = Boolean(useMatch('/books'))
  const params = new URLSearchParams(location.search)
  const sessionId = params.get('session')
  const [books, setBooks] = useState<Book[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<unknown>()
  const [created, setCreated] = useState<Record<string, Session[]>>({})
  const [navigationOpen, setNavigationOpen] = useState(false)
  const menuButton = useRef<HTMLButtonElement>(null)
  const closeButton = useRef<HTMLButtonElement>(null)
  const activeLoad = useRef<AbortController | null>(null)

  const refresh = useCallback(async () => {
    activeLoad.current?.abort()
    const controller = new AbortController()
    activeLoad.current = controller
    setLoading(true)
    setError(undefined)
    try {
      const result = await listBooks(controller.signal)
      if (!controller.signal.aborted) setBooks(result)
    } catch (problem) {
      if (!controller.signal.aborted) setError(problem)
    } finally {
      if (!controller.signal.aborted) setLoading(false)
    }
  }, [])

  useEffect(() => {
    if (onLibrary || !activeLoad.current || activeLoad.current.signal.aborted) void refresh()
  }, [onLibrary, refresh])

  useEffect(() => () => activeLoad.current?.abort(), [])

  useEffect(() => {
    if (navigationOpen) closeButton.current?.focus()
  }, [navigationOpen])

  function updateBook(book: Book) {
    setBooks(current => current.some(item => item.id === book.id)
      ? current.map(item => item.id === book.id ? book : item)
      : [book, ...current])
  }

  const imports = useBookImport(books, updateBook)
  const workspace: Workspace = {
    books, loading, error, refresh, imports,
    recordSession(session) {
      setCreated(current => ({
        ...current,
        [session.book_id]: [session, ...(current[session.book_id] ?? [])],
      }))
    },
  }

  function closeNavigation() {
    setNavigationOpen(false)
    if (navigationOpen) menuButton.current?.focus()
  }

  return (
    <div className="workspace" onKeyDown={event => {
      if (event.key === 'Escape' && navigationOpen) closeNavigation()
    }}>
      <aside id="workspace-sidebar" className={'workspace-sidebar' + (navigationOpen ? ' sidebar-open' : '')}>
        <header className="sidebar-header">
          <Link className="wordmark" to="/books" aria-label="AI Read 书架" onClick={closeNavigation}>
            <span className="brand-mark" aria-hidden="true"><i /><i /></span>
            AI Read
          </Link>
          <button type="button" className="sidebar-close button button-quiet" ref={closeButton}
            aria-label="关闭书籍导航" onClick={closeNavigation}>×</button>
        </header>
        <WorkspaceSidebar books={books} bookId={bookId} sessionId={sessionId} loading={loading}
          newChat={!sessionId && params.get('view') === 'chat'} created={created} onNavigate={closeNavigation} />
      </aside>
      {navigationOpen && <div className="sidebar-scrim" aria-hidden="true" onClick={closeNavigation} />}
      <div className="workspace-panel">
        <header className="mobile-header">
          <button type="button" className="button button-quiet" ref={menuButton}
            aria-expanded={navigationOpen} aria-controls="workspace-sidebar"
            onClick={() => setNavigationOpen(open => !open)}>
            <span className="shelf-icon" aria-hidden="true" /> 书籍与对话
          </button>
        </header>
        <main id="main"><Outlet context={workspace} /></main>
      </div>
    </div>
  )
}
