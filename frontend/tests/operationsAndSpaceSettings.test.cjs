const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const esbuild = require('esbuild')

const apiSource = esbuild.buildSync({
  stdin: {
    contents: "export { api, ApiError } from './lib/api'; export * from './store/auth'; export { useDeleteSpace } from './hooks/queries'",
    resolveDir: path.resolve(__dirname, '../src'),
    loader: 'ts',
  },
  bundle: true,
  platform: 'node',
  format: 'cjs',
  write: false,
  external: ['react', '@tanstack/react-query'],
  define: { 'import.meta.env.VITE_API_BASE': '""' },
}).outputFiles[0].text

function setupApi() {
  let handler
  const requests = []
  const mod = { exports: {} }
  vm.runInNewContext(apiSource, {
    module: mod,
    exports: mod.exports,
    require(name) {
      if (name === '@tanstack/react-query') return { useMutation: options => options }
      return require(name)
    },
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
    console_session_id: 'a'.repeat(32), owner_id: 'synthetic-owner', default_space_id: spaceId,
  })
  return {
    ...mod.exports,
    spaceId,
    requests,
    respond(fn) { handler = fn },
  }
}

test('删除当前空间后重新读取账号默认空间，拒绝删除时保留当前空间', async () => {
  const s = setupApi()
  const deletion = s.useDeleteSpace()
  const replacement = 'b'.repeat(32)
  s.respond(async (url, init) => {
    if (url === '/v1/me') return Response.json({ owner_id: 'synthetic-owner', default_space_id: replacement })
    if (url === '/v1/spaces/' + s.spaceId && init.method === 'DELETE') {
      return Response.json({ code: 'last_space_required', detail: '至少保留一个空间' }, { status: 409 })
    }
    assert.fail('Unexpected request')
  })
  await assert.rejects(deletion.mutationFn(), { status: 409 })
  assert.equal(s.currentSession().spaceId, s.spaceId)
  assert.equal(s.requests.length, 1)

  s.respond(async url => url === '/v1/me'
    ? Response.json({ owner_id: 'synthetic-owner', default_space_id: replacement })
    : new Response(null, { status: 204 }))
  await deletion.onSuccess(await deletion.mutationFn())
  assert.equal(s.currentSession().spaceId, replacement)
  assert.deepEqual(s.requests.slice(1).map(({ url, method }) => [method, url]), [
    ['DELETE', '/v1/spaces/' + s.spaceId],
    ['GET', '/v1/me'],
  ])
  assert.equal(s.requests.at(-1).headers.get('X-MnemoTrace-Console-Session'), 'a'.repeat(32))
})

test('空间统计读取当前空间，拒绝缺字段或不能准确显示的数字', async () => {
  const s = setupApi()
  const valid = { current_fact_count: 4, historical_fact_count: 0, session_count: 3, message_count: 12 }
  s.respond(async () => Response.json(valid))
  assert.deepEqual(await s.api.spaceStats(), valid)
  assert.equal(s.requests[0].url, '/v1/spaces/' + s.spaceId + '/stats')
  assert.equal(s.requests[0].headers.get('X-MnemoTrace-Console-Session'), 'a'.repeat(32))
  for (const invalid of [undefined, null, -1, '12', Number.MAX_SAFE_INTEGER + 1]) {
    s.respond(async () => Response.json({ ...valid, message_count: invalid }))
    await assert.rejects(s.api.spaceStats(), { status: 502 })
  }
})

