import { useEffect, useMemo, useRef } from 'react'
import { ErrorNotice } from '../../../shared/ui/ErrorNotice'
import { documentBlocks, highlightedParts } from '../citationLocation'
import type { BookCitation, DocumentPage } from '../types'

type Selection = { citation: BookCitation; range: { start: number; end: number } | null }

export function DocumentPane({ page, fallback, error, loading, selection, load, previous, onAsk }: {
  page: DocumentPage | null
  fallback: string
  error: unknown
  loading: boolean
  selection: Selection | null
  load: (start: number) => void
  previous: number | null
  onAsk: (ord: number) => void
}) {
  const highlighted = useRef<HTMLElement>(null)
  const preview = useRef<HTMLElement>(null)
  const body = useRef<HTMLDivElement>(null)
  const blocks = useMemo(() => page ? documentBlocks(page) : [], [page])
  useEffect(() => {
    if (body.current) body.current.scrollTop = 0
  }, [page])
  useEffect(() => {
    if (!selection) return
    const target = selection.range ? highlighted.current : preview.current
    target?.focus({ preventScroll: true })
    target?.scrollIntoView({ behavior: 'instant', block: 'nearest' })
  }, [selection])

  const firstMark = selection?.range
    ? blocks.find(block => block.char_end > selection.range!.start && block.char_start < selection.range!.end)?.ord
    : null

  return (
    <section className="reading-pane source-pane" id="source-pane" aria-labelledby="source-title">
      <div className="pane-heading">
        <h2 id="source-title">原文</h2>
        {page && (
          <nav className="document-navigation" aria-label="原文分页">
            <button type="button" className="button button-quiet" disabled={loading || previous === null}
              onClick={() => previous !== null && load(previous)}>上一段</button>
            <button type="button" className="button button-quiet" disabled={loading || page.next_start === null}
              onClick={() => page.next_start !== null && load(page.next_start)}>下一段</button>
          </nav>
        )}
      </div>
      <div className="source-body" ref={body} aria-busy={loading}>
        {error instanceof Error && <ErrorNotice error={error} retry={() => load(0)} />}
        {loading && !page && <p className="empty-note" role="status">正在加载原文…</p>}
        {selection && !selection.range && (
          <aside className="citation-preview" ref={preview} aria-label="引用快照" tabIndex={-1}>
            <h3>引用摘录</h3>
            <p>{selection.citation.location === 'stale' ? '索引已更新，以下为回答时保存的原文。'
              : '当前无法确认原文位置，以下为回答时保存的原文。'}</p>
            <blockquote>{selection.citation.text}</blockquote>
          </aside>
        )}
        {selection?.range && (
          <p className="sr-only" role="status">
            {selection.citation.page_start
              ? '已定位到第 ' + selection.citation.page_start + ' 页的引用'
              : '已定位到引用原文'}
          </p>
        )}
        {blocks.map((block, index) => {
          const parts = highlightedParts(block.text, block.char_start, selection?.range ?? null)
          const previousBlock = blocks[index - 1]
          const heading = block.heading_path.join(' / ')
          const newHeading = heading && heading !== previousBlock?.heading_path.join(' / ')
          const newPage = block.page_start !== null && block.page_start !== previousBlock?.page_end
          return <div className="source-block" key={block.ord}>
            {(newHeading || newPage) && <p className="source-locator">
              {newHeading ? heading : ''}{newHeading && newPage ? ' · ' : ''}
              {newPage ? '第 ' + block.page_start + ' 页' : ''}
            </p>}
            <p className="source-text">
              {parts.before}
              {parts.highlighted && (
                block.ord === firstMark
                  ? <mark tabIndex={-1} ref={highlighted}>{parts.highlighted}</mark>
                  : <mark>{parts.highlighted}</mark>
              )}
              {parts.after}
            </p>
            <button type="button" className="button button-quiet source-ask" disabled={loading || Boolean(error)}
              aria-label={`围绕此片段提问 · 片段 ${block.ord + 1}`}
              onClick={() => onAsk(block.ord)}>围绕此片段提问</button>
          </div>
        })}
        {!blocks.length && fallback && <p className="source-text">{fallback}</p>}
        {!loading && !error && !blocks.length && !fallback && <p className="empty-note">当前没有可阅读的原文。</p>}
      </div>
    </section>
  )
}
