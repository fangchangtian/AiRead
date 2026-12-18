import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readSse } from '../src/shared/api/sse.ts'
import { advanceCursor } from '../src/features/reading/runEvents.ts'
import { citationRange, documentBlocks, highlightedParts } from '../src/features/reading/citationLocation.ts'

test('SSE handles split UTF-8, CRLF, comments, multiline events and an unfinished event', async () => {
  const bytes = new TextEncoder().encode(': ping\r\n\r\nid: 8\r\ndata: 示例𠮷\r\ndata: 原文\r\n\r\nid: 9\ndata: truncated')
  const stream = new ReadableStream({
    start(controller) {
      for (const byte of bytes) controller.enqueue(Uint8Array.of(byte))
      controller.close()
    },
  })
  const events = []
  await readSse(stream, event => { events.push(event) })
  assert.deepEqual(events, [{ id: '8', data: '示例𠮷\n原文' }])
})

test('Run event cursor ignores duplicate and unrelated events', () => {
  assert.equal(advanceCursor(6, 'A', { run_id: 'A', sequence: 6 }), 6)
  assert.equal(advanceCursor(6, 'A', { run_id: 'B', sequence: 7 }), 6)
  assert.equal(advanceCursor(6, 'A', { run_id: 'A', sequence: 8 }), 8)
})

test('citation uses version, order and code point offsets even when an excerpt is repeated', () => {
  const version = 'revision-a'
  const first = { ord: 0, char_start: 0, char_end: 6, text: '𠮷字。𠮷字。' }
  const second = { ord: 1, char_start: 3, char_end: 8, text: '𠮷字。末句' }
  const page = { book_id: 'book-a', document_revision: version, chunks: [first, second] }
  const citation = {
    book_id: 'book-a', document_revision: version, location: 'passage',
    ord: 1, text: '𠮷字。', char_start: 3, char_end: 6,
  }
  const range = citationRange(citation, page)
  assert.deepEqual(range, { start: 3, end: 6 })
  assert.equal(citationRange({ ...citation, document_revision: 'revision-old' }, page), null)
  assert.equal(citationRange({ ...citation, location: 'stale' }, page), null)
  assert.equal(documentBlocks(page)[1].text, '末句')
  assert.deepEqual(highlightedParts(first.text, 0, range), {
    before: '𠮷字。', highlighted: '𠮷字。', after: '',
  })
})
