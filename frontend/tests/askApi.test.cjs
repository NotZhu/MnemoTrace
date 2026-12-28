const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const esbuild = require('esbuild')

const bundleSource = esbuild.buildSync({
  stdin: {
    contents: "export { api, ApiError } from './lib/api'; export { readSseEvents } from './lib/sse'; export * from './store/auth'",
    resolveDir: path.resolve(__dirname, '../src'),
    loader: 'ts',
  },
  bundle: true,
  platform: 'node',
  format: 'cjs',
  write: false,
  external: ['react'],
  define: { 'import.meta.env.VITE_API_BASE': '""' },
}).outputFiles[0].text

function setupApi() {
  let handler
  const requests = []
  const mod = { exports: {} }
  vm.runInNewContext(bundleSource, {
    module: mod,
    exports: mod.exports,
    require,
    Headers,
    URLSearchParams,
    AbortController,
    AbortSignal,
    TextDecoder,
    ReadableStream,
    Uint8Array,
    fetch: (url, init) => {
      requests.push({
        url,
        method: init.method ?? 'GET',
        body: init.body,
        headers: new Headers(init.headers),
      })
      return handler(url, init)
    },
  })
  const spaceId = 'a'.repeat(32)
  mod.exports.useAuth.getState().setSession({
    console_session_id: 'a'.repeat(32),
    owner_id: 'synthetic-owner',
    default_space_id: spaceId,
  })
  return {
    ...mod.exports,
    spaceId,
    requests,
    respond(fn) { handler = fn },
  }
}

test('readSseEvents 正确处理跨 chunk 拆行与注释帧', async () => {
  const s = setupApi()
  const encoder = new TextEncoder()
  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(encoder.encode(': ping\n\nevent: delta\nda'))
      controller.enqueue(encoder.encode('ta: {"text":"你"}\n\nevent: done\r\ndata: {"answer_status":"answered"}\r\n\r\n'))
      controller.close()
    },
  })
  const frames = []
  for await (const frame of s.readSseEvents(stream)) frames.push(frame)
  assert.deepEqual(JSON.parse(JSON.stringify(frames)), [
    { event: 'delta', data: '{"text":"你"}' },
    { event: 'done', data: '{"answer_status":"answered"}' },
  ])
})

test('api.recall 与 api.answerStream 遵循 /v1/spaces/{space_id} 契约并校验响应', async () => {
  const s = setupApi()
  const factId = 'b'.repeat(32)
  const messageId = 'c'.repeat(32)
  const iso = '2026-12-05T08:00:00Z'
  const evidencePayload = {
    evidence: [{
      fact_id: factId,
      text: '喜欢喝美式咖啡',
      kind: 'STATE', schedule: null,
      valid_at: { value: iso, precision: 'SECOND' },
      invalid_at: null,
      source_message_ids: [messageId],
      relation: null,
    }],
    degraded_reasons: ['reranker_timeout', 'date_parser_unavailable'],
    rerank_applied: false,
    source_messages: [{
      message_id: messageId, session_id: 'd'.repeat(32), role: 'user',
      content: '我喜欢美式咖啡', created_at: iso, sent_at: null,
    }],
    source_messages_truncated: false,
    truncated: false,
  }

  s.respond(async (url, init) => {
    if (url === `/v1/spaces/${s.spaceId}/recall`) {
      return Response.json(evidencePayload)
    }
    if (url === `/v1/spaces/${s.spaceId}/answer`) {
      const encoder = new TextEncoder()
      const stream = new ReadableStream({
        start(controller) {
          controller.enqueue(encoder.encode(`event: evidence\ndata: ${JSON.stringify(evidencePayload)}\n\n`))
          controller.enqueue(encoder.encode('event: delta\ndata: {"text":"你喜欢"}\n\n'))
          controller.enqueue(encoder.encode('event: delta\ndata: {"text":"美式咖啡。"}\n\n'))
          controller.enqueue(encoder.encode('event: done\ndata: {"answer_status":"answered"}\n\n'))
          controller.close()
        },
      })
      return new Response(stream, {
        status: 200,
        headers: { 'content-type': 'text/event-stream; charset=utf-8' },
      })
    }
    assert.fail(`Unexpected request: ${init.method} ${url}`)
  })

  const recalled = await s.api.recall({ query: '咖啡', top_k: 5, track_usage: false, include_source_messages: true })
  assert.equal(recalled.evidence.length, 1)
  assert.equal(s.requests[0].url, `/v1/spaces/${s.spaceId}/recall`)
  assert.deepEqual(JSON.parse(s.requests[0].body), { query: '咖啡', top_k: 5, track_usage: false, include_source_messages: true })

  let gotEvidence = null
  let gotAnswer = ''
  let gotStatus = null
  await s.api.answerStream(
    { query: '我喜欢喝什么？', top_k: 10, track_usage: false, include_source_messages: true },
    {
      onEvidence(res) { gotEvidence = res },
      onDelta(text) { gotAnswer += text },
      onDone(status) { gotStatus = status },
    },
  )
  assert.equal(s.requests[1].url, `/v1/spaces/${s.spaceId}/answer`)
  assert.equal(s.requests[1].headers.get('Accept'), 'text/event-stream')
  assert.deepEqual(JSON.parse(JSON.stringify(gotEvidence)), evidencePayload)
  assert.equal(gotAnswer, '你喜欢美式咖啡。')
  assert.equal(gotStatus, 'answered')
})

