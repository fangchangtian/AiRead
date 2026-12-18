export type Book = {
  id: string
  title: string
  author: string | null
  status: string
  file: { name: string; size: number; mime: string }
  ingest_error: { code?: string; message?: string } | null
  created_at: string | null
}

export type Job = {
  id: string
  stage: string
  progress: number
  error: { code: string; message: string } | null
  finished_at: string | null
}

export function isImporting(status: string) {
  return status === 'parsing' || status === 'indexing'
}
