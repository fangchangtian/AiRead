import { expect, test } from '@playwright/test'

const date = '2026-12-09T07:00:00Z'
const bookId = 'book01'
const sessionId = '736ccc3f-dde3-4b91-b210-e109fc8d3d0a'
const earlierSessionId = 'a499a48f-1fe7-438b-bcdc-f24f091b28e5'
const earlierTurnId = '294c2f62-cfb3-4be4-8f80-1ec9a8cb06a8'
const runId = '41f3129a-fa28-4107-8dd0-65fa1cf658c2'
const documentRevision = 'a'.repeat(64)
const chunk = {
  ord: 0, text: '水位记录用于比较连续观测的变化。', heading_path: ['第一章'],
  page_start: 3, page_end: 3, char_start: 0, char_end: 16,
}
chunk.char_end = Array.from(chunk.text).length

test('saves a turn, searches its answer and compiles a chapter', async ({ page }) => {
  const session = { session_id: sessionId, book_id: bookId, created_at: date }
  const turn = { turn_id: earlierTurnId, question: '为何记录？', answer: '用于比较观测。', citations: [], status: 'answered' }
  const unit = { id: 'unit', question: turn.question, answer: turn.answer, citations: [] }
  const note = { id: 'note', turn, comment: '', units: [unit], state: 'ready' }
  let saved = false
  let compiled = false
  await page.route('**/api/v1/**', route => {
    const req = route.request()
    const url = new URL(req.url())
    const path = url.pathname
    const reply = (data: unknown) => route.fulfill({ json: { data, code: 'OK', message: 'success', request_id: 'fixture' } })
    const book = { id: bookId, title: '水位观测', status: 'ready' }
    if (path.endsWith('/books')) return reply({ items: [book], next_offset: null })
    if (path.endsWith('/' + bookId)) return reply(book)
    if (path.endsWith('/document')) return reply({ book_id: bookId, document_revision: documentRevision, chunks: [chunk], next_start: null })
    if (path.endsWith('/reading-sessions')) return reply({ items: [session], next_offset: null })
    if (path.endsWith('/' + sessionId)) return reply(session)
    if (path.endsWith('/turns')) return reply([turn])
    if (path.endsWith('/notes/draft')) {
      compiled = req.postDataJSON().topics.note === '观测'
      return reply([])
    }
    if (path.endsWith('/notes') && req.method() === 'POST') {
      saved = req.postDataJSON().turn_id === earlierTurnId
      return reply(note.id)
    }
    return reply({ notes: saved ? [note] : [], failed: [],
      hits: url.searchParams.get('query') ? [{ id: unit.id, channels: ['answer'] }] : [],
      chapters: compiled ? [{ title: '观测', items: [{ note_id: note.id, unit_id: unit.id, citations: [] }], related: [], failed: [] }] : [] })
  })
  await page.goto('/books/' + bookId + '/read?session=' + sessionId)
  await page.getByText('保存为笔记').click()
  await expect(page.getByText('已保存到本书笔记')).toBeVisible()
  await page.getByRole('button', { name: '本书笔记' }).click()
  await page.getByLabel('检索笔记').fill('比较')
  await page.getByRole('button', { name: '检索' }).click()
  await expect(page.getByText('回答命中')).toBeVisible()
  await page.getByRole('checkbox').check()
  await page.getByLabel('章节名').fill('观测')
  await page.getByText('生成草稿（1）').click()
  await expect(page.getByText('个人解读草稿 · 1 条笔记')).toBeVisible()
})

