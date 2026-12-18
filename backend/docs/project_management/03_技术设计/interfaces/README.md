# HTTP 接口与历史样例

业务路由统一使用 `/api/v1`，联调时通过 `X-User-Id` 指定开发身份，缺失时返回 401。常规业务响应包含 `code`、`message`、`data`、`request_id`。错误响应的 `data` 为 `null`，排查时可用响应头 `X-Request-Id` 关联日志。健康检查成功直接返回 `{"status":"ok"}`，解析文本成功返回纯文本。 [认证依赖](../../../../app/gateway/auth.py) · [响应映射](../../../../app/gateway/http.py) · [请求中间件](../../../../app/gateway/middleware/request_context.py)

## 路由清单

表中书籍、任务和会话路径均以 `/api/v1` 为前缀，`/health` 使用根路径。

| 方法与路径 | 输入 | 成功响应 |
| --- | --- | --- |
| `GET /health` | 无 | 200，进程健康状态 |
| `GET /books` | 可选 `offset`（从 0 开始）和 `limit` | 200，当前用户的书目 `items` 和 `next_offset`，已删除的书不计入列表 |
| `POST /books` | JSON，`file` 含 `name`、`size`、`sha256`、`mime` | 201 新建或 200 复用，`data` 含 `book`、可空的 `upload`、`reused` |
| `POST /books` | multipart，`file` 为文件 | 201 新建或 200 复用，`data` 含 `book`、`reused` |
| `POST /books/{book_id}/upload-url` | 书籍 ID | 200，新预签名上传信息和书籍 |
| `POST /books/{book_id}/upload/complete` | JSON，`sha256`、`size` | 202，书籍状态和任务 |
| `POST /books/{book_id}/ingest` | 可选 JSON，`mode` 为 `resume` 或 `full`，默认 `resume` | 202，书籍状态和任务 |
| `GET /books/{book_id}` | 书籍 ID | 200，书目、文件信息、状态与导入错误 |
| `GET /books/{book_id}/parsed-text` | 书籍 ID | 200，UTF-8 纯文本，`Cache-Control: private, no-store` |
| `GET /books/{book_id}/document` | 可选 `start`（从块序号 0 开始）和 `limit` | 200，当前索引版本的文档片段，`Cache-Control: private, no-store` |
| `GET /books/{book_id}/jobs/latest` | 书籍 ID | 200，最新任务及 `book_status` |
| `GET /jobs/{job_id}` | 任务 ID | 200，指定任务及 `book_status` |
| `POST /books/{book_id}/reading-sessions` | 书籍 ID | 201，`session_id`、`book_id`、`created_at` |
| `GET /books/{book_id}/reading-sessions` | 可选 `offset` 和 `limit` | 200，本书会话 `items` 和 `next_offset`，按创建时间倒序 |
| `GET /reading-sessions/{session_id}` | UUID `session_id` | 200，会话及其所属书籍，可用于校验阅读链接 |
| `POST /reading-sessions/{session_id}/branches` | `Idempotency-Key` 请求头和 JSON `fork_turn_id` | 201，新建分支。200，重放同一创建请求 |
| `POST /reading-sessions/{session_id}/turns` | JSON，UUID `turn_id` 和字符串 `question` | 200，一条已完成轮次 |
| `GET /reading-sessions/{session_id}/turns` | UUID `session_id` | 200，已完成轮次数组 |
| `POST /runs` | `Idempotency-Key` 和 JSON `session_id`、`turn_id`、`question` | 202 新提交，200 重放同一 Run |
| `GET /runs/{run_id}` | UUID `run_id` | 200，状态、执行次数、时间戳、结果或错误码 |
| `POST /runs/{run_id}/cancel` | UUID `run_id` | 200，最新状态和取消请求时间 |
| `GET /runs/{run_id}/events` | UUID `run_id`，可选 `after` 和 `limit` | 200，顺序事件与后续游标 |
| `GET /runs/{run_id}/events/stream` | UUID `run_id`，可选 `after` 或 `Last-Event-ID` 请求头 | 200，`text/event-stream`。终态且没有未读事件时返回 204 |

