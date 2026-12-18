import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, NavLink } from 'react-router-dom'
import type { Book } from '../features/library/types'
import { listSessions, updateSession } from '../features/reading/readingApi'
import type { Session } from '../features/reading/types'
import { ErrorNotice } from '../shared/ui/ErrorNotice'
import { bookReaderPath } from './bookReaderPath'

const sessionTime = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit',
  hourCycle: 'h23',
})

const noSessions: Session[] = []

function sessionLabel(session: Session) {
  const title = session.title || sessionTime.format(new Date(session.created_at))
  return session.parent_session_id ? '分支 · ' + title : title
}

function SessionHistory({ bookId, sessionId, archived, created, onNavigate, onArchiveChange, revision, onDiscardedUpdate }: {
  bookId: string
  sessionId: string | null
  archived: boolean
  created: Session[]
  onNavigate: () => void
  onArchiveChange: (message: string) => void
  revision: number
  onDiscardedUpdate: () => void
}) {
  const [sessions, setSessions] = useState<Session[]>([])
  const [loadedCreations, setLoadedCreations] = useState(created)
  const [nextOffset, setNextOffset] = useState<number | null>(null)
  const [loading, setLoading] = useState(true)
  const [failedOffset, setFailedOffset] = useState<number | null>(null)
  const [actionsId, setActionsId] = useState<string | null>(null)
  const [draft, setDraft] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<unknown>()
  const actionButton = useRef<HTMLButtonElement | null>(null)
  const request = useRef<AbortController | null>(null)
  const load = useCallback(async (offset: number) => {
    request.current?.abort()
    const controller = new AbortController()
    request.current = controller
    setLoading(true)
    setFailedOffset(null)
    try {
      const page = await listSessions(bookId, offset, controller.signal, archived)
      if (controller.signal.aborted) return
      setSessions(current => offset ? [...current, ...page.items] : page.items)
      if (!offset) setLoadedCreations(created)
      setNextOffset(page.next_offset)
    } catch {
      if (!controller.signal.aborted) setFailedOffset(offset)
    } finally {
      if (!controller.signal.aborted) setLoading(false)
    }
  }, [archived, bookId, created])

  useEffect(() => {
    void load(0)
    return () => request.current?.abort()
  }, [load, revision])

  function closeActions() {
    actionButton.current?.focus()
    setActionsId(null)
    setDraft(null)
    setError(undefined)
  }

  async function save(session: Session, changes: { title: string } | { archived: boolean }) {
    if (saving || loading) return
    setSaving(true)
    setError(undefined)
    try {
      const updated = await updateSession(session.session_id, changes)
      if (request.current?.signal.aborted) {
        onDiscardedUpdate()
        return
      }
      const optimistic = recent.find(item => item.session_id === updated.session_id)
      if (optimistic) setLoadedCreations(current => [...current, optimistic])
      if ('archived' in changes) {
        setSessions(current => current.filter(item => item.session_id !== updated.session_id))
        setActionsId(null)
        onArchiveChange(changes.archived ? '对话已归档' : '对话已恢复')
        void load(0)
      } else {
        setSessions(current => current.some(item => item.session_id === updated.session_id)
          ? current.map(item => item.session_id === updated.session_id ? updated : item)
          : [updated, ...current])
        closeActions()
      }
    } catch (problem) {
      if (!request.current?.signal.aborted) setError(problem)
    } finally {
      if (!request.current?.signal.aborted) setSaving(false)
    }
  }

  const recent = created.filter(session => !loadedCreations.includes(session))
  const visible = [...new Map([...recent, ...sessions].map(session => [session.session_id, session])).values()]
  const base = bookReaderPath(bookId)
  return <ul className="session-history" aria-label={archived ? '已归档对话' : '历史对话'}>
    {visible.map(session => {
      const label = sessionLabel(session)
      const open = actionsId === session.session_id
      const selected = session.session_id === sessionId
      return <li key={session.session_id} onKeyDown={event => {
        if (event.key === 'Escape' && open && !saving) {
          event.stopPropagation()
          closeActions()
        }
      }}>
        <div className={'session-row' + (selected ? ' session-row-active' : '')}>
          <Link className="sidebar-row session-link" title={label}
            to={base + '?session=' + encodeURIComponent(session.session_id)}
            aria-current={selected ? 'page' : undefined} onClick={onNavigate}>
            <span className="session-icon" aria-hidden="true" /><span>{label}</span>
          </Link>
          <button className="session-options" type="button" aria-label={label + '的会话操作'}
            aria-expanded={open} aria-disabled={saving} onClick={event => {
              if (saving) return
              if (open) closeActions()
              else {
                actionButton.current = event.currentTarget
                setActionsId(session.session_id)
                setDraft(null)
                setError(undefined)
              }
            }}>⋯</button>
        </div>
        {open && <div className="session-editor">
          {draft === null ? <div className="session-buttons">
            <button className="sidebar-row session-action" type="button" disabled={saving}
              onClick={() => setDraft(session.title ?? '')}>重命名</button>
            <button className="sidebar-row session-action" type="button" disabled={loading || saving}
              onClick={() => void save(session, { archived: !archived })}>{archived ? '恢复' : '归档'}</button>
          </div> : <form onSubmit={event => {
            event.preventDefault()
            const title = draft.trim()
            if (!title || Array.from(title).length > 100) {
              setError(new Error('请输入 1 至 100 个字符的会话名称。'))
              return
            }
            void save(session, { title })
          }}>
            <input aria-label="会话名称" placeholder="输入会话名称" value={draft} autoFocus
              readOnly={saving} onChange={event => { setDraft(event.target.value); setError(undefined) }} />
            <div className="session-buttons">
              <button className="sidebar-row session-action" type="submit" disabled={loading || saving}>保存</button>
              <button className="sidebar-row session-action" type="button" disabled={saving} onClick={closeActions}>取消</button>
            </div>
          </form>}
          {saving && <p className="session-note" role="status">正在保存…</p>}
          {error instanceof Error && <ErrorNotice error={error} />}
        </div>}
      </li>
    })}
    {loading && <li className="session-note" role="status">正在加载对话…</li>}
    {!loading && failedOffset !== null && <li><button className="sidebar-row session-action" type="button"
      disabled={saving} onClick={() => void load(failedOffset)}>重试加载对话</button></li>}
    {!loading && failedOffset === null && !visible.length && <li className="session-note">
      {archived ? '暂无归档对话' : '暂无历史对话'}</li>}
    {!loading && failedOffset === null && nextOffset !== null && <li><button
      className="sidebar-row session-action" type="button" disabled={saving}
      onClick={() => void load(nextOffset)}>展开更多对话</button></li>}
  </ul>
}