test('restores web citations and preserves book citation navigation', async ({ page, context }) => {
  const book = { id: bookId, title: '水位观测', status: 'ready' }
  const session = { session_id: sessionId, book_id: bookId, created_at: date }
  const sourceUrl = 'https://example.org/tides'
  const turn = {
    turn_id: earlierTurnId, question: '潮位如何影响读数？',
    answer_format: 'markdown', status: 'answered',
    answer: [
      '## 观测记录', '> **连续观测**', '[C1]', '### 相关背景', '- *潮位* [C2]', '---',
      '| 项目 | 水位 | 时间 | 地点 | 单位 | 备注 |\n| --- | --- | --- | --- | --- | --- |\n| 观测 | 高 | 早 | 湖 | 米 | 示例 |',
      '[C99] [链接](https://example.org) ![图片](test.png)', '<img src=x onerror=alert(1)>',
    ].join('\n\n'),
    citations: [
      { ...chunk, citation_id: 'C1', book_id: bookId, location: 'page', document_revision: documentRevision },
      { citation_id: 'C2', source: 'web', location: 'web', title: '潮位背景', url: sourceUrl, text: '来源摘录' },
    ],
  }
  await context.route(sourceUrl, route => route.fulfill({ body: '潮位背景', contentType: 'text/plain' }))
  await page.route('**/api/v1/**', route => {
    const path = new URL(route.request().url()).pathname.slice('/api/v1'.length)
    const reply = (data: unknown) => route.fulfill({ json: { code: 'OK', message: 'success', data, request_id: 'fixture' } })
    if (path === '/books') return reply({ items: [book], next_offset: null })
    if (path === `/books/${bookId}`) return reply(book)
    if (path === `/books/${bookId}/document`) return reply({
      book_id: bookId, document_revision: documentRevision, chunks: [chunk], next_start: null,
    })
    if (path === `/books/${bookId}/reading-sessions`) return reply({ items: [session], next_offset: null })
    if (path === `/reading-sessions/${sessionId}`) return reply(session)
    if (path === `/reading-sessions/${sessionId}/turns`) return reply([turn])
    throw new Error('Unexpected API request ' + path)
  })

  await page.goto(`/books/${bookId}/read?session=${sessionId}`)
  const link = page.getByRole('link', { name: '网页来源 · 潮位背景' })
  await expect(link).toHaveAttribute('href', sourceUrl)
  const body = page.locator('.answer-markdown')
  await expect(body.locator('h2')).toHaveText('观测记录')
  await expect(body.locator('blockquote strong')).toHaveText('连续观测')
  await expect(body.locator('li em')).toHaveText('潮位')
  await expect(body.locator('table tbody td')).toHaveCount(6)
  await expect(body.locator('img, a:not(.citation-link)')).toHaveCount(0)
  await expect(body).toContainText('[C99]')
  await page.reload()
  await expect(link).toBeVisible()
  const popupPromise = page.waitForEvent('popup')
  await link.click()
  const popup = await popupPromise
  await expect(popup).toHaveURL(sourceUrl)
  await popup.close()
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(body.locator('.answer-table')).toBeVisible()
  expect(await body.locator('.answer-table').evaluate(el => el.scrollWidth > el.clientWidth)).toBe(true)
  expect(await page.locator('.dialogue-body').evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
  await page.getByRole('button', { name: /C1/ }).click()
  await expect(page.locator('mark')).toHaveText(chunk.text)
})

test('renames, archives and restores a conversation across reloads', async ({ page }) => {
  let session = { session_id: sessionId, book_id: bookId, created_at: date, title: '', archived_at: '' }
  const book = { id: bookId, title: '水位观测', status: 'ready', author: null }
  await page.route('**/api/v1/**', route => {
    const url = new URL(route.request().url())
    const path = url.pathname.slice('/api/v1'.length)
    const reply = (data: unknown) => route.fulfill({
      json: { code: 'OK', message: 'success', data, request_id: 'fixture' },
    })
    if (path === '/books') return reply({ items: [book], next_offset: null })
    if (path === `/books/${bookId}/reading-sessions`) {
      const archived = url.searchParams.get('archived') === 'true'
      return reply({ items: archived === Boolean(session.archived_at) ? [session] : [], next_offset: null })
    }
    if (path === `/books/${bookId}`) return reply(book)
    if (path === `/books/${bookId}/document`) return reply({ chunks: [chunk], next_start: null })
    if (path === `/reading-sessions/${sessionId}/turns`) return reply([])
    if (path === `/reading-sessions/${sessionId}`) {
      if (route.request().method() === 'PATCH') {
        const changes = route.request().postDataJSON()
        if ('title' in changes) session = { ...session, title: changes.title }
        if ('archived' in changes) session = { ...session, archived_at: changes.archived ? date : '' }
      }
      return reply(session)
    }
    throw new Error('Unexpected API request ' + path)
  })

  await page.goto(`/books/${bookId}/read?session=${sessionId}`)
  const sidebar = page.getByRole('navigation', { name: '书籍与对话' })
  const options = sidebar.getByRole('button', { name: /的会话操作$/ })
  await options.click()
  await sidebar.getByRole('button', { name: '重命名' }).click()
  await sidebar.getByRole('button', { name: '保存' }).click()
  await expect(sidebar.getByRole('alert')).toContainText('请输入 1 至 100 个字符')
  await sidebar.getByRole('textbox', { name: '会话名称' }).fill('  原文笔记  ')
  await sidebar.getByRole('button', { name: '保存' }).click()
  const renamed = sidebar.getByRole('link', { name: '原文笔记' })
  await expect(renamed).toHaveAttribute('aria-current', 'page')
  await expect(options).toBeFocused()
  await page.reload()
  await expect(renamed).toBeVisible()

  await options.click()
  await sidebar.getByRole('button', { name: '归档', exact: true }).click()
  await expect(sidebar.getByText('暂无历史对话')).toBeVisible()
  await expect(renamed).toHaveCount(0)
  await page.reload()
  await expect(sidebar.getByText('暂无历史对话')).toBeVisible()
  await sidebar.getByRole('button', { name: '已归档', exact: true }).click()
  await expect(renamed).toHaveAttribute('aria-current', 'page')
  await options.click()
  await sidebar.getByRole('button', { name: '恢复', exact: true }).click()
  await expect(sidebar.getByText('暂无归档对话')).toBeVisible()
  await sidebar.getByRole('button', { name: '返回对话列表' }).click()
  await expect(renamed).toBeVisible()
})

test('reports an API target mismatch and can retry after the target is restored', async ({ page }) => {
  let responseType: 'wrong-service' | 'html' | 'api' = 'wrong-service'
  await page.route('**/api/v1/books?*', route => {
    if (responseType === 'wrong-service') return route.fulfill({
      status: 404,
      json: { statusCode: 404, message: "Error: ENOENT: no such file or directory, stat '/app/dist/build/index.html'" },
    })
    if (responseType === 'html') {
      return route.fulfill({ status: 200, contentType: 'text/html', body: '<h1>Frontend</h1>' })
    }
    return route.fulfill({
      status: 200, json: { code: 'OK', message: 'success', data: { items: [], next_offset: null }, request_id: 'fixture' },
    })
  })
  await page.goto('/books')
  await expect(page.getByRole('alert')).toContainText('请核对前端 API_TARGET 和后端 APP_PORT')
  await expect(page.getByText('ENOENT')).toHaveCount(0)
  responseType = 'html'
  await page.getByRole('button', { name: '重试' }).click()
  await expect(page.getByRole('alert')).toContainText('请核对前端 API_TARGET 和后端 APP_PORT')
  responseType = 'api'
  await page.getByRole('button', { name: '重试' }).click()
  await expect(page.getByText('书架还是空的')).toBeVisible()
})

test('imports a book, resumes a Run after reload, links its citation and restores history', async ({ page }) => {
  let status: string | null = null
  let jobs = 0
  let attempts = 0
  let streamReads = 0
  let finish = false
  let stale = false
  let foreign = false
  let turn: unknown = null
  let sessionCreated = false

  await page.route('**/api/v1/**', async route => {
    const method = route.request().method()
    const path = new URL(route.request().url()).pathname.slice('/api/v1'.length)
    const envelope = (data: unknown, httpStatus = 200) => route.fulfill({
      status: httpStatus, json: { code: 'OK', message: 'success', data, request_id: 'fixture' },
    })
    const book = {
      id: bookId, title: '水位观测', status, author: null, ingest_error: null,
      file: { name: 'reading.txt', mime: 'text/plain', size: 42 },
    }
    const session = { session_id: sessionId, book_id: foreign ? 'elsewhere' : bookId, created_at: date }
    const earlierSession = { session_id: earlierSessionId, book_id: bookId, created_at: '2026-12-08T01:00:00Z' }
    const job = { id: 'job-1', stage: 'parse', progress: 20, finished_at: null, error: null }
    const currentRun = () => ({
      run_id: runId, status: finish ? 'completed' : 'running',
      result: finish ? turn : null, error_code: null, cancel_requested_at: null,
    })

    if (path === '/books' && method === 'GET') return envelope({ items: status ? [book] : [], next_offset: null })
    if (path === '/books' && method === 'POST') {
      status = 'uploaded'
      return envelope({ book: { ...book, status }, reused: false }, 201)
    }
    if (path === '/books/book01/ingest') {
      status = 'parsing'
      return envelope({ book: { ...book, status }, job }, 202)
    }
    if (path === '/books/book01/jobs/latest') {
      status = ++jobs > 1 ? 'ready' : 'parsing'
      return envelope({ book_status: status, job })
    }
    if (path === '/books/book01') return envelope(book)
    if (path === '/books/book01/document') return envelope({
      book_id: bookId, chunks: [chunk], document_revision: stale ? 'b'.repeat(64) : documentRevision, next_start: null,
    })
    if (path === '/books/book01/reading-sessions') {
      if (method === 'POST') {
        sessionCreated = true
        return envelope(session, 201)
      }
      return envelope({ items: sessionCreated ? [session, earlierSession] : [earlierSession], next_offset: null })
    }
    if (path === '/reading-sessions/' + earlierSessionId) return envelope(earlierSession)
    if (path === '/reading-sessions/' + earlierSessionId + '/turns') return envelope([{
      turn_id: earlierTurnId, question: '如何记录水位？', answer: '这是上一条对话的历史回答。',
      status: 'answered', citations: [],
    }])
    if (path === '/reading-sessions/' + sessionId) return envelope(session)
    if (path === '/reading-sessions/' + sessionId + '/turns') return envelope(finish ? [turn] : [])
    if (path === '/runs' && method === 'POST') {
      attempts += 1
      const input = route.request().postDataJSON()
      expect(route.request().headers()['idempotency-key']).toBeTruthy()
      expect(input.reading_anchor).toEqual({ book_id: bookId, document_revision: documentRevision, ord: chunk.ord })
      turn = {
        turn_id: input.turn_id, question: input.question, answer: '**它用于比较连续观测。** [C1]',
        answer_format: 'markdown', status: 'answered',
        citations: [{ ...chunk, book_id: bookId, citation_id: 'C1', location: 'page', document_revision: documentRevision }],
      }
      return envelope(currentRun(), 202)
    }
    if (path === '/runs/' + runId + '/events/stream') {
      streamReads += 1
      if (!finish) return route.abort('failed')
      return route.fulfill({
        status: 200, contentType: 'text/event-stream',
        body: 'id: 2\ndata: ' + JSON.stringify({ run_id: runId, sequence: 2, type: 'completed' }) + '\n\n',
      })
    }
    if (path === '/runs/' + runId + '/events') return envelope({ events: [], next_after: 0 })
    if (path === '/runs/' + runId) return envelope(currentRun())
    throw new Error('Unexpected API request ' + method + ' ' + path)
  })

  await page.goto('/books')
  await expect(page.getByText('书架还是空的')).toBeVisible()
  await page.getByRole('button', { name: '导入书籍' }).click()
  await page.getByLabel('选择文档').setInputFiles({
    name: 'reading.txt', mimeType: 'text/plain', buffer: Buffer.from(chunk.text),
  })
  await page.getByRole('button', { name: '导入书架' }).click()
  await expect(page.getByText('可阅读')).toBeVisible()
  await page.getByRole('link', { name: '打开 水位观测' }).click()
  await expect(page.getByRole('heading', { name: '水位观测' })).toBeVisible()
  await expect(page.getByText(chunk.text, { exact: true })).toBeVisible()
  await expect(page.getByRole('region', { name: '本书问答' })).toHaveCount(0)

  const sidebar = page.getByRole('navigation', { name: '书籍与对话' })
  const bookHeader = sidebar.getByRole('link', { name: '水位观测' })
  const earlierConversation = sidebar.locator('a[href$="session=' + earlierSessionId + '"]')
  await earlierConversation.click()
  await expect(earlierConversation).toHaveAttribute('aria-current', 'page')
  await expect(page.getByText('这是上一条对话的历史回答。')).toBeVisible()
  await expect(page.getByRole('region', { name: '原文' })).toHaveCount(0)
  await bookHeader.click()
  await expect(page).toHaveURL(/\/books\/book01\/read$/)
  await expect(bookHeader).toHaveAttribute('aria-current', 'page')
  await expect(page.getByText(chunk.text, { exact: true })).toBeVisible()
  await page.goBack()
  await expect(page.getByText('这是上一条对话的历史回答。')).toBeVisible()
  await sidebar.getByRole('link', { name: '新对话' }).click()
  await expect(page.getByText('这是上一条对话的历史回答。')).toHaveCount(0)
  await page.getByRole('button', { name: '查看原文' }).click()
  await page.getByRole('button', { name: '围绕此片段提问' }).click()
  await expect(page.getByText('已选原文 · 片段 1')).toBeVisible()
  await page.getByLabel('向本书提问').fill('水位记录有什么用途？')
  await page.getByRole('button', { name: '发送' }).click()
  await expect(page).toHaveURL(new RegExp('session=' + sessionId))
  await expect.poll(() => streamReads).toBeGreaterThan(0)
  await expect(page.getByText('正在恢复连接')).toBeVisible()
  finish = true
  await page.reload()
  await expect(page.getByText('它用于比较连续观测。')).toHaveCount(1)
  expect(attempts).toBe(1)
  await page.getByRole('button', { name: /C1/ }).click()
  await expect(page.locator('mark')).toHaveText(chunk.text)
  await expect(page.locator('mark')).toBeFocused()

  await page.setViewportSize({ width: 390, height: 844 })
  await page.getByRole('button', { name: '返回对话' }).click()
  await page.getByRole('button', { name: '书籍与对话' }).click()
  await bookHeader.click()
  await expect(sidebar).toBeHidden()
  await expect(page.getByText(chunk.text, { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '书籍与对话' }).click()
  await sidebar.locator('a[href$="session=' + sessionId + '"]').click()
  await expect(sidebar).toBeHidden()
  await expect(page.getByText('它用于比较连续观测。')).toBeVisible()
  stale = true
  await page.getByRole('button', { name: /C1/ }).click()
  await expect(page.getByRole('complementary', { name: '引用快照' })).toBeVisible()
  await expect(page.locator('mark')).toHaveCount(0)

  foreign = true
  await page.reload()
  await expect(page.getByText('此会话属于另一本书，请重新选择会话。')).toBeVisible()
  await expect(page.getByRole('button', { name: '发送' })).toHaveCount(0)
})

test('forks an old turn and keeps its conversation separate after navigation and reload', async ({ page }) => {
  const branchId = earlierSessionId
  const parent = { session_id: sessionId, book_id: bookId, created_at: date }
  const branch = { ...parent, session_id: branchId, parent_session_id: sessionId, fork_turn_id: earlierTurnId }
  const inherited = { turn_id: earlierTurnId, question: '共享问题', answer: '**共享回答**',
    answer_format: 'markdown', status: 'answered', citations: [] }
  const legacy = { ...inherited, turn_id: 'later', question: '父会话旧轮次', answer_format: undefined }
  const histories = new Map([[sessionId, [inherited, legacy]],
    [branchId, [inherited]]])
  const runs = new Map()
  const keys: string[] = []
  let created = false

  await page.route('**/api/v1/**', async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname.slice('/api/v1'.length)
    const reply = (data: unknown, status = 200) => route.fulfill({
      status, json: { code: 'OK', message: 'success', data, request_id: 'fixture' },
    })
    const book = { id: bookId, title: '水位观测', status: 'ready', author: null, ingest_error: null }
    if (path === '/books') return reply({ items: [book], next_offset: null })
    if (path === '/books/' + bookId) return reply(book)
    if (path.endsWith('/document')) return reply({ book_id: bookId, chunks: [chunk], document_revision: documentRevision, next_start: null })
    if (path === '/books/' + bookId + '/reading-sessions') return reply({ items: created ? [branch, parent] : [parent], next_offset: null })
    if (path === '/reading-sessions/' + sessionId + '/branches') {
      expect(request.postDataJSON()).toEqual({ fork_turn_id: earlierTurnId })
      keys.push(request.headers()['idempotency-key'])
      created = true
      if (keys.length === 1) return route.abort('failed')
      return reply(branch)
    }
    if (path.startsWith('/reading-sessions/')) {
      const [, , id, target] = path.split('/')
      return reply(target === 'turns' ? histories.get(id) : id === branchId ? branch : parent)
    }
    if (path === '/runs' && request.method() === 'POST') {
      const { session_id, turn_id, question } = request.postDataJSON()
      const result = { ...inherited, turn_id, question, answer: question + '的回答' }
      histories.get(session_id)?.push(result)
      const run = { run_id: turn_id, status: 'completed', result, error_code: null, cancel_requested_at: null }
      runs.set(turn_id, run)
      return reply(run, 202)
    }
    if (path.endsWith('/events/stream')) return route.fulfill({ status: 204 })
    if (path.endsWith('/events')) return reply({ events: [], next_after: 0 })
    if (path.startsWith('/runs/')) return reply(runs.get(path.split('/')[2]))
    throw new Error('Unexpected API request ' + request.method() + ' ' + path)
  })

  await page.goto('/books/' + bookId + '/read?session=' + sessionId)
  const fork = page.getByRole('article').filter({ hasText: '共享问题' }).getByRole('button', { name: '从此轮创建分支' })
  await fork.click()
  await expect(page.getByRole('alert')).toBeVisible()
  await fork.click()
  await expect(page).toHaveURL(new RegExp('session=' + branchId))
  expect(keys[0]).toBeTruthy()
  expect(keys[1]).toBe(keys[0])
  await expect(page.getByRole('link', { name: /分支 ·/ })).toHaveAttribute('aria-current', 'page')
  await expect(page.getByText('父会话旧轮次')).toHaveCount(0)

  async function ask(question: string) {
    await page.getByLabel('向本书提问').fill(question)
    await page.getByRole('button', { name: '发送' }).click()
    await expect(page.getByText(question + '的回答', { exact: true })).toBeVisible()
  }

  await ask('分支追问')
  await page.getByRole('link', { name: '返回来源会话' }).click()
  await expect(page.getByText('父会话旧轮次')).toBeVisible()
  await expect(page.getByText('**共享回答**', { exact: true })).toBeVisible()
  await expect(page.getByText('分支追问', { exact: true })).toHaveCount(0)
  await ask('父会话追问')
  await page.getByRole('link', { name: /分支 ·/ }).click()
  await page.reload()
  await expect(page.locator('.answer-markdown strong')).toHaveText('共享回答')
  await expect(page.getByText('分支追问的回答')).toBeVisible()
  await expect(page.getByText('父会话追问', { exact: true })).toHaveCount(0)
})
