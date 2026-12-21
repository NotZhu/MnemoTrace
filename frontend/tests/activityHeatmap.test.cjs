const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const esbuild = require('esbuild')
const React = require('react')

const bundled = esbuild.buildSync({
  entryPoints: [path.resolve(__dirname, '../src/components/ActivityHeatmap.tsx')],
  bundle: true,
  platform: 'node',
  format: 'cjs',
  write: false,
  jsx: 'automatic',
  external: ['react', 'react/jsx-runtime'],
}).outputFiles[0].text

function loadModule(react = React, viewport = {}) {
  const moduleData = { exports: {} }
  const customRequire = (id) => {
    if (id === 'react') return react
    return require(id)
  }
  vm.runInNewContext(bundled, { module: moduleData, exports: moduleData.exports, require: customRequire, ...viewport })
  return moduleData.exports
}

const { buildActivityHeatmap, buildMonotoneSplinePath, getAvailableYears } = loadModule()

test('getAvailableYears 仅返回有数据的年份（倒序），空数据时回退当年', () => {
  const now = Date.UTC(2026, 11, 16, 12, 0, 0)
  assert.deepEqual([...getAvailableYears(undefined, now)], [2026])
  assert.deepEqual([...getAvailableYears({ '2020-01-01': 0 }, now)], [2026])
  assert.deepEqual(
    [...getAvailableYears({ '2023-05-01': 2, '2025-11-02': 1, '2020-01-01': 0 }, now)],
    [2025, 2023],
  )
})

test('自然年模式覆盖全年 1-12 月、按周一对齐并区分热力等级', () => {
  const model = buildActivityHeatmap({
    '2025-01-01': 20,
    '2025-06-15': 15,
    '2025-09-01': 10,
    '2025-12-31': 5,
    '2026-01-01': 100,
  }, 2025)
  const inRangeCells = model.columns.flat().filter((c) => c.inRange)
  assert.equal(inRangeCells.length, 365)
  assert.equal(inRangeCells[0].date, '2025-01-01')
  assert.equal(inRangeCells[inRangeCells.length - 1].date, '2025-12-31')
  assert.equal(model.totalCount, 50)
  assert.deepEqual([...model.monthLabels.map((m) => m.month)], [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11])
  assert.equal(inRangeCells.find((c) => c.date === '2025-01-01').level, 4)
  assert.equal(inRangeCells.find((c) => c.date === '2025-06-15').level, 3)
  assert.equal(inRangeCells.find((c) => c.date === '2025-09-01').level, 2)
  assert.equal(inRangeCells.find((c) => c.date === '2025-12-31').level, 1)
  assert.equal(model.activeDays, 4)
  assert.equal(model.longestStreak, 1)
})

test('buildActivityHeatmap 正确统计所选年份的活跃天数与最长连续天数', () => {
  const model = buildActivityHeatmap({
    '2025-12-31': 3,
    '2026-01-01': 2,
    '2026-01-02': 1,
    '2026-01-04': 4,
    '2026-01-05': 2,
    '2026-01-06': 1,
    '2026-01-07': 5,
    '2026-01-08': 0,
    '2026-03-10': 1,
  }, 2026)
  assert.equal(model.activeDays, 7)
  assert.equal(model.longestStreak, 4)

  const empty = buildActivityHeatmap(undefined, 2026)
  assert.equal(empty.activeDays, 0)
  assert.equal(empty.longestStreak, 0)
  assert.deepEqual([...empty.monthlyCounts], Array(12).fill(0))
})

test('buildActivityHeatmap 按自然月聚合 monthlyCounts 且 buildMonotoneSplinePath 在零值处不下穿底线', () => {
  const model = buildActivityHeatmap({
    '2026-01-05': 3,
    '2026-01-20': 2,
    '2026-06-15': 10,
    '2026-12-01': 4,
    '2025-06-15': 99,
  }, 2026)
  assert.equal(model.monthlyCounts.length, 12)
  assert.equal(model.monthlyCounts[0], 5)
  assert.equal(model.monthlyCounts[5], 10)
  assert.equal(model.monthlyCounts[11], 4)
  assert.equal(model.monthlyCounts[1], 0)

  assert.equal(buildMonotoneSplinePath([]), '')
  assert.equal(buildMonotoneSplinePath([{ x: 0, y: 100 }]), 'M 0.0 100.0')

  const baselineY = 114
  const path = buildMonotoneSplinePath([
    { x: 0, y: baselineY },
    { x: 100, y: 20 },
    { x: 200, y: baselineY },
    { x: 300, y: baselineY },
  ])
  assert.ok(path.startsWith('M 0.0 114.0 C '))
  // 校验所有控制点与锚点的 y 坐标都不会下穿底线 baselineY
  const coords = [...path.matchAll(/(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)/g)].map((m) => Number(m[2]))
  assert.ok(coords.length > 0)
  assert.ok(coords.every((y) => y <= baselineY + 0.01))
})

function nodes(node) {
  if (Array.isArray(node)) return node.flatMap(nodes)
  if (!node?.props) return []
  return [node, ...nodes(node.props.children)]
}

