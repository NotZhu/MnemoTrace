const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const esbuild = require('esbuild')
const React = require('react')

const source = esbuild.buildSync({
  entryPoints: [path.resolve(__dirname, '../src/pages/Facts.tsx')],
  bundle: true, platform: 'node', format: 'cjs', write: false, jsx: 'automatic',
  external: ['../store/auth', './SpacePicker', 'react', 'react/jsx-runtime', '../components/ui', '../components/Modal', '../components/Toast', '../hooks/queries', '../store/preferences'],
}).outputFiles[0].text
function nodes(tree) {
  if (!tree || typeof tree !== 'object') return []
  return [tree, ...(Array.isArray(tree) ? tree : [].concat(tree.props?.children ?? [], tree.props?.footer ?? [], tree.props?.action ?? [])).flatMap(nodes)]
}
function setup({ empty = false, hideSensitive = false } = {}) {
  const states = [], effects = [], queries = [], preferences = { state: 'current', categories: [], hideSensitive }
  let queryResult = {}, retries = 0, nextPages = 0
  let cursor, effectCursor, pending
  const timers = []
  const mutation = () => ({ mutate() {} })
  const moduleData = { exports: {} }
  const sampleFact = {
    fact_id: 'a'.repeat(32),
    text: 'Synthetic fact',
    valid_at: '2026-12-05T08:00:00Z',
    invalid_at: null,
    created_at: '2026-12-05T08:00:00Z',
    expired_at: null,
    sensitive: false,
    source: 'extracted',
    source_message_ids: [],
    relation: null,
    labels: ['technology'],
  }
  vm.runInNewContext(source, { module: moduleData, exports: moduleData.exports,
    window: {
      setTimeout: (fn) => { timers.push(fn); return timers.length },
      clearTimeout: () => {},
    },
    require(name) {
      if (name === 'react') return { ...React, useRef: () => ({ current: null }),
        useState(initial) { const index = cursor++; if (!(index in states)) states[index] = initial; return [states[index], value => { states[index] = typeof value === 'function' ? value(states[index]) : value }] },
        useEffect(callback, deps) { const index = effectCursor++; if (!effects[index] || deps.some((value, i) => !Object.is(value, effects[index][i]))) { effects[index] = deps; pending.push(callback) } },
      }
      if (name === '../store/preferences') return { useSpacePreference: (_, field) => [preferences[field], value => { preferences[field] = typeof value === 'function' ? value(preferences[field]) : value }] }
      if (name === '../hooks/queries') return { useDeleteFact: mutation, useFactSources: () => ({}),
        useFacts(params) {
          queries.push(params)
          return {
            isSuccess: true,
            hasNextPage: !empty,
            fetchNextPage: () => { nextPages++ },
            refetch: () => { retries++ },
            data: { pages: [{ items: empty ? [] : [sampleFact], next_cursor: empty ? null : 'next-page', evaluated_at: '2026-12-05T08:00:00Z' }] },
            ...queryResult,
          }
        },
      }
      if (name === '../components/ui') return new Proxy({}, { get: (_, prop) => ({ [prop]: () => null })[prop] })
      if (name === '../components/Modal') return { Modal: () => null, ConfirmDialog: () => null }
      if (name === '../components/Toast') return { toast: {} }
      return require(name)
    },
  })
  function render() { cursor = effectCursor = 0; pending = []; const tree = moduleData.exports.default(); pending.forEach(effect => effect()); return tree }
  function flushTimers() { while (timers.length) timers.shift()(); render() }
  const find = predicate => nodes(render()).find(predicate)
  return { render, flushTimers, preferences, queries,
    fact: overrides => ({ ...sampleFact, ...overrides }),
    setResult: result => { queryResult = result }, retries: () => retries, nextPages: () => nextPages,
    categoryFilter: () => find(node => node.type?.name === 'CategoryFilter'),
    select: label => find(node => node.type?.name === 'FilterSelect' && node.props.label === label),
    search: value => { find(node => node.type === 'input').props.onChange({ target: { value } }); render(); flushTimers() },
    button: label => find(node => node.props?.children === label || (node.type === 'button' && node.props['aria-label'] === label)),
    query() { render(); return queries.at(-1) },
  }
}

