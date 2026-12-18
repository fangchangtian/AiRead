import { useEffect, useState } from 'react'
import { getHistory, getSession } from '../readingApi'
import type { Session, Turn } from '../types'

type History = { turns: Turn[]; ready: boolean; session?: Session; error?: unknown }

export function useReadingSession(bookId: string, sessionId: string | null, revision: number) {
  const [history, setHistory] = useState<History>({ turns: [], ready: !sessionId })
  useEffect(() => {
    if (!sessionId) return
    const controller = new AbortController()
    const { signal } = controller
    const id = sessionId
    async function load() {
      try {
        const session = await getSession(id, signal)
        if (session.book_id !== bookId) throw new Error('此会话属于另一本书，请重新选择会话。')
        const turns = await getHistory(id, signal)
        if (!signal.aborted) setHistory({ turns, session, ready: true })
      } catch (error) {
        if (!signal.aborted) setHistory(current => ({ ...current, ready: false, error }))
      }
    }
    void load()
    return () => controller.abort()
  }, [bookId, sessionId, revision])
  return history
}
