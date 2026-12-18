import { createBrowserRouter, Link, Navigate, useParams } from 'react-router-dom'
import { AppShell } from './AppShell'
import { LibraryPage } from '../features/library/LibraryPage'
import { ReadingPage } from '../features/reading/ReadingPage'

function ReadingRoute() {
  const { bookId } = useParams()
  return bookId ? <ReadingPage key={bookId} bookId={bookId} /> : <Navigate to="/books" replace />
}

export const router = createBrowserRouter([
  {
    element: <AppShell />,
    children: [
      { index: true, element: <Navigate to="/books" replace /> },
      { path: 'books', element: <LibraryPage /> },
      { path: 'books/:bookId/read', element: <ReadingRoute /> },
      { path: '*', element: <section className="page-width"><h1>页面不存在</h1><Link to="/books">返回书架</Link></section> },
    ],
  },
])
