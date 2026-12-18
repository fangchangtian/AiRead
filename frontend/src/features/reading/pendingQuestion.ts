import type { PendingQuestion, ReadingAnchor } from './types'

const keyFor = (session: string) => 'ai-read:pending:' + session

export function newQuestion(session_id: string, question: string, reading_anchor?: ReadingAnchor): PendingQuestion {
  return { session_id, question, turn_id: crypto.randomUUID(), key: crypto.randomUUID(), reading_anchor }
}

export function getPending(session: string): PendingQuestion | null {
  try {
    const value = sessionStorage.getItem(keyFor(session))
    return value ? JSON.parse(value) as PendingQuestion : null
  } catch {
    return null
  }
}

export function savePending(value: PendingQuestion) {
  try {
    sessionStorage.setItem(keyFor(value.session_id), JSON.stringify(value))
  } catch {
    // The in-memory request can still finish when browser storage is unavailable.
  }
}

export function clearPending(session: string) {
  try {
    sessionStorage.removeItem(keyFor(session))
  } catch {
    // No persisted request can be removed when browser storage is unavailable.
  }
}
