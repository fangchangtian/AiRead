# AI Read 阅读工作台

新版入口为 `src/main.tsx` 和 `src/app/RouterRoot.tsx`，技术说明见 [工作台架构](docs/7.4.2-architecture.md)。书库路径为 `/`。单书页面使用 `/books/:bookId/read`、`/books/:bookId/notes` 和 `/books/:bookId/drafts`。

## 启动本地工作台

需 Node.js 22.12 以上、后端 Python 环境及独立 PostgreSQL 数据库。后端需要先完成 Harness 的 `PostgresStore.migrate()` 和 App 的 `migrate_app()`。新 App 当前使用 schema v10，可在 backend 目录执行 `python -m app.bootstrap.migrate`。启动服务只检查版本，不自动升级。不要对旧库执行初始化脚本。

比赛站新访客首次创建身份时，若库中已发布指定版本的《韩昌黎文集（20240324）.docx》，书库将自动显示《韩昌黎文集》。后端按文件 SHA-256 匹配，见 `app/infrastructure/postgres/books.py`。已有身份不补发，找不到指定版本时仍使用空书库。默认书不占上传名额，访客使用独立的书籍 ID，共用原版正文和索引。共享引用存在期间须保留原书及其版本和索引。更新后端时先执行 v10 迁移，再启动新版 API。

在后端配置 `APP_DATABASE_URL`、`APP_BOOKS_ENABLED=true`，仅本机开发可启用 `APP_DEV_AUTH=true`。在 backend 运行 `python -m app.main` 可验证书库、阅读、笔记等基础能力。默认关闭模型。比赛环境请按[访客部署指南](../deploy/README.md)配置同源身份与模型。不要在网页中配置模型密钥。

在 frontend 目录执行以下命令。

```powershell
npm ci
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
npm run dev
```

开发代理将浏览器的 `/api/v1` 前缀剥离后转发到 `API_TARGET`，使用 `DEV_USER_ID` 提供本地身份。修改后重启 Vite。生产环境需配置同源反向代理、真实身份认证和 SSE 无缓冲转发。开发身份只限本机。

## 复测

```powershell
npm run build
npm test
npm run test:browser
```

浏览器测试脚本面向 Windows、Edge、PowerShell 和 PostgreSQL 18。其他 PostgreSQL 安装位置通过 `PG_BIN` 指向 bin 目录。Python 环境需可从 backend 导入 ai_read_harness、FastAPI、uvicorn、psycopg、PyMuPDF 及测试依赖。脚本使用回环端口、独立临时数据库和离线模型，自动启动并关闭服务。临时目录以 ai742_ 开头，保留用于排障。不要将测试用身份、模型或 trust 数据库用于部署。

浏览器测试由 `tests/workspace.ps1` 装配，直接运行 Playwright 不会准备隔离数据库和样本。测试截图输出在 `test-results/`，复测会覆盖。
