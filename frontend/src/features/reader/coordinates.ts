export type Span = { start: number; end: number }
export function segments(start: number, end: number, ranges: Span[]) {
  const cuts = new Set([start, end])
  const hits = ranges.filter((r) => r.end > start && r.start < end)
  for (const r of hits) {
    cuts.add(Math.max(start, r.start))
    cuts.add(Math.min(end, r.end))
  }
  const points = [...cuts].sort((a, b) => a - b)
  return points.slice(1).map((right, i) => ({
    start: points[i],
    end: right,
    marked: hits.some((r) => r.start <= points[i] && r.end >= right),
  }))
}
export function numbered(text: string, citations: { number: number; offsets: number[] }[]) {
  const chars = Array.from(text)
  let cursor = 0
  const parts: (string | number)[] = []
  const offsets = citations
    .flatMap((c) => c.offsets.map((offset) => ({ offset, n: c.number })))
    .sort((a, b) => a.offset - b.offset)
  for (const { offset, n } of offsets) {
    const token = '[' + n + ']'
    if (offset < cursor || chars.slice(offset, offset + token.length).join('') !== token) continue
    parts.push(chars.slice(cursor, offset).join(''), n)
    cursor = offset + token.length
  }
  return [...parts, chars.slice(cursor).join('')]
}

// Canonical anchors count Unicode code points. Keep one UTF-16 offset per
// block instead of allocating a JS string for every character of the book.
export function indexedText(body: string) {
  const stride = 512
  const offsets = [0]
  let length = 0
  for (let i = 0; i < body.length;) {
    i += body.codePointAt(i)! > 0xffff ? 2 : 1
    if (++length % stride === 0) offsets.push(i)
  }
  function offset(n: number) {
    if (n >= length) return body.length
    if (n <= 0 || length === body.length) return Math.max(0, n)
    const block = Math.floor(n / stride)
    let i = offsets[block]
    for (let j = block * stride; j < n; j++) i += body.codePointAt(i)! > 0xffff ? 2 : 1
    return i
  }
  return {
    length,
    slice: (start: number, end: number) => body.slice(offset(start), offset(end)),
  }
}

export function lowerBound(size: number, matches: (i: number) => boolean) {
  let low = 0, high = size
  while (low < high) {
    const mid = (low + high) >>> 1
    if (matches(mid)) high = mid
    else low = mid + 1
  }
  return low
}
// Source page numbers in a printed table of contents are independent of
// the page numbers produced by the current viewport.
export function contentsRows(body: string) {
  const rows = new Map<number, { titleEnd: number; number: number; end: number }>()
  const leaders = /(?<![.．·…])[.．·…]{3,256}(?:[ \t\n\r]+[.．·…]{1,256}){0,3}\s*(\d{1,6})[ \t]*(?=\r?\n|$)/gu
  let offset = 0, previous = 0
  for (const match of body.matchAll(leaders)) {
    const end = match.index + match[0].length
    const before = body.slice(Math.max(previous, match.index - 200), match.index)
    const lines = before.trimEnd().split('\n')
    let title = lines.pop() ?? ''
    while (lines.length && title.length < 135 && !/^\s*(?:\d{6,8}|第.{1,8}[章节讲])/u.test(title)) {
      const line = lines.pop()!
      if (!line.trim() || /[。！？：]$|^\s*目\s*录\s*$/u.test(line.trim())) break
      title = line + '\n' + title
    }
    if (!title.trim() || title.length > 160) continue
    const start = match.index - before.length + before.lastIndexOf(title)
    offset += Array.from(body.slice(previous, start)).length
    const number = match.index + match[0].lastIndexOf(match[1])
    const count = Array.from(body.slice(start, end)).length
    rows.set(offset, {
      titleEnd: offset + Array.from(title).length,
      number: offset + count - (end - number),
      end: offset + count,
    })
    previous = end
    offset += count
  }
  return rows
}

// Keep one displayed code point per source character, even across highlight cuts.
export function reflow(value: string, mode?: 'title' | 'pdf' | 'epub') {
  if (mode === 'title') return value.replace(/[\r\n]/gu, '\u200b')
  if (mode === 'epub') return value.replace(/(?<=[^\n])\n(?=[^\n])/gu, ' ')
  if (mode !== 'pdf') return value
  return value
    .replace(/(?<=[\p{Script=Han}，、；：])\n(?=[\p{Script=Han}，。！？、；：”》])/gu, '\u200b')
    .replace(/(?<=[a-zA-Z,])\n(?=[a-z])/gu, ' ')
}
