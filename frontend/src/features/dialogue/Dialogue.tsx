import { useState, useEffect, useRef } from 'react'
import {
  useSaved,
  act,
  get,
  notify,
  send,
  useResource,
  type Anchor,
  type Session,
} from '../../shared/workspace'
import { GuestKey } from './GuestKey'
import { numbered } from '../reader/coordinates'
import { active, labels, submit, snapshot, type Snapshot } from '../tasks/client'
type Question = {
  web_query?: string
  question: string
  session_id: string
  version_id: string
  position: Anchor | null
  selection?: Anchor | null
  reading_scope: string
  note_ids: string[]
}
type Citation = { anchor: Anchor; number: number; offsets: number[]; text: string }
type Turn = Question & {
  web_used?: boolean
  web_sources?: { title: string; url: string }[]
  turn_id: string
  answer: string
  task_id: string
  citations: Citation[]
  citation_warnings: string[]
}
type Job = { task_id: string; question: string }
type Props = {
  id: string
  cursor: Anchor
  quote?: Anchor
  remove: () => void
  sessions: Session[]
  sid: string
  setSid: (s: string) => void
  go: (a: Anchor) => void
  refresh: () => void
  notes: string[]
  setNotes: (s: string[]) => void
}
const root = '/reading/sessions'
export function Sessions({
  sid,
  sessions,
  select,
  refresh,
}: {
  sid: string
  sessions: Session[]
  select: (id: string) => void
  refresh: () => void
}) {
  const [archive, set] = useState(false)
  function edit(s: Session, body: unknown) {
    act(send(root + '/' + s.session_id, body, 'PATCH').then(refresh))
  }
  return (
    <>
      <button onClick={() => select('')}>＋ 新会话</button>
      <button onClick={() => set(!archive)}>{archive ? '返回会话' : '已归档'}</button>
      {sessions
        .filter((s) => s.archived === archive)
        .map((s) => (
          <article key={s.session_id}>
            <button aria-pressed={s.session_id === sid} onClick={() => select(s.session_id)}>
              {s.parent_session_id ? '↳ ' : ''}
              {s.title || '未命名会话'}
            </button>
            <div>
              <button
                onClick={() => {
                  const title = prompt('会话名称', s.title)?.trim()
                  if (title) edit(s, { title })
                }}
              >
                改名
              </button>
              <button onClick={() => edit(s, { archived: !archive })}>
                {archive ? '取消归档' : '归档'}
              </button>
            </div>
          </article>
        ))}
    </>
  )
}

const stopMessages: Record<string, string> = {
  AGENT_CONTEXT_LIMIT: '本次需要参考的内容过多，未能生成回答。请选中相关段落，或缩小提问范围后再试。',
  AGENT_REQUIRED_CONTEXT_MISSING: '无法完整读取所需资料，请检查所选笔记或减少引用内容。',
  AGENT_STEP_LIMIT: '查阅次数已达本轮上限，请把问题拆成几个小问题。',
  AGENT_TOKEN_BUDGET: '本轮问答的用量已达上限，请缩小提问范围后再试。',
  AGENT_USAGE_UNVERIFIABLE: '暂时无法核实模型用量，请稍后再试。',
  AGENT_OUTPUT_TRUNCATED: '回答过长，未能完整生成。请尝试要求简短回答。',
}

