import { useEffect, useRef, useState } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router-dom'
import { bookReaderPath } from '../../app/bookReaderPath'
import { useWorkspace } from '../../app/workspaceContext'
import { ErrorNotice } from '../../shared/ui/ErrorNotice'
import { getBook } from '../library/booksApi'
import type { Book } from '../library/types'
import { citationRange } from './citationLocation'
import { DialoguePane } from './components/DialoguePane'
import { DocumentPane } from './components/DocumentPane'
import { newQuestion, savePending } from './pendingQuestion'
import { createBranch, createSession, documentPageSize, readDocument, readParsedText } from './readingApi'
import type { BookCitation, DocumentPage, ReadingAnchor } from './types'

export function ReadingPage({ bookId }: { bookId: string }) {
  const [params, setParams] = useSearchParams()
  const { key: navigationKey } = useLocation()
  const { recordSession } = useWorkspace()
  const sessionId = params.get('session')
  const newChat = params.get('view') === 'chat'
  const bookPath = bookReaderPath(bookId)
  const [book, setBook] = useState<Book>()
  const [bookError, setBookError] = useState<unknown>()
  const [document, setDocument] = useState<DocumentPage | null>(null)
  const [fallback, setFallback] = useState('')
  const [sourceError, setSourceError] = useState<unknown>()
  const [loadingSource, setLoadingSource] = useState(true)
  const [start, setStart] = useState(0)
  const [selection, setSelection] = useState<{
    citation: BookCitation; range: { start: number; end: number } | null
  } | null>(null)
  const [citationView, setCitationView] = useState<string | null>(null)
  const [selectedAnchor, setSelectedAnchor] = useState<{ sessionId: string | null; value: ReadingAnchor } | null>(null)
  const readingAnchor = selectedAnchor?.sessionId === sessionId ? selectedAnchor.value : undefined
  const showingCitation = citationView === navigationKey
  const showingDialogue = Boolean(sessionId || newChat) && !showingCitation
  const requests = useRef({
    book: new AbortController(), document: new AbortController(),
    create: new AbortController(),
  })

  function replaceRequest(name: keyof typeof requests.current) {
    requests.current[name].abort()
    const controller = new AbortController()
    requests.current[name] = controller
    return controller.signal
  }

  async function loadDocument(offset: number, citation?: BookCitation) {
    const signal = replaceRequest('document')
    setLoadingSource(true)
    setSourceError(undefined)
    setSelection(null)
    try {
      const page = await readDocument(bookId, offset, signal)
      if (signal.aborted) return
      setDocument(page)
      setStart(offset)
      setFallback('')
      if (citation) setSelection({ citation, range: citationRange(citation, page) })
      if (!page.chunks.length && offset === 0) {
        const text = await readParsedText(bookId, signal)
        if (!signal.aborted) setFallback(text)
      }
    } catch (problem) {
      if (signal.aborted) return
      setSourceError(problem)
      if (citation) setSelection({ citation, range: null })
    } finally {
      if (!signal.aborted) setLoadingSource(false)
    }
  }

  async function loadBook() {
    const signal = replaceRequest('book')
    setBookError(undefined)
    try {
      const loaded = await getBook(bookId, signal)
      if (signal.aborted) return
      setBook(loaded)
      if (loaded.status === 'ready') void loadDocument(0)
    } catch (problem) {
      if (!signal.aborted) setBookError(problem)
    }
  }

  useEffect(() => {
    void loadBook()
    return () => Object.values(requests.current).forEach(controller => controller.abort())
  }, [bookId])

  useEffect(() => () => requests.current.create.abort(), [navigationKey])

  async function create(question: string, anchor?: ReadingAnchor) {
    const signal = replaceRequest('create')
    const session = await createSession(bookId, signal)
    if (signal.aborted) return
    savePending(newQuestion(session.session_id, question, anchor))
    if (anchor) setSelectedAnchor({ sessionId: session.session_id, value: anchor })
    recordSession(session)
    setParams({ session: session.session_id }, { replace: true })
  }

  async function fork(turnId: string, key: string) {
    if (!sessionId) return
    const signal = replaceRequest('create')
    const session = await createBranch(sessionId, turnId, key, signal)
    if (signal.aborted) return
    recordSession(session)
    setParams({ session: session.session_id })
  }

  function askAt(ord: number) {
    if (!document || document.book_id !== bookId) return
    setSelectedAnchor({ sessionId, value: { book_id: bookId, document_revision: document.document_revision, ord } })
    setCitationView(null)
    if (!sessionId && !newChat) setParams({ view: 'chat' })
  }

  function showCitation(citation: BookCitation) {
    setCitationView(navigationKey)
    if (citation.book_id !== bookId || citation.location === 'stale' || citation.location === 'unavailable') {
      setSelection({ citation, range: null })
      return
    }
    const offset = Math.floor(citation.ord / documentPageSize) * documentPageSize
    void loadDocument(offset, citation)
  }

  return (
    <section className="reading">
      {bookError instanceof Error && <ErrorNotice error={bookError} retry={() => void loadBook()} />}
      {!book && !bookError && <p className="empty-note" role="status">正在打开书籍…</p>}
      {book && <header className="reading-head">
        <div className="reading-title">
          <h1><Link to={bookPath} title="打开书籍原文">{book.title}</Link></h1>
          {book.author && <p>{book.author}</p>}
        </div>
        {book.status === 'ready' && (showingCitation
          ? <button className="button button-quiet" type="button" onClick={() => setCitationView(null)}>返回对话</button>
          : showingDialogue
            ? <button className="button button-quiet" type="button" onClick={() => {
              setCitationView(navigationKey)
              void loadDocument(start)
            }}>查看原文</button>
            : <Link className="button button-quiet" to={bookPath + '?view=chat'}>新对话</Link>)}
      </header>}
      {book && book.status !== 'ready' && <div className="notice">
        <p>书籍尚未就绪，请先在书架查看导入进度。</p>
        <Link to="/books">查看书架</Link>
      </div>}
      {book?.status === 'ready' && <>
        <div className="reading-view" hidden={showingDialogue}>
          <DocumentPane page={document} fallback={fallback} error={sourceError} loading={loadingSource}
            selection={showingCitation ? selection : null} load={offset => void loadDocument(offset)}
            previous={start ? Math.max(0, start - documentPageSize) : null} onAsk={askAt} />
        </div>
        {(sessionId || newChat) && <div className="reading-view" hidden={!showingDialogue}>
          <DialoguePane key={sessionId || 'new'} bookId={bookId} sessionId={sessionId}
            create={create} fork={fork} onCitation={showCitation} anchor={readingAnchor}
            clearAnchor={() => setSelectedAnchor(null)} />
        </div>}
      </>}
    </section>
  )
}
