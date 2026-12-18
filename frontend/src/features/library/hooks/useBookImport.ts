import { useEffect, useRef, useState } from 'react'
import { latestJob, startImport, uploadBook } from '../booksApi'
import { isImporting, type Book, type Job } from '../types'

export function useBookImport(books: Book[], updateBook: (book: Book) => void) {
  const [jobs, setJobs] = useState<Record<string, Job>>({})
  const [pollError, setPollError] = useState(false)
  const [busy, setBusy] = useState<string[]>([])
  const actions = useRef(new Map<string, AbortController>())
  const latest = useRef({ books, updateBook })
  latest.current = { books, updateBook }

  useEffect(() => () => {
    for (const action of actions.current.values()) action.abort()
    actions.current.clear()
  }, [])

  const active = JSON.stringify(books.filter(book => isImporting(book.status)).map(book => book.id))
  useEffect(() => {
    const ids: string[] = JSON.parse(active)
    if (!ids.length) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    async function poll() {
      const results = await Promise.allSettled(ids.map(id => latestJob(id, controller.signal)))
      if (controller.signal.aborted) return
      const failed = results.some(result => result.status === 'rejected')
      setPollError(failed)
      results.forEach((result, index) => {
        if (result.status !== 'fulfilled') return
        const id = ids[index]
        const current = latest.current.books.find(book => book.id === id)
        const { job, book_status } = result.value
        setJobs(previous => ({ ...previous, [id]: job }))
        if (current && current.status !== book_status) {
          latest.current.updateBook({ ...current, status: book_status, ingest_error: job.error })
        }
      })
      timer = setTimeout(poll, failed ? 4000 : 1600)
    }
    void poll()
    return () => {
      controller.abort()
      clearTimeout(timer)
    }
  }, [active])

  async function run<T>(id: string, task: (signal: AbortSignal) => Promise<T>) {
    if (actions.current.has(id)) return
    const controller = new AbortController()
    actions.current.set(id, controller)
    setBusy(current => [...current, id])
    try {
      return await task(controller.signal)
    } finally {
      actions.current.delete(id)
      if (!controller.signal.aborted) setBusy(current => current.filter(value => value !== id))
    }
  }

  async function ingest(book: Book, signal: AbortSignal) {
    const result = await startImport(book, signal)
    if (signal.aborted) return
    setJobs(previous => ({ ...previous, [book.id]: result.job }))
    updateBook({ ...book, status: result.book.status, ingest_error: result.job.error })
  }

  return {
    jobs,
    pollError: Boolean(active !== '[]' && pollError),
    busy,
    importFile: (file: File, title: string, author: string) => run('upload', async signal => {
      const { book } = await uploadBook(file, title, author, signal)
      if (signal.aborted) return
      updateBook(book)
      if (book.status === 'uploaded' || book.status === 'failed') await ingest(book, signal)
    }),
    retry: (book: Book) => run(book.id, signal => ingest(book, signal)),
    cancelUpload: () => {
      actions.current.get('upload')?.abort()
      setBusy(current => current.filter(value => value !== 'upload'))
    },
  }
}