[健康检查](../../../../app/main.py) · [书籍路由](../../../../app/gateway/routers/books.py) · [书籍 DTO](../../../../app/modules/books/schemas.py) · [阅读路由](../../../../app/gateway/routers/reading.py) · [阅读 DTO](../../../../app/gateway/schemas/reading.py)

## 上传、导入与轮询

两种创建书目方式都可提供 `title`、`author`、`skill_config` 和 `metadata`。multipart 的后两项传 JSON 对象字符串。预签名分支文件上限为 100 MiB，multipart 为 10 MiB。

- **预签名上传**。按 `upload` 指定的方法和请求头上传文件，再提交 `upload/complete`。服务端核验大小和 SHA-256 后创建导入任务。链接过期时可为原书目申请新链接。复用时根据返回的 `reused`、书籍状态和 `upload` 决定后续操作。
- **multipart 上传**。新书返回 `uploaded` 后调用 ingest。两条路径拿到 202 后，用任务 ID 查询进度。网络中断且受理结果未知时，可先查询最新任务和书籍状态。任务查询是普通 GET，客户端按需轮询。
- **解析文本**。已保存 PDF 解析全文时可读取，缺少全文返回 `PARSED_TEXT_NOT_FOUND`。书籍权限与详情接口一致。

[上传字段](../../../../app/gateway/schemas/books.py) · [上传限制](../../../../app/modules/books/constants.py) · [导入状态与恢复](../modules/书籍与导入.md)

## 阅读轮次契约

文档片段按 `ord` 排序。响应包含 `book_id`、`document_revision`、`chunks` 和可空的 `next_start`。用 `next_start` 继续读取下一批，或按引用的 `ord` 请求包含该块的内容。字符区间按 Unicode 码点计算，结束位置为开区间。连续片段可能重叠，展示全文时按区间去除重叠内容。书籍重建索引期间返回 409，历史引用仍保留当时的摘录。前端应核对引用的 `document_revision` 与文档版本一致，再使用对应字符区间高亮。

提问受 `RETRIEVAL_QA_ENABLED` 控制。响应轮次包含 `turn_id`、`question`、`answer`、`status` 和 `citations`。有有效引用时状态为 `answered`，否则为 `insufficient_evidence`。引用包含书籍 ID、块序号、原文、章节路径、可空页码、字符区间及定位状态。相同会话内，保留原 `turn_id` 与问题可重放已完成结果，定位状态按当前索引重新计算。 [问答与定位语义](../modules/阅读会话与问答.md)

通过 `POST /api/v1/runs` 触发网页兜底时，Run 结果和会话历史中的 `citations` 可以包含网页引用。网页条目带有 `source: "web"`、`location: "web"`、`citation_id`、`title`、`url` 和摘要 `text`。书籍条目沿用现有字段，客户端按 `citation_id` 解析正文中的 `[C1]` 等标记，并根据来源打开网页或定位原文。书籍重新导入只影响书籍引用的定位状态。 [引用响应模型](../../../../app/gateway/schemas/reading.py)

分支创建要求分叉轮次已完成且位于来源会话的可见历史中。分支响应、列表和详情都包含 `parent_session_id` 和 `fork_turn_id`。读取分支轮次时，结果按顺序包含截至分叉轮次的共享前缀和本分支新增的轮次。相同来源会话用相同键重试时返回原分支，同一键改用其他轮次时返回 409 `READING_BRANCH_CONFLICT`。分叉轮次不可见时返回 404 `READING_FORK_TURN_NOT_FOUND`。继续提问时使用分支的 `session_id` 以及新的 `turn_id`。[分支数据与历史语义](../modules/阅读会话与问答.md)

