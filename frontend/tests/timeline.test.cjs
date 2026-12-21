const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const esbuild = require('esbuild')
const rq = require('@tanstack/react-query')

const apiSource = esbuild.buildSync({
  stdin: {
    contents: "export { api, ApiError } from './lib/api'; export * from './store/auth'; export { useTimeline } from './hooks/queries'",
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

const pageSource = esbuild.buildSync({
  entryPoints: [path.resolve(__dirname, '../src/pages/TimelinePage.tsx')],
  bundle: true,
  platform: 'node',
  format: 'cjs',
  write: false,
  jsx: 'automatic',
  external: ['react', 'react/jsx-runtime', '../components/ui', '../components/PageEmptyState', '../hooks/queries'],
}).outputFiles[0].text

function makeFact(id, text, overrides = {}) {
  return {
    fact_id: id,
    text,
    valid_at: '2026-11-15T10:30:00Z',
    invalid_at: null,
    created_at: '2026-11-15T10:30:00Z',
    expired_at: null,
    sensitive: false,
    source: 'extracted',
    source_message_ids: [],
    relation: null,
    labels: [],
    ...overrides,
  }
}

function setupApi() {
  let handler
  const requests = []
  const mod = { exports: {} }
  let capturedOptions = null
  vm.runInNewContext(apiSource, {
    module: mod,
    exports: mod.exports,
    require(name) {
      if (name === 'react') {
        return {
          ...React,
          useCallback: (fn) => fn,
          useDebugValue: () => {},
          useSyncExternalStore: (_sub, getSnapshot) => getSnapshot(),
          useRef: (initial) => ({ current: initial }),
        }
      }
      if (name === '@tanstack/react-query') {
        return {
          ...rq,
          useInfiniteQuery: (options) => {
            capturedOptions = options
            return { data: undefined, isFetching: false }
          },
        }
      }
      return require(name)
    },
    Headers,
    URLSearchParams,
    AbortController,
    AbortSignal,
    fetch: (url, init) => {
      requests.push({ url, method: init.method ?? 'GET' })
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
    infiniteOptions() {
      mod.exports.useTimeline()
      return capturedOptions
    },
  }
}

function nodes(tree) {
  if (!tree || typeof tree !== 'object') return []
  if (Array.isArray(tree)) return tree.flatMap(nodes)
  const children = [].concat(tree.props?.children ?? [])
  const rendered = typeof tree.type === 'function' ? [tree, ...nodes(tree.type(tree.props))] : [tree]
  return [...rendered, ...children.flatMap(nodes)]
}

function setupPage(listState, viewport = {}) {
  const states = []
  const effects = []
  let cursor = 0
  const mod = { exports: {} }
  let currentList = listState
  const react = {
    ...React,
    useState(initial) {
      const idx = cursor++
      if (!(idx in states)) states[idx] = typeof initial === 'function' ? initial() : initial
      return [states[idx], (value) => { states[idx] = typeof value === 'function' ? value(states[idx]) : value }]
    },
    useEffect(effect) { effects.push(effect) },
    useMemo(build) { return build() },
    useRef(initial) {
      const idx = cursor++
      if (!(idx in states)) states[idx] = { current: initial }
      return states[idx]
    },
  }
  const stub = (name) => Object.defineProperty(
    (props) => React.createElement(name, props, props.children),
    'name',
    { value: name },
  )
  vm.runInNewContext(pageSource, {
    module: mod,
    exports: mod.exports,
    ...viewport,
    require(name) {
      if (name === 'react') return react
      if (name === '../hooks/queries') return { useTimeline: () => currentList }
      if (name === '../components/ui') {
        return {
          Button: stub('Button'),
          ErrorState: stub('ErrorState'),
          PageHeader: stub('PageHeader'),
          Spinner: stub('Spinner'),
          cx: (...parts) => parts.filter(Boolean).join(' '),
        }
      }
      if (name === '../components/PageEmptyState') return { PageEmptyState: stub('PageEmptyState') }
      return require(name)
    },
  })
  const render = () => {
    cursor = 0
    effects.length = 0
    return nodes(mod.exports.default())
  }
  return {
    render,
    runEffects() { return effects.map(effect => effect()) },
    setList(next) { currentList = next },
  }
}

test('时间线接口遵循 /v1/spaces/{space_id}/timeline 契约并拒绝无发生时间的主事实', async () => {
  const s = setupApi()
  const latest = makeFact('1'.repeat(32), '住在上海', { valid_at: '2026-11-15T10:30:00Z' })
  const old = makeFact('2'.repeat(32), '住在杭州', { valid_at: '2025-03-01T02:00:00Z', invalid_at: '2026-11-15T10:30:00Z' })

  s.respond(async () => Response.json({
    items: [{ fact: latest, superseded: [old] }],
    next_cursor: 'cursor_2',
    evaluated_at: '2026-12-07T08:00:00Z',
  }))
  const page = await s.api.timeline({ limit: 60 })
  assert.equal(s.requests[0].url, `/v1/spaces/${s.spaceId}/timeline?limit=60`)
  assert.equal(page.items.length, 1)
  assert.equal(page.items[0].superseded[0].fact_id, old.fact_id)

  s.respond(async () => Response.json({
    items: [{ fact: makeFact('3'.repeat(32), '无发生时间', { valid_at: null }), superseded: [] }],
    next_cursor: null,
    evaluated_at: '2026-12-07T08:00:00Z',
  }))
  await assert.rejects(s.api.timeline(), { status: 502 })
})

test('useTimeline 遇到 A -> B -> A 循环游标时停止翻页', () => {
  const s = setupApi()
  const options = s.infiniteOptions()
  const pageA = { items: [], next_cursor: 'cursor_A', evaluated_at: '2026-12-07T08:00:00Z' }
  const pageB = { items: [], next_cursor: 'cursor_B', evaluated_at: '2026-12-07T08:00:00Z' }
  const pageLoop = { items: [], next_cursor: 'cursor_A', evaluated_at: '2026-12-07T08:00:00Z' }
  assert.equal(options.getNextPageParam(pageA, [pageA], null, [null]), 'cursor_A')
  assert.equal(options.getNextPageParam(pageB, [pageA, pageB], 'cursor_A', [null, 'cursor_A']), 'cursor_B')
  assert.equal(
    options.getNextPageParam(pageLoop, [pageA, pageB, pageLoop], 'cursor_B', [null, 'cursor_A', 'cursor_B']),
    undefined,
  )
})

test('时间线区分三态并在默认收起下点击展开完整 Diff 对比块', () => {
  const evalAt = '2026-12-07T08:00:00.000500Z'
  const currentFact = makeFact('1'.repeat(32), '目前住在上海浦东', { valid_at: evalAt })
  const oldHangzhou = makeFact('2'.repeat(32), '目前住在杭州西湖', { valid_at: '2025-03-01T08:00:00Z', invalid_at: evalAt })
  const oldBeijing = makeFact('3'.repeat(32), '目前住在北京海淀', { valid_at: '2023-01-10T08:00:00Z', invalid_at: '2025-03-01T08:00:00Z' })
  const upcomingFact = makeFact('4'.repeat(32), '计划去东京出差', { valid_at: '2026-12-07T08:00:00.000501Z' })
  const expiredFact = makeFact('5'.repeat(32), '川西自驾游', { valid_at: '2025-10-01T08:00:00Z', invalid_at: evalAt })

  const p = setupPage({
    isLoading: false,
    isFetching: false,
    isFetchingNextPage: false,
    hasNextPage: false,
    isFetchNextPageError: false,
    error: null,
    paginationError: null,
    refetch: () => {},
    fetchNextPage: () => {},
    data: {
      pages: [{
        evaluated_at: evalAt,
        next_cursor: null,
        items: [
          { fact: upcomingFact, superseded: [] },
          { fact: currentFact, superseded: [oldHangzhou, oldBeijing] },
          { fact: expiredFact, superseded: [] },
        ],
      }],
    },
  })

  // 初始渲染：三态标签准确，Diff 块默认收起，无旧记录条目不显示按钮。
  let tree = p.render()
  const dots = tree.filter(n => n.type === 'span' && n.props?.role === 'img').map(n => n.props['aria-label'])
  assert.deepEqual(dots, ['尚未生效', '有效', '已失效'])
  const toggles = tree.filter(n => n.type === 'button' && 'aria-expanded' in (n.props ?? {}))
  assert.equal(toggles.length, 1)
  assert.equal(toggles[0].props['aria-expanded'], false)
  assert.equal(toggles[0].props.children, '2 条旧记录')
  assert.equal(tree.some(n => n.props?.children === '目前住在杭州西湖'), false)

  // 点击展开：显示旧记录（按从旧到新：北京 -> 杭州）和最新记录（+ 上海）。
  toggles[0].props.onClick()
  tree = p.render()
  const diffLines = tree
    .filter(n => typeof n.props?.className === 'string' && (n.props.className.includes('timeline-diff-del') || n.props.className.includes('timeline-diff-add')))
    .map(n => {
      const spans = nodes(n).filter(child => child.type === 'span')
      return [spans[0].props.children, spans[2].props.children]
    })
  assert.deepEqual(diffLines, [
    ['−', '目前住在北京海淀'],
    ['−', '目前住在杭州西湖'],
    ['+', '目前住在上海浦东'],
  ])

  // 再次点击收起。
  const closeBtn = tree.find(n => n.type === 'button' && n.props?.['aria-expanded'] === true)
  assert.equal(closeBtn.props.children, '收起 2 条旧记录')
  closeBtn.props.onClick()
  tree = p.render()
  assert.equal(tree.some(n => n.props?.children === '目前住在杭州西湖'), false)
})

test('时间线遇到重复游标错误时保留已加载条目并提供重新加载', () => {
  let retried = 0
  const p = setupPage({
    isLoading: false,
    isFetching: false,
    isFetchingNextPage: false,
    hasNextPage: false,
    isFetchNextPageError: false,
    error: null,
    paginationError: '分页响应异常，请重新加载',
    refetch: () => { retried++ },
    fetchNextPage: () => {},
    data: {
      pages: [{
        evaluated_at: '2026-12-07T08:00:00Z',
        next_cursor: 'cursor_A',
        items: [{ fact: makeFact('1'.repeat(32), '已加载的时间线事实'), superseded: [] }],
      }],
    },
  })
  const tree = p.render()
  assert.ok(tree.some(n => n.props?.children === '已加载的时间线事实'))
  const error = tree.find(n => n.type === 'ErrorState')
  assert.equal(error.props.message, '分页响应异常，请重新加载')
  error.props.onRetry()
  assert.equal(retried, 1)
})

function textContent(node) {
  if (node == null || typeof node === 'boolean') return ''
  if (typeof node === 'string' || typeof node === 'number') return String(node)
  if (Array.isArray(node)) return node.map(textContent).join('')
  return textContent(node.props?.children)
}

test('时间线按年月与同日分组、年份不重复展示，并生成右侧年月导航尺', () => {
  const evalAt = '2026-12-20T00:00:00Z'
  // 使用不带 Z 的本地时间字符串，确保在不同时区下年月日与时分完全确定。
  const p = setupPage({
    isLoading: false,
    isFetching: false,
    isFetchingNextPage: false,
    hasNextPage: false,
    isFetchNextPageError: false,
    error: null,
    paginationError: null,
    refetch: () => {},
    fetchNextPage: () => {},
    data: {
      pages: [{
        evaluated_at: evalAt,
        next_cursor: null,
        items: [
          { fact: makeFact('a'.repeat(32), '第一条 14:32', { valid_at: '2026-12-13T14:32:08' }), superseded: [] },
          { fact: makeFact('b'.repeat(32), '同分钟第二条', { valid_at: '2026-12-13T14:32:45' }), superseded: [] },
          { fact: makeFact('c'.repeat(32), '同日更早时间', { valid_at: '2026-12-13T09:15:20' }), superseded: [] },
          { fact: makeFact('d'.repeat(32), '同年上月零点', { valid_at: '2026-11-15T00:00:00' }), superseded: [] },
          { fact: makeFact('e'.repeat(32), '跨年记录', { valid_at: '2025-10-01T08:00:00' }), superseded: [] },
        ],
      }],
    },
  })

  const tree = p.render()
  const sections = tree.filter(n => n.type === 'section')
  assert.deepEqual(
    sections.map(s => s.props['aria-label']),
    ['2026 年 12 月', '2026 年 11 月', '2025 年 10 月'],
  )

  // 每个分组标题仅展示月份，年份只在首组和跨年时出现一次，不重复拼接年月。
  const headers = sections.map(s => textContent(s.props.children[0]))
  assert.deepEqual(headers, ['12月2026年', '11月', '10月2025年'])

  // 同一天的三条记录聚合到一张日卡中，共 3 个日历小方块（13日 / 15日 / 01日）。
  const dateTiles = tree.filter(n => typeof n.props?.className === 'string' && n.props.className.includes('timeline-date-tile'))
  assert.deepEqual(dateTiles.map(textContent), ['周日13', '周日15', '周三01'])
  const dayCards = tree.filter(n => n.type === 'ul' && n.props?.className === 'timeline-day-card')
  assert.equal(dayCards.length, 3)

  // 右侧 <time> 展示精简时分（00:00:00 留空），气泡保留完整时间戳。
  const times = tree.filter(n => n.type === 'time')
  assert.deepEqual(times.map(textContent), ['14:32', '14:32', '09:15', '', '08:00'])
  assert.equal(times[0].props['data-tooltip'], '2026/12/13 14:32:08')
  assert.equal(times[1].props['data-tooltip'], '2026/12/13 14:32:45')
  assert.equal(times[3].props['data-tooltip'], '2026/11/15 00:00:00')

  // 右侧年月导航尺包含 3 个月份入口，默认激活最新月份。
  const nav = tree.find(n => n.type === 'nav' && n.props?.['aria-label'] === '年月导航')
  assert.ok(nav)
  const navButtons = nodes(nav).filter(n => n.type === 'button')
  assert.deepEqual(navButtons.map(textContent), ['12月', '11月', '10月'])
  assert.equal(navButtons[0].props['data-active'], 'true')
  assert.equal(navButtons[1].props['data-active'], 'false')
})

test('跳转到短月份时保留高亮，手动滚动到页底时选中最后一个月', () => {
  const scrollingElement = { scrollHeight: 1350, clientHeight: 600 }
  const listeners = new Map()
  const timers = new Map()
  let nextTimer = 0
  const requests = []
  const window = {
    scrollY: 0,
    getComputedStyle() { return { scrollMarginTop: '92px' } },
    matchMedia() { return { matches: false } },
    scrollTo(options) { requests.push(options) },
    addEventListener(name, callback) { listeners.set(name, callback) },
    removeEventListener(name) { listeners.delete(name) },
    setTimeout(callback) { timers.set(++nextTimer, callback); return nextTimer },
    clearTimeout(timer) { timers.delete(timer) },
  }
  const scroll = (top) => {
    window.scrollY = top
    listeners.get('scroll')()
  }
  const p = setupPage({
    data: { pages: [{
      evaluated_at: '2026-12-20T00:00:00Z',
      items: ['2026-12-12', '2026-11-12', '2026-10-12'].map((date, index) => ({
        fact: makeFact(String(index), date, { valid_at: `${date}T12:00:00` }),
        superseded: [],
      })),
    }] },
  }, { window, document: { scrollingElement } })
  const tree = p.render()
  const sections = tree.filter(node => node.type === 'section')
  sections.forEach((section, index) => section.ref({
    getBoundingClientRect: () => ({ top: [240, 680, 1160][index] - window.scrollY }),
  }))
  const [cleanup] = p.runEffects()
  const currentMonth = () => textContent(p.render().find(node => node.props?.['aria-current'] === 'true'))
  const nav = tree.find(node => node.type === 'nav')
  const buttons = nodes(nav).filter(node => node.type === 'button')

  buttons[2].props.onClick()
  assert.equal(requests[0].behavior, 'smooth')
  assert.equal(requests[0].top, 750)
  scroll(590)
  assert.equal(currentMonth(), '10月')
  scroll(750)
  assert.equal(currentMonth(), '10月')
  assert.equal(timers.size, 0)

  scroll(700)
  assert.equal(currentMonth(), '11月')
  scroll(749.5)
  assert.equal(currentMonth(), '10月')

  buttons[0].props.onClick()
  scroll(630)
  assert.equal(currentMonth(), '12月')
  const [timerId, finish] = [...timers.entries()][0]
  timers.delete(timerId)
  finish()
  assert.equal(currentMonth(), '11月')
  cleanup()
  assert.equal(listeners.size, 0)
})
