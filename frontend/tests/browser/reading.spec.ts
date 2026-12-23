import { test, expect } from '@playwright/test'

test('reports an API target mismatch and recovers on reconnect', async ({ page }) => {
  await page.route('**/api/v1/books/workspace/identity', (route) =>
    route.fulfill({ contentType: 'text/html', body: '<html>Wrong service</html>' }),
  )
  await page.goto('/')
  await expect(page.getByText(/未到达 AI Read/)).toBeVisible()
  await page.unroute('**/api/v1/books/workspace/identity')
  await page.getByText('重新连接').click()
  await expect(page.getByRole('heading', { name: '个人书库' })).toBeVisible()
})

test('cancel waiting and running tasks then restore the session after reload', async ({ page }) => {
  test.setTimeout(60000)
  await page.goto('/')
  await page.getByLabel('导入书籍').setInputFiles({
    name: '边界测试.txt',
    mimeType: 'text/plain',
    buffer: Buffer.from('原文与问题。'),
  })
  await page.getByRole('link', { name: /边界测试/ }).click({ timeout: 25000 })
  async function ask(question: string) {
    await page.getByRole('textbox', { name: '提问' }).fill(question)
    await page.getByText('发送', { exact: true }).click()
  }
  const split = page.getByRole('separator', { name: '导航宽度' })
  await split.press('ArrowRight')
  await expect(split).toHaveAttribute('aria-valuenow', '247')
  await ask('slow')
  await expect(page.getByText('停止生成')).toBeVisible({ timeout: 15000 })
  await ask('取消排队')
  await page.getByText('取消任务').click()
  await expect(page.getByText('已取消')).toBeVisible()
  await page.getByText('停止生成').click()
  await expect(page.getByText('已取消')).toHaveCount(2, { timeout: 12000 })
  await ask('恢复中的问题')
  await expect(page.getByText('停止生成')).toBeVisible()
  await page.reload()
  await expect(page.locator('.answer')).toHaveCount(1, { timeout: 15000 })
  await expect(page.locator('.bubble')).toHaveText('恢复中的问题')
  await page.getByText('重新生成', { exact: true }).click()
  await expect(page.getByRole('button', { name: '上一分支' })).toBeVisible()
  await expect(page.locator('.answer')).toHaveCount(1, { timeout: 15000 })
  await page.getByRole('button', { name: '上一分支' }).click()
  await page.reload()
  await expect(page.locator('.answer')).toHaveCount(1)
})
