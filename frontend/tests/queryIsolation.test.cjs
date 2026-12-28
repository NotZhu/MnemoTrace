const assert = require('node:assert/strict')
const test = require('node:test')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const esbuild = require('esbuild')
const React = require('react')
const reactQuery = require('@tanstack/react-query')

// 走真实入口、鉴权 store、API 客户端与 QueryClient，仅替换浏览器挂载和网络。
const source = esbuild.buildSync({
  stdin: {
    contents: fs.readFileSync(path.resolve(__dirname, '../src/main.tsx'), 'utf8') + `
      export { queryClient }
      export { useAuth } from './store/auth'
      export { useQueryErrors } from './store/queryErrors'
      export { api } from './lib/api'
      export { StaleSessionError } from './lib/api'
      export { useFacts, useFactSources, useDeleteFact, useCurrentSpace, useUpdateSpace } from './hooks/queries'
      export { GlobalErrorBanner } from './components/GlobalErrorBanner'
    `,
    resolveDir: path.resolve(__dirname, '../src'), loader: 'tsx',
  },
  bundle: true, platform: 'node', format: 'cjs', write: false, jsx: 'automatic',
  external: ['react', 'react/jsx-runtime', 'react-dom/client', 'react-router-dom', '@tanstack/react-query', './App', './ui'],
  loader: { '.css': 'empty' },
  define: { 'import.meta.env.VITE_API_BASE': '""', 'import.meta.env.BASE_URL': '"/ui/"' },
}).outputFiles[0].text

const spaceA = 'a'.repeat(32), spaceB = 'b'.repeat(32)
const keyFor = space => ['memories', space, {}]
const response = data => ({ ok: true, status: 200, json: async () => data })
const profileResponse = data => response({
  profile: null, updated_at: null, refresh_status: 'idle', next_retry_at: null, refresh_error: null, ...data,
})
const turn = () => new Promise(resolve => setImmediate(resolve))
const resourceId = value => value.toString(16).padStart(32, '0')
const sourceMessage = messageId => response({
  message_id: messageId, session_id: 'e'.repeat(32), role: 'user', content: 'Synthetic source',
  sent_at: null, created_at: '2026-12-05T08:00:00Z',
})

function setup(savedErrors = null, hooks = {}, browser = {}) {
  const storage = () => {
    const data = new Map()
    return { getItem: key => data.get(key) ?? null, setItem: (key, value) => data.set(key, value), removeItem: key => data.delete(key), values: () => [...data.values()] }
  }
  const localStorage = storage(), sessionStorage = storage()
  if (savedErrors !== null) sessionStorage.setItem('mnemotrace.query-errors', savedErrors)
  const requests = []
  let runtime, observedQuery, handler = async () => { throw new TypeError('synthetic network failure') }
  const moduleData = { exports: {} }
  vm.runInNewContext(source, {
    module: moduleData, exports: moduleData.exports, Headers, URLSearchParams, AbortController, AbortSignal,
    setTimeout, clearTimeout, console, localStorage,
    window: { localStorage, sessionStorage, ...browser }, document: { getElementById: () => ({}) },
    require(name) {
      if (name === 'react') return {
        ...React,
        useSyncExternalStore: (_subscribe, snapshot) => snapshot(),
        useCallback: callback => callback,
        useRef: current => ({ current }),
        useDebugValue() {},
        ...hooks,
      }
      if (name === '@tanstack/react-query') return {
        ...reactQuery,
        useQueryClient: () => runtime.queryClient,
        useIsMutating: filters => runtime.queryClient.isMutating(filters),
        useMutation: options => {
          if (options.mutationKey?.[0] !== 'update-space') return options
          const observer = new reactQuery.MutationObserver(runtime.queryClient, options)
          return { mutateAsync: observer.mutate }
        },
        useQuery: options => {
          if (!observedQuery) return options
          observedQuery.setOptions(options)
          return { ...options, ...observedQuery.getCurrentResult() }
        },
        useInfiniteQuery: options => ({ options, data: runtime.queryClient.getQueryData(options.queryKey) }),
      }
      if (name === 'react-dom/client') return { createRoot: () => ({ render() {} }) }
      if (name === 'react-router-dom') return { BrowserRouter() {} }
      if (name === './App') return () => null
      if (name === './ui') return { ErrorBanner() {} }
      return require(name)
    },
    fetch: async (url, init) => {
      const request = { url, method: init.method ?? 'GET', signal: init.signal, sessionId: new Headers(init.headers).get('X-MnemoTrace-Console-Session') }
      requests.push(request)
      return handler(request)
    },
  })
  runtime = moduleData.exports
  return {
    ...runtime, requests, localStorage, sessionStorage,
    respond: next => { handler = next },
    observe: observer => { observedQuery = observer },
    login: space => runtime.useAuth.getState().setSession({
      console_session_id: space, owner_id: space, default_space_id: space,
    }),
    query: space => runtime.queryClient.fetchQuery({ queryKey: keyFor(space), queryFn: () => runtime.api.profile(), retry: false }),
    retry: () => runtime.GlobalErrorBanner().props.children.props.action.props.onClick(),
    cleanup: () => runtime.queryClient.clear(),
  }
}

