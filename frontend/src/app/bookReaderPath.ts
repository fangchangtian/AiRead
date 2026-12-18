export function bookReaderPath(bookId: string) {
  return '/books/' + encodeURIComponent(bookId) + '/read'
}
