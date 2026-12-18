export type Chunk = {
  ord: number
  text: string
  heading_path: string[]
  page_start: number | null
  page_end: number | null
  char_start: number
  char_end: number
}

export type DocumentPage = {
  book_id: string
  document_revision: string
  chunks: Chunk[]
  next_start: number | null
}

export type BookCitation = Chunk & {
  source?: 'book'
  citation_id: string
  book_id: string
  location: 'page' | 'passage' | 'stale' | 'unavailable'
  document_revision?: string | null
}

export type WebCitation = {
  source: 'web'
  location: 'web'
  citation_id: string
  title: string
  url: string
  text: string
}

export type Citation = BookCitation | WebCitation

export type Turn = {
  turn_id: string
  question: string
  answer: string
  answer_format?: 'markdown'
  status: 'answered' | 'insufficient_evidence'
  citations: Citation[]
}

export type Session = {
  session_id: string
  book_id: string
  created_at: string
  title?: string | null
  archived_at?: string | null
  parent_session_id?: string
  fork_turn_id?: string
}

export type RunStatus = 'queued' | 'running' | 'completed' | 'failed' | 'timed_out' | 'cancelled'

export type Run = {
  run_id: string
  status: RunStatus
  cancel_requested_at: string | null
  result: Turn | null
  error_code: string | null
}

export type RunEvent = { run_id: string; sequence: number; type: string }

export type ReadingAnchor = Pick<DocumentPage, 'book_id' | 'document_revision'> & Pick<Chunk, 'ord'>

export type PendingQuestion = {
  session_id: string
  turn_id: string
  question: string
  key: string
  reading_anchor?: ReadingAnchor
  run_id?: string
}