function JobCard({ job, done }: { job: Job; done: () => void }) {
  const [revision, restart] = useState(0)
  const [checking, setChecking] = useState(false)
  const [state, set] = useState<Snapshot>()
  const [live, show] = useState<{ phase: string; text: string }>()
  const [offline, disconnect] = useState(false)
  const id = job.task_id
  const finish = useRef(done)
  finish.current = done
  useEffect(() => {
    let stop = false
    async function poll() {
      if (stop) return
      try {
        const s = await snapshot(id)
        if (stop) return
        disconnect(false)
        set(s)
        if (!active(s.status)) {
          finish.current()
          return
        }
      } catch {
        if (!stop) disconnect(true)
      }
      if (!stop) setTimeout(poll, 900)
    }
    void poll()
    return () => {
      stop = true
    }
  }, [id, revision])
  useEffect(() => {
    if (state?.status !== 'running') return
    const stream = new EventSource('/api/v1/reading/tasks/' + id + '/events')
    stream.onmessage = (e) => show(JSON.parse(e.data))
    stream.addEventListener('end', () => stream.close())
    stream.onerror = () => show(undefined)
    return () => stream.close()
  }, [id, state?.status])
  if (state?.status === 'succeeded') return null
  const running = state?.status === 'running'
  return (
    <article>
      <b>{job.question}</b>
      <div role="status">
        {offline ? '等待重连' : state?.queue_blocked
          ? '会话受阻，正在等待前一条问答完成校验。可重新校验受阻的回答，或取消本次提问后新建会话。'
          : running && live ? live.phase : state?.stopped
          ? stopMessages[state.stopped.reason] ?? '本次问答已停止，请稍后再试。'
          : state ? labels[state.status] : '查询中'}
      </div>
      {running && live?.text && (
        <div className="preview">
          <small>预览 · 待校验</small>
          <p>{live.text}</p>
        </div>
      )}
      {state && active(state.status) && (
        <button
          disabled={state.status === 'cancelling'}
          onClick={() => act(send('/tasks/' + id + '/cancel'))}
        >
          {running ? '停止生成' : '取消任务'}
        </button>
      )}
      {state?.stopped && (
        <details>
          <summary>诊断信息</summary>
          {state.stopped.reason} · {state.stopped.usage.total_tokens ?? '未知'} Token
        </details>
      )}
      {state?.error_code && (
        <p>
          {state.error_code === 'TASK_ACCESS_OR_INPUT_REJECTED'
            ? '交付受阻，请核对权限和来源，或新建会话'
            : state.error_code === 'TASK_ANSWER_REJECTED'
              ? '回答中的引用未通过校验，未写入历史。后续提问可继续。'
            : state.error_code === 'TASK_VERIFICATION_FAILED'
              ? '交付结果尚未确认，本会话后续提问已暂停。'
              : '任务失败，请检查服务后重试'}
        </p>
      )}
      {state?.can_recheck && (
        <button disabled={checking} onClick={() => {
          setChecking(true)
          act(send('/tasks/' + id + '/recheck').then(() => {
            set(undefined)
            restart(n => n + 1)
          }).finally(() => setChecking(false)))
        }}>
          {checking ? '正在提交…' : '重新校验已有回答'}
        </button>
      )}
    </article>
  )
}
function Usage({ id }: { id: string }) {
  const [open, toggle] = useState(false)
  const { data } = useResource<Snapshot>(open ? '/tasks/' + id : '')
  return (
    <button onClick={() => toggle(!open)}>
      {open ? (data?.result?.usage?.total_tokens ?? '未知') + ' Token' : '用量'}
    </button>
  )
}

