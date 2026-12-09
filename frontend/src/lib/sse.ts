export interface SseFrame {
  event: string
  data: string
}

/** 逐帧解析 text/event-stream 响应体。 */
export async function* readSseEvents(
  body: ReadableStream<Uint8Array>,
): AsyncGenerator<SseFrame> {
  const reader = body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let skipLf = false
  let reachedEof = false
  let event = ''
  let dataLines: string[] = []

  try {
    while (true) {
      const { done, value } = await reader.read()
      reachedEof = done
      const text = decoder.decode(value, { stream: !done })
      let start = skipLf && text.startsWith('\n') ? 1 : 0
      if (text) skipLf = text.endsWith('\r')
      for (const match of text.matchAll(/\r\n?|\n/g)) {
        const end = match.index
        if (end < start) continue
        const line = buffer + text.slice(start, end)
        buffer = ''
        start = end + match[0].length
        if (line === '') {
          if (dataLines.length > 0) yield { event: event || 'message', data: dataLines.join('\n') }
          event = ''
          dataLines = []
          continue
        }
        const colon = line.indexOf(':')
        const field = colon === -1 ? line : line.slice(0, colon)
        const raw = colon === -1 ? '' : line.slice(colon + 1)
        const fieldValue = raw.startsWith(' ') ? raw.slice(1) : raw
        if (field === 'event') event = fieldValue
        if (field === 'data') dataLines.push(fieldValue)
      }
      if (done) return
      buffer += text.slice(start)
    }
  } finally {
    if (!reachedEof) await reader.cancel().catch(() => {})
    reader.releaseLock()
  }
}
