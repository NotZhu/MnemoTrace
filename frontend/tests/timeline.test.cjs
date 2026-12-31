const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const React = require('react')
const esbuild = require('esbuild')
const rq = require('@tanstack/react-query')

const apiSource = esbuild.buildSync({
  stdin: {
    contents: "export { api, ApiError } from './lib/api'; export * from './store/auth'; export { qk, useDeleteFact, usePurgeSpace, useTimeline, useTimelineMonth } from './hooks/queries'",
    resolveDir: path.resolve(__dirname, '../src'),
    loader: 'ts',
  },
  bundle: true,
  platform: 'node',
  format: 'cjs',
  write: false,
  external: ['react-router-dom', 'react', '@tanstack/react-query'],
  define: { 'import.meta.env.VITE_API_BASE': '""' },
}).outputFiles[0].text

const pageSource = esbuild.buildSync({
  entryPoints: [path.resolve(__dirname, '../src/pages/TimelinePage.tsx')],
  bundle: true,
  platform: 'node',
  format: 'cjs',
  write: false,
  jsx: 'automatic',
  external: ['react-router-dom', 'react', 'react/jsx-runtime', '../components/ui', '../components/PageEmptyState', '../hooks/queries', '../store/auth', '../store/timelineView'],
}).outputFiles[0].text

function makeFact(id, text, overrides = {}) {
  return {
    fact_id: id,
    text,

    created_at: '2026-11-15T10:30:00Z',
    expired_at: null,
    sensitive: false,
    source: 'extracted',
    source_message_ids: [],
    relation: null,
    labels: [],
    kind: 'STATE',
    schedule: null,
    ...overrides,
    valid_at: overrides.valid_at === null ? null : { value: overrides.valid_at ?? '2026-11-15T10:30:00Z', precision: 'SECOND' },
    invalid_at: overrides.invalid_at ? { value: overrides.invalid_at, precision: 'SECOND' } : null,
  }
}

