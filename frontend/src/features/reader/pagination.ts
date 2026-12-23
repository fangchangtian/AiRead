import { useLayoutEffect, useRef, useState, type RefObject } from 'react'
import { lowerBound, type indexedText } from './coordinates'

// Use the browser's actual line breaks for both navigation directions.
// Every displayed run has a canonical start and preserves code point count.
function geometry(root: HTMLElement, text: ReturnType<typeof indexedText>) {
  const stride = root.clientWidth + parseFloat(getComputedStyle(root).columnGap)
  const count = 1 + Math.round((root.scrollWidth - root.clientWidth) / stride)
  const origin = root.getBoundingClientRect().left - root.scrollLeft
  const runs = root.querySelectorAll<HTMLElement>('[data-pos]')
  const range = document.createRange()
  function pageAt(n: number) {
    if (n <= 0 || !runs.length) return 0
    if (n >= text.length) return count - 1
    const index = lowerBound(runs.length, i => Number(runs[i].dataset.pos) > n) - 1
    const run = runs[Math.max(index, 0)]
    const node = run.firstChild
    if (!node) return 0
    const start = Number(run.dataset.pos)
    const offset = Math.min(node.textContent!.length, text.slice(start, n).length)
    range.setStart(node, offset)
    range.setEnd(node, Math.min(node.textContent!.length, offset + 1))
    const x = range.getBoundingClientRect().left - origin
    return Math.max(0, Math.min(count - 1, Math.floor((x + 1) / stride)))
  }
  return { count, stride, pageAt }
}

export function usePagination(
  viewport: RefObject<HTMLDivElement | null>,
  enabled: boolean,
  text: ReturnType<typeof indexedText>,
  position: number,
  move: (n: number) => void,
  layout: unknown,
  content: unknown,
) {
  const [pages, set] = useState({ page: 0, count: 1 })
  const navigate = useRef<(step: number) => void>(() => {})
  useLayoutEffect(() => {
    if (!enabled) return
    const frame = viewport.current!
    const root = frame.firstElementChild as HTMLElement
    frame.scrollTop = 0
    function update() {
      if (!root.clientWidth || !root.clientHeight) return
      const { count, stride, pageAt } = geometry(root, text)
      const page = pageAt(position)
      root.scrollLeft = page * stride
      set(old => old.count === count && old.page === page ? old : { page, count })
    }
    update()
    const resize = new ResizeObserver(update)
    resize.observe(root)
    document.fonts.addEventListener('loadingdone', update)
    return () => {
      resize.disconnect()
      document.fonts.removeEventListener('loadingdone', update)
    }
  }, [enabled, text, position, layout, content, viewport])

  useLayoutEffect(() => {
    if (!enabled) return
    navigate.current = step => {
      const root = viewport.current!.firstElementChild as HTMLElement
      const { count, pageAt } = geometry(root, text)
      const dest = pages.page + step
      if (dest < 0 || dest >= count) return
      move(dest === 0 ? 0 : lowerBound(text.length, i => pageAt(i) >= dest))
    }
  })
  useLayoutEffect(() => {
    if (!enabled) return
    const frame = viewport.current!
    function key(e: KeyboardEvent) {
      if (e.defaultPrevented || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return
      if ((e.target as HTMLElement).closest('input,textarea,select,[contenteditable],[role=separator],aside,header,dialog')) return
      if (['ArrowRight','PageDown','ArrowLeft','PageUp'].includes(e.key)) {
        e.preventDefault()
        navigate.current(e.key === 'ArrowRight' || e.key === 'PageDown' ? 1 : -1)
      }
    }
    let x = 0, y = 0
    function start(e: TouchEvent) {
      x = e.touches[0].clientX
      y = e.touches[0].clientY
    }
    function end(e: TouchEvent) {
      if (e.touches.length || !window.getSelection()?.isCollapsed) return
      const dx = x - e.changedTouches[0].clientX
      const dy = y - e.changedTouches[0].clientY
      if (Math.abs(dx) > Math.max(55, Math.abs(dy) * 1.5)) navigate.current(Math.sign(dx))
    }
    window.addEventListener('keydown', key)
    frame.addEventListener('touchstart', start)
    frame.addEventListener('touchend', end)
    return () => {
      window.removeEventListener('keydown', key)
      frame.removeEventListener('touchstart', start)
      frame.removeEventListener('touchend', end)
    }
  }, [enabled, viewport])
  return { ...pages, turn: (step: number) => navigate.current(step) }
}
