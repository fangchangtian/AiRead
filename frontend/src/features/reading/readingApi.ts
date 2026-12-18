import { jsonPost, request, requestText } from '../../shared/api/http'
import type { DocumentPage, Session, Turn } from './types'

export const documentPageSize = 36
const bookPath = (id: string) => '/books/' + encodeURIComponent(id)
const sessionPath = (id: string) => '/reading-sessions/' + encodeURIComponent(id)

export function readDocument(bookId: string, start: number, signal?: AbortSignal) {
  return request<DocumentPage>(
    bookPath(bookId) + '/document?start=' + start + '&limit=' + documentPageSize, { signal },
  )
}

export function readParsedText(bookId: string, signal?: AbortSignal) {
  return requestText(bookPath(bookId) + '/parsed-text', signal)
}

export function getHistory(sessionId: string, signal?: AbortSignal) {
  return request<Turn[]>(sessionPath(sessionId) + '/turns', { signal })
}

export function getSession(sessionId: string, signal?: AbortSignal) {
  return request<Session>(sessionPath(sessionId), { signal })
}

export function createSession(bookId: string, signal?: AbortSignal) {
  return request<Session>(bookPath(bookId) + '/reading-sessions', { method: 'POST', signal })
}

export function createBranch(sessionId: string, turnId: string, key: string, signal?: AbortSignal) {
  return request<Session>(sessionPath(sessionId) + '/branches', {
    ...jsonPost({ fork_turn_id: turnId }, { 'Idempotency-Key': key }), signal,
  })
}

export function listSessions(bookId: string, offset = 0, signal?: AbortSignal, archived = false) {
  return request<{ items: Session[]; next_offset: number | null }>(
    bookPath(bookId) + '/reading-sessions?offset=' + offset + (archived ? '&archived=true' : ''), { signal },
  )
}

export function updateSession(sessionId: string, changes: { title: string } | { archived: boolean }) {
  return request<Session>(sessionPath(sessionId), { ...jsonPost(changes), method: 'PATCH' })
}
