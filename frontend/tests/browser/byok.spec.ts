import { test, expect } from '@playwright/test'

test('BYOK 访客授权、问答、刷新与撤销', async ({ page }) => {
  test.setTimeout(60000)
  await page.goto('/')
  await page.getByLabel('导入书籍').setInputFiles({
    name: 'byok.txt', mimeType: 'text/plain', buffer: Buffer.from('可读的故事。'.repeat(60)),
  })
  await page.getByRole('link', {name:/byok/}).click({timeout:20000})
  const input = page.getByRole('textbox', {name:'提问'})
  await expect(input).toBeDisabled()
  await page.getByText(/设置 DeepSeek Key/).click()
  const secret = 'sk-browser-fixture-only'
  await page.getByLabel('DeepSeek API Key').fill(secret)
  await page.getByText('临时保存', {exact:true}).click()
  await expect(input).toBeEnabled()
  await input.fill('解释')
  const req = page.waitForRequest(r => r.url().endsWith('/tasks') && r.method()==='POST')
  await page.getByText('发送', {exact:true}).click()
  expect((await req).postData()).not.toContain(secret)
  await expect(page.locator('.answer').first()).toContainText('先看', {timeout:20000})
  expect(await page.evaluate(()=>JSON.stringify([localStorage,sessionStorage]))).not.toContain(secret)
  await page.reload()
  await page.getByText(/管理 DeepSeek Key/).click()
  await expect(page.getByLabel('DeepSeek API Key')).toHaveValue('')
  await page.getByText('撤销授权', {exact:true}).click()
  await expect(input).toBeDisabled()
  await page.reload()
  await expect(page.getByText(/设置 DeepSeek Key/)).toBeVisible()
  await expect(page.locator('.answer').first()).toContainText('先看')
})