test('空间与任务接口遵循 /v1/spaces/{space_id} 契约且空正文请求不附带额外正文', async () => {
  const s = setupApi()
  const opId = 'b'.repeat(32)
  const sessId = 'chat-Test_1'
  const factId = 'd'.repeat(32)
  const iso = '2026-12-05T08:00:00Z'

  s.respond(async (url, init) => {
    const method = init.method ?? 'GET'
    if (method === 'GET' && url === `/v1/spaces/${s.spaceId}`) {
      return Response.json({
        space_id: s.spaceId,
        name: '合成空间',
        memory_decay: false,
        profile_auto_refresh: true,
        session_summary_enabled: false,
        created_at: iso,
      })
    }
    if (method === 'PATCH' && url === `/v1/spaces/${s.spaceId}`) {
      return Response.json({
        space_id: s.spaceId,
        name: '新空间名',
        memory_decay: true,
        profile_auto_refresh: true,
        session_summary_enabled: false,
        created_at: iso,
      })
    }
    if (method === 'POST' && url === `/v1/spaces/${s.spaceId}/purge`) {
      return new Response(null, { status: 204 })
    }
    if (method === 'DELETE' && url === `/v1/spaces/${s.spaceId}`) {
      return new Response(null, { status: 204 })
    }
    if (url.startsWith(`/v1/spaces/${s.spaceId}/operations/${opId}/fact-changes`)) {
      return Response.json({
        status: 'succeeded',
        next_cursor: null,
        items: [{
          fact_id: factId,
          changed_at: iso,
          before: null,
          after: { valid_at: iso, invalid_at: null },
          cutoff_triggers: [],
        }],
      })
    }
    if (url === `/v1/spaces/${s.spaceId}/operations/${opId}`) {
      return Response.json({
        operation_id: opId,
        session_id: sessId,
        status: 'succeeded',
        attempts: 1,
        created_at: iso,
        updated_at: iso,
        message_ids: ['e'.repeat(32)],
        fact_change_count: 1,
      })
    }
    if (url.startsWith(`/v1/spaces/${s.spaceId}/operations`)) {
      return Response.json({
        next_cursor: null,
        items: [{
          operation_id: opId,
          session_id: sessId,
          status: 'succeeded',
          attempts: 1,
          created_at: iso,
          updated_at: iso,
        }],
      })
    }
    throw new Error(`unexpected ${method} ${url}`)
  })

  const current = await s.api.space()
  assert.equal(current.name, '合成空间')
  assert.equal(s.requests.at(-1).headers.get('Content-Type'), null)

  const updated = await s.api.updateSpace({ name: '新空间名', memory_decay: true })
  assert.equal(updated.memory_decay, true)
  assert.equal(s.requests.at(-1).headers.get('Content-Type'), 'application/json')
  assert.deepEqual(JSON.parse(s.requests.at(-1).body), { name: '新空间名', memory_decay: true })

  await s.api.purgeSpace('idem-synthetic-1')
  assert.equal(s.requests.at(-1).body, undefined)
  assert.equal(s.requests.at(-1).headers.get('Content-Type'), null)
  assert.equal(s.requests.at(-1).headers.get('Idempotency-Key'), 'idem-synthetic-1')

  await s.api.deleteSpace()
  assert.equal(s.requests.at(-1).body, undefined)
  assert.equal(s.requests.at(-1).headers.get('Content-Type'), null)

  const list = await s.api.operations({ status: 'succeeded', session_id: sessId })
  assert.equal(list.items.length, 1)
  assert.ok(s.requests.at(-1).url.includes(`status=succeeded`))
  assert.ok(!s.requests.at(-1).url.includes('space_id='))

  const detail = await s.api.operation(opId)
  assert.equal(detail.fact_change_count, 1)

  const changes = await s.api.operationFactChanges(opId, { include_sensitive: true })
  assert.equal(changes.items[0].fact_id, factId)
  assert.ok(s.requests.at(-1).url.includes('include_sensitive=true'))
})