test('空间设置在一次提交期间拒绝重复请求，失败后核对持久状态', async t => {
  for (const committed of [false, true]) {
    await t.test(committed ? '响应丢失但服务端已保存' : '服务端明确拒绝保存', async () => {
      const s = setup()
      s.login(spaceA)
      const key = ['space', spaceA]
      const original = {
        timezone: 'UTC', space_id: spaceA, name: '合成空间', created_at: '2026-12-05T08:00:00Z',
        memory_decay: false, profile_auto_refresh: false, session_summary_enabled: false,
      }
      const persisted = { ...original, memory_decay: committed }
      s.queryClient.setQueryData(key, original)
      const observer = new reactQuery.QueryObserver(s.queryClient, s.useCurrentSpace())
      const unsubscribe = observer.subscribe(() => {})
      let finishPatch
      const patchResult = new Promise(resolve => { finishPatch = resolve })
      s.respond(async ({ method }) => {
        if (method === 'GET') return response(persisted)
        await patchResult
        if (committed) throw new TypeError('合成网络故障')
        return { ok: false, status: 422, json: async () => ({ detail: '合成校验失败' }) }
      })
      try {
        const first = s.useUpdateSpace().save({ memory_decay: true })
        const failed = assert.rejects(first, committed ? /合成网络故障/ : /合成校验失败/)
        assert.equal(await s.useUpdateSpace().save({ memory_decay: false }), undefined)
        assert.equal(await s.useUpdateSpace().save({ profile_auto_refresh: true }), undefined)
        await turn()
        assert.equal(s.useUpdateSpace().isPending, true)
        assert.equal(s.queryClient.getQueryData(key).memory_decay, true)
        assert.deepEqual(s.requests.map(r => r.method), ['PATCH'])

        finishPatch()
        await failed
        assert.equal(s.useUpdateSpace().isPending, false)
        assert.deepEqual(s.requests.map(r => r.method), committed ? ['PATCH', 'GET'] : ['PATCH'])
        assert.deepEqual(s.queryClient.getQueryData(key), persisted)
      } finally {
        finishPatch()
        unsubscribe()
        s.cleanup()
      }
    })
  }
})

function deletion(t, reducedMotion = false) {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const refs = []
  let index, callback, callbackDeps, cleanup, effectDeps
  const changed = (prev, next) => !prev || next.some((value, i) => value !== prev[i])
  const s = setup(null, {
    useRef(current) { return refs[index++] ??= { current } },
    useCallback(fn, deps) {
      if (changed(callbackDeps, deps)) callback = fn
      callbackDeps = deps
      return callback
    },
    useEffect(effect, deps) {
      if (changed(effectDeps, deps)) {
        cleanup?.()
        cleanup = effect()
        effectDeps = deps
      }
    },
  }, { setTimeout, clearTimeout, matchMedia: () => ({ matches: reducedMotion }) })
  t.after(s.cleanup)
  s.login(spaceA)
  const key = ['facts', spaceA]
  s.queryClient.setQueryData(key, [])
  const render = () => {
    index = 0
    return s.useDeleteFact({ invalidateDelayMs: 240 })
  }
  render().onSuccess()
  return {
    ...s, render, unmount: () => cleanup(),
    stale: (space = spaceA) => s.queryClient.getQueryState(['facts', space]).isInvalidated,
  }
}

test('删除后重新渲染仍等到折叠动画结束才刷新', async t => {
  const s = deletion(t)
  s.render()
  t.mock.timers.tick(239)
  await turn()
  assert.equal(s.stale(), false)
  t.mock.timers.tick(1)
  await turn()
  assert.equal(s.stale(), true)
})