function setupApi() {
  let handler
  const requests = []
  const mod = { exports: {} }
  let capturedOptions = null
  let capturedMutationOptions = null
  const queryClient = new rq.QueryClient()
  vm.runInNewContext(apiSource, {
    module: mod,
    exports: mod.exports,
    require(name) {
      if (name === 'react-router-dom') return { useOutletContext: () => 'UTC' }
      if (name === 'react') {
        return {
          ...React,
          useCallback: (fn) => fn,
          useDebugValue: () => {},
          useEffect: () => {},
          useSyncExternalStore: (_sub, getSnapshot) => getSnapshot(),
          useRef: (initial) => ({ current: initial }),
        }
      }
      if (name === '@tanstack/react-query') {
        return {
          ...rq,
          useQueryClient: () => queryClient,
          useMutation: (options) => {
            capturedMutationOptions = options
            return options
          },
          useQuery: (options) => options,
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
    queryClient,
    respond(fn) { handler = fn },
    infiniteOptions() {
      mod.exports.useTimeline()
      return capturedOptions
    },
    deleteMutationOptions() {
      mod.exports.useDeleteFact()
      return capturedMutationOptions
    },
    purgeMutationOptions() {
      mod.exports.usePurgeSpace()
      return capturedMutationOptions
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

function setupPage(listState, viewport = {}, options = {}) {
  const componentStates = new Map()
  let activeOwner = null
  let cursor = 0
  const effects = []
  const layoutEffects = []
  const focusHistory = []
  const mod = { exports: {} }
  let currentList = listState
  let currentMonthQuery = options.monthQuery
  let currentSpaceId = 'space-a'
  let currentViewMode = options.initialView ?? 'list'
  const storage = new Map([['mnemotrace.timeline.view', currentViewMode]])
  const ownerStates = () => {
    let bucket = componentStates.get(activeOwner)
    if (!bucket) {
      bucket = []
      componentStates.set(activeOwner, bucket)
    }
    return bucket
  }
  const react = {
    ...React,
    useState(initial) {
      const states = ownerStates()
      const idx = cursor++
      if (!(idx in states)) states[idx] = typeof initial === 'function' ? initial() : initial
      return [states[idx], (value) => { states[idx] = typeof value === 'function' ? value(states[idx]) : value }]
    },
    useEffect(effect) { effects.push(effect) },
    useLayoutEffect(effect) { layoutEffects.push(effect) },
    useMemo(build) { return build() },
    useRef(initial) {
      const states = ownerStates()
      const idx = cursor++
      if (!(idx in states)) states[idx] = { current: initial }
      return states[idx]
    },
  }
  const walk = (tree) => {
    if (!tree || typeof tree !== 'object') return []
    if (Array.isArray(tree)) return tree.flatMap(walk)
    const children = [].concat(tree.props?.children ?? [])
    if (typeof tree.type === 'function') {
      const prevOwner = activeOwner
      const prevCursor = cursor
      activeOwner = tree.type
      cursor = 0
      const out = tree.type(tree.props)
      activeOwner = prevOwner
      cursor = prevCursor
      return [tree, ...walk(out), ...children.flatMap(walk)]
    }
    return [tree, ...children.flatMap(walk)]
  }
  const stub = (name) => Object.defineProperty(
    (props) => React.createElement(name, props, props.children),
    'name',
    { value: name },
  )
  const baseWindow = viewport.window ?? {
    matchMedia: () => ({ matches: true }),
    scrollTo: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
  }
  if (!baseWindow.localStorage) {
    baseWindow.localStorage = {
      getItem: (k) => storage.get(k) ?? null,
      setItem: (k, v) => { storage.set(k, String(v)) },
    }
  }
  vm.runInNewContext(pageSource, {
    module: mod,
    exports: mod.exports,
    ...viewport,
    window: baseWindow,
    require(name) {
      if (name === 'react-router-dom') return { useOutletContext: () => 'UTC' }
      if (name === 'react') return react
      if (name === '../store/auth') {
        return { useAuth: (selector) => selector({ spaceId: currentSpaceId }) }
      }
      if (name === '../store/timelineView') {
        return {
          useTimelineView: (selector) => selector({
            mode: currentViewMode,
            setMode: (next) => { currentViewMode = next },
            toggleMode: () => { currentViewMode = currentViewMode === 'calendar' ? 'list' : 'calendar' },
          }),
        }
      }
      if (name === '../hooks/queries') {
        return {
          useTimeline: () => currentList,
          useTimelineMonths: () => ({ data: currentList.data?.pages[0]?.months, isSuccess: Boolean(currentList.data) }),
          useTimelineMonth: () => currentMonthQuery ?? { data: currentList.data?.pages[0], isFetching: false, isSuccess: Boolean(currentList.data) },
        }
      }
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
    effects.length = 0
    activeOwner = mod.exports.default
    cursor = 0
    layoutEffects.length = 0
    const tree = walk(mod.exports.default())
    // React 在布局副作用前绑定 DOM 引用。
    for (const node of tree) {
      if (typeof node.type === 'string' && node.ref && typeof node.ref === 'object') {
        node.ref.current = { focus: () => focusHistory.push(node) }
      }
    }
    layoutEffects.forEach(effect => effect())
    return tree
  }
  return {
    render,
    focusHistory,
    runEffects() { return effects.map(effect => effect()) },
    setList(next) { currentList = next },
    setMonthQuery(next) { currentMonthQuery = next },
    setSpace(next) { currentSpaceId = next },
    setViewMode(next) { currentViewMode = next },
  }
}

test('时间线接口遵循 /v1/spaces/{space_id}/timeline 契约并拒绝无发生时间的主事实', async () => {
  const s = setupApi()
  const latest = makeFact('1'.repeat(32), '住在上海', { valid_at: '2026-11-15T10:30:00Z' })
  const old = makeFact('2'.repeat(32), '住在杭州', { valid_at: '2025-03-01T02:00:00Z', invalid_at: '2026-11-15T10:30:00Z' })

  s.respond(async () => Response.json({
    items: [{ fact: latest, superseded: [old] }],
    next_cursor: 'cursor_2',
    prev_cursor: null,
    evaluated_at: '2026-12-07T08:00:00Z',
  }))
  const page = await s.api.timeline({ limit: 60 })
  assert.equal(s.requests[0].url, `/v1/spaces/${s.spaceId}/timeline?limit=60`)
  assert.equal(page.items.length, 1)
  assert.equal(page.items[0].superseded[0].fact_id, old.fact_id)
  s.respond(async () => Response.json({ months: ['2026-11'] }))
  assert.deepEqual([...await s.api.timelineMonths()], ['2026-11'])
  assert.equal(s.requests[1].url, `/v1/spaces/${s.spaceId}/timeline/months?calendar_only=true`)
  s.respond(async () => Response.json({ months: ['2026-13'] }))
  await assert.rejects(s.api.timelineMonths(), { status: 502 })

  s.respond(async () => Response.json({
    items: [{ fact: makeFact('3'.repeat(32), '无发生时间', { valid_at: null }), superseded: [] }],
    next_cursor: null,
    prev_cursor: null,
    evaluated_at: '2026-12-07T08:00:00Z',
  }))
  await assert.rejects(s.api.timeline(), { status: 502 })
})

test('月查询读取超过 1000 条，所有续页保留本地月份边界，循环游标和取消均中止', async () => {
  const s = setupApi()
  const controller = new AbortController()
  const query = s.useTimelineMonth({ year: 2026, month: 12 }, 'Asia/Shanghai')
  const load = () => query.queryFn({ signal: controller.signal })
  let page = 0
  s.respond(async (url) => {
    const params = new URL(url, 'http://test').searchParams
    assert.equal(params.get('calendar_only'), 'true')
    assert.equal(params.get('since'), '2026-11-30T16:00:00.000Z')
    assert.equal(params.get('before'), '2026-12-31T16:00:00.000Z')
    assert.equal(params.get('cursor'), page ? String(page) : null)
    const items = Array.from({ length: page === 10 ? 1 : 100 }, (_, i) => ({
      fact: makeFact(String(page * 100 + i + 1).padStart(32, '0'), '记忆', { valid_at: '2026-12-04T12:00:00Z' }),
      superseded: [],
    }))
    page++
    return Response.json({ items, next_cursor: page === 11 ? null : String(page),
      prev_cursor: null, evaluated_at: '2026-12-07T08:00:00Z' })
  })
  assert.equal((await load()).items.length, 1001)
  assert.equal(page, 11)
  s.respond(async () => Response.json({ items: [], next_cursor: 'loop', prev_cursor: null,
    evaluated_at: '2026-12-07T08:00:00Z' }))
  await assert.rejects(load(), /游标|分页/)
  controller.abort()
  await assert.rejects(load(), { name: 'AbortError' })
})

test('useTimeline 遇到 A -> B -> A 循环游标时停止翻页并支持双向分页', () => {
  const s = setupApi()
  const options = s.infiniteOptions()
  const initParam = { kind: 'initial' }
  const olderA = { kind: 'older', cursor: 'cursor_A' }
  const olderB = { kind: 'older', cursor: 'cursor_B' }
  const pageA = { items: [], next_cursor: 'cursor_A', prev_cursor: null, evaluated_at: '2026-12-07T08:00:00Z' }
  const pageB = { items: [], next_cursor: 'cursor_B', prev_cursor: null, evaluated_at: '2026-12-07T08:00:00Z' }
  const pageLoop = { items: [], next_cursor: 'cursor_A', prev_cursor: null, evaluated_at: '2026-12-07T08:00:00Z' }
  assert.deepEqual({ ...options.getNextPageParam(pageA, [pageA], initParam, [initParam]) }, olderA)
  assert.deepEqual({ ...options.getNextPageParam(pageB, [pageA, pageB], olderA, [initParam, olderA]) }, olderB)
  assert.equal(
    options.getNextPageParam(pageLoop, [pageA, pageB, pageLoop], olderB, [initParam, olderA, olderB]),
    undefined,
  )

  const newerP = { kind: 'newer', prevCursor: 'prev_A' }
  const pageWithPrev = { items: [], next_cursor: null, prev_cursor: 'prev_A', evaluated_at: '2026-12-07T08:00:00Z' }
  assert.deepEqual({ ...options.getPreviousPageParam(pageWithPrev, [pageWithPrev], initParam, [initParam]) }, newerP)
  assert.equal(options.getPreviousPageParam(pageWithPrev, [pageWithPrev], newerP, [initParam, newerP]), undefined)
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

  // 初始渲染：三态通过文本样式区分（无状态圆点），Diff 块默认收起，无旧记录条目不显示按钮。
  let tree = p.render()
  const rows = tree.filter(n => n.type === 'li' && 'data-validity' in (n.props ?? {}))
  assert.deepEqual(rows.map(n => n.props['data-validity']), ['upcoming', 'current', 'expired'])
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

test('时间线列表采用 L2 杂志双栏无框排版且不含右侧导航尺', () => {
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
          { fact: makeFact('a'.repeat(32), '第一条 14:32', { valid_at: '2026-12-13T14:32:08Z' }), superseded: [] },
          { fact: makeFact('b'.repeat(32), '同分钟第二条', { valid_at: '2026-12-13T14:32:45Z' }), superseded: [] },
          { fact: makeFact('c'.repeat(32), '同日更早时间', { valid_at: '2026-12-13T09:15:20Z' }), superseded: [] },
          { fact: makeFact('d'.repeat(32), '同年上月零点', { valid_at: '2026-11-15T00:00:00Z' }), superseded: [] },
          { fact: makeFact('e'.repeat(32), '跨年记录', { valid_at: '2025-10-01T08:00:00Z' }), superseded: [] },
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

  const monthBars = tree.filter(n => typeof n.props?.className === 'string' && n.props.className.includes('timeline-l2-month-bar'))
  assert.deepEqual(monthBars.map(textContent), ['2026年 12月', '2026年 11月', '2025年 10月'])

  // 同一天的三条记录聚合到一行双栏，共 3 个左侧无框日期块（13 周日 / 15 周日 / 01 周三）。
  const dates = tree.filter(n => typeof n.props?.className === 'string' && n.props.className.includes('timeline-l2-date'))
  assert.deepEqual(dates.map(textContent), ['13周日', '15周日', '01周三'])
  const dayLists = tree.filter(n => n.type === 'ul' && n.props?.className === 'timeline-l2-list')
  assert.equal(dayLists.length, 3)

  // 右侧 <time> 保留秒精度和午夜，气泡保留完整时间戳。
  const times = tree.filter(n => n.type === 'time')
  assert.deepEqual(times.map(textContent), ['14:32:08', '14:32:45', '09:15:20', '00:00:00', '08:00:00'])
  assert.equal(times[0].props['data-tooltip'], '2026/12/13 14:32:08')
  assert.equal(times[1].props['data-tooltip'], '2026/12/13 14:32:45')
  assert.equal(times[3].props['data-tooltip'], '2026/11/15 00:00:00')

  // 已彻底移除右侧年月导航尺。
  assert.equal(tree.find(n => n.type === 'nav'), undefined)
})

test('切换空间重置日历目标月份且不向空空间残留旧月份', () => {
  const p = setupPage({
    data: {
      pages: [{
        evaluated_at: '2026-12-20T00:00:00Z',
        next_cursor: null,
        prev_cursor: null,
        months: ['2026-12', '2025-03'],
        items: [{
          fact: makeFact('1'.repeat(32), '十二月记录', { valid_at: '2026-12-10T12:00:00Z' }),
          superseded: [],
        }],
      }],
    },
  }, {}, { initialView: 'calendar' })

  let tree = p.render()
  tree.find(n => n.type === 'button' && n.props?.['aria-label'] === '选择年月').props.onClick()
  tree = p.render()
  tree.filter(n => n.props?.role === 'option')[1].props.onClick()
  tree = p.render()
  tree.find(n => n.type === 'button' && textContent(n) === '03月').props.onClick()
  tree = p.render()
  assert.equal(textContent(tree.find(n => n.props?.['aria-label'] === '选择年月')), '2025/03')

  // 切换到空空间 B：不残留空间 A 的日历月份与记录。
  p.setSpace('space-b')
  p.setList({
    data: {
      pages: [{
        evaluated_at: '2026-12-20T00:00:00Z',
        next_cursor: null,
        prev_cursor: null,
        months: [],
        items: [],
      }],
    },
  })
  const spaceBTree = p.render()
  assert.ok(spaceBTree.some(n => n.type === 'PageEmptyState'))
})

test('月历与单日视图交替禁用隐藏区域，返回时聚焦当前日期', () => {
  const items = [2, 4].map(day => ({
    fact: makeFact(String(day).repeat(32), `日期${day}`, { valid_at: `2026-12-0${day}T12:00:00` }),
    superseded: [],
  }))
  let keydown
  const p = setupPage({
    data: { pages: [{ items, months: ['2026-12'], evaluated_at: '2026-12-20T00:00:00Z' }] },
  }, { window: {
    addEventListener(name, handler) { if (name === 'keydown') keydown = handler },
    removeEventListener() {},
  } }, { initialView: 'calendar' })
  let tree = p.render()
  const scene = name => tree.find(n => n.props?.className?.split?.(' ').includes(name))
  const button = label => tree.find(n => n.type === 'button' && n.props['aria-label'] === label)
  const day = number => tree.find(n => n.type === 'button' && textContent(n).includes(`日期${number}`))
  const checkScenes = open => {
    assert.equal(scene('cal-month-scene').ref.current.inert, open)
    assert.equal(scene('cal-day-scene').ref.current.inert, !open)
  }
  checkScenes(false)
  assert.equal(p.focusHistory.length, 0)
  day(4).props.onClick()
  tree = p.render()
  checkScenes(true)
  assert.equal(p.focusHistory.at(-1), button('返回月历'))
  p.runEffects()
  keydown({ key: 'ArrowLeft' })
  tree = p.render()
  assert.equal(p.focusHistory.length, 1)
  p.runEffects()
  keydown({ key: 'Escape' })
  tree = p.render()
  checkScenes(false)
  assert.equal(p.focusHistory.at(-1), day(2))
  day(4).props.onClick()
  tree = p.render()
  button('返回月历').props.onClick()
  tree = p.render()
  checkScenes(false)
  assert.equal(p.focusHistory.at(-1), day(4))
})

test('跨月跳转失败后重试定位目标月有记忆的日期，且加载期间不可再次跳转', () => {
  const evaluated_at = '2026-12-24T00:00:00Z'
  const entry = (id, text, valid_at) => ({
    fact: makeFact(id.repeat(32), text, { valid_at }), superseded: [],
  })
  const december = { items: [
    entry('d', '十二月较晚记录', '2026-12-24T12:00:00'),
    entry('a', '十二月记录', '2026-12-04T12:00:00'),
  ], evaluated_at }
  const november = { items: [
    entry('b', '十一月较晚记录', '2026-11-20T12:00:00'),
    entry('c', '十一月较早记录', '2026-11-02T12:00:00'),
  ], evaluated_at }
  const months = ['2026-12', '2026-11', '2026-10']
  let keydown
  let retries = 0
  const p = setupPage({ data: { pages: [{ ...december, months }] } }, { window: {
    addEventListener(name, handler) { if (name === 'keydown') keydown = handler },
    removeEventListener() {},
  } }, { initialView: 'calendar', monthQuery: { data: december, isSuccess: true, isFetching: false } })
  let tree = p.render()
  const button = label => tree.find(n => n.type === 'button' && n.props?.['aria-label'] === label)
  const title = () => textContent(tree.find(n => n.props?.className === 'cal-day-title'))
  const monthTitle = () => textContent(button('选择年月'))
  const render = () => { tree = p.render(); p.runEffects(); tree = p.render(); p.runEffects() }

  tree.find(n => n.type === 'button' && textContent(n).includes('十二月记录')).props.onClick()
  render()
  assert.match(title(), /2026\/12\/04/)
  button('上一个有记忆的日子').props.onClick()
  p.setMonthQuery({ isFetching: true, isSuccess: false })
  render()
  assert.equal(title(), '')
  assert.equal(button('上一个有记忆的日子').props.disabled, true)
  keydown({ key: 'ArrowLeft' })
  render()
  assert.equal(monthTitle(), '2026/11')

  p.setMonthQuery({ isFetching: false, isSuccess: false, error: new Error('月份加载失败'), refetch: () => { retries++ } })
  render()
  assert.equal(title(), '')
  assert.equal(button('上一个有记忆的日子').props.disabled, true)
  keydown({ key: 'ArrowLeft' })
  render()
  assert.equal(monthTitle(), '2026/11')
  tree.find(n => n.type === 'ErrorState').props.onRetry()
  assert.equal(retries, 1)
  p.setMonthQuery({ isFetching: true, isSuccess: false })
  render()
  p.setMonthQuery({ data: november, isFetching: false, isSuccess: true })
  render()
  assert.match(title(), /2026\/11\/20/)
  assert.ok(tree.some(n => n.props?.children === '十一月较晚记录'))

  button('上一个有记忆的日子').props.onClick()
  render()
  assert.match(title(), /2026\/11\/02/)
  button('下一个有记忆的日子').props.onClick()
  render()
  button('下一个有记忆的日子').props.onClick()
  p.setMonthQuery({ data: december, isFetching: false, isSuccess: true })
  render()
  assert.match(title(), /2026\/12\/04/)
})

test('跨月跳转取消或成功返回空月时返回月历，后续加载不会自动打开单日视图', () => {
  const evaluated_at = '2026-12-24T00:00:00Z'
  const entry = (id, text, valid_at) => ({
    fact: makeFact(id.repeat(32), text, { valid_at }), superseded: [],
  })
  const december = { items: [entry('a', '十二月记录', '2026-12-04T12:00:00')], evaluated_at }
  const november = { items: [entry('b', '十一月记录', '2026-11-20T12:00:00')], evaluated_at }
  for (const cancel of [true, false]) {
    const p = setupPage({ data: { pages: [{ ...december, months: ['2026-12', '2026-11'] }] } }, {}, {
      initialView: 'calendar', monthQuery: { data: december, isSuccess: true, isFetching: false },
    })
    let tree = p.render()
    const button = label => tree.find(n => n.type === 'button' && n.props?.['aria-label'] === label)
    const render = () => { tree = p.render(); p.runEffects(); tree = p.render(); p.runEffects() }
    const daySceneOpen = () => tree.find(n => n.props?.className === 'cal-day-scene open') !== undefined
    tree.find(n => n.type === 'button' && textContent(n).includes('十二月记录')).props.onClick()
    render()
    button('上一个有记忆的日子').props.onClick()
    p.setMonthQuery({ isFetching: true, isSuccess: false })
    render()
    if (cancel) {
      button('返回月历').props.onClick()
    } else {
      p.setMonthQuery({ data: { items: [], evaluated_at }, isFetching: false, isSuccess: true })
    }
    render()
    assert.equal(daySceneOpen(), false)
    p.setMonthQuery({ data: november, isFetching: false, isSuccess: true })
    render()
    assert.equal(daySceneOpen(), false)
    assert.ok(tree.some(n => n.type === 'button' && textContent(n).includes('十一月记录')))
  }
})

test('日历视图支持年份切换至一月、点击进入单日视图（DH1-B）以及右上角切换列表视图', () => {
  const evalAt = '2026-12-24T00:00:00Z'
  const items = [
    { fact: makeFact('a'.repeat(32), '第一条事实', { valid_at: '2026-12-04T11:05:00Z' }), superseded: [] },
    { fact: makeFact('b'.repeat(32), '第二条事实', { valid_at: '2026-12-04T16:30:00Z' }), superseded: [] },
    { fact: makeFact('c'.repeat(32), '更早记忆', { valid_at: '2026-12-02T09:40:00Z' }), superseded: [] },
  ]
  const p = setupPage({
    isLoading: false,
    isFetching: false,
    error: null,
    paginationError: null,
    refetch: () => {},
    data: {
      pages: [{
        evaluated_at: evalAt,
        next_cursor: null,
        prev_cursor: null,
        months: ['2026-12', '2025-10'],
        items,
      }],
    },
  }, {}, { initialView: 'calendar' })

  let tree = p.render()
  const day4Btn = tree.find(n =>
    n.type === 'button'
    && typeof n.props?.className === 'string'
    && n.props.className.includes('cal-day-cell has-facts')
    && textContent(n).includes('第一条事实'),
  )
  assert.ok(day4Btn)
  day4Btn.props.onClick()
  tree = p.render()
  const dayTitle = tree.find(n => n.props?.className === 'cal-day-title')
  assert.equal(textContent(dayTitle), '2026/12/04周五')

  const prevMemBtn = tree.find(n => n.type === 'button' && n.props?.['aria-label'] === '上一个有记忆的日子')
  assert.ok(prevMemBtn && !prevMemBtn.props.disabled)
  prevMemBtn.props.onClick()
  tree = p.render()
  assert.equal(textContent(tree.find(n => n.props?.className === 'cal-day-title')), '2026/12/02周三')

  tree.find(n => n.type === 'button' && n.props?.['aria-label'] === '返回月历').props.onClick()
  tree = p.render()
  tree.find(n => n.type === 'button' && n.props?.['aria-label'] === '选择年月').props.onClick()
  tree = p.render()
  const yearOptions = tree.filter(n => n.props?.role === 'option')
  assert.deepEqual(yearOptions.map(textContent), ['2026', '2025'])
  yearOptions[1].props.onClick()
  tree = p.render()
  tree.find(n => n.type === 'button' && textContent(n) === '10月').props.onClick()
  tree = p.render()
  assert.equal(textContent(tree.find(n => n.props?.['aria-label'] === '选择年月')), '2025/10')

  p.setViewMode('list')
  tree = p.render()
  assert.ok(tree.some(n => typeof n.props?.className === 'string' && n.props.className.includes('timeline-l2-wrap')))
})

test('删除事实或清空空间时会使时间线按月缓存失效', async () => {
  const ctx = setupApi()
  const monthKey = ctx.qk.timelineMonth(2026, 12, 'UTC')
  const listKey = ctx.infiniteOptions().queryKey

  ctx.queryClient.setQueryData(monthKey, { items: [], evaluated_at: '2026-12-20T00:00:00Z', months: ['2026-12'] })
  ctx.queryClient.setQueryData(listKey, { pages: [], pageParams: [] })

  ctx.deleteMutationOptions().onSuccess()
  await new Promise((resolve) => setTimeout(resolve, 0))
  assert.equal(ctx.queryClient.getQueryState(monthKey)?.isInvalidated, true)
  assert.equal(ctx.queryClient.getQueryState(listKey)?.isInvalidated, true)

  ctx.queryClient.setQueryData(monthKey, { items: [], evaluated_at: '2026-12-21T00:00:00Z', months: ['2026-12'] })
  assert.equal(ctx.queryClient.getQueryState(monthKey)?.isInvalidated, false)

  ctx.purgeMutationOptions().onSuccess()
  await new Promise((resolve) => setTimeout(resolve, 0))
  assert.equal(ctx.queryClient.getQueryState(monthKey)?.isInvalidated, true)
})

const time = (() => {
  const module = { exports: {} }
  const code = esbuild.buildSync({
    stdin: {
      contents: "export * from './format'; export { monthStart } from './temporal'",
      resolveDir: path.resolve(__dirname, '../src/lib'),
    },
    bundle: true, platform: 'node', format: 'cjs', write: false,
  }).outputFiles[0].text
  vm.runInNewContext(code, { module, exports: module.exports })
  return module.exports
})()

test('同一空间按原始精度显示计划成立与执行，跨区不补未知日期', () => {
  const value = '2026-05-31T16:00:00Z'
  const zone = 'Asia/Shanghai'
  const stamp = { value, precision: 'DAY' }
  const plan = { kind: 'PLAN', text: '出差', valid_at: stamp, invalid_at: null,
    schedule: { start: { value: '2026-06-19T16:00:00Z', precision: 'DAY' }, end: null, deadline: null } }
  assert.equal(time.evidenceTime(plan, zone), '计划成立 2026/06/01 · 预定执行 2026/06/20')
  assert.equal(time.formatTemporal(stamp, 'America/New_York'), '2026/05/31')
  assert.equal(time.formatTemporal(null, zone), '')
  const precisions = ['YEAR', 'MONTH', 'WEEK', 'DAY', 'HOUR', 'MINUTE', 'SECOND']
  assert.deepEqual(precisions.map(precision => time.formatTemporal({ value, precision }, zone)), [
    '2026年', '2026/06', '2026-W23', '2026/06/01', '2026/06/01 00时', '2026/06/01 00:00', '2026/06/01 00:00:00',
  ])
  assert.equal(time.formatTemporal({ value: '2021-01-01T00:00:00Z', precision: 'WEEK' }, 'UTC'), '2020-W53')
})

test('日历只接收精确到日或更细的时间，分组日期取空间当地日期', () => {
  const zone = 'Asia/Shanghai'
  const value = '2026-05-31T16:00:00Z'
  assert.equal(time.temporalStamp(null, zone).calendar, null)
  for (const precision of ['YEAR', 'MONTH', 'WEEK']) {
    assert.equal(time.temporalStamp({ value, precision }, zone).calendar, null)
  }
  for (const precision of ['DAY', 'HOUR', 'MINUTE', 'SECOND']) {
    const { year, month, day } = time.temporalStamp({ value, precision }, zone).calendar
    assert.deepEqual([year, month, day], ['2026', '06', '01'])
  }
})

test('月界按空间时区独立换算夏令时偏移与跳过的零点', () => {
  assert.equal(time.monthStart(2026, 3, 'America/New_York'), '2026-03-01T05:00:00.000Z')
  assert.equal(time.monthStart(2026, 4, 'America/New_York'), '2026-04-01T04:00:00.000Z')
  assert.equal(time.monthStart(2017, 10, 'America/Asuncion'), '2017-10-01T04:00:00.000Z')
})

test('时间线列表与日历视图对计划类事实仅显示原文，不附加计划成立或日程后缀', () => {
  const evalAt = '2026-12-24T00:00:00Z'
  const oldPlan = makeFact('c'.repeat(32), '原计划去杭州出差', {
    kind: 'PLAN',
    valid_at: '2026-12-01T09:00:00Z',
    invalid_at: '2026-12-04T11:05:00Z',
    schedule: { start: { value: '2026-12-18T00:00:00Z', precision: 'DAY' }, end: null, deadline: null },
  })
  const scheduledPlan = makeFact('d'.repeat(32), '准备去上海出差', {
    kind: 'PLAN',
    valid_at: '2026-12-04T11:05:00Z',
    schedule: { start: { value: '2026-12-20T00:00:00Z', precision: 'DAY' }, end: null, deadline: null },
  })
  const unscheduledPlan = makeFact('e'.repeat(32), '尝试做草莓蛋糕', {
    kind: 'PLAN',
    valid_at: '2026-12-04T16:30:00Z',
    schedule: null,
  })
  const pageData = {
    isLoading: false,
    isFetching: false,
    error: null,
    paginationError: null,
    refetch: () => {},
    data: {
      pages: [{
        evaluated_at: evalAt,
        next_cursor: null,
        prev_cursor: null,
        months: ['2026-12'],
        items: [
          { fact: scheduledPlan, superseded: [oldPlan] },
          { fact: unscheduledPlan, superseded: [] },
        ],
      }],
    },
  }
  const diffTexts = (tree) => tree
    .filter(n => typeof n.props?.className === 'string' && (n.props.className.includes('timeline-diff-del') || n.props.className.includes('timeline-diff-add')))
    .map(n => {
      const spans = nodes(n).filter(child => child.type === 'span')
      return [spans[0].props.children, spans[2].props.children]
    })

  const listPage = setupPage(pageData, {}, { initialView: 'list' })
  let listTree = listPage.render()
  const listTexts = listTree
    .filter(n => n.type === 'li' && n.props?.['data-timeline-fact'])
    .map(n => textContent(nodes(n).find(c => c.type === 'span')))
  assert.deepEqual(listTexts, ['准备去上海出差', '尝试做草莓蛋糕'])
  const listToggle = listTree.find(n => n.type === 'button' && 'aria-expanded' in (n.props ?? {}))
  assert.ok(listToggle)
  listToggle.props.onClick()
  assert.deepEqual(diffTexts(listPage.render()), [
    ['−', '原计划去杭州出差'],
    ['+', '准备去上海出差'],
  ])

  const calPage = setupPage(pageData, {}, { initialView: 'calendar' })
  let calTree = calPage.render()
  const dayBtn = calTree.find(n =>
    n.type === 'button'
    && typeof n.props?.className === 'string'
    && n.props.className.includes('cal-day-cell has-facts'),
  )
  assert.ok(dayBtn)
  dayBtn.props.onClick()
  calTree = calPage.render()
  const calRows = calTree.filter(n => n.type === 'li' && n.props?.className === 'cal-day-fact-row')
  const calTexts = calRows.map(n => textContent(nodes(n).find(c => c.type === 'span')))
  assert.deepEqual(calTexts, ['准备去上海出差', '尝试做草莓蛋糕'])
  const calToggle = nodes(calRows[0]).find(n => n.type === 'button' && 'aria-expanded' in (n.props ?? {}))
  assert.ok(calToggle)
  calToggle.props.onClick()
  assert.deepEqual(diffTexts(calPage.render()), [
    ['−', '原计划去杭州出差'],
    ['+', '准备去上海出差'],
  ])
})
