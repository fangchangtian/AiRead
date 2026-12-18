# TASK-020 阅读回答 Markdown 排版与引用

状态为进行中，优先级高。涉及阅读问答、会话快照、Run 结果和阅读工作台。

## 目标与执行清单

- [x] 1. 定义正文协议。模型保留 status、paragraphs 和 citation_ids，每个 text 写完整 Markdown 片段，标题与对应内容放在一起。
- [x] 2. 在首次生成和纠错中应用排版规范。校验可见证据，普通段落行内标注，列表、表格和引文后独立标注。
- [x] 3. 贯通 answer_format，从草稿经会话与 Run 快照传递至接口和前端。旧记录缺省为纯文本。
- [x] 4. 解析 Markdown 后在文本节点渲染已核验引用，复用书内定位、网页来源和末尾补充区。禁用正文 HTML、图片和外链。
- [x] 5. 调整阅读栏标题、段落、强调、列表、引文、分隔线与表格样式，窄屏表格局部滚动。
- [x] 6. 回归生成、纠错、预算、历史、分支、刷新与引用交互，执行类型检查和构建。
- [ ] 7. 用已索引书籍验收真实模型输出并核对引用。

## 验收标准

简短事实以自然段为主。多点解释按需分层，比较题按维度组织，原句与解释边界清晰。证据不足时沿用现有提示。新回答、刷新和分支回看排版一致，旧回答保留换行。点击引用能核对书内原文或网页来源。

## 实施与测试记录

### 2026-12-13 本地实现

- 在 `grounded_qa.py` 中对生成与纠错应用同一套排版规则。若完整提示词连同空历史和空证据的预估输入超过可用输入预算的一半，切换为精简版。单行自然段在行内附引用，多行正文和单行列表、引文使用独立引用段。
- 在 `contracts.py`、`state.py`、`gateway/schemas/reading.py` 和前端 `types.ts` 增加可选的 `answer_format`。旧快照缺省按纯文本读取。
- 在 `DialoguePane.tsx` 接入 `AnswerMarkdown.tsx`，使用 marked 17 的 GFM 分词结果创建 React 元素。样式位于 `global.css`，依赖与锁文件位于 frontend。

### 回归结果

- 后端在独立 PostgreSQL 18 临时库运行。Windows 使用 Selector 事件循环，配置 TEST_READING_POSTGRES_URL 和 TEST_RUN_POSTGRES_URL。pytest 覆盖 test_reading_qa.py、test_reading_budget.py、test_reading.py、test_web_fallback.py 和 test_runs.py，133 项通过。缺少独立 TEST_INGEST_REDIS_URL，跳过 1 项 Redis 投递恢复测试。补充同步与 Worker 格式一致性断言后，相关 4 个参数化用例复跑通过。
- frontend 下执行 `npm test` 通过 3 项，`npm run test:browser` 使用 Edge 和模拟接口通过 5 项，`npm run build` 类型检查与构建通过。
- 本机默认 API 地址 127.0.0.1:8000 拒绝连接。真实模型验收待具备可用服务与已索引书籍后执行，逐题记录简答、多点解释、比较、原句和证据不足场景的回答及引用核对结果。
