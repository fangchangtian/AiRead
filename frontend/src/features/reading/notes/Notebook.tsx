import { useRef, useState } from 'react'
import { jsonPost, request } from '../../../shared/api/http'
import type { BookCitation, Turn } from '../types'
import { AnswerMarkdown } from '../components/AnswerMarkdown'
import './notes.css'

type Unit = { id: string; question: string; answer: string; citations: string[]; inferred?: boolean }
type Note = { id: string; turn: Turn; comment: string; state: string; units: Unit[] }
type Chapter = {
  title: string
  items: { note_id: string; unit_id: string; citations: string[] }[]
  related: string[]
  failed: string[]
}
type Page = {
  notes: Note[]
  hits: { id: string; channels: string[] }[]
  failed: string[]
  chapters: Chapter[]
}

const path = (book: string) => '/books/' + encodeURIComponent(book) + '/notes'
const quiet = 'button button-quiet'

export function SaveNote({ bookId, sessionId, turnId }: { bookId: string; sessionId: string; turnId: string }) {
  const [status, setStatus] = useState('')
  async function save() {
    setStatus('保存中…')
    try {
      await request(path(bookId), jsonPost({ session_id: sessionId, turn_id: turnId }))
      setStatus('已保存到本书笔记')
    } catch (error) {
      setStatus(String(error))
    }
  }
  return <>
    <button type="button" className={quiet} disabled={status === '保存中…'} onClick={save}>保存为笔记</button>
    <small role="status">{status}</small>
  </>
}