export function Dialogue({
  id,
  sid,
  setSid,
  sessions,
  cursor,
  quote,
  remove,
  go,
  refresh,
  notes,
  setNotes,
}: Props) {
  const [question, type] = useState('')
  const [webQuery, setWebQuery] = useState<string | null>(null)
  const [safe, protect] = useSaved('spoilers.' + id, false)
  const [rev, bump] = useState(0)
  const [tick, refreshPolicy] = useState(0)
  const { data: policy } = useResource<{ model: string; available?: boolean; web_search?: boolean }>('/books/workspace/policy', rev + tick)
  const searching = !!policy?.web_search && !safe && webQuery !== null
  useEffect(() => setWebQuery(null), [id, sid, safe])
  const exhausted = policy?.available === false
  useEffect(() => {
    if (!exhausted) return
    const timer = window.setInterval(() => refreshPolicy(n => n + 1), 60000)
    return () => window.clearInterval(timer)
  }, [exhausted])
  const [generation, change] = useState<string | null>(null)
  const byok = policy?.model === 'byok'
  const canAsk = !!policy && !exhausted && policy.model !== 'disabled' && (!byok || !!generation)
  const [busy, setBusy] = useState(false)
  const [pending, track] = useState<(Job & { sid: string })[]>([])
  const path = sid ? root + '/' + sid : ''
  const queue = useResource<Job[]>(path && path + '/queue', rev)
  // A delivered task disappears from the queue atomically with the new turn.
  // Re-read history after each queue change, even if its JobCard already unmounted.
  const [historyRevision, syncHistory] = useState(0)
  const queueIds = queue.data?.map(job => job.task_id).join(',')
  useEffect(() => {
    if (path && queueIds !== undefined) syncHistory(n => n + 1)
  }, [path, queueIds])
  const history = useResource<Turn[]>(path && path + '/history', rev + historyRevision)
  const turns = history.data ?? []
  const viewed = useRef<HTMLDivElement>(null)
  const parent = sessions.find((s) => s.session_id === sid)?.parent_session_id
  const family = sessions.filter(
    (s) =>
      s.session_id === sid ||
      s.parent_session_id === sid ||
      s.session_id === parent ||
      (!!parent && s.parent_session_id === parent),
  )
  const index = family.findIndex((s) => s.session_id === sid)
  const jobs = [
    ...new Map(
      [...(queue.data ?? []), ...pending.filter((j) => j.sid === sid)].map((j) => [j.task_id, j]),
    ).values(),
  ].filter((j) => !turns.some((t) => t.task_id === j.task_id))
  useEffect(() => {
    const node = viewed.current
    if (node) node.scrollTop = node.scrollHeight
  }, [sid, turns.length, jobs.length])
  function complete() {
    bump((n) => n + 1)
    refresh()
  }
  async function ask(q: Question) {
    const { task_id } = await submit('reading.ask', byok ? { ...q, key_generation: generation } : q)
    track((old) => [...old, { task_id, question: q.question, sid: q.session_id }])
    setWebQuery(null)
    type((text) => (text === q.question ? '' : text))
    remove()
    setNotes([])
    complete()
  }
  async function run(action: () => Promise<void>) {
    if (busy) return
    setBusy(true)
    try {
      await action()
    } finally {
      setBusy(false)
    }
  }
  async function post() {
    if (!question.trim() || (searching && !webQuery.trim())) return
    if (safe && quote && quote.end > cursor.start) {
      notify('选区超出防剧透范围，请先调整阅读进度')
      return
    }
    const session = sid || (await send<Session>(root, { book_id: id })).session_id
    setSid(session)
    refresh()
    await ask({
      ...(searching ? { web_query: webQuery.trim() } : {}),
      question,
      session_id: session,
      version_id: cursor.version_id,
      position: cursor,
      selection: quote,
      reading_scope: safe ? 'UP_TO_POSITION' : 'FULL_BOOK',
      note_ids: notes,
    })
  }
  async function fork(t: Turn, mode: string) {
    const text = mode === 'edit' ? prompt('修改问题并创建分支', t.question)?.trim() : undefined
    if (mode === 'edit' && !text) return
    const { session, draft } = await send<{ session: Session; draft: Question | null }>(
      path + '/branches',
      { mode, turn_id: t.turn_id, question: text },
    )
    setSid(session.session_id)
    refresh()
    if (draft) {
      protect(draft.reading_scope === 'UP_TO_POSITION')
      if (t.web_query && policy?.web_search && window.confirm(
        '允许 AI 按需将以下关键词发送给博查搜索？取消则仅使用书籍和模型知识。\n' + t.web_query
      )) draft.web_query = t.web_query
      await ask(draft)
    }
  }
  const selected = sessions.find((s) => s.session_id === sid)
  return (
    <div className="dialogue">
      <div className="row">
        <b className="fill truncate">{selected?.title || '新会话'}</b>
        {family.length > 1 && (
          <>
            <button
              aria-label="上一分支"
              onClick={() => setSid(family[(index + family.length - 1) % family.length].session_id)}
            >
              ‹
            </button>
            <small>
              {index + 1}/{family.length}
            </small>
            <button
              aria-label="下一分支"
              onClick={() => setSid(family[(index + 1) % family.length].session_id)}
            >
              ›
            </button>
          </>
        )}
        <button
          onClick={() => {
            setSid('')
            type('')
          }}
        >
          ＋ 新建
        </button>
      </div>
      <div className="thread" ref={viewed}>
        {history.error || queue.error}
        {!turns.length && !jobs.length && (
          <div className="welcome">
            {policy?.model === 'disabled' ? (
              <>
                <h2>AI 问答暂未开启</h2>
                <p>选中原文即可高亮、批注或创建笔记。</p>
              </>
            ) : (
              <>
                <h2>一起读这一页</h2>
                <p>选中一段文字，或直接提出问题。</p>
              </>
            )}
          </div>
        )}
        {turns.map((t) => (
          <article key={t.turn_id}>
            <p className="bubble">{t.question}</p>
            <div className="answer">
              {numbered(t.answer, t.citations).map((p, i) => {
                // Resolve citation offsets before formatting. Never inject model HTML.
                if (typeof p === 'string') return p.split(/(\*\*[^*\n]+\*\*)/g).map(
                  (part, j) => j % 2 ? <strong key={j}>{part.slice(2, -2)}</strong> : part,
                )
                const c = t.citations.find((c) => c.number === p)!
                return (
                  <button key={i} className="cite" onClick={() => go(c.anchor)}>
                    [{p}]<span>{c.text}</span>
                  </button>
                )
              })}
            </div>
            {t.web_used === false && <small>本轮未调用联网搜索</small>}
            {t.web_query && t.web_used !== false && (
              <div className="web-sources">
                <small>联网搜索 · {t.web_query}</small>
                {t.web_sources?.length ? t.web_sources.map((source, i) =>
                  URL.canParse(source.url) && /^https?:\/\//i.test(source.url) && (
                    <div key={source.url}>
                      <a href={source.url} target="_blank" rel="noopener noreferrer">
                        [网{i + 1}] {source.title} · {new URL(source.url).hostname}
                      </a>
                    </div>
                  )
                ) : <div>{t.web_sources ? '没有找到可用的网页摘要' : '联网搜索失败，本轮没有网络证据'}</div>}
              </div>
            )}
            {!!t.citations.length && (
              <details>
                <summary>引用来源 · {t.citations.length}</summary>
                {t.citations.map((c) => (
                  <button key={c.number} onClick={() => go(c.anchor)}>
                    [{c.number}] {c.text}
                  </button>
                ))}
              </details>
            )}
            {!!t.citation_warnings.length && <small>部分引用无法精确核实，请查看来源。</small>}
            <div className="actions">
              <button
                onClick={() =>
                  act(
                    send('/books/' + id + '/notes', {
                      kind: 'turn',
                      session_id: sid,
                      turn_id: t.turn_id,
                    }).then(() => {
                      refresh()
                      notify('已收藏问答')
                    }),
                  )
                }
              >
                收藏
              </button>
              {['fork', 'edit', 'regenerate'].map((m, i) => (
                <button
                  disabled={busy || (!canAsk && m !== 'fork')}
                  key={m}
                  onClick={() => act(run(() => fork(t, m)))}
                >
                  {['分支', '编辑', '重新生成'][i]}
                </button>
              ))}
              <Usage id={t.task_id} />
            </div>
          </article>
        ))}
        {jobs.map((j) => (
          <JobCard key={j.task_id} job={j} done={complete} />
        ))}
      </div>
      {byok && window.isSecureContext && <GuestKey generation={generation} change={change} />}
      <form
        className="compose"
        onSubmit={(e) => {
          e.preventDefault()
          if (canAsk) act(run(post))
        }}
      >
        <div className="actions">
          {['解释', '总结', '翻译', '批判性分析'].map((a) => (
            <button type="button" key={a} disabled={!canAsk} onClick={() => type(a + '：' + question)}>
              {a}
            </button>
          ))}
        </div>
        {quote && (
          <button type="button" onClick={remove}>
            已选择 {quote.end - quote.start} 字 ×
          </button>
        )}
        {notes.map((n) => (
          <Attached
            key={n}
            path={'/books/' + id + '/notes/' + n}
            remove={() => setNotes(notes.filter((x) => x !== n))}
          />
        ))}
        {exhausted && <p role="status">今日全站问答额度已用完，北京时间零点恢复。阅读和笔记仍可使用。</p>}
        {policy?.model === 'deepseek' && !window.isSecureContext && <small>HTTP 演示 · 仅使用公开材料，请勿输入密钥或隐私信息。由站点付费。</small>}
        {(policy?.model === 'deepseek' || (byok && generation)) && (
          <small>发送即同意将问题、相关书摘、历史和所选笔记提交至 DeepSeek。</small>
        )}
        {searching && (
          <label>
            <small>由 AI 按需搜索。调用时仅将下方关键词发送给博查，请勿填写隐私信息。</small>
            <input className="web-query" aria-label="联网搜索关键词" value={webQuery} maxLength={256} required
              placeholder="输入公开关键词，如 关陇集团 陈寅恪"
              onChange={e => setWebQuery(e.target.value)} />
          </label>
        )}
        <textarea
          aria-label="提问"
          disabled={!canAsk}
          placeholder={canAsk ? '关于这本书，想了解什么？' : byok ? '设置 DeepSeek Key 后即可提问' : '问答暂未启用，仍可阅读和记笔记'}
          value={question}
          required
          maxLength={32000}
          onChange={(e) => type(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault()
              e.currentTarget.form?.requestSubmit()
            }
          }}
        />
        <div className="row">
          <label>
            <input type="checkbox" checked={safe} onChange={(e) => protect(e.target.checked)} />
            防剧透
          </label>
          {policy?.web_search && (
            <label title={safe ? '关闭防剧透后可搜索网页' : '允许 AI 按需搜索网页'}>
              <input type="checkbox" disabled={!canAsk || safe || busy} checked={searching}
                onChange={e => setWebQuery(e.target.checked ? question.slice(0, 256) : null)} />
              联网搜索
            </label>
          )}
          <small className="fill">{safe ? '前 ' + cursor.start + ' 字' : '全书'}</small>
          <button className="primary" disabled={!canAsk || busy || !question.trim() || (searching && !webQuery.trim())}>
            发送
          </button>
        </div>
      </form>
    </div>
  )
}
function Attached({ path, remove }: { path: string; remove: () => void }) {
  const { data } = useResource<{
    content: { title: string; body: string; source?: { text?: string; question?: string } }
  }>(path)
  const c = data?.content
  return (
    <button type="button" onClick={remove}>
      笔记 · {(c?.title || c?.body || c?.source?.text || c?.source?.question || '…').slice(0, 10)} ×
    </button>
  )
}


