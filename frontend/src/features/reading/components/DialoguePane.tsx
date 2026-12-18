import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { Link } from 'react-router-dom'
import { bookReaderPath } from '../../../app/bookReaderPath'
import { ErrorNotice } from '../../../shared/ui/ErrorNotice'
import { useQuestionRun } from '../hooks/useQuestionRun'
import { useReadingSession } from '../hooks/useReadingSession'
import { AnswerMarkdown } from './AnswerMarkdown'
import { Notebook, SaveNote } from '../notes/Notebook'
import type { BookCitation, ReadingAnchor, RunStatus, Turn } from '../types'

const runStatus: Record<RunStatus, string> = {
  queued: '等待处理', running: '正在查阅原文', completed: '已完成',
  failed: '问答失败', timed_out: '问答超时', cancelled: '已取消',
}

function TurnCard({ turn, onCitation, fork, forking, sessionId, bookId }: {
  sessionId: string | null
  bookId: string
  turn: Turn
  onCitation: (citation: BookCitation) => void
  fork?: (turnId: string) => void
  forking: string | null
}) {
  return <article className="turn">
    <p className="user-question">{turn.question}</p>
    <div className="turn-answer">
      {turn.status === 'insufficient_evidence' && <p className="evidence-note">本书原文证据不足</p>}
      <AnswerMarkdown turn={turn} onCitation={onCitation} />
    </div>
    {sessionId && <SaveNote bookId={bookId} sessionId={sessionId} turnId={turn.turn_id} />}
    {fork && <button type="button" className="button button-quiet" disabled={forking !== null}
      onClick={() => fork(turn.turn_id)}>
      {forking === turn.turn_id ? '正在创建分支…' : '从此轮创建分支'}
    </button>}
  </article>
}

function Questions({ bookId, sessionId, turns, create, fork, onCitation, refreshHistory, anchor, clearAnchor }: {
  bookId: string
  sessionId: string | null
  turns: Turn[]
  create: (question: string, anchor?: ReadingAnchor) => Promise<void>
  fork: (turnId: string, key: string) => Promise<void>
  anchor?: ReadingAnchor
  clearAnchor: () => void
  onCitation: (citation: BookCitation) => void
  refreshHistory: () => void
}) {
  const [draft, setDraft] = useState('')
  const [creating, setCreating] = useState(false)
  const [error, setError] = useState<unknown>()
  const [forking, setForking] = useState<string | null>(null)
  const [forkError, setForkError] = useState<unknown>()
  const forkKeys = useRef(new Map<string, string>())
  const run = useQuestionRun(sessionId)
  const visibleTurns = run.result && !turns.some(turn => turn.turn_id === run.result?.turn_id)
    ? [...turns, run.result] : turns
  const showPending = run.question && (run.busy || run.status !== 'completed' || !run.result)

  useEffect(() => {
    if (run.settled) refreshHistory()
  }, [run.settled, refreshHistory])

  async function forkFrom(turnId: string) {
    if (forking !== null) return
    setForking(turnId)
    setForkError(undefined)
    try {
      const key = forkKeys.current.get(turnId) ?? crypto.randomUUID()
      forkKeys.current.set(turnId, key)
      await fork(turnId, key)
      forkKeys.current.delete(turnId)
    } catch (problem) {
      setForkError(problem)
    } finally {
      setForking(null)
    }
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const question = draft.trim()
    if (!question || run.busy || creating) return
    if (Array.from(question).length > 256 || !/[\p{L}\p{N}]/u.test(question) || question.includes('\0')) {
      setError(new Error('问题最多 256 个字符，且需要包含文字或数字。'))
      return
    }
    setError(undefined)
    if (sessionId) {
      run.send(question, anchor)
      setDraft('')
      return
    }
    setCreating(true)
    try {
      await create(question, anchor)
    } catch (problem) {
      setError(problem)
      setCreating(false)
    }
  }

  return <>
    <div className="dialogue-body" aria-label="问答记录">
      {!visibleTurns.length && !showPending && (
        <div className="conversation-empty">
          <h3>从原文里的一个问题开始</h3>
        </div>
      )}
      {visibleTurns.map(turn => <TurnCard key={turn.turn_id} turn={turn} onCitation={onCitation}
        sessionId={sessionId} bookId={bookId}
        fork={sessionId ? id => void forkFrom(id) : undefined} forking={forking} />)}
      {showPending && <div className="turn">
        <p className="user-question">{run.question}</p>
        <p className="run-status" role="status">
          {run.reconnecting ? '正在恢复连接'
            : run.cancelling ? '正在取消'
            : run.problem && !run.busy ? '问答暂未完成'
            : run.status ? runStatus[run.status] : ''}
          {run.run?.error_code && !run.busy && <small> · {run.run.error_code}</small>}
        </p>
        {run.busy && run.run && (
          <button className="button button-quiet" disabled={run.cancelling}
            type="button" onClick={() => void run.cancel()}>取消回答</button>
        )}
        {!run.busy && (Boolean(run.problem) || run.status !== 'completed') && (
          <button className="button button-quiet" type="button" onClick={run.retry}>重试这次提问</button>
        )}
      </div>}
      {run.problem instanceof Error && <ErrorNotice error={run.problem} />}
      {error instanceof Error && <ErrorNotice error={error} />}
      {forkError instanceof Error && <ErrorNotice error={forkError} />}
    </div>
    {anchor && <div className="reading-anchor">
      <span>已选原文 · 片段 {anchor.ord + 1}</span>
      <button className="button button-quiet" type="button" onClick={clearAnchor}>移除原文位置</button>
    </div>}
    <form className="composer" onSubmit={submit}>
      <label className="sr-only" htmlFor="question">向本书提问</label>
      <textarea id="question" rows={2} value={draft} placeholder="向本书提问…"
        onChange={event => setDraft(event.target.value)} />
      <button className="button button-primary" type="submit" disabled={!draft.trim() || run.busy || creating}>发送 <span aria-hidden="true">↑</span></button>
    </form>
  </>
}

export function DialoguePane({ bookId, sessionId, create, fork, onCitation, anchor, clearAnchor }: {
  bookId: string
  sessionId: string | null
  create: (question: string, anchor?: ReadingAnchor) => Promise<void>
  fork: (turnId: string, key: string) => Promise<void>
  anchor?: ReadingAnchor
  clearAnchor: () => void
  onCitation: (citation: BookCitation) => void
}) {
  const [revision, setRevision] = useState(0)
  const history = useReadingSession(bookId, sessionId, revision)
  const refreshHistory = useCallback(() => {
    setRevision(value => value + 1)
  }, [])
  return <section className="reading-pane dialogue-pane" id="dialogue-pane" aria-labelledby="dialogue-title">
    <div className="pane-heading">
      <h2 id="dialogue-title">本书问答</h2>
      <Notebook key={bookId} bookId={bookId} onCitation={onCitation} />
      {history.session?.parent_session_id && <Link className="button button-quiet"
        to={bookReaderPath(bookId) + '?session=' + encodeURIComponent(history.session.parent_session_id)}>
        返回来源会话
      </Link>}
    </div>
    {history.error instanceof Error && <div className="dialogue-body">
      <ErrorNotice error={history.error} retry={refreshHistory} />
    </div>}
    {history.ready
      ? <Questions bookId={bookId} sessionId={sessionId} turns={history.turns} create={create} fork={fork}
          onCitation={onCitation} refreshHistory={refreshHistory} anchor={anchor} clearAnchor={clearAnchor} />
      : !history.error && <p className="empty-note" role="status">正在加载会话…</p>}
  </section>
}
