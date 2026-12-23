import { useEffect, useMemo, useRef, useState, type CSSProperties } from 'react'
import { Link, useParams } from 'react-router-dom'
import {
  Theme,
  act,
  notify,
  save,
  send,
  useResource,
  useSaved,
  type Anchor,
  type Book,
  type Passage,
  type Session,
  type Version,
} from '../shared/workspace'
import { Notebook } from '../features/notes/Notebook'
import { Dialogue, Sessions } from '../features/dialogue/Dialogue'
import { usePagination } from '../features/reader/pagination'
import { contentsRows, indexedText, lowerBound } from '../features/reader/coordinates'
import { PdfPage, TextPage, selection } from '../features/reader/Pages'

type Mark = { id: string; comment: string; start: number; end: number }
export function OpenBook() {
  const id = useParams().bookId!
  return <Load key={id} id={id} />
}
function Load({ id }: { id: string }) {
  const path = '/books/' + id
  const b = useResource<Book>(path)
  const progress = useResource<{ position: Anchor } | null>('/reading/progress/' + id)
  const [revision, select] = useState('')
  const v = useResource<Version>(path + '/structure' + (revision ? '?version_id=' + revision : ''))
  const body = useResource<string>(v.data ? path + '/text?version_id=' + v.data.version_id : '')
  const target = useRef<Anchor | null>(null)
  const error = b.error || v.error || body.error || progress.error
  if (error || !b.data || !v.data || !body.data || progress.data === undefined)
    return (
      <main className="empty">
        <Link to="/">← 书库</Link>
        <p>{error || '正在打开书籍…'}</p>
      </main>
    )
  return (
    <Desk
      key={v.data.version_id}
      book={b.data}
      v={v.data}
      body={body.data}
      initial={target.current ?? progress.data?.position}
      change={(a) => {
        target.current = a
        select(a.version_id)
      }}
    />
  )
}
function Desk({
  book,
  v,
  body,
  initial,
  change,
}: {
  book: Book
  v: Version
  body: string
  initial?: Anchor
  change: (a: Anchor) => void
}) {
  const id = book.book_id,
    path = '/books/' + id,
    version = v.version_id
  const base = { book_id: id, version_id: version, start: 0, end: 0 }
  const text = useMemo(() => indexedText(body), [body])
  const [pos, position] = useState(initial?.version_id === version ? initial.start : 0)
  const scrollTimer = useRef(0)
  const [target, focus] = useState<Anchor | null>(initial?.version_id === version ? initial : base)
  const [back, remember] = useState<number | null>(null)
  const [quote, choose] = useState<Anchor>()
  const [sel, select] = useState<Anchor>()
  const [rev, reload] = useState(0)
  const refresh = () => reload((r) => r + 1)
  const marks = useResource<Mark[]>('/reading/highlights?book_id=' + id + '&version_id=' + version, rev)
  const [custom, customize] = useSaved('appearance', {
    size: 19,
    height: 1.95,
    width: 740,
    font: 'serif',
    paper: 'normal',
  })
  const small = window.matchMedia('(max-width: 960px)').matches
  const [layout, layoutSet] = useSaved('layout.' + id + (small ? '.small' : ''), {
    left: !small,
    right: !small,
    l: 235,
    r: 384,
  })
  const [zen, immerse] = useState(false)
  const [tab, setTab] = useSaved('navigation.' + id, '目录')
  const [panel, switchTo] = useSaved('panel.' + id, 'AI 对话')
  const [pdf, mode] = useSaved('pdf.' + id, book.format === 'pdf')
  const [flip, setFlip] = useSaved('pageMode', true)
  const paged = flip && !pdf
  const [notes, setNotes] = useState<string[]>([])
  const [sid, setSid] = useSaved('session.' + id, '')
  const sessions = useResource<Session[]>('/reading/sessions?book_id=' + id, rev)
  const [query, search] = useState('')
  const [hits, results] = useState<Passage[]>([])
  const scroll = useRef<HTMLDivElement>(null)
  const [jump, bump] = useState(0)
  const left = layout.left && !zen,
    right = layout.right && !zen
  function show(side: 'left' | 'right', open: boolean) {
    immerse(false)
    layoutSet({ ...layout, ...(small && open ? { left: false, right: false } : {}), [side]: open })
  }
  function go(a: Anchor, track = true) {
    if (a.version_id !== version) {
      change(a)
      return
    }
    if (track) remember((previous) => previous ?? pos)
    else remember(null)
    clearTimeout(scrollTimer.current)
    focus({ ...a })
    position(a.start)
    bump((n) => n + 1)
    if (small) layoutSet({ ...layout, left: false, right: false })
  }
  const highlighted = target && target.end > target.start ? target : null
  const ranges = useMemo(
    () => [...(marks.data ?? []), ...(highlighted ? [highlighted] : [])],
    [marks.data, highlighted],
  )
  // Keep printed characters and canonical offsets aligned inside chapter titles.
  const headings = useMemo(() => {
    const ends = new Map<number, number>()
    for (const c of v.chapters) {
      const length = Array.from(c.title).length
      const str = text.slice(c.start, c.start + length + 16)
      const prefix = str.match(/^[ \t\u3000]*(?:#{1,6}[ \t]+)?/)?.[0] ?? ''
      if (str.slice(prefix.length).startsWith(c.title))
        ends.set(c.start, c.start + prefix.length + length)
    }
    return ends
  }, [v, text])
  const rows = useMemo(() => paged ? contentsRows(body) : new Map<never, never>(), [paged, body])
  const starts = useMemo(() => {
    if (pdf) return v.pages
    // Bound inline layout work in multi-column mode. Prefer existing paragraph
    // breaks, including the newline in the preceding block for stable offsets.
    const breaks = [0]
    for (let i = 2000; i < text.length; i += 2000) {
      if (!paged || text.slice(i - 1, i) === '\n') {
        breaks.push(i)
        continue
      }
      const sample = text.slice(i, i + 1000)
      const line = sample.indexOf('\n')
      if (line >= 0) breaks.push(i + Array.from(sample.slice(0, line + 1)).length)
      else if (i - breaks[breaks.length - 1] >= 8000) {
        const sentence = sample.search(/[。！？]/u)
        breaks.push(sentence < 0 ? i : i + Array.from(sample.slice(0, sentence + 1)).length)
      }
    }
    let coveredUntil = 0
    return [
            ...new Set([
              0,
              ...v.chapters.map((c) => c.start),
              ...headings.values(),
              ...rows.keys(),
              ...Array.from(rows.values(), row => row.end),
              ...breaks,
            ]),
          ].sort((a, b) => a - b).filter(n => {
            if (n >= text.length || n < coveredUntil) return false
            coveredUntil = rows.get(n)?.end ?? n
            return true
          })
  }, [pdf, v, text, headings, rows])
  const chunks = useMemo(
    () =>
      starts.map((start, i) => {
        const end = starts[i + 1] ?? v.length
        const row = rows.get(start)
        if (row) return (
          <section key={i} className="contents-row" data-start={start}>
            <span><TextPage text={text} start={start} end={row.titleEnd} ranges={ranges} flow="title" /></span>
            <i aria-hidden="true" />
            <span><TextPage text={text} start={row.number} end={row.end} ranges={ranges} /></span>
          </section>
        )
        const gap = paged && rows.size && rows.has(end) && !text.slice(start,end).trim()
        if (gap) return null
        return (
          <section
            data-start={start}
            key={i}
            className={!pdf && headings.has(start) ? 'section-title' :
              paged && end - start >= 1000 && (text.slice(end - 1, end) === '\n' || end - start >= 7000)
                ? 'flow-block' : undefined}
          >
            {pdf ? (
              <PdfPage
                text={text}
                path={path + '/pages/' + i + '?version_id=' + version}
                ranges={ranges}
                fallback={() => mode(false)}
              />
            ) : (
              <TextPage
                start={start}
                end={end}
                text={text}
                ranges={ranges}
                flow={book.format === 'epub' ? 'epub' : paged && book.format === 'pdf' ? 'pdf' : undefined}
              />
            )}
          </section>
        )
      }),
    [starts, ranges, text, pdf, rows, paged, headings, book.format],
  )
  useEffect(() => {
    if (paged) return
    const n = pos
    const i = lowerBound(starts.length, (i) => starts[i] > n) - 1
    const section = scroll.current?.firstElementChild?.children[i]
    if (!section) return
    const locate = () => {
      const el = Array.from(section.querySelectorAll<HTMLElement>('[data-pos]'))
        .reverse()
        .find((e) => Number(e.dataset.pos) <= n)
      if (!el) return
      if (pdf) {
        el.scrollIntoView({ block: 'center' })
        return
      }
      const node = el.firstChild
      if (!node) return
      const r = document.createRange()
      r.setStart(node, text.slice(Number(el.dataset.pos), n).length)
      r.collapse(true)
      scroll.current!.scrollTop +=
        r.getBoundingClientRect().top - scroll.current!.getBoundingClientRect().top - 42
    }
    section.scrollIntoView({ block: 'start' })
    locate()
    if (pdf) {
      const obs = new MutationObserver(locate)
      obs.observe(section, { childList: true, subtree: true })
      const timer = setTimeout(() => obs.disconnect(), 3500)
      return () => {
        clearTimeout(timer)
        obs.disconnect()
      }
    }
  }, [jump, pdf, paged])
  useEffect(() => {
    if (paged) return
    const root = scroll.current!
    function track() {
      clearTimeout(scrollTimer.current)
      scrollTimer.current = window.setTimeout(() => {
        const y = root.getBoundingClientRect().top + 48
        const sections = root.firstElementChild!.children
        const index = lowerBound(sections.length, (i) => sections[i].getBoundingClientRect().bottom >= y)
        const section = sections[index] as HTMLElement | undefined
        if (!section) return
        const el = Array.from(section.querySelectorAll<HTMLElement>('[data-pos]')).find(
          (e) => e.getBoundingClientRect().bottom >= y,
        )
        let n = Number(el?.dataset.pos ?? section.dataset.start)
        if (!pdf && el?.firstChild) {
          const range = document.createRange(),
            node = el.firstChild
          let l = 0,
            h = node.textContent!.length
          while (l < h) {
            const m = (l + h) >> 1
            range.setStart(node, m)
            range.collapse(true)
            if (range.getBoundingClientRect().bottom < y) l = m + 1
            else h = m
          }
          n += Array.from(node.textContent!.slice(0, l)).length
        }
        if (
          root.scrollHeight > root.clientHeight &&
          root.scrollTop + root.clientHeight >= root.scrollHeight - 2
        )
          n = v.length
        position(n)
      }, 200)
    }
    root.addEventListener('scroll', track)
    return () => {
      clearTimeout(scrollTimer.current)
      root.removeEventListener('scroll', track)
    }
  }, [pdf, paged])
  const { page, count, turn } = usePagination(scroll, paged, text, pos, n => {
    window.getSelection()?.removeAllRanges()
    select(undefined)
    remember(null)
    focus(null)
    position(n)
  }, custom, chunks)
  const pct = Math.round((pos * 100) / v.length)
  useEffect(() => {
    if (back !== null || version !== book.version_id) return
    save('time.' + id, Date.now())
    save('pct.' + id, pct)
    const timer = setTimeout(
      () => act(send('/reading/progress/' + id, { ...base, start: pos, end: pos }, 'PUT')),
      350,
    )
    return () => clearTimeout(timer)
  }, [pos, back])
  function grip(side: 'l' | 'r') {
    const left = side === 'l'
    const min = left ? 190 : 310
    const max = left ? 330 : 560
    const adjust = (n: number) =>
      layoutSet((old) => ({ ...old, [side]: Math.min(max, Math.max(min, n)) }))
    return (
      <div
        role="separator"
        className="grip"
        tabIndex={0}
        aria-orientation="vertical"
        aria-label={left ? '导航宽度' : '助手宽度'}
        title="拖动或使用左右方向键调节宽度"
        aria-valuemin={min}
        aria-valuemax={max}
        aria-valuenow={layout[side]}
        onPointerDown={(e) => e.currentTarget.setPointerCapture(e.pointerId)}
        onPointerMove={(e) => {
          if (e.currentTarget.hasPointerCapture(e.pointerId))
            adjust(left ? e.clientX : window.innerWidth - e.clientX)
        }}
        onKeyDown={(e) => {
          if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
            e.preventDefault()
            adjust(layout[side] + ((e.key === 'ArrowLeft') === left ? -12 : 12))
          }
        }}
      />
    )
  }
  return (
    <div
      className="desk"
      style={
        {
          '--l': layout.l + 'px',
          '--r': layout.r + 'px',
          '--size': custom.size + 'px',
          '--width': custom.width + 'px',
          '--height': custom.height,
          '--font': custom.font,
        } as CSSProperties
      }
    >
      {!zen ? (
        <header>
          <Link to="/">← 书库</Link>
          <button onClick={() => show('left', !left)}>导航</button>
          <b className="fill truncate">{book.title}</b>
          <details className="prefs">
            <summary>排版</summary>
            <div className="popover">
              <Theme />
              {book.format === 'pdf' && (
                <button
                  onClick={() => {
                    focus({ ...base, start: pos, end: pos })
                    mode(!pdf)
                  }}
                >
                  {pdf ? '文本模式' : 'PDF 原版'}
                </button>
              )}
              {!pdf && (
                <select aria-label="阅读方式" value={flip ? 'pages' : 'scroll'}
                  onChange={e => setFlip(e.target.value === 'pages')}>
                  <option value="pages">翻页阅读</option>
                  <option value="scroll">连续滚动</option>
                </select>
              )}
              <select
                aria-label="字体"
                value={custom.font}
                onChange={(e) => customize({ ...custom, font: e.target.value })}
              >
                <option value="serif">宋体</option>
                <option value="sans-serif">黑体</option>
              </select>
              {(['size', 'height', 'width'] as const).map((k, i) => (
                <label key={k}>
                  {['字号', '行距', '宽度'][i]} {custom[k]}
                  <input
                    type="range"
                    min={[14, 1.3, 420][i]}
                    max={[32, 2.6, 1080][i]}
                    step={[1, 0.05, 10][i]}
                    value={custom[k]}
                    onChange={(e) => customize({ ...custom, [k]: +e.target.value })}
                  />
                </label>
              ))}
              <select
                aria-label="纸色"
                value={custom.paper}
                onChange={(e) => customize({ ...custom, paper: e.target.value })}
              >
                <option value="normal">默认纸色</option>
                <option value="warm">暖纸</option>
                <option value="sage">青纸</option>
              </select>
            </div>
          </details>
          <button onClick={() => immerse(true)}>沉浸</button>
          <button onClick={() => show('right', !right)}>助手</button>
        </header>
      ) : (
        <button className="escape" onClick={() => immerse(false)}>
          退出沉浸
        </button>
      )}
      <div className="panes">
        {left && (
          <aside className="nav">
            <div className="row">
              {['目录', '会话', '搜索', '标注'].map((t) => (
                <button key={t} aria-pressed={t === tab} onClick={() => setTab(t)}>
                  {t}
                </button>
              ))}
            </div>

            {tab === '目录' && (
              <>
                {!v.chapters.length && <p>本书没有目录</p>}
                {v.chapters.map((c, i) => (
                  <button
                    key={i}
                    style={{ paddingLeft: Math.min(c.level, 5) * 10 }}
                    onClick={() => go({ ...base, start: c.start, end: c.start }, false)}
                  >
                    {c.title}
                  </button>
                ))}
              </>
            )}
            {tab === '搜索' && (
              <form
                onSubmit={(e) => {
                  e.preventDefault()
                  act(send<Passage[]>(path + '/search', { query, version_id: version }).then(results))
                }}
              >
                <input
                  aria-label="书内搜索"
                  required
                  value={query}
                  onChange={(e) => search(e.target.value)}
                  placeholder="输入关键词，按回车"
                />
                {hits.map((h, i) => (
                  <button key={i} onClick={() => go(h.anchor)}>
                    {h.text}
                  </button>
                ))}
              </form>
            )}
            {marks.error || sessions.error}
            {tab === '标注' &&
              marks.data?.map((m) => (
                <article key={m.id}>
                  <button onClick={() => go({ ...base, start: m.start, end: m.end })}>
                    {text.slice(m.start, m.end)}
                  </button>
                  <p>{m.comment}</p>
                  <button
                    onClick={() => act(send('/reading/highlights/' + m.id, {}, 'DELETE').then(refresh))}
                  >
                    移除标注
                  </button>
                </article>
              ))}
            {tab === '会话' && (
              <Sessions
                sid={sid}
                sessions={sessions.data ?? []}
                refresh={refresh}
                select={(s) => {
                  setSid(s)
                  switchTo('AI 对话')
                  show('right', true)
                }}
              />
            )}
          </aside>
        )}
        {left && grip('l')}
        <main className="reader">
          {back !== null && (
            <button
              className="return"
              onClick={() => {
                go({ ...base, start: back, end: back }, false)
                remember(null)
              }}
            >
              ← 返回阅读位置
            </button>
          )}
          {version !== book.version_id && (
            <button onClick={() => change({ ...base, version_id: book.version_id! })}>
              返回最新版
            </button>
          )}
          <div
            ref={scroll}
            className={'scroll ' + custom.paper + (paged ? ' paged' : '')}
            onMouseUp={() => select(selection(scroll.current!, base))}
            onTouchEnd={() =>
              setTimeout(() => scroll.current && select(selection(scroll.current, base)), 100)
            }
          >
            <div className={'body ' + (pdf ? 'pdf' : '')}>{chunks}</div>
          </div>
          {sel && (
            <div className="selection row wrap">
              <button
                onClick={() => {
                  choose(sel)
                  select(undefined)
                  switchTo('AI 对话')
                  show('right', true)
                }}
              >
                提问
              </button>
              <button
                onClick={() => {
                  const excerpt = text.slice(sel.start, sel.end)
                  if (!navigator.clipboard) {
                    window.prompt('请手动复制所选文字', excerpt)
                    return
                  }
                  act(navigator.clipboard.writeText(excerpt).then(() => notify('已复制')))
                }}
              >
                复制
              </button>
              <button
                onClick={() =>
                  act(
                    send(path + '/notes', { kind: 'excerpt', anchor: sel }).then(() => {
                      refresh()
                      select(undefined)
                      notify('已保存摘录')
                    }),
                  )
                }
              >
                创建笔记
              </button>
              <button
                onClick={() => {
                  const comment = prompt('添加批注，留空仅高亮', '')
                  if (comment !== null)
                    act(
                      send('/reading/highlights', { anchor: sel, comment }).then(() => {
                        refresh()
                        select(undefined)
                      }),
                    )
                }}
              >
                高亮批注
              </button>
              <button
                onClick={() => {
                  position(sel.end)
                  clearTimeout(scrollTimer.current)
                  remember(null)
                  select(undefined)
                }}
              >
                读到这里
              </button>
            </div>
          )}
          {paged && (
            <nav className="page-controls" aria-label="翻页">
              <button disabled={page === 0} onClick={() => turn(-1)} aria-label="上一页">‹ 上一页</button>
              <span aria-live="polite" title="根据当前排版计算的页码">{page + 1} / {count}</span>
              <button disabled={page + 1 >= count} onClick={() => turn(1)} aria-label="下一页">下一页 ›</button>
            </nav>
          )}
          {pdf && (
            <button className="read-reflow" onClick={() => {
              focus({ ...base, start: pos, end: pos })
              setFlip(true)
              mode(false)
            }}>切换到文字翻页</button>
          )}
          <footer>
            <small>{v.chapters[lowerBound(v.chapters.length, (i) => v.chapters[i].start > pos) - 1]?.title ?? book.title}</small>
            <input
              aria-label="阅读进度"
              type="range"
              min="0"
              max={v.length}
              value={pos}
              onChange={(e) => {
                const n = +e.target.value
                remember(null)
                go({ ...base, start: n, end: n }, false)
              }}
            />
            <small>{pct}%</small>
          </footer>
        </main>
        {right && grip('r')}
        <aside className="side" hidden={!right}>
          <div className="row">
            {['AI 对话', '笔记'].map((t) => (
              <button key={t} aria-pressed={panel === t} onClick={() => switchTo(t)}>
                {t}
              </button>
            ))}
          </div>
          <div hidden={panel !== 'AI 对话'} className="assistant">
            <Dialogue
              id={id}
              sid={sid}
              setSid={setSid}
              sessions={sessions.data ?? []}
              cursor={{ ...base, start: pos, end: pos }}
              quote={quote}
              remove={() => choose(undefined)}
              go={go}
              refresh={refresh}
              notes={notes}
              setNotes={setNotes}
            />
          </div>
          <div hidden={panel !== '笔记'}>
            <Notebook
              id={id}
              go={go}
              revision={rev}
              attach={(key) => {
                if (notes.includes(key)) notify('已加入本轮问题')
                else if (notes.length >= 5) notify('最多选择 5 条笔记')
                else {
                  setNotes([...notes, key])
                  switchTo('AI 对话')
                }
              }}
            />
          </div>
        </aside>
      </div>
    </div>
  )
}
