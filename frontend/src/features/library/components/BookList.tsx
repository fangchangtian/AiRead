import { Link } from 'react-router-dom'
import { bookReaderPath } from '../../../app/bookReaderPath'
import { ImportStatus } from './ImportStatus'
import type { Book, Job } from '../types'

export function BookList({ books, jobs, busy, retry }: {
  books: Book[]
  jobs: Record<string, Job>
  busy: string[]
  retry: (book: Book) => void
}) {
  return <ul className="book-list">
    {books.map(book => (
      <li className="book-card" key={book.id}>
        <div className="book-cover" aria-hidden="true">
          <span>{book.file.name.split('.').at(-1)?.toUpperCase().slice(0, 4) || 'TXT'}</span>
        </div>
        <div className="book-info">
          <h2>{book.title}</h2>
          <p>{book.author || book.file.name}</p>
          <ImportStatus book={book} job={jobs[book.id]} />
        </div>
        {book.status === 'ready' && (
          <Link className="button button-quiet" to={bookReaderPath(book.id)} aria-label={'打开 ' + book.title}>打开 <span aria-hidden="true">↗</span></Link>
        )}
        {(book.status === 'uploaded' || book.status === 'failed') && (
          <button className="button button-quiet" disabled={busy.includes(book.id)} onClick={() => retry(book)}>
            {busy.includes(book.id) ? '正在提交…' : book.status === 'failed' ? '重试导入' : '开始解析'}
          </button>
        )}
      </li>
    ))}
  </ul>
}
