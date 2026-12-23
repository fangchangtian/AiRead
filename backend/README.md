# 阅笺后端

本目录包含独立的 Agent Harness 和阅读应用。比赛演示优先使用 [Compose 部署指南](../deploy/README.md)。工作台见 [前端说明](../frontend/README.md)。旧项目管理文档保留历史背景，当前运行入口以本页为准。

## Word 导入

在书库选择或拖入未加密的 `.docx` 文件（最多 30 MB）。系统按原文顺序提取段落和表格文字，用 Word 内置的“标题 1”到“标题 9”生成目录，供阅读、检索和引用使用。导入后按正文重新排版，不保留原始页码，也不识别图片中的文字。旧版 `.doc` 请先用 Word 另存为 `.docx`。

## 本机开发

推荐 Python 3.12 与独立的 PostgreSQL 17 或 18 空数据库。在 backend 目录的独立 Python 环境执行以下命令。先将 APP_DATABASE_URL 设置为新库连接串，核对主机与库名，避免使用旧数据库。已有 .env 可被读取，环境变量优先。

```powershell
python -m pip install -r requirements.txt
$env:APP_HOST = '127.0.0.1'
$env:APP_PORT = '8000'
$env:APP_BOOKS_ENABLED = 'true'
$env:APP_DEV_AUTH = 'true'
$env:APP_READING_MODEL = 'disabled'
python -m app.bootstrap.migrate
python -m app.main
```

开发身份仅限本地，使用 Vite 代理的 DEV_USER_ID。不要同时配置 APP_GUEST_ORIGIN。访问 /health 查看服务状态。默认可导入书籍、阅读和管理笔记，问答需单独配置。比赛部署使用访客身份，禁止开启开发身份。不向浏览器下发模型密钥。

## 执行与存储

| 目录 | 职责 |
| --- | --- |
| app/bootstrap | API 装配、显式迁移、访客身份与任务调度 |
| app/books、reading、notes、tasks | 各自的业务规则、路由和契约 |
| app/infrastructure | PostgreSQL、模型适配与调用预算 |
| app/config、shared | 配置、认证依赖、错误与日志 |
| packages/harness | 通用 Workflow、Runtime、Agent、工具及存储实现 |

迁移命令先升级 Harness，再升级 App。API 启动时仅校验。工作台通过 /api/v1 代理到后端根路径，任务通过 /tasks 提交。App 在进程内调度，Harness 负责执行权和故障恢复。正式交付以已校验的业务记录为准。无需额外启动独立 Worker、Redis、对象存储或 Milvus。

## 验收

在 backend 目录执行 `python scripts/verify.py`。脚本使用 PG_BIN、PATH 或 Windows 默认 PostgreSQL 18 安装路径，在回环地址创建临时集群和十个独立测试库，运行 Ruff 与完整 pytest。仅在可信开发机运行，临时库使用 trust，测试结束停止集群，保留目录以便排查。模型使用离线替身。直接运行 pytest 且未配置测试库时，部分集成用例会跳过。

运行时依赖见 requirements.reader.txt。开发依赖由 requirements.txt 引入。独立安装 Harness 时在 backend 目录执行 `python -m pip install ./packages/harness`，需要 PostgreSQL 实现时追加 [postgres]。修改 Harness 源码后，直接运行应用前重新安装该包，或在开发环境中使用可编辑安装。