function setupPage(pageName) {
  const source = esbuild.buildSync({
    entryPoints: [path.resolve(__dirname, `../src/pages/${pageName}.tsx`)],
    bundle: true,
    platform: 'node',
    format: 'cjs',
    write: false,
    jsx: 'automatic',
    external: ['react', 'react/jsx-runtime', 'lucide-react', '../components/*', '../hooks/queries', '../store/auth', '../store/preferences', '../lib/api', '../lib/clipboard'],
  }).outputFiles[0].text

  const spaceId = 'a'.repeat(32)
  const opId = 'b'.repeat(32)
  const sessId = 'chat-Test_1'
  const iso = '2026-12-05T08:00:00Z'
  const operation = {
    operation_id: opId,
    session_id: sessId,
    status: 'failed',
    attempts: 2,
    created_at: iso,
    updated_at: iso,
  }
  const operationSummary = () => ({
    ...operation,
    error: operation.status === 'failed' ? { code: 'inference_failed', stage: 'extraction' } : undefined,
  })
  let idCounter = 0
  let selectedSpace = spaceId
  const mutations = [], toasts = [], listQueries = []

  const results = {
    useCurrentSpace: {
      data: {
        space_id: spaceId,
        name: '测试空间',
        memory_decay: false,
        profile_auto_refresh: false,
        session_summary_enabled: false,
        created_at: iso,
      },
    },
    useOperationList: (params) => {
      listQueries.push(params)
      return {
        data: {
          pages: [{
            items: [operationSummary()],
            next_cursor: null,
          }],
        },
        hasNextPage: false,
        isFetching: false,
        isLoading: false,
        isError: false,
        refetch() {},
      }
    },
    useOperationDetail: (id) => ({
      data: id ? {
        ...operationSummary(),
        ...(operation.status === 'succeeded' ? { message_ids: ['e'.repeat(32)], fact_change_count: 1 } : {}),
      } : undefined,
      isLoading: false,
      isError: false,
    }),
    useOperationFactChanges: (id, includeSensitive) => ({
      data: id ? {
        pages: [{
          status: operation.status,
          next_cursor: null,
          items: operation.status === 'succeeded' ? [{
            fact_id: 'd'.repeat(32),
            changed_at: iso,
            before: null,
            after: { valid_at: iso, invalid_at: null },
            cutoff_triggers: includeSensitive ? [{ fact_id: 'f'.repeat(32), valid_end: iso, source_message_ids: [] }] : [],
          }] : [],
        }],
      } : undefined,
      hasNextPage: false,
      isLoading: false,
      isError: false,
      isSuccess: Boolean(id),
    }),
  }

  let active, hookIndex, nextId = 0, tree
  const instances = new Map(), pendingEffects = []
  const react = {
    ...React,
    useState(initial) {
      const instance = active, slot = hookIndex++
      if (!(slot in instance.states)) instance.states[slot] = typeof initial === 'function' ? initial() : initial
      return [instance.states[slot], (value) => { instance.states[slot] = typeof value === 'function' ? value(instance.states[slot]) : value }]
    },
    useRef(initial) { return react.useState({ current: initial })[0] },
    useId() { return react.useState(() => `synthetic-${++nextId}`)[0] },
    useEffect(callback, deps = []) {
      const instance = active, slot = hookIndex++, previous = instance.states[slot]
      if (!previous || deps.some((dep, index) => !Object.is(dep, previous.deps[index]))) {
        instance.states[slot] = { deps }
        pendingEffects.push(callback)
      }
    },
  }

  const component = (name) => Object.defineProperty(function (props) {
    if ((name === 'Modal' || name === 'ConfirmDialog') && !props.open) return null
    return React.createElement(name, props, props.children, props.body, props.footer, props.hint, props.action)
  }, 'name', { value: name })

  const queries = new Proxy({}, {
    get: (_, name) => (...args) => {
      if (name in results) {
        return typeof results[name] === 'function' ? results[name](...args) : results[name]
      }
      return {
        isPending: false,
        mutate: (payload, callbacks) => mutations.push({ name, payload, callbacks }),
      }
    },
  })

  const mod = { exports: {} }
  vm.runInNewContext(source, {
    module: mod,
    exports: mod.exports,
    require(name) {
      if (name === 'react') return react
      if (name === 'lucide-react') return new Proxy({}, { get: () => () => null })
      if (name === '../hooks/queries') return queries
      if (name === '../store/auth') return { useAuth: (selector) => selector({ spaceId: selectedSpace, selectSpace: (next) => { selectedSpace = next } }) }
      if (name === '../store/preferences') {
        const defaults = {
          ask: { topK: 10, sourceTopK: 0, asOf: '', hideSensitive: true, generateAnswer: true, preferRecent: false, graphEnabled: false },
        }
        return {
          DEFAULT_SPACE_PREFERENCES: defaults,
          useSpacePreference: (page, field) => react.useState(defaults[page][field]),
        }
      }
      if (name === '../lib/api') return { newMessageId: () => `idem-${++idCounter}` }
      if (name === '../lib/clipboard') return { copyText: async () => {} }
      if (name === '../components/Toast') return { toast: { success: (m) => toasts.push(m), error: (m) => toasts.push(m) } }
      if (name.startsWith('../components/')) {
        return new Proxy({}, { get: (_, key) => key === 'cx' ? (...parts) => parts.filter(Boolean).join(' ') : component(key) })
      }
      return require(name)
    },
  })

  function reconcile(element, key, live) {
    if (element == null || typeof element === 'boolean') return null
    if (Array.isArray(element)) return element.map((child, index) => reconcile(child, `${key}/${child?.key ?? index}`, live))
    if (typeof element !== 'object') return element
    if (typeof element.type === 'function') {
      let instance = instances.get(key)
      if (!instance || instance.type !== element.type) instances.set(key, instance = { id: ++nextId, type: element.type, states: [] })
      live.add(key); active = instance; hookIndex = 0
      const rendered = element.type(element.props)
      return reconcile(rendered, `${key}/render`, live)
    }
    return { ...element, props: { ...element.props, children: reconcile(element.props.children, `${key}/children`, live) } }
  }

  function render() {
    for (let pass = 0; pass < 3; pass++) {
      const live = new Set()
      tree = reconcile(React.createElement(mod.exports.default), 'root', live)
      for (const key of instances.keys()) if (!live.has(key)) instances.delete(key)
      pendingEffects.splice(0).forEach((effect) => effect())
    }
    return tree
  }

  function nodes(node = render()) {
    if (node == null || typeof node !== 'object') return []
    return Array.isArray(node) ? node.flatMap((child) => nodes(child)) : [node, ...nodes(node.props?.children)]
  }

  function textOf(node) {
    if (typeof node === 'string' || typeof node === 'number') return String(node)
    if (!node || typeof node !== 'object') return ''
    return (Array.isArray(node) ? node : [].concat(node.props?.children ?? [])).map(textOf).join('')
  }

  return {
    results,
    mutations,
    toasts,
    listQueries,
    operation,
    selectedSpace: () => selectedSpace,
    opId,
    sessId,
    render,
    nodes,
    textOf,
    find: (predicate) => nodes().find(predicate),
  }
}

