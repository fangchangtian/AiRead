import { useEffect, useState } from 'react'
import { examples } from './examples'
import { Link } from 'react-router-dom'
import {
  Theme,
  act,
  get,
  notify,
  saved,
  useResource,
  useSaved,
  type Book,
} from '../../shared/workspace'
import { active, labels, snapshot, submit } from '../tasks/client'

const importErrors: Record<string, string> = {
  BOOK_PARSER_UNAVAILABLE: '站点解析组件不可用，请稍后重新入库',
  BOOK_PARSE_FAILED: '文档无法解析，请检查文件格式、加密状态或大小',
  BOOK_OCR_REQUIRED: '需要文字识别，请启用云端解析或先对文件做 OCR',
  BOOK_PARSE_TIMEOUT: '解析超时，建议拆分文档后导入',
}

export function Shelf() {
  const [rev, bump] = useState(0)
  const { data, error } = useResource<Book[]>('/books', rev)
  const { data: policy } = useResource<{ guest: boolean; model: string; cloud_documents?: boolean }>('/books/workspace/policy')
  const [query, search] = useState('')
  const [order, sort] = useState('recent')
  const [grid, toggle] = useSaved('grid', true)
  const [jobs, setJobs] = useSaved<Record<string, string>>('imports', {})
  const [states, update] = useState<Record<string, string>>({})
  const [pending, count] = useState(0)
  const [drag, setDrag] = useState(false)
  useEffect(() => {
    let stop = false
    async function poll() {
      for (const [book, id] of Object.entries(jobs)) {
        if (stop) return
        try {
          const s = await snapshot(id)
          if (stop) return
          const message = s.status === 'failed'
            ? importErrors[s.error_code ?? ''] ?? '入库失败，请稍后重试'
            : labels[s.status]
          update((old) => ({ ...old, [book]: message }))
          if (!active(s.status)) {
            setJobs((old) => {
              const next = { ...old }
              delete next[book]
              return next
            })
            bump((n) => n + 1)
          }
        } catch {
          if (!stop) update((old) => ({ ...old, [book]: '等待重连' }))
        }
      }
      if (!stop && Object.keys(jobs).length) setTimeout(poll, 1200)
    }
    void poll()
    return () => {
      stop = true
    }
  }, [jobs])
  async function ingest(book_id: string, filename: string) {
    const external = policy?.cloud_documents && window.confirm(
      '是否为《' + filename + '》开启云端解析与语义检索？\n\n同意后，本站会将正文片段及后续全书检索词提交给阿里云百炼；若 PDF 文字层不合格，还会把整份 PDF 发给 MinerU 进行 OCR。由站点付费。请仅使用公开且有权处理的资料。\n\n确定启用，取消则使用本站解析和检索。AI 问答仍按站点说明发送给 DeepSeek。'
    )
    const { task_id } = await submit('books.ingest', external ? { book_id, external: true } : { book_id })
    setJobs((old) => ({ ...old, [book_id]: task_id }))
  }
  async function upload(files: File[]) {
    const inFlight = new Set(Object.keys(jobs))
    count((n) => n + files.length)
    for (const file of files) {
      const body = new FormData()
      const mime: Record<string, string> = {
        pdf: 'application/pdf',
        epub: 'application/epub+zip',
        docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        txt: 'text/plain',
        md: 'text/markdown',
        markdown: 'text/markdown',
      }
      const type = mime[file.name.split('.').pop()!.toLowerCase()]
      body.append('file', type ? file.slice(0, file.size, type) : file, file.name)
      try {
        const b = await get<Book>('/books', { method: 'POST', body })
        if (!b.version_id && !inFlight.has(b.book_id)) {
          await ingest(b.book_id, b.filename)
          inFlight.add(b.book_id)
        }
      } catch (e) {
        notify(file.name + ' · ' + (e as Error).message)
      } finally {
        count((n) => n - 1)
        bump((n) => n + 1)
      }
    }
  }
  const recent = (b: Book) => saved('time.' + b.book_id, 0)
  const needle = query.trim().toLowerCase()
  const books = (data ?? []).filter((b) =>
    [b.filename, b.title].some((s) => s.toLowerCase().includes(needle)),
  )
  if (order === 'recent') books.sort((a, b) => recent(b) - recent(a))
  if (order === 'name') books.sort((a, b) => a.title.localeCompare(b.title, 'zh'))
  const last = books.filter((b) => b.version_id && recent(b)).sort((a,b) => recent(b) - recent(a))[0]
  return (
    <main
      className={'shelf ' + (drag ? 'drag' : '')}
      onDragOver={(e) => {
        e.preventDefault()
        setDrag(true)
      }}
      onDragLeave={() => setDrag(false)}
      onDrop={(e) => {
        e.preventDefault()
        setDrag(false)
        void upload([...e.dataTransfer.files])
      }}
    >
      <header>
        <strong className="brand">◫　阅笺</strong>
        <span className="fill" />
        <Theme />
      </header>
      <section className="library">
        <div className="row">
          <div className="fill">
            <small>{data?.length ? `共 ${data.length} 本 · ${data.filter(b => b.version_id).length} 本可阅读` : '我的阅读空间'}</small>
            <h1>个人书库</h1>
          </div>
          <label className="primary upload">
            {pending ? '上传中 · ' + pending : '＋ 导入书籍'}
            <input
              type="file"
              multiple
              aria-label="导入书籍"
              accept=".txt,.md,.markdown,.epub,.pdf,.docx"
              disabled={!!pending}
              onChange={(e) => {
                void upload(Array.from(e.target.files ?? []))
                e.target.value = ''
              }}
            />
          </label>
        </div>
        {policy?.guest && (
          <p className="guest-info">
            {!window.isSecureContext && (
              <strong>HTTP 测试站 · 连接未加密，请只使用公开测试书，勿填写密钥或个人信息。<br /></strong>
            )}
            访客书库限 5 本，凭本浏览器 Cookie 访问 7 天。清除 Cookie
            会失去访问权，资料不会随之自动删除。
            {policy.model === 'deepseek' &&
              '提问时，问题、相关原文、历史及所选笔记可能发送至 DeepSeek。'}
            {policy.model === 'byok' && '在书中打开问答可临时设置自己的 DeepSeek Key，调用费用由你承担。'}
            请勿上传敏感内容。
          </p>
        )}
        {last && !needle && (
          <Link className="resume row" to={'/books/' + last.book_id + '/read'}>
            <span>继续阅读</span>
            <strong className="fill">{last.title}</strong>
            <span>{saved('pct.' + last.book_id, 0)}%　→</span>
          </Link>
        )}
        {!!data?.length && <div className="row wrap">
          <input
            type="search"
            aria-label="搜索书库"
            placeholder="搜索书名…"
            value={query}
            onChange={(e) => search(e.target.value)}
          />
          <span className="fill" />
          <select aria-label="排序" value={order} onChange={(e) => sort(e.target.value)}>
            <option value="recent">最近阅读</option>
            <option value="name">书名</option>
            <option value="new">最近导入</option>
          </select>
          <button onClick={() => toggle(!grid)}>{grid ? '列表' : '网格'}</button>
        </div>}
        {error ? (
          <p role="alert">{error} <button onClick={() => bump(n => n + 1)}>重新加载</button></p>
        ) : !data ? (
          <p>正在打开书库…</p>
        ) : !books.length ? (
          needle ? <div className="empty">
            <h2>没有匹配的书籍</h2>
            <button onClick={() => search('')}>清空搜索</button>
          </div> : <section className="starter">
            <h2>从一本书开始</h2>
            <p>拖入 Word（.docx）、PDF、EPUB、TXT 或 Markdown 文件，每本最多 30 MB。也可以先试读一篇原创短文。</p>
            <div className="samples">
              {examples.map(({ name, question, text }, i) => (
                <button key={name} aria-label={'试读《' + name + '》'} disabled={!!pending}
                  onClick={() => void upload([new File([text], name + '.md')])}>
                  <span className="sample-cover">{name}</span>
                  <span>
                    <small>{i ? '科学观察' : '短篇故事'} · 约 1 分钟</small>
                    <strong>{question}</strong>
                    <span>试读《{name}》 →</span>
                  </span>
                </button>
              ))}
            </div>
            <p>试读会将短文加入书库，完成后点击封面打开。选中文字即可高亮或创建笔记。</p>
            {policy?.model === 'disabled' && <small>当前未开启 AI 问答，阅读和笔记功能可正常使用。</small>}
          </section>
        ) : (
          <div className={grid ? 'covers' : 'list'}>
            {books.map((b) => {
              const id = b.book_id
              const content = (
                <>
                  <div
                    className="cover"
                    style={{
                      backgroundColor: ['#355d52', '#874a35', '#42556e', '#65533e'][
                        parseInt(id[0], 16) % 4
                      ],
                    }}
                  >
                    <strong>{b.title}</strong>
                    <small>{b.format.toUpperCase()}</small>
                  </div>
                  <div className="fill">
                    <b>{b.title}</b>
                    <small role="status">
                      {b.version_id
                        ? recent(b)
                          ? '已读 ' + saved('pct.' + id, 0) + '%'
                          : '可阅读'
                        : (states[id] ?? (jobs[id] ? '排队中' : '未完成入库'))}
                    </small>
                  </div>
                </>
              )
              return b.version_id ? (
                <Link key={id} to={'/books/' + id + '/read'}>
                  {content}
                </Link>
              ) : (
                <section key={id}>
                  {content}
                  {!jobs[id] && <button onClick={() => act(ingest(id, b.filename))}>重新入库</button>}
                </section>
              )
            })}
          </div>
        )}
      </section>
    </main>
  )
}