test('删除后离开页面立即刷新当前空间', async t => {
  const s = deletion(t)
  s.unmount()
  await turn()
  assert.equal(s.stale(), true)
})

test('删除后切换空间不刷新新空间', async t => {
  const s = deletion(t)
  s.useAuth.getState().selectSpace(spaceB)
  s.queryClient.setQueryData(['facts', spaceB], [])
  s.unmount()
  t.mock.timers.tick(240)
  await turn()
  assert.equal(s.stale(spaceB), false)
})

test('减少动态效果时删除后立即刷新', async t => {
  const s = deletion(t, true)
  await turn()
  assert.equal(s.stale(), true)
})

test('失败查询包含凭证的标识仅留在内存，不写入 localStorage 或 sessionStorage', async () => {
  const s = setup()
  try {
    s.login(spaceA)
    await assert.rejects(s.query(spaceA))
    assert.equal(s.useQueryErrors.getState().failures.length, 1)
    assert.equal(s.localStorage.getItem('mnemotrace.auth'), null)
    assert.equal(s.sessionStorage.getItem('mnemotrace.auth'), null)
    assert.equal(s.sessionStorage.getItem('mnemotrace.query-errors'), null)
    assert.ok(![...s.localStorage.values(), ...s.sessionStorage.values()].some(value => value.includes(spaceA)))
  } finally { s.cleanup() }
})

test('刷新时移除旧查询错误中的凭证，不恢复旧重试入口', () => {
  const s = setup(JSON.stringify([{ key: JSON.stringify(keyFor(spaceA)), message: 'synthetic error' }]))
  try {
    assert.equal(s.useAuth.getState().consoleSessionId, null)
    assert.equal(s.useQueryErrors.getState().failures.length, 0)
    assert.equal(s.sessionStorage.getItem('mnemotrace.query-errors'), null)
  } finally { s.cleanup() }
})

test('账号切换同步移除旧账号的成功与失败查询，保留公共健康缓存', async () => {
  const s = setup()
  try {
    s.login(spaceA)
    s.queryClient.setQueryData(['profile', spaceA], { private: 'synthetic-a' })
    s.queryClient.setQueryData(['health'], { ok: true })
    await assert.rejects(s.query(spaceA))
    s.login(spaceB)
    assert.ok(!s.queryClient.getQueryCache().find({ queryKey: keyFor(spaceA) }), '旧账号查询必须被移除')
    assert.equal(s.queryClient.getQueryData(['profile', spaceA]), undefined)
    assert.equal(s.queryClient.getQueryData(['health']).ok, true)
    assert.equal(s.useQueryErrors.getState().failures.length, 0)
  } finally { s.cleanup() }
})

test('全局重试只使用当前账号的查询，不把当前数据写入其他账号缓存', async () => {
  const s = setup()
  try {
    s.login(spaceA)
    await assert.rejects(s.query(spaceA))
    s.login(spaceB)
    // 即使缓存里残留旧账号查询，重试入口也必须再次验证归属。
    await assert.rejects(s.query(spaceA))
    await assert.rejects(s.query(spaceB))
    assert.equal(s.useQueryErrors.getState().failures.length, 1)
    const before = s.requests.length
    s.respond(async () => profileResponse({ user: spaceB, facts: ['synthetic-b-private'] }))
    s.retry()
    await turn()
    assert.equal(s.requests.length - before, 1)
    assert.equal(s.queryClient.getQueryData(keyFor(spaceA)), undefined)
    assert.equal(s.queryClient.getQueryData(keyFor(spaceB)).user, spaceB)
    assert.equal(s.useQueryErrors.getState().failures.length, 0)
    s.login(spaceA)
    assert.equal(s.queryClient.getQueryData(keyFor(spaceA)), undefined)
  } finally { s.cleanup() }
})

test('退出时取消进行中的查询，旧请求迟到后不恢复缓存或错误提示', async () => {
  const s = setup()
  try {
    s.login(spaceA)
    let finish
    s.respond(() => new Promise(resolve => { finish = resolve }))
    const pending = s.query(spaceA).catch(() => {})
    s.useAuth.getState().clearSession('anonymous')
    assert.equal(s.queryClient.isFetching(), 0)
    s.login(spaceB)
    finish(profileResponse({ user: spaceA, facts: ['synthetic-a-private'] }))
    await pending
    await turn()
    assert.equal(s.queryClient.getQueryData(keyFor(spaceA)), undefined)
    assert.equal(s.useQueryErrors.getState().failures.length, 0)
  } finally { s.cleanup() }
})

