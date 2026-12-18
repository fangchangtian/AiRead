import { isImporting, type Book, type Job } from '../types'

const stages: Record<string, string> = {
  parse: '解析原文', slice: '划分段落', embed: '生成向量', index: '建立索引', done: '完成',
}

export function ImportStatus({ book, job }: { book: Book; job?: Job }) {
  if (book.status === 'ready') return <span className="book-status ready">可阅读</span>
  if (book.status === 'failed') {
    return <div className="book-status failed">{job?.error?.message || book.ingest_error?.message || '导入失败'}</div>
  }
  if (isImporting(book.status)) {
    const label = job ? stages[job.stage] || '正在导入' : book.status === 'indexing' ? '建立索引' : '准备解析'
    return <div className="import-progress">
      <span>{label}{job && ' · ' + job.progress + '%'}</span>
      <progress aria-label={label} max={100} value={job?.progress} />
    </div>
  }
  return <span className="book-status">{book.status === 'uploaded' ? '等待解析' : '等待上传'}</span>
}