function BookSessions({ bookId, sessionId, newChat, created, onNavigate, revision, onDiscardedUpdate }: {
  bookId: string
  sessionId: string | null
  newChat: boolean
  created: Session[]
  onNavigate: () => void
  revision: number
  onDiscardedUpdate: () => void
}) {
  const [archived, setArchived] = useState(false)
  const [announcement, setAnnouncement] = useState('')
  const archiveButton = useRef<HTMLButtonElement>(null)

  return <div className="session-list">
    <Link className="sidebar-row session-new" to={bookReaderPath(bookId) + '?view=chat'}
      aria-current={newChat ? 'page' : undefined} onClick={() => { setArchived(false); onNavigate() }}>
      <span className="sidebar-glyph" aria-hidden="true">+</span> 新对话
    </Link>
    <button type="button" ref={archiveButton} className="sidebar-row session-action"
      onClick={() => { setArchived(!archived); setAnnouncement('') }}>
      {archived ? '返回对话列表' : '已归档'}
    </button>
    <span className="sr-only" role="status">{announcement}</span>
    <SessionHistory key={String(archived)} bookId={bookId} sessionId={sessionId} archived={archived}
      created={archived ? noSessions : created} revision={revision} onDiscardedUpdate={onDiscardedUpdate}
      onNavigate={onNavigate} onArchiveChange={message => {
        setAnnouncement(message)
        archiveButton.current?.focus()
      }} />
  </div>
}

export function WorkspaceSidebar({ books, bookId, sessionId, newChat, loading, created, onNavigate }: {
  books: Book[]
  bookId: string | undefined
  sessionId: string | null
  newChat: boolean
  loading: boolean
  created: Record<string, Session[]>
  onNavigate: () => void
}) {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({})
  const [sessionRevisions, setSessionRevisions] = useState<Record<string, number>>({})
  const firstReady = books.find(book => book.status === 'ready')?.id

  return <nav className="workspace-nav" aria-label="书籍与对话">
    <NavLink end to="/books" className="sidebar-row library-link" onClick={onNavigate}>
      <span className="shelf-icon" aria-hidden="true" /> 我的书架
    </NavLink>
    <h2 className="sidebar-label">书籍</h2>
    {loading && !books.length && <p className="sidebar-caption">正在加载书籍…</p>}
    <ul className="book-groups">
      {books.map(book => {
        const ready = book.status === 'ready'
        const active = book.id === bookId
        const open = ready && (expanded[book.id] ?? (book.id === (bookId ?? firstReady)))
        const groupId = 'book-sessions-' + book.id
        return <li key={book.id} className="book-group">
          <div className={'book-group-header' + (active ? ' book-group-active' : '')}>
            <Link className="sidebar-row book-link" to={bookReaderPath(book.id)} title={book.title}
              aria-current={active && !sessionId && !newChat ? 'page' : undefined}
              onClick={() => {
                if (ready) setExpanded(current => ({ ...current, [book.id]: true }))
                onNavigate()
              }}>
              <span className="book-icon" aria-hidden="true" />
              <span>{book.title}</span>
            </Link>
            {ready && <button className="disclosure" type="button" aria-expanded={open}
              aria-controls={groupId} aria-label={(open ? '收起' : '展开') + book.title + '的对话'}
              onClick={() => setExpanded(current => ({ ...current, [book.id]: !open }))}>
              <span aria-hidden="true" />
            </button>}
          </div>
          <div id={groupId} hidden={!open}>
            {open && <BookSessions bookId={book.id} sessionId={active ? sessionId : null}
              newChat={active && newChat} created={created[book.id] ?? noSessions} onNavigate={onNavigate}
              revision={sessionRevisions[book.id] ?? 0} onDiscardedUpdate={() => setSessionRevisions(current => ({
                ...current, [book.id]: (current[book.id] ?? 0) + 1,
              }))} />}
          </div>
        </li>
      })}
    </ul>
  </nav>
}