test('旧账号迟到的 401 不会退出新账号', async () => {
  const s = setup()
  try {
    s.login(spaceA)
    let finish
    s.respond(() => new Promise(resolve => { finish = resolve }))
    const pending = s.api.profile()
    s.login(spaceB)
    finish({ ok: false, status: 401 })
    await assert.rejects(pending, error => error.status === 409)
    assert.equal(s.useAuth.getState().consoleSessionId, spaceB)
  } finally { s.cleanup() }
})

test('读取响应正文期间切换账号，旧响应也不会作为成功结果返回', async () => {
  const s = setup()
  try {
    s.login(spaceA)
    let finish
    s.respond(async () => ({ ok: true, status: 200, json: () => new Promise(resolve => { finish = resolve }) }))
    const pending = s.api.profile()
    await turn()
    s.login(spaceB)
    finish({ user: spaceA, facts: ['synthetic-a-private'] })
    await assert.rejects(pending, error => error.status === 409)
    assert.equal(s.useAuth.getState().consoleSessionId, spaceB)
  } finally { s.cleanup() }
})

test('原文溯源查询按账号隔离，切换账号后重新请求且退出后禁用', async () => {
  const s = setup()
  const messageId = 'd'.repeat(32)
  const sessionId = 'e'.repeat(32)
  const validSpaceA = 'a'.repeat(32)
  const validSpaceB = 'b'.repeat(32)
  try {
    s.respond(async request => response({
      message_id: messageId,
      session_id: sessionId,
      role: 'user',
      content: request.sessionId,
      sent_at: null,
      created_at: '2026-12-05T08:00:00Z',
    }))
    s.login(validSpaceA)
    const first = s.useFactSources([messageId], true)
    await s.queryClient.fetchQuery(first)
    s.login(validSpaceB)
    const second = s.useFactSources([messageId], true)
    assert.notEqual(first.queryKey[1], second.queryKey[1])
    assert.equal(s.queryClient.getQueryData(first.queryKey), undefined)
    const result = await s.queryClient.fetchQuery(second)
    assert.equal(result.messages[0].content, validSpaceB)
    assert.equal(s.requests.length, 2)
    s.useAuth.getState().clearSession('anonymous')
    assert.equal(s.useFactSources([messageId], true).enabled, false)
  } finally { s.cleanup() }
})

test('重新打开来源时重新校验所有原文，读取期间隐藏上次部分结果', async () => {
  const s = setup()
  const ids = [1, 2].map(resourceId)
  s.login('a'.repeat(32))
  s.respond(async ({ url }) => url.endsWith(ids[0]) ? sourceMessage(ids[0]) : Response.json({}, { status: 503 }))
  const observer = new reactQuery.QueryObserver(s.queryClient, s.useFactSources(ids, true))
  const unsubscribe = observer.subscribe(() => {})
  s.observe(observer)
  try {
    const first = (await observer.refetch({ cancelRefetch: false })).data
    assert.deepEqual(Array.from(first.messages, item => item.message_id), [ids[0]])
    assert.deepEqual(Array.from(first.failedMessageIds), [ids[1]])
    await s.useFactSources(ids, true).retryFailed()
    assert.deepEqual(s.requests.slice(2).map(request => request.url.split('/').pop()), [ids[1]])
    s.useFactSources([], false)

    const replies = new Map()
    s.respond(({ url }) => new Promise(resolve => replies.set(url.split('/').pop(), resolve)))
    const reopening = s.useFactSources(ids, true)
    assert.equal(reopening.isLoading, true)
    assert.equal(reopening.data, undefined)
    assert.deepEqual([...replies.keys()], ids)

    const pending = observer.refetch({ cancelRefetch: false })
    replies.get(ids[0])(Response.json({}, { status: 404 }))
    replies.get(ids[1])(sourceMessage(ids[1]))
    await pending
    const current = s.useFactSources(ids, true)
    assert.equal(current.isLoading, false)
    assert.deepEqual(Array.from(current.data.messages, item => item.message_id), [ids[1]])
  } finally {
    unsubscribe()
    s.cleanup()
  }
})

