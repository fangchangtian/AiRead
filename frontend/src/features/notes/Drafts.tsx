import { useEffect, useState } from 'react'
import { act, get, notify, send, useResource } from '../../shared/workspace'
import { Notebook, NoteText, type Content } from './Notebook'

type Block =
  | { kind: 'text'; text: string }
  | {
      kind: 'note'
      note_id: string
      block_id?: string
      snapshot: Content
      status?: string
      sync?: boolean
    }
type Chapter = { title: string; blocks: Block[] }
type Summary = { id: string; revision: number; title: string }
type Doc = {
  id: string
  revision: number
  content: { title: string; description: string; chapters: Chapter[] }
}
const fresh = (): Doc => ({
  id: '',
  revision: 0,
  content: { title: '未命名草稿', description: '', chapters: [{ title: '第一章', blocks: [] }] },
})
export function Drafts({ id }: { id: string }) {
  const path = '/books/' + id + '/drafts'
  const [trash, toggle] = useState(false)
  const [rev, bump] = useState(0)
  const [doc, set] = useState<Doc>()
  const [dirty, mark] = useState(false)
  const [busy, wait] = useState(false)
  const [idx, select] = useState(0)
  const [picker, pick] = useState(false)
  const { data, error } = useResource<Summary[]>(path + '?deleted=' + trash, rev)
  const current = doc?.content.chapters[idx]
  const refresh = () => bump((n) => n + 1)
  useEffect(() => {
    if (!dirty) return
    const guard = (event: BeforeUnloadEvent) => event.preventDefault()
    window.addEventListener('beforeunload', guard)
    return () => window.removeEventListener('beforeunload', guard)
  }, [dirty])
  function change(fn: (d: Doc) => void) {
    if (!doc || busy) return
    const next = structuredClone(doc)
    fn(next)
    set(next)
    mark(true)
  }
  function blocks(fn: (rows: Block[]) => void) {
    change((d) => fn(d.content.chapters[idx].blocks))
  }
  function move(i: number, j: number) {
    blocks((rows) => {
      if (i >= 0 && i < rows.length && j >= 0 && j < rows.length)
        rows.splice(j, 0, rows.splice(i, 1)[0])
    })
  }
  async function open(key?: string) {
    if (dirty && !confirm('放弃未保存的草稿修改？')) return
    const next = key ? await get<Doc>(path + '/' + key) : fresh()
    set(next)
    select(0)
    mark(!key)
    pick(false)
  }
  async function save() {
    if (!doc || busy) return
    const content = doc.content
    const payload = {
      ...content,
      chapters: content.chapters.map((ch) => ({
        ...ch,
        blocks: ch.blocks.map((b) =>
          b.kind === 'text'
            ? b
            : { kind: b.kind, note_id: b.note_id, block_id: b.block_id, sync: !!b.sync },
        ),
      })),
    }
    wait(true)
    try {
      const saved = await send<Doc>(
        doc.id ? path + '/' + doc.id + '?revision=' + doc.revision : path,
        payload,
        doc.id ? 'PUT' : 'POST',
      )
      set(saved)
      mark(false)
      refresh()
      notify('草稿已保存')
    } finally {
      wait(false)
    }
  }
  return (
    <section>
      <div className="row wrap">
        <button className="primary" disabled={busy} onClick={() => act(open())}>
          新建草稿
        </button>
        <button onClick={() => toggle(!trash)}>{trash ? '返回草稿' : '草稿回收站'}</button>
      </div>
      {error}
      {data?.map((d) => (
        <div className="row" key={d.id}>
          <button disabled={trash || busy} onClick={() => act(open(d.id))}>
            {d.title} · v{d.revision}
          </button>
          <button
            disabled={busy || (dirty && d.id === doc?.id)}
            onClick={() =>
              act(
                send(
                  path + '/' + d.id + (trash ? '/restore' : '') + '?revision=' + d.revision,
                  {},
                  trash ? 'POST' : 'DELETE',
                ).then(() => {
                  refresh()
                  if (d.id === doc?.id) set(undefined)
                }),
              )
            }
          >
            {trash ? '恢复草稿' : '删除草稿'}
          </button>
        </div>
      ))}
      {doc && (
        <fieldset className="edit" disabled={busy}>
          <div className="row wrap">
            <input
              aria-label="草稿标题"
              className="fill"
              value={doc.content.title}
              onChange={(e) => change((d) => (d.content.title = e.target.value))}
            />
            <button className="primary" onClick={() => act(save())}>
              保存草稿{dirty ? ' *' : ''}
            </button>
            {doc.id && !dirty && (
              <a href={'/api/v1' + path + '/' + doc.id + '/markdown'} download>
                导出 Markdown
              </a>
            )}
          </div>
          <textarea
            placeholder="简介"
            aria-label="草稿简介"
            value={doc.content.description}
            onChange={(e) => change((d) => (d.content.description = e.target.value))}
          />
          <div className="row wrap">
            {doc.content.chapters.map((ch, i) => (
              <button key={i} aria-pressed={idx === i} onClick={() => select(i)}>
                {ch.title || '未命名章节'}
              </button>
            ))}
            <button
              onClick={() => {
                change((d) => d.content.chapters.push({ title: '新章节', blocks: [] }))
                select(doc.content.chapters.length)
              }}
            >
              ＋ 章节
            </button>
          </div>
          {current && (
            <>
              <input
                aria-label="章节名"
                value={current.title}
                onChange={(e) => change((d) => (d.content.chapters[idx].title = e.target.value))}
              />
              {current.blocks.map((b, i) => (
                <article
                  key={i}
                  draggable
                  onDragStart={(e) => e.dataTransfer.setData('application/x-block', String(i))}
                  onDragOver={(e) => e.preventDefault()}
                  onDrop={(e) => {
                    e.preventDefault()
                    const value = e.dataTransfer.getData('application/x-block')
                    if (/^\d+$/.test(value)) move(+value, i)
                  }}
                >
                  <div className="actions">
                    ⠿　{i + 1}
                    <button onClick={() => move(i, i - 1)}>上移</button>
                    <button onClick={() => move(i, i + 1)}>下移</button>
                    <button onClick={() => blocks((rows) => rows.splice(i, 1))}>移除</button>
                  </div>
                  {b.kind === 'text' ? (
                    <textarea
                      aria-label="内容块"
                      value={b.text}
                      onChange={(e) =>
                        blocks((rows) => (rows[i] = { kind: 'text', text: e.target.value }))
                      }
                    />
                  ) : (
                    <>
                      <NoteText note={b.snapshot} />
                      {b.status === 'updated' && (
                        <button onClick={() => blocks((rows) => (rows[i] = { ...b, sync: !b.sync }))}>
                          {b.sync ? '保存时同步，点击撤销' : '来源已更新 · 同步笔记'}
                        </button>
                      )}
                      {b.status === 'deleted' && <small>来源已删除，保留快照</small>}
                    </>
                  )}
                </article>
              ))}
              <div className="row">
                <button onClick={() => blocks((rows) => rows.push({ kind: 'text', text: '' }))}>
                  ＋ 文本
                </button>
                <button onClick={() => pick(!picker)}>＋ 笔记</button>
              </div>
              {picker && (
                <Notebook
                  id={id}
                  insert={(n) => {
                    blocks((rows) => rows.push({ kind: 'note', note_id: n.id, snapshot: n.content }))
                    pick(false)
                  }}
                />
              )}
            </>
          )}
        </fieldset>
      )}
    </section>
  )
}