test('标签筛选和状态下拉框位于隐藏敏感开关左侧', () => {
  const s = setup(), controls = nodes(s.render()).filter(node => ['FilterSelect', 'CategoryFilter'].includes(node.type?.name) || node.props?.role === 'switch')
  assert.deepEqual(controls.map(node => node.props.label ?? node.props['aria-label'] ?? node.type.name), ['CategoryFilter', '事实状态', '隐藏敏感'])
  assert.deepEqual(Array.from(s.categoryFilter().props.value), [])
  assert.equal(s.select('事实状态').props.value, 'current')
})

test('加载时保留开关和筛选，旧列表及分页一起退出', () => {
  const s = setup()
  s.categoryFilter().props.onChange(['professional_details', 'technology'])
  s.setResult({ data: undefined, isLoading: true, isFetching: true, isSuccess: false, hasNextPage: false })
  s.button('隐藏敏感').props.onClick()
  assert.equal(s.query().include_sensitive, false)
  const tree = nodes(s.render())
  assert.ok(tree.some(n => n.type?.name === 'Spinner'))
  assert.equal(s.button('加载更多'), undefined)
  assert.equal(tree.some(n => n.type?.name === 'PageEmptyState'), false)
})

test('失败时工具栏和当前查询重试仍可用，不误报空结果', () => {
  const s = setup()
  s.setResult({ data: undefined, isLoading: false, isError: true, isSuccess: false, hasNextPage: false, error: new Error('synthetic failure') })
  assert.ok(s.button('隐藏敏感'))
  assert.ok(nodes(s.render()).some(n => n.props?.message === 'synthetic failure'))
  nodes(s.render()).find(n => n.props?.message === 'synthetic failure').props.onRetry()
  assert.equal(s.retries(), 1)
  assert.equal(nodes(s.render()).some(n => n.type?.name === 'PageEmptyState'), false)
})

test('占位列表标明更新并禁用加载更多', () => {
  const s = setup()
  s.setResult({ isPlaceholderData: true, isFetching: true })
  assert.equal(s.button('加载更多').props.disabled, true)
  assert.ok(nodes(s.render()).some(n => n.props?.children === '正在更新事实…'))
})

test('全部状态用服务端参考时间区分尚未生效、生效时刻和失效时刻', () => {
  const s = setup()
  const evaluated_at = '2026-12-05T08:00:00.000500Z'
  s.select('事实状态').props.onChange('all')
  const items = [
    s.fact({ fact_id: 'a'.repeat(32), valid_at: '2026-12-05T08:00:00.000501Z' }),
    s.fact({ fact_id: 'b'.repeat(32), valid_at: evaluated_at }),
    s.fact({ fact_id: 'c'.repeat(32), invalid_at: evaluated_at }),
    s.fact({ fact_id: 'd'.repeat(32), invalid_at: '2026-12-05T08:00:00.000501Z' }),
  ]
  s.setResult({ data: { pages: [{ items, evaluated_at, next_cursor: null }] } })
  const spans = nodes(s.render()).filter(node => node.type === 'li').map(row =>
    nodes(row).find(node => node.type === 'span' && 'data-validity' in (node.props ?? {})))
  assert.deepEqual(spans.map(node => node.props['data-validity']), ['upcoming', 'current', 'expired', 'current'])
  assert.ok(spans[0].props.className.includes('text-ghost/75') && !spans[0].props.className.includes('line-through'))
  assert.ok(spans[2].props.className.includes('text-ghost/75') && spans[2].props.className.includes('line-through'))
  assert.ok(spans[1].props.className.includes('text-foreground'))
})