test('事实游标 A → B → A 时停止翻页，保留已加载页并返回可显示的错误', async () => {
  const s = setup()
  try {
    s.login('a'.repeat(32))
    const nextCursor = new Map([[null, 'A'], ['A', 'B'], ['B', 'A']])
    s.respond(async ({ url }) => {
      const cursor = new URL(url, 'http://test').searchParams.get('cursor')
      return response({ items: [], next_cursor: nextCursor.get(cursor), evaluated_at: '2026-12-05T08:00:00Z' })
    })
    const observer = new reactQuery.InfiniteQueryObserver(s.queryClient, s.useFacts().options)
    await observer.refetch()
    await observer.fetchNextPage()
    const result = await observer.fetchNextPage()
    assert.deepEqual(result.data.pageParams, [null, 'A', 'B'])
    assert.equal(result.hasNextPage, false)
    assert.match(s.useFacts().paginationError, /重复游标/)

    await observer.fetchNextPage()
    assert.equal(s.requests.length, 3)
    s.respond(async () => response({ items: [], next_cursor: null, evaluated_at: '2026-12-05T08:00:00Z' }))
    await observer.refetch()
    assert.equal(s.useFacts().paginationError, null)
  } finally { s.cleanup() }
})

test('原文溯源同时最多读取四条，保留成功结果且只重试失败的条目', async () => {
  const s = setup()
  const ids = [1, 2, 3, 4, 5, 6].map(resourceId)
  const selection = [...ids, ids[0]]
  const replies = new Map()
  s.login('a'.repeat(32))
  s.respond(({ url }) => new Promise(resolve => replies.set(url.split('/').pop(), resolve)))
  const observer = new reactQuery.QueryObserver(s.queryClient, s.useFactSources(selection, true))
  const unsubscribe = observer.subscribe(() => {})
  s.observe(observer)
  try {
    const pending = observer.refetch({ cancelRefetch: false })
    await turn()
    assert.deepEqual([...replies.keys()], ids.slice(0, 4))

    replies.get(ids[2])(sourceMessage(ids[2]))
    await turn()
    assert.deepEqual([...replies.keys()], ids.slice(0, 5))
    replies.get(ids[0])(Response.json({}, { status: 503 }))
    await turn()
    assert.deepEqual([...replies.keys()], ids)
    replies.get(ids[1])(Response.json({}, { status: 404 }))
    for (const id of ids.slice(3)) replies.get(id)(sourceMessage(id))

    const partial = (await pending).data
    assert.deepEqual(Array.from(partial.messages, item => item.message_id), ids.slice(2))
    assert.deepEqual(Array.from(partial.failedMessageIds), [ids[0]])

    let finishRetry
    s.respond(({ url }) => new Promise(resolve => {
      finishRetry = () => resolve(sourceMessage(url.split('/').pop()))
    }))
    const retrying = s.useFactSources(selection, true).retryFailed()
    await turn()
    assert.deepEqual(Array.from(s.useFactSources(selection, true).data.messages, item => item.message_id), ids.slice(2))
    finishRetry()
    await retrying
    const complete = observer.getCurrentResult().data
    assert.deepEqual(Array.from(complete.messages, item => item.message_id), [ids[0], ...ids.slice(2)])
    assert.deepEqual(Array.from(complete.failedMessageIds), [])
    assert.equal(s.requests.length, 7)
    assert.match(s.requests[6].url, new RegExp(`${ids[0]}$`))
  } finally {
    unsubscribe()
    s.cleanup()
  }
})

for (const action of ['关闭弹窗', '切换空间']) {
  test(`${action}后取消正在读取的原文，并停止排队请求`, async () => {
    const s = setup()
    const finish = []
    s.login('a'.repeat(32))
    s.respond(({ url }) => new Promise(resolve => finish.push(() => resolve(sourceMessage(url.split('/').pop())))))
    const options = s.useFactSources([1, 2, 3, 4, 5].map(resourceId), true)
    const observer = new reactQuery.QueryObserver(s.queryClient, options)
    const unsubscribe = observer.subscribe(() => {})
    try {
      await turn()
      assert.equal(s.requests.length, 4)
      if (action === '关闭弹窗') observer.setOptions(s.useFactSources([], false))
      else s.useAuth.getState().selectSpace('b'.repeat(32))
      assert.ok(s.requests.every(request => request.signal.aborted))
      finish.forEach(reply => reply())
      await turn()
      assert.equal(s.requests.length, 4)
      assert.equal(s.queryClient.getQueryData(options.queryKey), undefined)
    } finally {
      unsubscribe()
      s.cleanup()
    }
  })
}

