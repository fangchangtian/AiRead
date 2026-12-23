import { test, expect } from '@playwright/test'

test('示例入库、访客隔离和跨站写入保护', async ({ page, browser, baseURL }) => {
  await page.goto('/')
  await page.getByRole('button', { name: '试读《第七盏灯》' }).click()
  const link = page.getByRole('link', { name: /第七盏灯/ })
  await expect(link).toBeVisible({ timeout: 15000 })
  const path = await link.getAttribute('href')
  await page.reload()
  await expect(link).toBeVisible()
  const other = await browser.newContext({
    baseURL,
    extraHTTPHeaders: { 'X-User-Id': 'workspace-reader' },
  })
  try {
    const second = await other.newPage()
    await second.goto('/')
    await expect(second.getByText('从一本书开始')).toBeVisible()
    expect((await second.request.get('/api/v1' + path!.replace('/read', ''))).status()).toBe(404)
    expect(
      (
        await page.request.post('/api/v1/reading/sessions', {
          headers: { Origin: 'https://outside.invalid' },
          data: { book_id: path!.split('/')[2] },
        })
      ).status(),
    ).toBe(401)
  } finally {
    await other.close()
  }
})

test('长书滚动、末尾定位和访客问答关闭提示', async ({ page }) => {
  test.setTimeout(60000)
  await page.route('**/books/workspace/policy', route => route.fulfill({
    json: { code: 'OK', request_id:'test', message:'ok', data: {guest:true, model:'disabled'} },
  }))
  await page.goto('/')
  await expect(page.getByText(/当前未开启 AI/)).toBeVisible()
  await page.getByRole('button', { name: '试读《一座花园的温度》' }).click()
  const link = page.getByRole('link', {name:/一座花园的温度/})
  await expect(link).toBeVisible({timeout:20000})
  await page.getByLabel('搜索书库').fill('不存在的书')
  await page.getByText('清空搜索').click()
  const text = '𠮷🌊春风吹过河岸。\n'.repeat(100000)
  await page.route('**/books/*/text?*', route => route.fulfill({json:{code:'OK',request_id:'test',message:'ok',data:text}}))
  await page.route('**/books/*/structure', async route => {
    const response = await route.fetch()
    const json = await response.json()
    Object.assign(json.data, {length:1000000, chapters:[]})
    await route.fulfill({response,json})
  })
  await page.route('**/reading/progress/*', route => route.fulfill({json:{code:'OK',request_id:'test',message:'ok',data:null}}))
  const before = Date.now()
  await link.click()
  await expect(page.getByText('AI 问答暂未开启')).toBeVisible({timeout:8000})
  console.log('long book open ms', Date.now() - before)
  await expect(page.getByRole('textbox',{name:'提问'})).toBeDisabled()
  await expect(page.locator('.body section')).toHaveCount(500)
  await page.getByLabel('阅读进度').press('End')
  await expect.poll(() => page.locator('.body section span').last().evaluate(span => {
    const node = span.firstChild as Text
    const range = document.createRange()
    const offset = node.length - 2
    range.setStart(node, offset)
    range.setEnd(node, offset + 1)
    const rect = range.getBoundingClientRect()
    const box = span.closest('.body')!.getBoundingClientRect()
    return rect.left >= box.left - 1 && rect.right <= box.right + 1 &&
      rect.top >= box.top - 1 && rect.bottom <= box.bottom + 1 ? 'visible' :
      JSON.stringify([rect.x,rect.y,box.x,box.y,box.width,box.height,span.closest('.body')!.scrollLeft])
  })).toBe('visible')
  await page.getByLabel('阅读进度').press('Home')
  await expect.poll(() => page.locator('.body section span').first().evaluate(span => {
    const node = span.firstChild as Text
    const range = document.createRange()
    const offset = 0
    range.setStart(node, offset)
    range.setEnd(node, offset + 1)
    const rect = range.getBoundingClientRect()
    const box = span.closest('.body')!.getBoundingClientRect()
    return rect.left >= box.left - 1 && rect.right <= box.right + 1 &&
      rect.top >= box.top - 1 && rect.bottom <= box.bottom + 1 ? 'visible' :
      JSON.stringify([rect.x,rect.y,box.x,box.y,box.width,box.height,span.closest('.body')!.scrollLeft])
  })).toBe('visible')
  await page.getByText('排版').click()
  await page.getByLabel('阅读方式').selectOption('scroll')
  await page.getByText('排版').click()
  await page.locator('.scroll').evaluate(el => {el.scrollTop = el.scrollHeight / 2})
  await expect.poll(async () => Number(await page.getByLabel('阅读进度').inputValue())).toBeGreaterThan(450000)
  expect(Number(await page.getByLabel('阅读进度').inputValue())).toBeLessThan(550000)
})