test('api.answerStream 对前置 Problem 错误和残缺流抛出 ApiError', async () => {
  const s = setupApi()
  s.respond(async () => new Response(
    JSON.stringify({ code: 'embedding_not_configured', detail: '服务未配置查询嵌入。' }),
    { status: 503, headers: { 'content-type': 'application/problem+json' } },
  ))
  await assert.rejects(
    s.api.answerStream(
      { query: '测试' },
      { onEvidence() {}, onDelta() {}, onDone() {} },
    ),
    (err) => err instanceof s.ApiError && err.status === 503 && err.detail?.code === 'embedding_not_configured',
  )

  s.respond(async () => new Response(
    new ReadableStream({
      start(controller) {
        controller.enqueue(new TextEncoder().encode('event: delta\ndata: {"text":"缺少 evidence 和 done"}\n\n'))
        controller.close()
      },
    }),
    { status: 200, headers: { 'content-type': 'text/event-stream' } },
  ))
  await assert.rejects(
    s.api.answerStream(
      { query: '测试' },
      { onEvidence() {}, onDelta() {}, onDone() {} },
    ),
    (err) => err instanceof s.ApiError && err.status === 502,
  )
})

const EVIDENCE_FRAME = 'event: evidence\ndata: {"evidence":[],"degraded_reasons":[],"rerank_applied":false,"truncated":false,"source_messages":null,"source_messages_truncated":false}\n\n'
const DONE_FRAME = 'event: done\ndata: {"answer_status":"no_evidence"}\n\n'

test('api.answerStream 拒绝缺少终态、末帧未闭合或证据顺序错误的响应', async (t) => {
  const cases = {
    缺少终态: EVIDENCE_FRAME + 'event: delta\ndata: {"text":"部分回答"}\n\n',
    末帧未闭合: EVIDENCE_FRAME + DONE_FRAME.slice(0, -1),
    终态早于证据: DONE_FRAME + EVIDENCE_FRAME,
    证据重复: EVIDENCE_FRAME.repeat(2) + DONE_FRAME,
  }
  for (const [name, body] of Object.entries(cases)) {
    await t.test(name, async () => {
      const s = setupApi()
      s.respond(async () => new Response(body, { headers: { 'content-type': 'text/event-stream' } }))
      await assert.rejects(s.api.answerStream(
        { query: '测试' },
        { onEvidence() {}, onDelta() {}, onDone() { assert.fail('收到了无效终态') } },
      ), err => err instanceof s.ApiError && err.status === 502)
    })
  }
})

test('api.answerStream 收到完整终态即结束并取消仍打开的响应体', async () => {
  const s = setupApi()
  let cancelled = false
  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(new TextEncoder().encode((EVIDENCE_FRAME + DONE_FRAME).replaceAll('\n', '\r')))
    },
    cancel() { cancelled = true },
  })
  s.respond(async () => new Response(stream, { headers: { 'content-type': 'text/event-stream' } }))
  const statuses = []
  await s.api.answerStream(
    { query: '测试' },
    { onEvidence() {}, onDelta() {}, onDone(status) { statuses.push(status) } },
  )
  assert.deepEqual(statuses, ['no_evidence'])
  assert.equal(cancelled, true)
  assert.equal(stream.locked, false)
})

test('api.recall 拒绝旧版、空值和未知降级原因', async () => {
  const s = setupApi()
  for (const fields of [{ degraded_reason: null }, { degraded_reasons: null }, { degraded_reasons: ['unknown'] }]) {
    s.respond(async () => Response.json({
      evidence: [], rerank_applied: false, truncated: false, source_messages: null,
      source_messages_truncated: false, ...fields,
    }))
    await assert.rejects(s.api.recall({ query: '今天' }), err => err instanceof s.ApiError && err.status === 502)
  }
})