| 客户端处理场景 | 常见状态及业务码 |
| --- | --- |
| 输入结构校验或领域参数校验失败 | 422 或 400 `INVALID_ARGUMENT` |
| 对象不存在或当前身份无法访问 | 404，如 `BOOK_NOT_FOUND`、`JOB_NOT_FOUND`、`READING_SESSION_NOT_FOUND` |
| 书籍或会话状态冲突 | 409，如 `BOOK_NOT_READY`、`BOOK_INGEST_IN_PROGRESS`、`READING_SESSION_BUSY`、`READING_TURN_CONFLICT` |
| 文件大小或上传完整性校验失败 | 413 `FILE_TOO_LARGE` 或 422 `UPLOAD_INTEGRITY_FAILED` |
| 依赖不可用或问答未启用 | 503，如 `INGEST_ENQUEUE_FAILED`、`READING_QA_DISABLED`、`READING_TURN_TIMEOUT` |

[书籍错误定义](../../../../app/modules/books/exceptions.py) · [阅读错误定义](../../../../app/modules/reading/contracts.py)

## Run API

`POST /api/v1/runs` 将已授权阅读会话的一轮问答提交到 PostgreSQL。请求沿用阅读轮次的 `turn_id` 与问题约定，并提供 `session_id` 及 `Idempotency-Key`。同一用户用相同键重复提交同一请求时收到原 Run。用同一键提交不同内容时返回 409 `RUN_IDEMPOTENCY_CONFLICT`。要为失败的 Run 发起新一次运行，使用新键创建 Run，并保留原 `turn_id` 和问题以复用可能已提交的阅读轮次。运行结果沿用阅读轮次的响应结构。

运行中的取消先写入请求，随后执行器协作停止。可通过 `cancel_requested_at` 查看请求是否受理，通过终态判断结果。排队中的任务立即取消，终态请求返回已有结果。取消发生前已经提交的阅读轮次仍可通过原历史接口读取。

用 `GET /api/v1/runs/{run_id}/events?after=0&limit=50` 读取首批事件。下一页将响应中的 `next_after` 作为 `after` 传入。状态转换与对应事件在同一事务提交。Run 与事件仅对提交者可见，越权按 `RUN_NOT_FOUND` 返回 404。 [Run 路由](../../../../app/gateway/routers/runs.py) · [持久化实现](../../../../app/modules/runs/repository.py)

### Run 事件流

`GET /api/v1/runs/{run_id}/events/stream` 用与分页查询相同的 Run 归属校验和事件数据。每条 SSE 消息的 `id` 是该 Run 的 `sequence`，`data` 是一条 JSON 事件，里面的 `type` 表示事件类型。

首次连接用 `after` 指定最后已处理的序号，默认从 0 开始。重连同时携带 `Last-Event-ID` 和 `after` 时，以请求头为准。客户端记录最后已处理的 `id`，用它续读并去重。无效游标返回 422，超过当前最新序号返回 `RUN_EVENT_CURSOR_INVALID`。

收到 `completed`、`failed`、`timed_out` 或 `cancelled` 后，客户端可调用 `GET /api/v1/runs/{run_id}` 读取最新结果或错误。服务端发完终态事件后关闭流，已收齐事件的终态 Run 再次订阅返回 204。事件流沿用分页接口的保留周期。

流在空闲时每 15 秒发送注释保活，单次订阅约 5 分钟后可以重新连接。`RUN_SSE_MAX_CONNECTIONS` 控制每个 API 进程的并发流，默认 64，达到上限返回 503 `RUN_EVENT_STREAM_BUSY`。开发认证需携带 `X-User-Id`，浏览器客户端可使用带请求头的 `fetch` 流式读取。返回 `Cache-Control: no-cache, no-store` 和 `X-Accel-Buffering: no`。 [SSE 断线续读规范](https://html.spec.whatwg.org/multipage/server-sent-events.html#server-sent-events)

## OpenAPI 与基线样例

运行中可访问 `/docs` 或 `/openapi.json`。2026-12-04 基线用于比较历史契约。 [OpenAPI 快照](../../02_任务管理/completed/baseline/openapi.json) · [响应与 checkpoint 样例](../../02_任务管理/completed/baseline/reading-contract.json)