function setupHeatmap(dailyCounts) {
  let slots
  let cursor
  let effects
  const panelSlots = []
  const gridSlots = []
  const listeners = new Map()
  const memo = (build, deps) => {
    const index = cursor++
    const saved = slots[index]
    if (!saved || deps.some((value, i) => !Object.is(value, saved.deps[i]))) {
      slots[index] = { deps, value: build() }
    }
    return slots[index].value
  }
  const react = {
    ...React,
    useState(initial) {
      const index = cursor++
      const state = slots[index] ??= { value: initial }
      state.set ??= value => { state.value = typeof value === 'function' ? value(state.value) : value }
      return [state.value, state.set]
    },
    useMemo: memo,
    useCallback: (fn, deps) => memo(() => fn, deps),
    useRef: initial => memo(() => ({ current: initial }), []),
    useEffect(effect, deps) {
      const index = cursor++
      const saved = slots[index]
      if (!saved || deps.some((value, i) => !Object.is(value, saved.deps[i]))) {
        const next = { deps }
        slots[index] = next
        effects.push(() => {
          saved?.cleanup?.()
          next.cleanup = effect()
        })
      }
    },
  }
  const { ActivityHeatmap } = loadModule(react, {
    window: { setTimeout: () => 1, clearTimeout() {} },
    document: {
      addEventListener: (name, callback) => listeners.set(name, callback),
      removeEventListener: name => listeners.delete(name),
    },
  })
  const render = (component, props, componentSlots) => {
    slots = componentSlots
    cursor = 0
    effects = []
    const tree = nodes(component(props))
    effects.forEach(effect => effect())
    return tree
  }
  const renderPanel = () => {
    const tree = render(ActivityHeatmap, { dailyCounts }, panelSlots)
    tree.find(node => node.props.className === 'relative').ref.current = {
      getBoundingClientRect: () => ({ left: 0, right: 600, top: 0 }),
    }
    return tree
  }
  const grid = tree => tree.find(node => node.type?.$$typeof === Symbol.for('react.memo'))
  return {
    listeners,
    renderPanel,
    grid,
    renderGrid: panel => render(grid(panel).type.type, grid(panel).props, gridSlots),
  }
}

test('锁定气泡不会被悬停或键盘聚焦覆盖，横向滚动后仍定位到锁定日期', () => {
  const page = setupHeatmap({ '2026-01-01': 2, '2026-01-02': 3 })
  const tooltip = tree => tree.find(node => node.props.className === 'activity-heat-tooltip')
  let firstLeft = 15
  const event = (getLeft) => ({
    currentTarget: {
      classList: { add() {}, remove() {} },
      getBoundingClientRect: () => ({ left: getLeft(), right: getLeft() + 10, top: 30, width: 10 }),
    },
  })
  const firstEvent = event(() => firstLeft)
  const secondEvent = event(() => 25)
  const getCells = tree => tree.filter(node => node.props.role === 'gridcell')
  const initial = page.renderPanel()
  const [first, second] = getCells(page.renderGrid(initial))
  first.props.onPointerEnter(firstEvent)
  const hoveredFirst = page.renderPanel()
  assert.match(tooltip(hoveredFirst).props.children, /01-01/)
  second.props.onPointerEnter(secondEvent)
  const hoveredSecond = page.renderPanel()
  assert.match(tooltip(hoveredSecond).props.children, /01-02/)
  assert.deepEqual(page.grid(hoveredSecond).props, page.grid(initial).props)
  assert.equal(first.ref, null)

  first.props.onClick(firstEvent)
  const locked = page.renderGrid(page.renderPanel())
  const [lockedFirst, other] = getCells(locked)
  other.props.onPointerEnter(secondEvent)
  other.props.onFocus(secondEvent)
  locked.find(node => node.props.role === 'grid').props.onPointerLeave()
  assert.equal(lockedFirst.props['aria-pressed'], true)
  assert.match(tooltip(page.renderPanel()).props.children, /01-01/)

  const scroll = () => page.renderPanel().find(node => node.props.className === 'activity-heat-scroll').props.onScroll()
  firstLeft = -20
  scroll()
  assert.equal(tooltip(page.renderPanel()), undefined)
  firstLeft = 40
  scroll()
  assert.equal(tooltip(page.renderPanel()).props.style.left, 40)

  lockedFirst.props.onClick(firstEvent)
  assert.equal(tooltip(page.renderPanel()), undefined)
  const [unlocked] = getCells(page.renderGrid(page.renderPanel()))
  unlocked.props.onClick(firstEvent)
  page.renderPanel()
  page.listeners.get('keydown')({ key: 'Escape' })
  const escaped = page.renderPanel()
  assert.equal(tooltip(escaped), undefined)
  const released = page.renderGrid(escaped)
  const [releasedFirst] = getCells(released)
  assert.equal(releasedFirst.props['aria-pressed'], false)

  let focused
  released.find(node => node.props.role === 'grid').ref.current = {
    querySelector: selector => ({ focus() { focused = selector } }),
  }
  releasedFirst.props.onKeyDown({ key: 'ArrowDown', preventDefault() {} })
  assert.equal(focused, '[data-date="2026-01-02"]')
})
