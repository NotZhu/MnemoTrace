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
    useSessions: {}, useSessionMessages: {}, useFactSources: {}, useProfileFacts: {},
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
      if (name === '../lib/api') return { apiBaseUrl: () => 'http://synthetic', ApiError: class ApiError extends Error {} }
      if (name === '../store/preferences') {
        const defaults = { state: 'current', categories: [], topK: 10, sourceTopK: 0, asOf: '', hideSensitive: true, generateAnswer: true, preferRecent: false, graphEnabled: false }
        return { useSpacePreference: (_page, field) => react.useState(field in defaults ? defaults[field] : false) }
      }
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

test('Facts 点击事实块查看来源且仅保留删除按钮，不提供编辑或敏感标记修改按钮', () => {
  const s = setup('Facts')
  const sourceTrigger = s.find(n => n.type === 'button' && n.props['aria-label'] === '查看来源')
  assert.ok(sourceTrigger)
  assert.ok(s.find(n => n.props.children === 'synthetic original'))
  assert.equal(s.find(n => n.type === 'FileSearch'), undefined)
  assert.equal(s.find(n => n.props['aria-label'] === '编辑'), undefined)
  assert.equal(s.find(n => n.props['aria-label'] === '标为敏感'), undefined)
  assert.ok(s.find(n => n.props['aria-label'] === '删除'))
})