test('登录过程中公共健康请求可以正常完成，不受私有查询隔离影响', async () => {
  const s = setup()
  try {
    let finish
    s.respond(() => new Promise(resolve => { finish = resolve }))
    const pending = s.queryClient.fetchQuery({ queryKey: ['health'], queryFn: ({ signal }) => s.api.health(signal) })
    s.login(spaceA)
    finish(response({ status: 'ready' }))
    assert.equal((await pending).status, 'ready')
    assert.equal(s.queryClient.getQueryData(['health']).status, 'ready')
    assert.equal(s.useAuth.getState().consoleSessionId, spaceA)
  } finally { s.cleanup() }
})

test('当前账号查询可正常重试，成功后清除错误；无缓存错误可直接恢复页面', async () => {
  const s = setup()
  try {
    s.login(spaceA)
    await assert.rejects(s.query(spaceA))
    assert.equal(s.useQueryErrors.getState().failures.length, 1)
    s.respond(async () => profileResponse({ user: spaceA, facts: [] }))
    s.retry()
    await turn()
    assert.equal(s.queryClient.getQueryData(keyFor(spaceA)).user, spaceA)
    assert.equal(s.useQueryErrors.getState().failures.length, 0)
    s.useQueryErrors.getState().report('synthetic-stale-error', 'synthetic error')
    const before = s.requests.length
    s.retry()
    assert.equal(s.requests.length, before)
    assert.equal(s.useQueryErrors.getState().failures.length, 0)
  } finally { s.cleanup() }
})

test('直接同 Key 登录也同步清空私有缓存和旧错误，保留健康缓存', async () => {
  const s = setup()
  try {
    s.login(spaceA)
    s.queryClient.setQueryData(['profile', spaceA], { private: 'synthetic-a' })
    s.queryClient.setQueryData(['health'], { ok: true })
    await assert.rejects(s.query(spaceA))
    s.login(spaceA)
    assert.equal(s.queryClient.getQueryData(['profile', spaceA]), undefined)
    assert.equal(s.useQueryErrors.getState().failures.length, 0)
    assert.equal(s.queryClient.getQueryData(['health']).ok, true)
  } finally { s.cleanup() }
})

test('同 Key 新登录取消旧查询，迟到结果不恢复缓存和错误', async () => {
  const s = setup()
  try {
    s.login(spaceA)
    let finish
    s.respond(() => new Promise(resolve => { finish = resolve }))
    const oldQuery = s.query(spaceA).catch(() => {})
    s.login(spaceA)
    assert.equal(s.queryClient.isFetching(), 0)
    finish(profileResponse({ user: spaceA, private: 'synthetic-old' }))
    await oldQuery
    await turn()
    assert.equal(s.queryClient.getQueryData(keyFor(spaceA)), undefined)
    assert.equal(s.useQueryErrors.getState().failures.length, 0)
    s.respond(async () => profileResponse({ user: spaceA, current: true }))
    assert.equal((await s.query(spaceA)).current, true)
  } finally { s.cleanup() }
})

test('取消类型不会进入当前查询的全局错误横幅', async () => {
  const s = setup()
  try {
    s.login(spaceA)
    await assert.rejects(s.queryClient.fetchQuery({
      queryKey: keyFor(spaceA), retry: false,
      queryFn: async () => { throw new s.StaleSessionError() },
    }))
    assert.equal(s.useQueryErrors.getState().failures.length, 0)
  } finally { s.cleanup() }
})

test('同一会话切换空间保留账号级 spaces 列表缓存，退出登录仍清除', async () => {
  const s = setup()
  try {
    s.login(spaceA)
    const { ownerId, consoleSessionId } = s.useAuth.getState()
    const spacesKey = ['spaces', ownerId, consoleSessionId]
    s.queryClient.setQueryData(spacesKey, [{ timezone: 'UTC', space_id: spaceA, name: 'default' }, { timezone: 'UTC', space_id: spaceB, name: 'second' }])
    s.queryClient.setQueryData(keyFor(spaceA), { user: spaceA })

    s.useAuth.getState().selectSpace(spaceB)
    assert.equal(s.queryClient.getQueryData(keyFor(spaceA)), undefined, '旧空间查询应被清除')
    assert.equal(s.queryClient.getQueryData(spacesKey)?.length, 2, '同一会话切空间应保留账号级空间列表缓存')

    s.useAuth.getState().clearSession('anonymous')
    assert.equal(s.queryClient.getQueryData(spacesKey), undefined, '退出登录必须清除 spaces 缓存')
  } finally { s.cleanup() }
})
