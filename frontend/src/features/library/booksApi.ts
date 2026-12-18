import { ApiError, jsonPost, request } from '../../shared/api/http'
import { isImporting, type Book, type Job } from './types'

type BookPage = { items: Book[]; next_offset: number | null }
type Upload = { book: Book; reused: boolean }
type Ingest = { book: Pick<Book, 'id' | 'status'>; job: Job }

const bookPath = (bookId: string) => '/books/' + encodeURIComponent(bookId)

export async function listBooks(signal?: AbortSignal): Promise<Book[]> {
  const books = new Map<string, Book>()
  let offset: number | null = 0
  do {
    const page: BookPage = await request<BookPage>('/books?limit=100&offset=' + offset, { signal })
    for (const book of page.items) books.set(book.id, book)
    offset = page.next_offset
  } while (offset !== null)
  return [...books.values()]
}

export function getBook(bookId: string, signal?: AbortSignal) {
  return request<Book>(bookPath(bookId), { signal })
}

export function uploadBook(file: File, title: string, author: string, signal: AbortSignal) {
  const body = new FormData()
  body.set('file', file)
  if (title.trim()) body.set('title', title.trim())
  if (author.trim()) body.set('author', author.trim())
  return request<Upload>('/books', { method: 'POST', body, signal })
}

export function latestJob(bookId: string, signal?: AbortSignal) {
  return request<{ job: Job; book_status: string }>(bookPath(bookId) + '/jobs/latest', { signal })
}

export async function startImport(book: Book, signal: AbortSignal): Promise<Ingest> {
  try {
    return await request<Ingest>(bookPath(book.id) + '/ingest', {
      ...jsonPost({ mode: 'resume' }),
      signal,
    })
  } catch (error) {
    if (!(error instanceof ApiError) || (error.status !== 0 && error.status !== 409 && error.status < 500)) throw error
    try {
      const latest = await latestJob(book.id, signal)
      if (isImporting(latest.book_status) || latest.book_status === 'ready') {
        return { book: { id: book.id, status: latest.book_status }, job: latest.job }
      }
    } catch {
      // Preserve the submit error so the user can retry with the known book ID.
    }
    throw error
  }
}
