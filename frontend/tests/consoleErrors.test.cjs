const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const esbuild = require('esbuild')

// Component reconciliation with state/effect lifetimes. Network/query states are
// controlled here; the real DOM + QueryClient integration is exercised in browser.
function setup(pageName) {
  const source = esbuild.buildSync({
    entryPoints: [path.resolve(__dirname, `../src/pages/${pageName}.tsx`)],
    bundle: true, platform: 'node', format: 'cjs', write: false, jsx: 'automatic',
    external: ['react', 'react/jsx-runtime', 'lucide-react', 'react-router-dom', '../components/*', '../hooks/queries', '../store/preferences', '../store/auth', '../lib/api'],
  }).outputFiles[0].text
  const fact = {
    fact_id: 'a'.repeat(32),
    text: 'synthetic original',
    valid_at: '2026-10-22T08:00:00Z',
    invalid_at: null,
    recorded_at: '2026-10-22T08:00:00Z',
    expired_at: null,
    sensitive: false,
    source: 'extracted',
    source_message_ids: ['b'.repeat(32)],
    relation: { subject_entity_id: 'e1', predicate: 'decision', object_entity_id: 'e2' },
    labels: ['food'],
  }
  const results = {
    useFacts: { isSuccess: true, data: { pages: [{ items: [fact], next_cursor: null, evaluated_at: '2026-10-22T08:00:00Z' }] } },
    useSpaceStats: {}, useProfile: {}, useRecall: {},
    useSessions: {}, useSessionMessages: {}, useFactSources: {},
  }
  let active, hookIndex, nextId = 0, tree
  const instances = new Map(), pendingEffects = [], retries = [], mutations = [], toasts = []
  const react = { ...React,
    useState(initial) {
      const instance = active, slot = hookIndex++
      if (!(slot in instance.states)) instance.states[slot] = typeof initial === 'function' ? initial() : initial
      return [instance.states[slot], value => { instance.states[slot] = typeof value === 'function' ? value(instance.states[slot]) : value }]
    },
    useRef(initial) { return react.useState({ current: initial })[0] },
    useEffect(callback, deps = []) {
      const instance = active, slot = hookIndex++, previous = instance.states[slot]
      if (!previous || deps.some((dep, index) => !Object.is(dep, previous.deps[index]))) {
        instance.states[slot] = { deps }
        pendingEffects.push(callback)
      }
    },
    useLayoutEffect() {}, useId() { return react.useState(() => `synthetic-${++nextId}`)[0] },
  }
  const components = new Map()
  const component = name => {
    if (!components.has(name)) components.set(name, Object.defineProperty(function(props) {
      if (name === 'Modal' && !props.open) return null
      return React.createElement(name, props, props.children, props.footer, props.hint, props.action)
    }, 'name', { value: name }))
    return components.get(name)
  }
  const modules = { exports: {} }
  const queries = new Proxy({}, { get: (_, name) => (...args) => {
    if (!(name in results)) return { isPending: false, mutate: (...args) => mutations.push({ name, args }), reset: () => {} }
    const result = typeof results[name] === 'function' ? results[name](...args) : results[name]
    return {
      ...result,
      reset: result.reset ?? (() => {}),
      refetch: result.refetch ?? (() => retries.push(name)),
      retryFailed: () => retries.push(`${name}.retryFailed`),
    }
  } })
  vm.runInNewContext(source, { module: modules, exports: modules.exports, console, performance, setTimeout, clearTimeout, AbortController,
    window: { setTimeout, clearTimeout, location: { origin: 'http://synthetic' } },
    document: { addEventListener() {}, removeEventListener() {} },
    crypto: require('node:crypto').webcrypto,
    require(name) {
      if (name === 'react') return react
      if (name === 'react-router-dom') return { Link: component('Link') }
      if (name === 'lucide-react') return new Proxy({}, { get: () => () => null })
      if (name === '../hooks/queries') return queries
      if (name === '../store/auth') return { useAuth: selector => selector({spaceId:'synthetic-space'}) }
      if (name === '../lib/api') return { apiBaseUrl: () => 'http://synthetic' }
      if (name === '../store/preferences') return { useSpacePreference: (_page, field) => react.useState(field === 'state' ? 'current' : field === 'categories' ? [] : field === 'topK' ? 10 : field === 'generateAnswer' ? true : false) }
      if (name === '../components/Toast') return { toast: { success: text => toasts.push(text), error() {}, info() {} } }
      if (name.startsWith('../components/')) return new Proxy({}, { get: (_, key) => key === 'cx' ? (...args) => args.filter(Boolean).join(' ') : component(key) })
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
      tree = reconcile(React.createElement(modules.exports.default), 'root', live)
      for (const key of instances.keys()) if (!live.has(key)) instances.delete(key)
      pendingEffects.splice(0).forEach(effect => effect())
    }
    return tree
  }
  function nodes(node = render()) {
    if (node == null || typeof node !== 'object') return []
    return Array.isArray(node) ? node.flatMap(child => nodes(child)) : [node, ...nodes(node.props?.children)]
  }
  return { results, retries, mutations, toasts, render, nodes,
    find: predicate => nodes().find(predicate),
    instance: name => [...instances.values()].filter(i => i.type.name === name).map(i => i.id).join(','),
  }
}

test('Facts 请求失败使用共享错误条的重新加载按钮，只重试事实请求', () => {
  const s = setup('Facts')
  Object.assign(s.results.useFacts, { isError: true, isFetching: true, error: new Error('synthetic facts failure') })
  const error = s.find(n => n.type === 'ErrorState' && n.props.message.includes('synthetic facts failure'))
  assert.ok(error)
  assert.equal(error.props.isRetrying, true)
  error.props.onRetry()
  assert.deepEqual(s.retries, ['useFacts'])
})

test('Facts 仅保留查看来源和删除操作，不提供编辑或敏感标记修改按钮', () => {
  const s = setup('Facts')
  assert.ok(s.find(n => n.props.children === 'synthetic original'))
  assert.equal(s.find(n => n.props['aria-label'] === '编辑'), undefined)
  assert.equal(s.find(n => n.props['aria-label'] === '标为敏感'), undefined)
  assert.ok(s.find(n => n.props['aria-label'] === '查看来源'))
  assert.ok(s.find(n => n.props['aria-label'] === '删除'))
})

test('会话记录按列表顺序展开指定会话，显示原文并支持分页', () => {
  const s = setup('Conversations')
  s.results.useSessions = { data: { pages: [{ items: [] }] } }
  assert.equal(s.find(n => n.type === 'PageEmptyState').props.title, '这个空间还没有会话')
  assert.equal(s.find(n => n.type === 'Card' || n.type === 'CardTitle'), undefined)

  const first = 'a'.repeat(32), second = 'b'.repeat(32)
  const createdAt = '2026-12-05T03:12:00Z'
  const requests = []
  s.results.useSessions = {
    data: { pages: [{ items: [first, second].map(session_id => ({ session_id, created_at: createdAt })) }] },
    hasNextPage: true,
    fetchNextPage: () => requests.push('sessions-next'),
  }
  s.results.useSessionMessages = id => {
    requests.push(id)
    return id === first ? {
      data: { pages: [{ items: [
        { message_id: '1', role: 'user', content: '合成第一条', recorded_at: createdAt },
        { message_id: '2', role: 'assistant', content: '合成第二条', recorded_at: createdAt },
      ] }] },
      hasNextPage: true,
      fetchNextPage: () => requests.push('messages-next'),
    } : { data: { pages: [{ items: [] }] } }
  }

  assert.equal(s.find(n => n.type === 'PageHeader').props.title, '会话记录')
  assert.equal(s.find(n => n.type === 'time').props.dateTime, createdAt)
  assert.equal(s.find(n => n.type === 'textarea'), undefined)
  assert.deepEqual(requests, [])
  const session = at => s.nodes().filter(n => n.type === 'button' && 'aria-expanded' in n.props)[at]
  session(0).props.onClick()
  const paragraphs = s.nodes().filter(n => n.type === 'p').map(n => n.props.children)
  assert.deepEqual(paragraphs, ['合成第一条', '合成第二条'])
  assert.equal(session(0).props['aria-expanded'], true)
  assert(requests.every(id => id === first))
  s.find(n => n.type === 'Button' && n.props.children.includes('加载更多会话')).props.onClick()
  s.find(n => n.type === 'Button' && n.props.children.includes('加载更多原文')).props.onClick()
  assert(requests.includes('sessions-next'))
  assert(requests.includes('messages-next'))

  session(1).props.onClick()
  assert.equal(session(0).props['aria-expanded'], false)
  assert.equal(s.find(n => n.type === 'p' && n.props.children === '合成第一条'), undefined)
  assert.ok(s.find(n => n.type === 'p' && n.props.children === '这个会话暂无原文'))
})

test('会话或原文读取失败时重试对应请求，分页失败保留已加载的原文', () => {
  const s = setup('Conversations')
  s.results.useSessions = { isError: true }
  s.find(n => n.type === 'ErrorState').props.onRetry()
  assert.deepEqual(s.retries, ['useSessions'])
  assert.equal(s.find(n => n.type === 'PageEmptyState'), undefined)

  const created_at = '2026-12-05T03:12:00Z'
  s.results.useSessions = { data: { pages: [{ items: [{ session_id: 'a'.repeat(32), created_at }] }] } }
  let nextRetries = 0
  s.results.useSessionMessages = {
    isError: true, isFetchNextPageError: true,
    data: { pages: [{ items: [{ message_id: '1', role: 'user', content: '合成已加载原文', recorded_at: created_at }] }] },
    fetchNextPage: () => nextRetries++,
  }
  s.find(n => n.type === 'button' && n.props['aria-expanded'] === false).props.onClick()
  assert.ok(s.find(n => n.type === 'p' && n.props.children === '合成已加载原文'))
  s.find(n => n.type === 'ErrorState').props.onRetry()
  assert.equal(nextRetries, 1)
})

test('总览读取统计失败时提示并提供重试', () => {
  const s = setup('Dashboard')
  s.results.useSpaceStats = { isError: true, error: new Error('请求失败 (500)') }
  const errors = s.nodes().filter(n => n.type === 'ErrorState')
  assert.equal(errors.length, 1)
  assert.equal(errors[0].props.message, '请求失败 (500)')
  errors[0].props.onRetry()
  assert.deepEqual(s.retries, ['useSpaceStats'])
})

test('总览内容区只显示统计，不展示空间名或会话记录快捷按钮', () => {
  const s = setup('Dashboard')
  s.results.useCurrentSpace = () => assert.fail('总览仍在读取空间名')
  s.results.useSpaceStats = { data: { current_fact_count: 0, historical_fact_count: 0, session_count: 0, message_count: 0 } }
  assert.equal(s.find(n => n.type === 'PageHeader').props.title, '总览')
  assert.equal(s.find(n => n.type === 'h1'), undefined)
  assert.equal(s.find(n => n.type === 'Link'), undefined)
  const cards = () => s.nodes().filter(n => n.type === 'StatCard').map(({ props }) => [props.label, props.value])
  assert.deepEqual(cards(), [['当前事实', 0], ['历史事实', 0], ['会话数', 0], ['消息总数', 0]])

  s.results.useSpaceStats = {
    data: { current_fact_count: 4, historical_fact_count: 1, session_count: 3, message_count: 12 },
    isError: true,
    error: new Error('统计刷新失败'),
  }
  assert.deepEqual(cards(), [['当前事实', 4], ['历史事实', 1], ['会话数', 3], ['消息总数', 12]])
  assert.equal(s.find(n => n.type === 'textarea'), undefined)
  s.find(n => n.type === 'ErrorState').props.onRetry()
  assert.deepEqual(s.retries, ['useSpaceStats'])
})

test('Profile 缓存读取失败提供独立重试', () => {
  const s = setup('Profile')
  s.results.useProfile = { isError: true, error: new Error('synthetic profile failure') }
  const error = s.nodes().find(n => n.type === 'ErrorState')
  assert.ok(error)
  error.props.onRetry()
  assert.deepEqual(s.retries, ['useProfile'])
})

function profileData(overrides = {}) {
  return {profile: {basic: [{text: 'Synthetic profile text', fact_ids: ['a'], fact_count: 1}],
    relationships: [], interests: [], habits: [], restrictions: [], goals: [], communication_preferences: []},
    updated_at: 100, pending_fact_count: 1, needs_refresh: true, refresh_state: null,
    operation_id: null, ...overrides}
}

test('Profile 只在点击时刷新，进行中禁用重复提交，失败保留缓存并重试原操作', () => {
  const s = setup('Profile')
  s.results.useProfile = {data: profileData()}
  s.render()
  assert.equal(s.mutations.length, 0)
  const refresh = s.find(n => n.type === 'Button' && [].concat(n.props.children ?? []).flat(Infinity).includes('刷新画像'))
  assert.ok(refresh)
  refresh.props.onClick()
  assert.equal(s.mutations[0].name, 'useRefreshProfile')
  s.results.useProfile = {data: profileData({operation_id: 'synthetic-op', refresh_state: 'running'})}
  assert.ok(s.find(n => n.type === 'Button' && n.props.disabled))
  s.results.useProfile = {data: profileData({operation_id: 'synthetic-op', refresh_state: 'failed', refresh_error: 'synthetic_failure'})}
  assert.ok(s.find(n => n.type === 'span' && n.props.children === 'Synthetic profile text'))
  const retry = s.find(n => n.type === 'Button' && [].concat(n.props.children ?? []).flat(Infinity).includes('重试刷新'))
  retry.props.onClick()
  assert.deepEqual(s.mutations.at(-1), {name: 'useRetryOperation', args: ['synthetic-op']})
})

test('Profile 区分尚未生成和成功生成空画像', () => {
  const s = setup('Profile')
  s.results.useProfile = {data: profileData({profile: {}, updated_at: null})}
  assert.equal(s.find(n => n.type === 'PageEmptyState').props.title, '尚未生成画像')
  s.results.useProfile = {data: profileData({profile: {}})}
  assert.equal(s.find(n => n.type === 'PageEmptyState').props.title, '当前没有可展示的画像条目')
})

test('Profile 按协议栏目顺序展示，不依赖响应对象的键顺序', () => {
  const s = setup('Profile')
  const entry = { text: 'Synthetic entry', fact_ids: ['a'], fact_count: 1 }
  s.results.useProfile = { data: profileData({ profile: { goals: [entry], basic: [entry] } }) }
  assert.deepEqual(s.nodes().filter(node => node.type === 'CardTitle').flatMap(node => node.props.children).filter(Boolean),
    ['基本信息', '目标与计划'])
})

test('来源读取失败显示错误和当前查询重试，不冒充来源缺失', () => {
  const s = setup('Facts')
  s.find(n => n.type === 'button' && n.props['aria-label'] === '查看来源').props.onClick()
  s.results.useFactSources = { isError: true, error: new Error('synthetic source failure') }
  const error = s.find(n => n.type === 'ErrorState' && n.props.message.includes('synthetic source failure'))
  assert.ok(error)
  error.props.onRetry()
  assert.deepEqual(s.retries, ['useFactSources.retryFailed'])
})

test('局部错误可被辅助技术识别，重新加载调用当前区域处理器', () => {
  const source = esbuild.buildSync({ entryPoints: [path.resolve(__dirname, '../src/components/ui.tsx')],
    bundle: true, platform: 'node', format: 'cjs', write: false, jsx: 'automatic',
    external: ['react', 'react/jsx-runtime', 'lucide-react', '../store/queryErrors'],
  }).outputFiles[0].text
  const mod = { exports: {} }
  vm.runInNewContext(source, { module: mod, exports: mod.exports, require(name) {
    if (name === '../store/queryErrors') return { useQueryErrors: selector => selector({ failures: [{ message: 'synthetic other failure' }] }) }
    return require(name)
  } })
  let retries = 0
  const result = mod.exports.ErrorState({ message: 'synthetic local failure', onRetry: () => retries++ })
  assert.ok(result)
  assert.equal(mod.exports.ErrorBanner(result.props).props.role, 'alert')
  assert.equal(result.props.action.props.children, '重新加载')
  result.props.action.props.onClick()
  assert.equal(retries, 1)
})

test('来源加载、成功空结果和成功原文分别呈现', () => {
  const s = setup('Facts')
  s.find(n => n.type === 'button' && n.props['aria-label'] === '查看来源').props.onClick()
  s.results.useFactSources = { isLoading: true }
  assert.ok(s.find(n => n.type === 'Spinner'))
  s.results.useFactSources = { data: { messages: [], failedMessageIds: [] } }
  assert.equal(s.find(n => n.type === 'Spinner'), undefined)
  assert.ok(s.find(n => n.type === 'p' && n.props.children === '来源对话已不在库中(可能被删除了)。'))
  const message = { message_id: 'b'.repeat(32), session_id: 'c'.repeat(32), role: 'user', content: 'synthetic provenance original', event_time: null, recorded_at: '2026-10-22T08:00:00Z' }
  s.results.useFactSources = { data: { messages: [message], failedMessageIds: [] } }
  assert.ok(s.find(n => n.type === 'p' && n.props.children === 'synthetic provenance original'))

  s.results.useFactSources = { data: { messages: [message], failedMessageIds: ['d'.repeat(32)] } }
  assert.ok(s.find(n => n.type === 'p' && n.props.children === 'synthetic provenance original'))
  const error = s.find(n => n.type === 'ErrorState' && n.props.message === '有 1 条来源暂时无法读取')
  assert.equal(error.props.retryLabel, '重试失败项')
  error.props.onRetry()
  assert.deepEqual(s.retries, ['useFactSources.retryFailed'])
})



test('Ask 在召回或生成回答期间拦截表单提交', () => {
  const s = setup('Ask')
  const submitted = []
  s.results.useAnswerStream = { phase: 'recalling', start: payload => submitted.push(payload) }

  s.find(node => node.type === 'input').props.onChange({ target: { value: '原来的问题' } })
  const submit = () => {
    let prevented = false
    s.find(node => node.type === 'form').props.onSubmit({ preventDefault() { prevented = true } })
    assert.equal(prevented, true)
  }

  submit()
  s.results.useAnswerStream.phase = 'streaming'
  submit()
  assert.deepEqual(submitted, [])

  s.results.useAnswerStream.phase = 'done'
  submit()
  assert.equal(submitted.length, 1)
  assert.equal(submitted[0].query, '原来的问题')
})

test('Ask 按服务返回的结构化证据渲染，并在问答降级时保留否定和条件', () => {
  const s = setup('Ask')
  const statement = 'Do not use the synthetic credential unless approved.'
  s.results.useAnswerStream = {
    phase: 'done',
    evidence: {
      evidence: [{
        fact_id: 'a'.repeat(32),
        text: statement,
        valid_at: null,
        invalid_at: null,
        source_message_ids: [],
        relation: null,
      }],
      degraded_reason: null,
      rerank_applied: true,
      truncated: false,
    },
    answer: '',
    answerStatus: 'model_failed',
    error: null,
    start: () => {},
    stop: () => {},
    reset: () => {},
  }
  const input = s.find(node => node.type === 'input' && node.props?.maxLength === 4096)
  assert.ok(input)
  input.props.onChange({ target: { value: 'credential?' } })
  const form = s.find(node => node.type === 'form')
  assert.ok(form)
  form.props.onSubmit({ preventDefault() {} })
  assert.ok(s.find(node => node.type === 'p' && node.props?.children === statement))
  assert.ok(s.find(node => node.props?.role === 'status' && String(node.props.children).includes('调用失败')))
})
