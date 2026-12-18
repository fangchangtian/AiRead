import type { BookCitation, DocumentPage } from './types.ts'

export function citationRange(citation: BookCitation, page: DocumentPage) {
  if (citation.book_id !== page.book_id || citation.location === 'stale' || citation.location === 'unavailable') {
    return null
  }
  if (!citation.document_revision || citation.document_revision !== page.document_revision) return null
  const chunk = page.chunks.find(value => value.ord === citation.ord)
  if (!chunk) return null
  const start = citation.char_start - chunk.char_start
  const end = citation.char_end - chunk.char_start
  const text = Array.from(chunk.text)
  if (start < 0 || end <= start || end > text.length || text.slice(start, end).join('') !== citation.text) return null
  return { start: citation.char_start, end: citation.char_end }
}

export function documentBlocks(page: DocumentPage) {
  let consumed = page.chunks[0]?.char_start ?? 0
  return page.chunks.flatMap(chunk => {
    const start = Math.max(consumed, chunk.char_start)
    if (start >= chunk.char_end) return []
    consumed = chunk.char_end
    const text = Array.from(chunk.text).slice(start - chunk.char_start).join('')
    return [{ ...chunk, text, char_start: start }]
  })
}

export function highlightedParts(text: string, offset: number, range: { start: number; end: number } | null) {
  if (!range) return { before: text, highlighted: '', after: '' }
  const points = Array.from(text)
  const start = Math.max(0, range.start - offset)
  const end = Math.min(points.length, range.end - offset)
  if (start >= end) return { before: text, highlighted: '', after: '' }
  return {
    before: points.slice(0, start).join(''),
    highlighted: points.slice(start, end).join(''),
    after: points.slice(end).join(''),
  }
}