test('目录点线重排、翻页定位和换宽后恢复', async ({ page }) => {
  test.setTimeout(60000)
  await page.goto('/')
  const contents = '目录\n\n20230506 第一讲 大唐凝\n思.............. 1\n\n20230513 第二讲 项目\n的思考........\n.......... 18\n'
  await page.getByLabel('导入书籍').setInputFiles({
    name: '分页试读.txt', mimeType: 'text/plain',
    buffer: Buffer.from(contents + Array.from({length:240}, (_, i) =>
      '第' + i + '段。𠮷🌊春风吹过河岸，清晨的渡船从石桥下缓缓驶过。\n').join('')),
  })
  await page.getByRole('link', {name:/分页试读/}).click({timeout:20000})
  const nav = page.locator('.page-controls span')
  const progress = page.getByLabel('阅读进度')
  const next = page.getByRole('button',{name:'下一页'})
  await expect(page.locator('.contents-row')).toHaveCount(2)
  await expect(page.locator('.contents-row > span:last-child')).toHaveText(['1','18'])
  await expect(next).toBeEnabled()
  await page.screenshot({path:'test-results/pages.png'})
  await next.click()
  await expect(nav).toHaveText(/^2 \//)
  const saved = await progress.inputValue()
  expect(+saved).toBeGreaterThan(0)
  await page.keyboard.press('ArrowRight')
  await expect(nav).toHaveText(/^3 \//)
  await page.keyboard.press('ArrowLeft')
  await expect(progress).toHaveValue(saved)
  await page.waitForResponse(r => r.url().includes('/reading/progress/') && r.request().method() === 'PUT')
  await page.reload()
  await expect(nav).toHaveText(/^2 \//)
  await page.getByText('沉浸').click()
  await page.setViewportSize({width:390,height:760})
  await expect(progress).toHaveValue(saved)
  await page.getByRole('button',{name:'下一页'}).click()
  expect(Number(await progress.inputValue())).toBeGreaterThan(+saved)
  await page.screenshot({path:'test-results/page-phone.png'})
  await progress.press('End')
  await expect(next).toBeDisabled()
  await progress.press('Home')
  await expect(page.getByRole('button',{name:'上一页'})).toBeDisabled()
})

test('云端解析必须逐本确认，取消仍可本地入库', async ({ page }) => {
  await page.route('**/books/workspace/policy', route => route.fulfill({
    json: { code: 'OK', request_id:'test', message:'ok', data: {guest:true, model:'disabled', cloud_documents:true} },
  }))
  const decisions: unknown[] = []
  await page.route('**/api/v1/tasks', async route => {
    const body = route.request().postDataJSON()
    decisions.push(body.input.external)
    delete body.input.external
    await route.continue({postData: JSON.stringify(body)})
  })
  await page.goto('/')
  await expect(page.getByText(/当前未开启 AI/)).toBeVisible()
  for (const [i, allow] of [false,true].entries()) {
    const name = 'consent' + i
    page.once('dialog', async dialog => {
      expect(dialog.message()).toContain(name)
      expect(dialog.message()).toContain('MinerU')
      if (allow) await dialog.accept()
      else await dialog.dismiss()
    })
    await page.getByLabel('导入书籍').setInputFiles({
      name:name+'.txt',mimeType:'text/plain',buffer:Buffer.from('Synthetic test ' + i),
    })
    await expect(page.getByRole('link',{name:new RegExp(name)}).first()).toBeVisible({timeout:12000})
  }
  expect(decisions).toEqual([undefined,true])
})
