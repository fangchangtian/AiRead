import { useMemo, useEffect, useRef, useState } from 'react'
import { useResource, type Anchor } from '../../shared/workspace'
import { reflow, segments, indexedText, type Span } from './coordinates'

type Page = { image: string; start: number; end: number; boxes: number[][] }
export function PdfPage({
  path,
  text,
  ranges,
  fallback,
}: {
  path: string
  text: ReturnType<typeof indexedText>
  ranges: Span[]
  fallback: () => void
}) {
  const root = useRef<HTMLDivElement>(null)
  const [visible, set] = useState(false)
  useEffect(() => {
    const watch = new IntersectionObserver(([entry]) => set(entry.isIntersecting), {
      rootMargin: '600px',
    })
    watch.observe(root.current!)
    return () => watch.disconnect()
  }, [])
  const { data: p, error } = useResource<Page>(visible ? path : '')
  // Only the visible PDF pages need an array for random glyph access.
  const chars = useMemo(() => p ? Array.from(text.slice(p.start, p.end)) : [], [text, p])
  const [ratio, resize] = useState(0.71)
  return (
    <div className="paper" ref={root} style={{ aspectRatio: ratio }}>
      {error ? (
        <button onClick={fallback}>页面无法显示，切换文本</button>
      ) : p ? (
        <>
          <img
            draggable={false}
            alt=""
            src={'data:image/png;base64,' + p.image}
            onLoad={(e) => resize(e.currentTarget.naturalWidth / e.currentTarget.naturalHeight)}
          />
          {!p.boxes.length && p.end > p.start && (
            <button className="fallback" onClick={fallback}>
              定位不确定，切换文本
            </button>
          )}
          {p.boxes.map(([offset, x, y, w, h]) => {
            const i = p.start + offset
            return (
              <span
                key={i}
                data-pos={i}
                className={ranges.some((r) => r.start <= i && i < r.end) ? 'lit' : ''}
                style={{
                  left: x * 100 + '%',
                  top: y * 100 + '%',
                  width: w * 100 + '%',
                  height: h * 100 + '%',
                  fontSize: h * 100 + 'cqw',
                }}
              >
                {chars[offset]}
              </span>
            )
          })}
        </>
      ) : (
        <small>正在载入页面…</small>
      )}
    </div>
  )
}
export function TextPage({
  text,
  start,
  end,
  ranges,
  flow,
}: {
  text: ReturnType<typeof indexedText>
  start: number
  end: number
  ranges: Span[]
  flow?: 'epub' | 'pdf' | 'title'
}) {
  const display = useMemo(() => flow
    ? indexedText(reflow(text.slice(start, end), flow))
    : undefined, [text, start, end, flow])
  return (
    <>
      {segments(start, end, ranges).map((s) => (
        <span key={s.start} data-pos={s.start} className={s.marked ? 'lit' : ''}>
          {display ? display.slice(s.start - start, s.end - start) : text.slice(s.start, s.end)}
        </span>
      ))}
    </>
  )
}
export function selection(root: HTMLElement, base: Anchor) {
  const s = window.getSelection()
  if (!s?.rangeCount || s.isCollapsed) return
  const r = s.getRangeAt(0)
  function at(node: Node, n: number) {
    if (node instanceof HTMLElement && node.hasAttribute('data-pos')) {
      if (!root.contains(node)) return
      return Number(node.dataset.pos) + (n ? Array.from(node.textContent ?? '').length : 0)
    }
    const el = node.parentElement?.closest<HTMLElement>('[data-pos]')
    if (!el || node.nodeType !== Node.TEXT_NODE || !root.contains(el)) return
    return Number(el.dataset.pos) + Array.from(node.textContent!.slice(0, n)).length
  }
  const start = at(r.startContainer, r.startOffset),
    end = at(r.endContainer, r.endOffset)
  if (start !== undefined && end !== undefined && end > start) return { ...base, start, end }
}
