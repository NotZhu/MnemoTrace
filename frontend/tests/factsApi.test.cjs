const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const esbuild = require('esbuild')

const apiSource = esbuild.buildSync({
  stdin: {
    contents: "export { api, ApiError } from './lib/api'; export * from './store/auth'",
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
  vm.runInNewContext(apiSource, {
    module: mod,
    exports: mod.exports,
    require,
    Headers,
    URLSearchParams,
    AbortController,
    AbortSignal,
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

test('事实列表、原文溯源和删除遵循 /v1/spaces/{space_id} 契约', async () => {
  const s = setupApi()
  const factId = 'b'.repeat(32)
  const messageId = 'c'.repeat(32)
  const sessionId = 'd'.repeat(32)
  const iso = '2026-12-05T08:00:00Z'

  s.respond(async (url, init) => {
    const method = init.method ?? 'GET'
    if (method === 'GET' && url.startsWith(`/v1/spaces/${s.spaceId}/facts`)) {
      return Response.json({
        items: [{
          fact_id: factId,
          text: '喜欢 Python',
          kind: 'STATE', schedule: null,
          valid_at: { value: iso, precision: 'SECOND' },
          invalid_at: null,
          created_at: iso,
          expired_at: null,
          sensitive: false,
          source: 'extracted',
          source_message_ids: [messageId],
          relation: { subject_entity_id: 'e1', predicate: 'likes', object_entity_id: 'e2' },
          labels: ['technology'],
        }],
        next_cursor: 'cursor_2',
        evaluated_at: iso,
      })
    }
    if (method === 'GET' && url === `/v1/spaces/${s.spaceId}/messages/${messageId}`) {
      return Response.json({
        message_id: messageId,
        session_id: sessionId,
        role: 'user',
        content: '我平时用 Python 写服务。',
        sent_at: null,
        created_at: iso,
      })
    }
    if (method === 'DELETE' && url === `/v1/spaces/${s.spaceId}/facts/${factId}`) {
      return new Response(null, { status: 204 })
    }
    assert.fail(`Unexpected request: ${method} ${url}`)
  })

  const page = await s.api.facts({
    state: 'history',
    include_sensitive: false,
    labels: ['technology', 'food'],
    q: '  Python  ',
    limit: 40,
  })
  assert.equal(page.items.length, 1)
  assert.equal(page.next_cursor, 'cursor_2')
  assert.equal(
    s.requests[0].url,
    `/v1/spaces/${s.spaceId}/facts?state=history&include_sensitive=false&labels=technology&labels=food&q=Python&limit=40`,
  )

  const message = await s.api.message(messageId)
  assert.equal(message.content, '我平时用 Python 写服务。')
  assert.equal(s.requests[1].url, `/v1/spaces/${s.spaceId}/messages/${messageId}`)

  await s.api.deleteFact(factId)
  assert.equal(s.requests[2].method, 'DELETE')
  assert.equal(s.requests[2].url, `/v1/spaces/${s.spaceId}/facts/${factId}`)
  assert.equal(s.requests[2].body, undefined)
})

test('事实与消息接口校验资源 ID、游标格式与响应结构', async () => {
  const s = setupApi()
  s.respond(async () => assert.fail('不应发送非法 ID 请求'))
  await assert.rejects(s.api.message('not-a-resource-id'), { status: 422 })
  await assert.rejects(s.api.deleteFact('not-a-resource-id'), { status: 422 })

  s.respond(async () => Response.json({
    items: [],
    next_cursor: 'invalid cursor',
    evaluated_at: '2026-12-05T08:00:00Z',
  }))
  await assert.rejects(s.api.facts(), { status: 502 })

  s.respond(async () => Response.json({
    items: [{ fact_id: 'invalid', text: 'bad' }],
    next_cursor: null,
    evaluated_at: '2026-12-05T08:00:00Z',
  }))
  await assert.rejects(s.api.facts(), { status: 502 })
})
