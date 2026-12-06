const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const esbuild = require('esbuild')

// 实际 API 与登录 store 共用一个 bundle；只替换网络和浏览器下载边界。
const source = esbuild.buildSync({
  stdin: {
    contents: "export { api, ApiError, StaleSessionError } from './lib/api'; export * from './store/auth'",
    resolveDir: path.resolve(__dirname, '../src'), loader: 'ts',
  },
  bundle: true, platform: 'node', format: 'cjs', write: false, external: ['react'],
  define: { 'import.meta.env.VITE_API_BASE': '""' },
}).outputFiles[0].text

function deferred() {
  let resolve, reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

function setup(options = {}) {
  let handler
  const calls = { requests: [], urls: [], clicks: [], removed: 0, revoked: [] }
  const moduleData = { exports: {} }
  vm.runInNewContext(source, {
    module: moduleData, exports: moduleData.exports, require, Headers, URLSearchParams, AbortController, AbortSignal,
    fetch: (url, init) => { calls.requests.push({ url, init }); return handler(url, init) },
    URL: {
      createObjectURL(blob) { calls.urls.push(blob); options.onCreate?.(); return 'blob:synthetic' },
      revokeObjectURL(url) { calls.revoked.push(url) },
    },
    document: {
      body: { appendChild() { options.onAppend?.() } },
      createElement() {
        options.onElement?.()
        return {
          click() { options.onClick?.(); calls.clicks.push(this.download) },
          remove() { calls.removed++ },
        }
      },
    },
  })
  return {
    ...moduleData.exports, calls,
    respond: next => { handler = next },
    login: key => {
      moduleData.exports.useAuth.getState().login(key, 'synthetic-space')
    },
    logout: () => moduleData.exports.useAuth.getState().logout(),
  }
}

test('string and message array use the same remember endpoint', async () => {
  const s = setup()
  s.login('synthetic-A')
  s.respond(async () => new Response(JSON.stringify({ ok: true })))
  const messages = [{ message_id: 'm1', role: 'user', content: 'Synthetic source', event_time: 0 }]
  await s.api.remember('Synthetic source', { session_id: 's', message_id: 'm1', event_time: 0 })
  await s.api.remember(messages, { session_id: 's' })
  const [text, batch] = s.calls.requests.map(({ init }) => JSON.parse(init.body))
  assert.deepEqual(text, batch)
  assert.deepEqual(batch.messages, messages)
  assert.equal(batch.session_id, 's')
})

test('login and logout atomically publish a new in-memory session, including invalid and same-key login', () => {
  const s = setup(), observed = []
  assert.equal(s.currentSession().epoch, 0)
  s.useAuth.subscribe(state => observed.push({ key: state.apiKey, spaceId: state.spaceId, epoch: state.epoch }))
  s.useAuth.getState().login('synthetic-A', 'a'.repeat(32))
  const first = s.currentSession()
  s.useAuth.getState().login('synthetic-A', 'b'.repeat(32))
  assert.equal(s.isCurrentSession(first), false)
  s.useAuth.getState().login('invalid\nkey', 'a'.repeat(32))
  s.logout()
  s.logout()
  assert.deepEqual(observed, [
    { key: 'synthetic-A', spaceId: 'a'.repeat(32), epoch: 1 },
    { key: 'synthetic-A', spaceId: 'b'.repeat(32), epoch: 2 },
    { key: null, spaceId: null, epoch: 3 }, { key: null, spaceId: null, epoch: 4 }, { key: null, spaceId: null, epoch: 5 },
  ])
  assert.equal(first.key, 'synthetic-A')
  assert.equal(first.epoch, 1)
})

for (const method of ['memories', 'sessions']) {
  for (const outcome of [200, 401, 500, 'network-error']) {
    test(`${method}: old ${outcome} response after same-key relogin is stale and cannot log out`, async () => {
      const s = setup(), pendingResponse = deferred()
      s.login('synthetic-A')
      if (method === 'sessions') s.useAuth.getState().selectSpace('a'.repeat(32))
      s.respond(() => pendingResponse.promise)
      const pending = s.api[method]()
      s.logout()
      s.login('synthetic-A')
      const current = s.currentSession()
      if (outcome === 'network-error') pendingResponse.reject(new TypeError('synthetic network failure'))
      else pendingResponse.resolve({ ok: outcome === 200, status: outcome,
        json: async () => ({ detail: 'synthetic old error' }), blob: async () => new Blob(['synthetic']) })
      await assert.rejects(pending, error => error instanceof s.StaleSessionError && error.status === 409)
      assert.equal(s.isCurrentSession(current), true)
      assert.equal(s.calls.clicks.length, 0)
    })
  }
}

test('会话列表和原文请求使用空间级路径及服务器游标', async () => {
  const s = setup()
  const space = 'a'.repeat(32), session = 'b'.repeat(32), message = 'c'.repeat(32)
  const createdAt = '2026-12-05T03:12:00Z'
  s.login('synthetic-A')
  s.useAuth.getState().selectSpace(space)
  s.respond(async () => Response.json({ items: [{ session_id: session, created_at: createdAt }], next_cursor: 'page_2' }))
  const list = await s.api.sessions({ limit: 30 })
  assert.equal(list.items[0].session_id, session)
  await s.api.sessions({ cursor: list.next_cursor, limit: 30 }).then(
    () => assert.fail('重复游标应被拒绝'),
    error => assert.equal(error.status, 502),
  )
  s.respond(async () => Response.json({ items: [
    { message_id: message, session_id: session, role: 'user', content: '合成原文', recorded_at: createdAt },
  ], next_cursor: null }))
  const messages = await s.api.sessionMessages(session, { cursor: 'message_page_2', limit: 30 })
  assert.equal(messages.items[0].content, '合成原文')
  assert.deepEqual(s.calls.requests.map(({ url }) => url), [
    `/v1/spaces/${space}/sessions?limit=30`,
    `/v1/spaces/${space}/sessions?cursor=page_2&limit=30`,
    `/v1/spaces/${space}/sessions/${session}/messages?cursor=message_page_2&limit=30`,
  ])
  assert.ok(s.calls.requests.every(({ init }) => init.headers.get('Authorization') === 'Bearer synthetic-A'))
  await assert.rejects(s.api.sessionMessages('invalid/path'), { status: 422 })
  assert.equal(s.calls.requests.length, 3)
  await assert.rejects(s.api.sessionMessages('d'.repeat(32)), { status: 502 })
})

test('切换空间取消旧会话原文请求，迟到响应无法返回', async () => {
  const s = setup(), response = deferred()
  s.login('synthetic-A')
  s.useAuth.getState().selectSpace('a'.repeat(32))
  s.respond(() => response.promise)
  const pending = s.api.sessionMessages('b'.repeat(32))
  s.useAuth.getState().selectSpace('c'.repeat(32))
  assert.equal(s.calls.requests[0].init.signal.aborted, true)
  response.resolve(Response.json({ items: [], next_cursor: null }))
  await assert.rejects(pending, s.StaleSessionError)
})

for (const outcome of ['json', 'json-error', 'error-detail', 'error-detail-rejection']) {
  test(`JSON body ${outcome} cannot cross a same-key login`, async () => {
    const s = setup(), body = deferred(), entered = deferred()
    s.login('synthetic-A')
    const status = outcome.startsWith('error-detail') ? 500 : 200
    s.respond(async () => ({ ok: status === 200, status, json: () => { entered.resolve(); return body.promise } }))
    const pending = s.api.memories()
    await entered.promise
    s.login('synthetic-A')
    if (outcome === 'json-error' || outcome === 'error-detail-rejection') body.reject(new Error('synthetic body failure'))
    else body.resolve({ detail: 'synthetic old content' })
    await assert.rejects(pending, error => error instanceof s.StaleSessionError)
  })
}

for (const stage of ['response', 'body']) {
  test(`public health ${stage} remains valid across login, logout and relogin`, async () => {
    const s = setup(), paused = deferred(), entered = deferred()
    const response = { ok: true, status: 200, json: async () => {
      if (stage === 'body') { entered.resolve(); await paused.promise }
      return { status: 'ready' }
    } }
    s.respond(async () => {
      if (stage === 'response') { entered.resolve(); await paused.promise }
      return response
    })
    const pending = s.api.health()
    await entered.promise
    s.login('synthetic-A'); s.logout(); s.login('synthetic-A'); s.login('synthetic-B')
    paused.resolve()
    assert.equal((await pending).status, 'ready')
    assert.equal(s.currentKey(), 'synthetic-B')
  })
}

test('old public health 401 cannot log out a newer same-key login', async () => {
  const s = setup(), response = deferred()
  s.login('synthetic-A')
  s.respond(() => response.promise)
  const pending = s.api.health()
  s.login('synthetic-A')
  response.resolve({ ok: false, status: 401 })
  await assert.rejects(pending, error => error.status === 401)
  assert.equal(s.currentKey(), 'synthetic-A')
})

test('current JSON 401 logs out once and keeps the unauthorized error contract', async () => {
  const s = setup()
  s.login('synthetic-A')
  const epoch = s.currentSession().epoch
  s.respond(async () => ({ ok: false, status: 401 }))
  await assert.rejects(s.api.memories(), error => error.status === 401 && !(error instanceof s.StaleSessionError))
  assert.equal(s.currentKey(), null)
  assert.equal(s.currentSession().epoch, epoch + 1)
})

test('current JSON errors retain server details, invalid JSON fallback and network errors', async () => {
  const s = setup()
  s.login('synthetic-A')
  s.respond(async () => ({ ok: false, status: 422, json: async () => ({ detail: 'synthetic detail' }) }))
  await assert.rejects(s.api.memories(), error => error.status === 422 && error.message === 'synthetic detail')
  s.respond(async () => ({ ok: false, status: 500, json: async () => { throw new Error('not JSON') } }))
  await assert.rejects(s.api.memories(), error => error.status === 500)
  const failure = new TypeError('synthetic offline')
  s.respond(async () => { throw failure })
  await assert.rejects(s.api.memories(), error => error === failure)
  s.respond(async () => ({ ok: true, status: 204 }))
  assert.equal(await s.api.memories(), undefined)
})

test('memory browse forwards cancellation and the complete browsing context to fetch', async () => {
  const s = setup(), controller = new AbortController()
  s.login('synthetic-A')
  s.respond(async () => ({ ok: true, status: 200, json: async () => ({ data_revision: 'synthetic-v1', evaluated_at: 1000 }) }))
  const result = await s.api.memories({ outcome_kind: 'lesson', expected_revision: 'synthetic-v1', evaluated_at: 1000 }, { signal: controller.signal })
  assert.equal(s.calls.requests[0].init.signal.aborted, false)
  controller.abort()
  assert.equal(s.calls.requests[0].init.signal.aborted, true)
  const url = s.calls.requests[0].url
  assert.ok(url.includes('outcome_kind=lesson') && url.includes('expected_revision=synthetic-v1') && url.includes('evaluated_at=1000'))
  assert.equal(result.evaluated_at, 1000)
})

test('switching space with the same key aborts the old scoped request', async () => {
  const s = setup()
  s.login('synthetic-A')
  const response = deferred()
  s.respond(() => response.promise)
  const pending = s.api.memories()
  assert.match(s.calls.requests[0].url, /space_id=synthetic-space/)
  s.useAuth.getState().selectSpace('synthetic-other')
  assert.equal(s.calls.requests[0].init.signal.aborted, true)
  response.resolve({ok: true, json: async () => ({facts: []})})
  await assert.rejects(pending, s.StaleSessionError)
})
