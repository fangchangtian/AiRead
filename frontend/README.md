# AI Read 前端

桌面优先的书架与单书阅读工作台。书架用于导入和追踪索引状态。阅读页支持打开同一本书的原文和历史会话、继续追问以及从引用回到原文。

## 本地运行

前端需要 Node.js 22.12 或更高版本。先按后端启动说明配置并启动 FastAPI 和导入 Worker。使用 LangGraph 单 Agent 问答时，在后端启用 `RETRIEVAL_QA_ENABLED` 和 `READING_AGENT_ENABLED`，并以 `READING_AGENT_BACKEND=langgraph` 启动 Run Worker。 [后端启动说明](../backend/README.md)

在 `frontend/` 执行以下命令。

```powershell
npm ci --cache .npm-cache --prefer-offline
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
npm run dev
```

用 Vite 输出的地址打开书架。默认代理目标是 `http://127.0.0.1:8000`。开发代理从 `.env` 读取 `API_TARGET` 和 `DEV_USER_ID`，并向 FastAPI 附加开发身份。浏览器通过当前网站的 `/api/v1` 请求接口。

如果后端 `APP_PORT` 是 `8001`，请将前端 `.env` 的 `API_TARGET` 设为 `http://127.0.0.1:8001`，然后重启 Vite。可先访问该端口的 `/health`，确认 FastAPI 返回 `{"status":"ok"}`。

如果数据库已有书籍而书架显示为空，请核对前端 `DEV_USER_ID` 与上传时使用的 `X-User-Id`。书架按当前身份查询，修改本地身份后需重启 Vite。

如果安装时遇到 `ECONNRESET`，且当前工作区的 `.npm-cache` 已缓存锁文件中的依赖，可运行 `npm ci --offline --cache .npm-cache --no-audit --no-fund` 离线安装。新检出需要先联网填充缓存。

首版支持不超过 10 MiB 的 TXT、Markdown 和 PDF。阅读页以后台索引中的文本片段呈现原文，已有的 PDF 解析文本可用于缺少片段时的显示。阅读链接使用 `/books/:bookId/read?session=:sessionId`。同一浏览器标签页刷新后会恢复已受理的问答运行，并与已完成轮次按 ID 合并。

## 验证

```powershell
npm test
npm run test:browser
npm run build
```

- 单元用例覆盖 SSE 跨分片、Run 去重、重复原句与 Unicode 引用坐标。
- 浏览器用例用可控 API 响应验证上传、等待就绪、断线刷新、引用定位、窄屏切换和会话归属。Windows 默认使用已安装的 Edge。其他平台可运行 `npx playwright install chromium`。可用 `PLAYWRIGHT_CHANNEL` 覆盖默认浏览器。
- 后端的 PostgreSQL 阅读生命周期测试覆盖书架分页、会话列表和归属、原文读取、版本一致性及跨用户拒绝。测试入口为 `backend/tests/app/modules/reading/test_reading.py`，真实数据库用例使用隔离的 `TEST_READING_POSTGRES_URL`。
- 使用目标后端验收时，上传一份小于 10 MiB 的测试文档，等待书架显示可阅读。打开书籍、提问、点击引用并确认原文高亮，刷新后在同一会话追问。再检查导入失败重试、重导后旧引用的摘录、取消问答以及断线续读。样例问题可参考 [后端评测语料](../backend/evals/reading/cases.json)。

## 部署

`npm run build` 输出 `dist/`。静态站点应将页面深链接回退到 `index.html`，并将 `/api/v1` 同域代理到后端。SSE 上游需要关闭缓冲、保留事件 ID 请求头，代理空闲超时需长于后端保活间隔。对外环境的验收依赖正式身份和后端的访问隔离配置。开发身份应只在本地启用。 [后端代理验证](../backend/README.md)

[实施任务与交付范围](docs/frontend-build-plan.md)