export function Notebook({ bookId, onCitation }: { bookId: string; onCitation: (citation: BookCitation) => void }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [page, setPage] = useState<Page>()
  const [query, setQuery] = useState('')
  const [mode, setMode] = useState('both')
  const [searched, setSearched] = useState(false)
  const [topics, setTopics] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const base = path(bookId)

  async function refresh(suffix = '', init?: RequestInit, term = '') {
    setBusy(true)
    setError('')
    try {
      if (init) await request(base + suffix, init)
      const data = await request<Page>(base + '?' + new URLSearchParams({ query: term, mode }))
      setPage(data)
      setSearched(Boolean(term))
      setTopics(previous => Object.fromEntries(data.notes.filter(n => n.id in previous)
        .map(n => [n.id, previous[n.id]])))
    } catch (e) {
      setError(String(e))
    } finally {
      setBusy(false)
    }
  }

  function jump(citation: BookCitation) {
    dialog.current?.close()
    onCitation(citation)
  }

  const units = new Map(page?.notes.flatMap(note => note.units.map(unit => [unit.id, { note, unit }] as const)))
  function excerpt(id: string, verified?: string[]) {
    const entry = units.get(id)
    if (!entry) return null
    const { note, unit } = entry
    const citations = note.turn.citations.filter(c => (verified ?? unit.citations).includes(c.citation_id))
    return <article key={id}>
      {unit.inferred && <small>从原问题归纳</small>}
      <a href={'#note-' + note.id}>{unit.question}</a>
      {verified && <p>我的批注 · {note.comment || '尚未填写'}</p>}
      <strong>AI 解读</strong>
      <AnswerMarkdown turn={{ ...note.turn, answer: unit.answer, citations }} onCitation={jump} />
      {verified && !citations.some(c => c.location === 'page' || c.location === 'passage') &&
        <p>待核对原文</p>}
    </article>
  }

  return <>
    <button className={quiet} onClick={() => {
      dialog.current?.showModal()
      setQuery('')
      void refresh()
    }}>本书笔记</button>
    <dialog className="notebook" ref={dialog} aria-label="本书笔记">
      <header><h2>本书笔记</h2><button className={quiet} onClick={() => dialog.current?.close()}>关闭</button></header>
      <form onSubmit={e => { e.preventDefault(); void refresh('', undefined, query.trim()) }}>
        <input aria-label="检索笔记" placeholder="查找问题或回答中的概念" value={query}
          onChange={e => setQuery(e.target.value)} />
        <select aria-label="召回方式" value={mode} onChange={e => setMode(e.target.value)}>
          <option value="both">问题和回答</option><option value="question">仅问题</option>
          <option value="answer">仅回答</option>
        </select>
        <button className={quiet} disabled={busy}>检索</button>
      </form>
      {busy && <p role="status">处理中…</p>}
      {error && <p role="alert">{error}</p>}
      {page && <fieldset disabled={busy}>
        {page.failed.length > 0 && <p>部分索引尚未就绪或服务不可用，可浏览下方全部笔记。</p>}
        {searched && <h3>检索结果 · {page.hits.length}</h3>}
        {page.hits.map(hit => <div key={hit.id}>
          <small>{hit.channels.map(c => c === 'answer' ? '回答' : '问题').join('、')}命中</small>
          {excerpt(hit.id)}
        </div>)}
        {page.chapters.length > 0 && <details open>
          <summary>个人解读草稿 · {new Set(page.chapters.flatMap(c => c.items.map(i => i.note_id))).size} 条笔记</summary>
          {page.chapters.map(chapter => <section key={chapter.title}>
            <h3>{chapter.title}</h3>
            {chapter.items.map(item => excerpt(item.unit_id, item.citations))}
            {chapter.failed.length > 0 && <p>关联检索不完整</p>}
            {!!chapter.related.length && <details><summary>相关讨论</summary>
              {chapter.related.map(id => excerpt(id))}</details>}
          </section>)}
        </details>}
        <h3>全部笔记 · {page.notes.length}</h3>
        {!page.notes.length ? <p>在回答下方选择「保存为笔记」即可收录。</p> : <>
          <button className={quiet} onClick={() => setTopics(Object.fromEntries(page.notes.map(
            n => [n.id, topics[n.id] ?? ''])))}>全选</button>
          <button className={quiet} onClick={() => setTopics({})}>取消全选</button>
          <button className={quiet} disabled={!Object.keys(topics).length}
            onClick={() => refresh('/draft', jsonPost({ topics }))}>生成草稿（{Object.keys(topics).length}）</button>
          <button className={quiet} onClick={() => refresh('/rebuild', jsonPost({}))}>重建本书索引</button>
          <p>勾选问题并填写章节名，同名章节会合并。修改批注或删除已选笔记后需重新生成草稿。</p>
        </>}
        {page.notes.map(note => <article id={'note-' + note.id} key={note.id}>
          <label><input type="checkbox" checked={note.id in topics} onChange={e => {
            const next = { ...topics }
            if (e.target.checked) next[note.id] = ''
            else delete next[note.id]
            setTopics(next)
          }} /> {note.turn.question}</label>
          {note.id in topics && <input aria-label="章节名" placeholder="未归类" maxLength={200}
            value={topics[note.id]} onChange={e => setTopics({ ...topics, [note.id]: e.target.value })} />}
          <small>{note.state === 'ready' ? '已索引' : note.state === 'failed' ? '索引失败，等待重试' : '等待索引'}</small>
          <AnswerMarkdown turn={note.turn} onCitation={jump} />
          {note.turn.citations.filter(c => c.location === 'stale' || c.location === 'unavailable').map(c =>
            <details key={c.citation_id}><summary>{c.citation_id} · 原文位置待确认</summary>{c.text}</details>)}
          <form onSubmit={e => {
            e.preventDefault()
            const comment = new FormData(e.currentTarget).get('comment')
            void refresh('/' + note.id, { ...jsonPost({ comment }), method: 'PATCH' })
          }}>
            <textarea name="comment" placeholder="我的想法或仍有的疑问" defaultValue={note.comment} maxLength={10000} />
            <button className={quiet}>保存批注</button>
            <button className={quiet} type="button" onClick={() => {
              if (window.confirm('删除这条笔记和批注？')) void refresh('/' + note.id, { method: 'DELETE' })
            }}>删除</button>
          </form>
        </article>)}
      </fieldset>}
    </dialog>
  </>
}