test('写入任务页面校验会话筛选格式，并展示失败任务的诊断', () => {
  const s = setupPage('Operations')
  assert(s.textOf(s.render()).includes('阶段：事实抽取'))
  const input = () => s.find((n) => n.type === 'input')
  input().props.onChange({ target: { value: 'invalid/session' } })
  assert.equal(input().props['aria-invalid'], true)
  assert.equal(s.listQueries.at(-1).session_id, undefined)

  input().props.onChange({ target: { value: s.sessId } })
  assert.equal(input().props['aria-invalid'], false)
  assert.equal(s.listQueries.at(-1).session_id, s.sessId)

  const inspectBtn = s.find((n) => n.type === 'Button' && s.textOf(n).includes('查看详情'))
  inspectBtn.props.onClick()
  const modal = () => s.find((n) => n.type === 'Modal')
  assert.ok(modal())
  assert(s.textOf(modal()).includes('阶段：事实抽取'))
  assert(!s.textOf(modal()).includes('本次发布的事实变更'))
})

test('详情保持打开时，等待任务成功后读取并展示事实变更', () => {
  const s = setupPage('Operations')
  const requestedIds = new Set()
  const useFactChanges = s.results.useOperationFactChanges
  let changesLoading = true
  s.results.useOperationFactChanges = (id, includeSensitive) => {
    if (id) requestedIds.add(id)
    if (id && changesLoading) return { isLoading: true }
    return useFactChanges(id, includeSensitive)
  }

  s.operation.status = 'queued'
  s.find((n) => n.type === 'Button' && s.textOf(n).includes('查看详情')).props.onClick()
  const modal = () => s.find((n) => n.type === 'Modal')
  for (const status of ['queued', 'running']) {
    s.operation.status = status
    assert(s.textOf(modal()).includes('任务成功后可查看事实变更。'))
    assert(!s.textOf(modal()).includes('该任务没有产生可见的事实变更。'))
  }
  assert.equal(requestedIds.size, 0)

  s.operation.status = 'succeeded'
  assert(s.find((n) => n.type === 'Spinner'))
  assert(!s.textOf(modal()).includes('该任务没有产生可见的事实变更。'))
  assert.deepEqual([...requestedIds], [s.opId])

  changesLoading = false
  assert(s.textOf(modal()).includes('关联原文 1 条'))
  assert(s.textOf(modal()).includes('新增事实'))
  const sensitiveSwitch = s.find((n) => n.props?.role === 'switch')
  sensitiveSwitch.props.onClick()
  assert(s.textOf(modal()).includes('截止依据 1 条'))
})

