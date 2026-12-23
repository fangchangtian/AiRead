import { useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { act, notify, send, useResource, type Anchor } from '../../shared/workspace'
import { Drafts } from './Drafts'

export type Content = {
  kind: 'personal' | 'excerpt' | 'turn'
  title: string
  comment: string
  tags: string[]
  body: string
  anchor?: Anchor
  source?: { text?: string; question?: string; answer?: string }
}
export type Entry = { id: string; revision: number; content: Content }
type Props = {
  id: string
  revision?: number
  attach?: (key: string) => void
  go?: (a: Anchor) => void
  insert?: (n: Entry) => void
}
const empty: Content = { kind: 'personal', title: '', comment: '', body: '', tags: [] }
export function NoteText({ note: n }: { note: Content }) {
  return (
    <div className="excerpt">
      <strong>{n.title || { turn: '问答', excerpt: '摘录', personal: '随记' }[n.kind]}</strong>
      {n.source && (
        <blockquote>{n.source.text || n.source.question + '\n' + n.source.answer}</blockquote>
      )}
      {n.body && <p>{n.body}</p>}
      {n.comment && <p>批注 · {n.comment}</p>}
      <small>{n.tags.map((t) => '#' + t).join('　')}</small>
    </div>
  )
}

export function Notebook({ id, revision = 0, attach, go, insert }: Props) {
  const path = '/books/' + id + '/notes'
  const [q, search] = useState('')
  const [tag, filter] = useState('')
  const [kind, by] = useState('')
  const [trash, toggle] = useState(false)
  const [page, move] = useState(0)
  const [rev, bump] = useState(0)
  const [edit, set] = useState<Entry>()
  const [busy, wait] = useState(false)
  const params = new URLSearchParams({
    q,
    deleted: String(trash),
    offset: String(page * 20),
    limit: '20',
  })
  if (tag) params.set('tag', tag)
  if (kind) params.set('kind', kind)
  const { data, error } = useResource<{ items: Entry[]; total: number }>(
    path + '?' + params,
    rev + revision,
  )
  function refresh() {
    bump((n) => n + 1)
  }
  async function store(form: HTMLFormElement) {
    if (!edit || busy) return
    const fields = Object.fromEntries(new FormData(form))
    const tags = String(fields.tags)
      .split(/[,，]/)
      .map((t) => t.trim())
      .filter(Boolean)
    wait(true)
    try {
      if (edit.id)
        await send(path + '/' + edit.id, { ...fields, tags, revision: edit.revision }, 'PATCH')
      else await send(path, { ...fields, tags, kind: 'personal' })
      set(undefined)
      move(0)
      refresh()
      notify('笔记已保存')
    } finally {
      wait(false)
    }
  }
  return (
    <section className="notebook">
      {!insert && (
        <div className="row wrap">
          <Link to={path}>笔记管理</Link>
          <Link to={'/books/' + id + '/drafts'}>草稿工作区</Link>
          <button
            onClick={() => {
              toggle(!trash)
              move(0)
            }}
          >
            {trash ? '返回笔记' : '回收站'}
          </button>
          {!trash && (
            <button className="primary" onClick={() => set({ id: '', revision: 0, content: empty })}>
              新建笔记
            </button>
          )}
        </div>
      )}
      {edit && (
        <form
          className="edit"
          key={edit.id}
          onSubmit={(e) => {
            e.preventDefault()
            act(store(e.currentTarget))
          }}
        >
          <input
            aria-label="笔记标题"
            placeholder="笔记标题"
            name="title"
            defaultValue={edit.content.title}
            maxLength={200}
          />
          {edit.content.kind === 'personal' ? (
            <textarea
              name="body"
              required
              aria-label="笔记正文"
              placeholder="写下想法…"
              defaultValue={edit.content.body}
            />
          ) : (
            <NoteText note={edit.content} />
          )}
          <textarea
            aria-label="批注"
            name="comment"
            placeholder="批注"
            defaultValue={edit.content.comment}
          />
          <input
            name="tags"
            aria-label="标签"
            defaultValue={edit.content.tags.join(',')}
            placeholder="标签，用逗号分隔"
          />
          <div>
            <button disabled={busy} className="primary">
              保存笔记
            </button>
            <button type="button" onClick={() => set(undefined)}>
              取消
            </button>
          </div>
        </form>
      )}
      <div className="row wrap">
        <input
          type="search"
          aria-label="搜索笔记"
          placeholder="搜索笔记"
          value={q}
          onChange={(e) => {
            search(e.target.value)
            move(0)
          }}
        />
        <input
          aria-label="筛选标签"
          placeholder="按标签筛选"
          value={tag}
          onChange={(e) => {
            filter(e.target.value)
            move(0)
          }}
        />
        <select
          aria-label="笔记类型"
          value={kind}
          onChange={(e) => {
            by(e.target.value)
            move(0)
          }}
        >
          <option value="">全部类型</option>
          <option value="personal">随记</option>
          <option value="excerpt">摘录</option>
          <option value="turn">问答</option>
        </select>
      </div>
      {error || (!data ? '查询中…' : !data.items.length ? '暂无匹配笔记' : '')}
      {data?.items.map((n) => (
        <article key={n.id}>
          <NoteText note={n.content} />
          {insert ? (
            <button onClick={() => insert(n)}>＋ 插入当前章节</button>
          ) : (
            <div className="actions">
              {!trash && (
                <>
                  <button onClick={() => set(n)}>编辑笔记</button>
                  {attach && <button onClick={() => attach(n.id)}>加入提问</button>}
                  {go && n.content.anchor && (
                    <button onClick={() => go(n.content.anchor!)}>查看原文</button>
                  )}
                </>
              )}
              <button
                onClick={() =>
                  act(
                    send(
                      path + '/' + n.id + (trash ? '/restore' : '') + '?revision=' + n.revision,
                      {},
                      trash ? 'POST' : 'DELETE',
                    ).then(refresh),
                  )
                }
              >
                {trash ? '恢复笔记' : '移到回收站'}
              </button>
            </div>
          )}
        </article>
      ))}
      <div className="row">
        {page > 0 && <button onClick={() => move(page - 1)}>上一页</button>}
        {data && data.total > (page + 1) * 20 && <button onClick={() => move(page + 1)}>下一页</button>}
      </div>
    </section>
  )
}
export function Assets({ drafts = false }: { drafts?: boolean }) {
  const id = useParams().bookId!
  return (
    <main key={id}>
      <header>
        <Link to={'/books/' + id + '/read'}>← 阅读</Link>
        <strong>{drafts ? '草稿工作区' : '书内笔记'}</strong>
        <span className="fill" />
        <Link to="/">书库</Link>
      </header>
      <div className="library">{drafts ? <Drafts id={id} /> : <Notebook id={id} />}</div>
    </main>
  )
}
