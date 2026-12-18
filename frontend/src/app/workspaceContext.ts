import { useOutletContext } from 'react-router-dom'
import type { useBookImport } from '../features/library/hooks/useBookImport'
import type { Book } from '../features/library/types'
import type { Session } from '../features/reading/types'

export type Workspace = {
  books: Book[]
  loading: boolean
  error: unknown
  refresh: () => Promise<void>
  imports: ReturnType<typeof useBookImport>
  recordSession: (session: Session) => void
}

export function useWorkspace() {
  return useOutletContext<Workspace>()
}