test('空间设置页面只提交变更字段，清空重试复用同一幂等键，且支持切换与删除空间', () => {
  const s = setupPage('SpaceSettings')
  const nameInput = () => s.find((n) => n.type === 'input' && n.props.maxLength === 128)
  assert.equal(nameInput().props.value, '测试空间')

  nameInput().props.onChange({ target: { value: '  新空间名称  ' } })
  const decaySwitch = s.find((n) => n.props?.role === 'switch' && n.props['aria-label'] === '记忆衰减')
  decaySwitch.props.onClick()

  // 后台刷新失败不覆盖未保存草稿
  s.results.useCurrentSpace = { ...s.results.useCurrentSpace, isError: true, error: new Error('后台读取失败') }
  assert.equal(nameInput().props.value, '  新空间名称  ')

  s.find((n) => n.type === 'form').props.onSubmit({ preventDefault() {} })
  assert.equal(s.mutations[0].name, 'useUpdateSpace')
  assert.deepEqual(JSON.parse(JSON.stringify(s.mutations[0].payload)), { name: '新空间名称', memory_decay: true })

  // 清空空间确认与重试复用同一幂等键
  s.find((n) => n.type === 'Button' && s.textOf(n).includes('清空空间数据')).props.onClick()
  const confirmDialog = () => s.find((n) => n.type === 'ConfirmDialog')
  assert.equal(confirmDialog().props.confirmDisabled, true)
  const confirmInput = () => s.nodes(confirmDialog()).find((n) => n.type === 'input')
  confirmInput().props.onChange({ target: { value: '测试空间' } })
  assert.equal(confirmDialog().props.confirmDisabled, false)

  confirmDialog().props.onConfirm()
  const firstPurge = s.mutations.at(-1)
  assert.equal(firstPurge.name, 'usePurgeSpace')
  assert.equal(firstPurge.payload, 'idem-1')
  firstPurge.callbacks.onError(new Error('暂时超时'))

  // 未关闭弹窗再次点击确认，使用同一幂等键重放
  confirmDialog().props.onConfirm()
  assert.equal(s.mutations.at(-1).payload, 'idem-1')
  s.mutations.at(-1).callbacks.onSuccess()
  assert.equal(confirmDialog(), undefined)

  assert(s.find((n) => n.type === 'SpacePicker'))
  assert.equal(s.find((n) => n.type === 'Button' && s.textOf(n).includes('设为默认空间')), undefined)
})