test('循环游标保留已加载事实并提供重新加载入口', () => {
  const s = setup()
  const paginationError = '事实列表返回了重复游标，请重新加载。'
  s.setResult({ paginationError, hasNextPage: false })
  assert.ok(s.button('Synthetic fact'))
  assert.equal(s.button('加载更多'), undefined)
  nodes(s.render()).find(node => node.props?.message === paginationError).props.onRetry()
  assert.equal(s.retries(), 1)
  assert.equal(s.nextPages(), 0)
})

test('旧空列表不能被解释成新搜索无结果，成功响应后按有无筛选区分空态文案', () => {
  const s = setup({ empty: true, hideSensitive: true })
  s.setResult({ isPlaceholderData: true, isFetching: true })
  assert.equal(nodes(s.render()).some(n => n.type?.name === 'PageEmptyState'), false)
  s.setResult({ isPlaceholderData: false, isFetching: false })
  let empty = nodes(s.render()).find(node => node.type?.name === 'PageEmptyState')
  assert.equal(empty?.props.title, '没有匹配的事实')
  s.select('事实状态').props.onChange('all')
  empty = nodes(s.render()).find(node => node.type?.name === 'PageEmptyState')
  assert.equal(empty?.props.title, '还没有事实记录')
})

test('问答页保留全局错误提示，其他页面使用局部错误反馈', () => {
  const layout = esbuild.buildSync({
    entryPoints: [path.resolve(__dirname, '../src/components/Layout.tsx')],
    bundle: true, platform: 'node', format: 'cjs', write: false, jsx: 'automatic',
    external: ['react', 'react/jsx-runtime', 'react-router-dom', './GlobalErrorBanner', './Sidebar', './Topbar', './Toast', '../store/queryErrors', '../store/auth'],
  }).outputFiles[0].text
  for (const route of ['/dashboard', '/facts', '/timeline', '/ask', '/profile', '/graph', '/settings']) {
    const moduleData = { exports: {} }, Outlet = () => null, GlobalErrorBanner = () => null
    vm.runInNewContext(layout, { module: moduleData, exports: moduleData.exports, require(name) {
      if (name === 'react') return { ...React, useEffect() {}, useState: () => [false, () => {}], useRef: current => ({ current }) }
      if (name === 'react-router-dom') return { Outlet, useLocation: () => ({ pathname: route }), useMatch: pattern => route === pattern }
      if (name === './GlobalErrorBanner') return { GlobalErrorBanner }
      if (name === '../store/auth') return {useAuth: select => select({spaceId:'synthetic-space'})}
      if (name === '../store/queryErrors') return { useQueryErrors: selector => selector({ failures: [{ message: 'synthetic failure' }] }) }
      if (name.startsWith('./')) return new Proxy({}, { get: () => () => null })
      return require(name)
    } })
    assert.equal(nodes(moduleData.exports.default()).some(n => n.type === Outlet), true, route)
    assert.equal(nodes(moduleData.exports.default()).some(n => n.type === GlobalErrorBanner), route === '/ask', route)
  }
})

test('分类、历史状态和搜索词共同送入服务查询，支持游标加载更多', () => {
  const s = setup()
  s.button('加载更多').props.onClick()
  assert.equal(s.nextPages(), 1)
  s.categoryFilter().props.onChange(['professional_details', 'technology'])
  s.select('事实状态').props.onChange('history')
  s.search('synthetic')
  const query = s.query()
  assert.deepEqual(Array.from(query.labels), ['professional_details', 'technology'])
  assert.equal(query.state, 'history')
  assert.equal(query.q, 'synthetic')
  assert.equal(query.include_sensitive, true)
  s.select('事实状态').props.onChange('all')
  assert.equal(s.query().state, 'all')
})

test('无结果时展示空状态且不显示重置筛选按钮', () => {
  const s = setup({ empty: true, hideSensitive: true })
  s.categoryFilter().props.onChange(['professional_details', 'technology'])
  s.select('事实状态').props.onChange('all')
  s.search('不存在的合成内容')
  const empty = nodes(s.render()).find(node => node.type?.name === 'PageEmptyState')
  assert.equal(empty.props.footer, undefined)
  assert.equal(s.button('重置筛选'), undefined)
})