test('会话记录默认展开首条会话，显示预览与计数胶囊并支持切换与分页', () => {
  const s = setup('Conversations')
  s.results.useSessions = { data: { pages: [{ items: [] }] } }
  assert.equal(s.find(n => n.type === 'PageEmptyState').props.title, '这个空间还没有会话')
  assert.equal(s.find(n => n.type === 'Card' || n.type === 'CardTitle'), undefined)

  const first = 'a'.repeat(32), second = 'b'.repeat(32)
  const createdAt = '2026-12-05T03:12:00Z'
  const requests = []
  s.results.useSessions = {
    data: {
      pages: [{
        items: [
          { session_id: first, created_at: createdAt, preview: '合成会话摘要', message_count: 6, fact_count: 3 },
          { session_id: second, created_at: createdAt, preview: null, message_count: 0, fact_count: 0 },
        ],
      }],
    },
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

  const sessionButtons = () => s.nodes().filter(n => n.type === 'button' && 'onClick' in n.props && !('aria-pressed' in n.props))
  const expandButton = () => s.find(n => n.type === 'button' && 'aria-pressed' in n.props)
  const spans = () => s.nodes().filter(n => n.type === 'span').map(n => n.props.children)
  assert.ok(spans().includes('合成会话摘要'))
  assert.ok(spans().includes('暂无对话内容'))
  assert.ok(spans().includes('6 条消息'))
  assert.ok(spans().includes('3 条记忆'))
  assert.equal(sessionButtons()[0].props['aria-current'], 'true')
  assert.equal(sessionButtons()[1].props['aria-current'], undefined)
  assert.equal(expandButton().props['aria-pressed'], false)
  assert.equal(expandButton().props.title, undefined)
  expandButton().props.onClick()
  assert.equal(expandButton().props['aria-pressed'], true)
  expandButton().props.onClick()
  assert.equal(expandButton().props['aria-pressed'], false)
  assert.deepEqual(s.nodes().filter(n => n.type === 'p').map(n => n.props.children), ['合成第一条', '合成第二条'])
  assert(requests.length > 0 && requests.every(id => id === first))

  // 再次点击当前选中项保持展开，不会关闭右侧对话流。
  sessionButtons()[0].props.onClick()
  assert.equal(sessionButtons()[0].props['aria-current'], 'true')
  assert.deepEqual(s.nodes().filter(n => n.type === 'p').map(n => n.props.children), ['合成第一条', '合成第二条'])

  const loadMoreButtons = s.nodes().filter(n => n.type === 'Button' && n.props.children.includes('加载更多'))
  assert.equal(loadMoreButtons.length, 2)
  loadMoreButtons[0].props.onClick()
  loadMoreButtons[1].props.onClick()
  assert(requests.includes('sessions-next'))
  assert(requests.includes('messages-next'))

  sessionButtons()[1].props.onClick()
  assert.equal(sessionButtons()[0].props['aria-current'], undefined)
  assert.equal(sessionButtons()[1].props['aria-current'], 'true')
  assert.equal(s.find(n => n.type === 'p' && n.props.children === '合成第一条'), undefined)
  assert.ok(s.find(n => n.type === 'p' && n.props.children === '这个会话暂无原文'))
})

test('搜索会话时只展示匹配的原文，清空搜索后恢复手动选择', () => {
  const s = setup('Conversations')
  const first = 'a'.repeat(32), second = 'b'.repeat(32)
  const created_at = '2026-12-05T03:12:00Z'
  const items = [
    { session_id: first, preview: '旅行计划', created_at },
    { session_id: second, preview: '学习计划', created_at },
  ]
  s.results.useSessions = { data: { pages: [{ items }] } }
  const requests = []
  s.results.useSessionMessages = id => {
    requests.push(id)
    return { data: { pages: [{ items: [] }] } }
  }
  const search = value => s.find(n => n.type === 'input').props.onChange({ target: { value } })
  const buttons = () => s.nodes().filter(n => n.type === 'button' && 'aria-current' in n.props)
  buttons()[1].props.onClick()
  search('计划')
  assert.equal(buttons()[1].props['aria-current'], 'true')
  assert.equal(requests.at(-1), second)
  search('旅行')
  assert.equal(buttons()[0].props['aria-current'], 'true')
  assert.equal(requests.at(-1), first)
  search('无匹配')
  requests.length = 0
  assert.ok(s.find(n => n.props.role === 'status' && n.props.children === '没有匹配的会话'))
  assert.deepEqual(requests, [])
  s.find(n => n.props['aria-label'] === '清空搜索').props.onClick()
  assert.equal(buttons()[1].props['aria-current'], 'true')
  assert.equal(requests.at(-1), second)
})

test('会话或原文读取失败时重试对应请求，分页失败保留已加载的原文', () => {
  const s = setup('Conversations')
  s.results.useSessions = { isError: true }
  s.find(n => n.type === 'ErrorState').props.onRetry()
  assert.deepEqual(s.retries, ['useSessions'])
  assert.equal(s.find(n => n.type === 'PageEmptyState'), undefined)

  const created_at = '2026-12-05T03:12:00Z'
  s.results.useSessions = {
    data: { pages: [{ items: [{ session_id: 'a'.repeat(32), created_at, preview: '首条消息', message_count: 1, fact_count: 0 }] }] },
  }
  let nextRetries = 0
  s.results.useSessionMessages = {
    isError: true, isFetchNextPageError: true,
    data: { pages: [{ items: [{ message_id: '1', role: 'user', content: '合成已加载原文', recorded_at: created_at }] }] },
    fetchNextPage: () => nextRetries++,
  }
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

test('总览内容区不读取空间名，展示统计与事实分类入口', () => {
  const s = setup('Dashboard')
  s.results.useCurrentSpace = () => assert.fail('总览仍在读取空间名')
  s.results.useSpaceStats = { data: { current_fact_count: 0, historical_fact_count: 0, session_count: 0, message_count: 0 } }
  assert.equal(s.find(n => n.type === 'PageHeader').props.title, '总览')
  assert.equal(s.find(n => n.type === 'h1'), undefined)
  assert.equal(s.find(n => n.type === 'Link'), undefined)
  assert.ok(s.find(n => n.type === 'DashboardHighlights'))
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
  return {profile: {basic: [{text: 'Synthetic profile text', fact_ids: ['a']}],
    preferences: [], constraints: [], communication_preferences: []},
    updated_at: '2026-01-01T00:00:00Z', next_retry_at: null, refresh_status: 'succeeded',
    refresh_error: null, ...overrides}
}

test('Profile 只在点击时刷新，进行中禁用重复提交，失败保留缓存并重新请求刷新', () => {
  const s = setup('Profile')
  const actionBtn = () => s.find(n => n.type === 'button' && n.props?.['data-profile-action'] === 'refresh')
  const textOf = node => (typeof node === 'string' ? node : [].concat(node?.props?.children ?? []).flat(Infinity).map(textOf).join(''))
  s.results.useProfile = {data: profileData()}
  s.render()
  assert.equal(s.mutations.length, 0)
  const refresh = actionBtn()
  assert.ok(refresh)
  assert.match(textOf(refresh), /刷新画像/)
  refresh.props.onClick()
  assert.equal(s.mutations[0].name, 'useRefreshProfile')
  s.results.useProfile = {data: profileData({refresh_status: 'running'})}
  assert.equal(actionBtn().props.disabled, true)
  assert.equal(actionBtn().props['data-state'], 'running')
  assert.match(textOf(actionBtn()), /刷新中…/)
  assert.ok(s.find(n => n.type === 'span' && typeof n.props?.children === 'string' && n.props.children.startsWith('更新于 ')))
  s.results.useProfile = {data: profileData({refresh_status: 'queued', next_retry_at: '2026-01-01T00:00:00Z'})}
  assert.ok(s.find(n => n.props?.role === 'status' && /^将于 .+ 自动重试$/.test(textOf(n))))
  assert.ok(s.find(n => n.type === 'span' && typeof n.props?.children === 'string' && n.props.children.startsWith('更新于 ')))
  s.results.useProfile = {data: profileData({refresh_status: 'succeeded'})}
  assert.equal(actionBtn().props['data-state'], 'done')
  assert.match(textOf(actionBtn()), /已刷新/)
  s.results.useProfile = {data: profileData({refresh_status: 'failed', refresh_error: {code: 'invalid_model_output'}})}
  assert.ok(s.find(n => n.type === 'span' && n.props.children === 'Synthetic profile text'))
  assert.ok(s.find(n => n.props?.role === 'alert' && textOf(n).includes('本次整理结果异常，已保留上次画像')))
  const retry = actionBtn()
  assert.match(textOf(retry), /刷新画像/)
  retry.props.onClick()
  assert.deepEqual(s.mutations.at(-1), {name: 'useRefreshProfile', args: []})
})

test('Profile 区分尚未生成、生成中、首次失败和成功生成空画像', () => {
  const s = setup('Profile')
  const actionBtn = () => s.find(n => n.type === 'button' && n.props?.['data-profile-action'] === 'refresh')
  const emptyState = () => s.find(n => n.type === 'PageEmptyState')
  const textOf = node => (typeof node === 'string' ? node : [].concat(node?.props?.children ?? []).flat(Infinity).map(textOf).join(''))
  s.results.useProfile = {data: profileData({profile: null, updated_at: null})}
  assert.equal(emptyState()?.props.title, '尚未生成画像')
  assert.equal(emptyState()?.props.hint, undefined)
  assert.equal(emptyState()?.props.footer, undefined)
  assert.match(textOf(actionBtn()), /生成画像/)
  s.results.useProfile = {data: profileData({profile: null, updated_at: null, refresh_status: 'queued'})}
  assert.equal(emptyState()?.props.title, '正在生成画像…')
  assert.equal(actionBtn().props.disabled, true)
  assert.match(textOf(actionBtn()), /生成中…/)
  s.results.useProfile = {data: profileData({profile: null, updated_at: null, refresh_status: 'queued', next_retry_at: '2026-01-01T00:00:00Z'})}
  assert.match(emptyState()?.props.title ?? '', /^将于 .+ 自动重试$/)
  s.results.useProfile = {data: profileData({profile: null, updated_at: null, refresh_status: 'running'})}
  assert.equal(emptyState()?.props.title, '正在生成画像…')
  s.results.useProfile = {data: profileData({profile: null, updated_at: null, refresh_status: 'failed', refresh_error: {code: 'invalid_model_output'}})}
  assert.equal(emptyState()?.props.title, '未能生成画像')
  assert.equal(emptyState()?.props.hint, undefined)
  assert.ok(s.find(n => n.type === 'ErrorBanner' && n.props.message === '本次整理结果异常，请稍后重试'))
  assert.match(textOf(actionBtn()), /重新生成/)
  s.results.useProfile = {data: profileData({profile: {}})}
  assert.equal(emptyState()?.props.title, '当前没有可展示的画像条目')
  assert.equal(emptyState()?.props.hint, undefined)
})

test('Profile 按协议栏目顺序展示，不依赖响应对象的键顺序', () => {
  const s = setup('Profile')
  const entry = { text: 'Synthetic entry', fact_ids: ['a'] }
  s.results.useProfile = { data: profileData({ profile: { constraints: [entry], basic: [entry] } }) }
  assert.deepEqual(s.nodes().filter(node => node.type === 'h2').flatMap(node => node.props.children).filter(Boolean),
    ['基本信息', '约束与禁止事项'])
})

test('Profile 默认隐藏关联事实，点击胶囊弹出气泡展示依据并支持收起', () => {
  const s = setup('Profile')
  const factId = 'f'.repeat(32)
  s.results.useProfile = { data: profileData({ profile: { basic: [{ text: '偏好深色模式', fact_ids: [factId] }] } }) }
  s.results.useProfileFacts = {
    data: {
      facts: [{
        fact_id: factId, text: '用户长期开启深色模式', valid_at: '2026-10-01T00:00:00Z',
        invalid_at: null, recorded_at: '2026-10-01T00:00:00Z', expired_at: null,
        sensitive: false, source: 'extracted', source_message_ids: [], relation: null, labels: [],
      }],
      failedFactIds: [],
    },
  }
  assert.equal(s.find(n => n.props?.['data-profile-popover'] === 'true'), undefined)
  const pill = s.find(n => n.props?.['data-profile-pill'] === 'true')
  assert.ok(pill)
  pill.props.onClick({ currentTarget: { getBoundingClientRect: () => ({ left: 40, top: 460, bottom: 520 }) } })
  const popover = s.find(n => n.props?.['data-profile-popover'] === 'true')
  assert.ok(popover)
  assert.equal(popover.props['data-placement'], 'top')
  assert.ok(s.find(n => n.type === 'p' && n.props.children === '用户长期开启深色模式'))
  const close = s.find(n => n.type === 'button' && n.props['aria-label'] === '关闭事实依据')
  close.props.onClick()
  assert.equal(s.find(n => n.props?.['data-profile-popover'] === 'true'), undefined)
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

  s.find(node => node.type === 'textarea').props.onChange({ target: { value: '原来的问题' } })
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
      source_messages: null,
      source_messages_truncated: false,
      truncated: false,
    },
    answer: '',
    answerStatus: 'model_failed',
    error: null,
    start: () => {},
    stop: () => {},
    reset: () => {},
  }
  const input = s.find(node => node.type === 'textarea' && node.props?.maxLength === 4096)
  assert.ok(input)
  input.props.onChange({ target: { value: 'credential?' } })
  const form = s.find(node => node.type === 'form')
  assert.ok(form)
  form.props.onSubmit({ preventDefault() {} })
  assert.ok(s.find(node => node.type === 'p' && node.props?.children === statement))
  assert.ok(s.find(node => node.props?.role === 'status' && String(node.props.children).includes('调用失败')))
})
