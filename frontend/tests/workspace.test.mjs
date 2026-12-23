import test from 'node:test'
import assert from 'node:assert/strict'
import { segments, numbered } from '../src/features/reader/coordinates.ts'
test('overlapping highlights never duplicate text across page edges', () => {
  const parts = segments(5, 11, [
    { start: 1, end: 6 },
    { start: 5, end: 8 },
    { start: 10, end: 20 },
  ])
  assert.deepEqual(
    parts.map((p) => p.marked),
    [true, true, false, true],
  )
  assert.equal(
    parts.reduce((sum, p) => sum + p.end - p.start, 0),
    6,
  )
})
test('only verified code point positions become citations', () => {
  assert.deepEqual(numbered('𠮷[1]和[1]。', [{ number: 1, offsets: [5] }]), ['𠮷[1]和', 1, '。'])
  assert.deepEqual(numbered('[2]', [{ number: 1, offsets: [0] }]), ['[2]'])
})

test('long books preserve code points across sparse blocks and the last page', async () => {
  const { indexedText, lowerBound } = await import('../src/features/reader/coordinates.ts')
  const sample = '𠮷🌊e\u0301文'.repeat(200000)
  const text = indexedText(sample)
  assert.equal(text.length, 1000000)
  for (const start of [0, 511, 512, 999990, 1000000]) {
    assert.equal(text.slice(start, start + 14), Array.from(sample.slice(0, 770)).slice(start % 5, start % 5 + Math.min(14, text.length - start)).join(''))
  }
  let probes = 0
  assert.equal(lowerBound(5000, i => { probes++; return i >= 4912 }), 4912)
  assert.ok(probes <= 13)
  assert.equal(lowerBound(0, () => true), 0)
  assert.equal(lowerBound(3, () => false), 3)
})

test('printed contents keep original Unicode anchors across soft wraps', async () => {
  const { contentsRows, indexedText } = await import('../src/features/reader/coordinates.ts')
  const sample = '目录\n\n20230506 🌊第一讲 大塘凝\n思........ 1\n\n20230520 课程3 的一些想\n法………..……\n......... 18\n正文'
  const rows = [...contentsRows(sample)]
  const text = indexedText(sample)
  assert.equal(rows.length, 2)
  assert.equal(text.slice(rows[0][0], rows[0][1].titleEnd), '20230506 🌊第一讲 大塘凝\n思')
  assert.equal(text.slice(rows[1][1].number, rows[1][1].end), '18')
  assert.equal(contentsRows('等一等……\n不是页码。').size, 0)
})

test('PDF reflow preserves offsets across highlights and paragraph breaks', async () => {
  const { reflow, indexedText } = await import('../src/features/reader/coordinates.ts')
  const raw = '𠮷山\n河。\n\nNext\nline'
  const visible = indexedText(reflow(raw, 'pdf'))
  assert.equal(visible.length, Array.from(raw).length)
  assert.equal(visible.slice(2, 4), '\u200b河')
  assert.equal(visible.slice(4, visible.length), '。\n\nNext line')
})
