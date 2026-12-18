export type ServerEvent = { id: string; data: string }

export async function readSse(
  stream: ReadableStream<Uint8Array>,
  onEvent: (event: ServerEvent) => boolean | void,
): Promise<void> {
  const reader = stream.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let id = ''
  let data: string[] = []

  function line(value: string): boolean {
    if (!value) {
      const event = data.length ? { id, data: data.join('\n') } : null
      data = []
      return event ? onEvent(event) !== false : true
    }
    const colon = value.indexOf(':')
    const field = colon === -1 ? value : value.slice(0, colon)
    const content = colon === -1 ? '' : value.slice(colon + 1).replace(/^ /, '')
    if (field === 'id' && !content.includes('\0')) id = content
    if (field === 'data') data.push(content)
    return true
  }

  try {
    for (;;) {
      const next = await reader.read()
      buffer += decoder.decode(next.value, { stream: !next.done })
      let boundary = buffer.search(/[\r\n]/)
      while (boundary !== -1) {
        const delimiter = buffer[boundary]
        if (delimiter === '\r' && boundary === buffer.length - 1 && !next.done) break
        const crlf = delimiter === '\r' && buffer[boundary + 1] === '\n'
        if (!line(buffer.slice(0, boundary))) return
        buffer = buffer.slice(boundary + (crlf ? 2 : 1))
        boundary = buffer.search(/[\r\n]/)
      }
      if (next.done) return
    }
  } finally {
    await reader.cancel().catch(() => undefined)
    reader.releaseLock()
  }
}
