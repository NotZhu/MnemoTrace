const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const { createElement } = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const { MemoryRouter } = require('react-router-dom')
const esbuild = require('esbuild')

const bundled = esbuild.buildSync({
  entryPoints: [path.resolve(__dirname, '../src/components/DashboardHighlights.tsx')],
  bundle: true,
  platform: 'node',
  format: 'cjs',
  jsx: 'automatic',
  write: false,
  external: ['react', 'react/jsx-runtime', 'react-router-dom'],
}).outputFiles[0].text

function loadModule() {
  const moduleData = { exports: {} }
  require('node:vm').runInNewContext(bundled, { module: moduleData, exports: moduleData.exports, require })
  return moduleData.exports
}

const { buildCategoryDistribution, CATEGORY_GROUPS, DashboardHighlights, formatFactDate } = loadModule()

test('近期事实按服务端微秒时点判断生效和截止，提前记录截止不划线', () => {
  const serverTime = '2026-01-01T00:00:00.000001Z'
  const later = '2026-01-01T00:00:00.000002Z'
  function render(valid_at, invalid_at) {
    const recentFacts = [{
      fact_id: 'sample', text: '合成事实',
      kind: 'STATE', schedule: null,
      valid_at: valid_at && { value: valid_at, precision: 'SECOND' },
      invalid_at: invalid_at && { value: invalid_at, precision: 'SECOND' },
      expired_at: invalid_at ? '2025-12-31T00:00:00Z' : null,
    }]
    return renderToStaticMarkup(createElement(MemoryRouter, null,
      createElement(DashboardHighlights, { recentFacts, serverTime })))
  }
  assert.doesNotMatch(render(serverTime, later), /line-through|尚未生效/)
  assert.match(render(null, serverTime), /line-through/)
  assert.match(render(later, null), /尚未生效/)
})

test('5 个大类完整无重复覆盖 14 个系统分类', () => {
  assert.equal(CATEGORY_GROUPS.length, 5)
  const members = CATEGORY_GROUPS.flatMap((g) => [...g.members])
  assert.equal(members.length, 14)
  assert.equal(new Set(members).size, 14)
})

test('按 5 个大类聚合计数、保留全部大类且进度条宽度与真实占比一致', () => {
  assert.deepEqual([...buildCategoryDistribution(undefined)], [])
  const result = buildCategoryDistribution({
    health: 6,
    fashion: 5,
    user_preferences: 5,
    technology: 4,
    music: 2,
    hobbies: 2,
  })
  assert.deepEqual(
    [...result].map((r) => [r.label, r.count, r.pct, r.barWidth]),
    [
      ['生活与消费', 10, 42, 42],
      ['健康与运动', 6, 25, 25],
      ['工作与技术', 4, 17, 17],
      ['兴趣与文娱', 4, 17, 17],
      ['个人与经历', 0, 0, 0],
    ],
  )
  const single = buildCategoryDistribution({ food: 6, fashion: 5, user_preferences: 5 })
  assert.equal(single[0].pct, 100)
  assert.equal(single[0].barWidth, 100)
})

test('近期事实跨夏令时也按自然日标记昨天', () => {
  const zone = 'America/New_York'
  const now = Date.parse('2026-03-09T04:00:00Z')
  assert.equal(formatFactDate('2026-03-08T05:00:00Z', now, zone), '昨天')
})

test('近期事实相对日期按本地自然日计算，凌晨不把昨天标成今天', () => {
  const localMorning = new Date(2026, 4, 10, 1, 30, 0).getTime()
  const yesterdayAfternoon = new Date(2026, 4, 9, 15, 0, 0).toISOString()
  const todayMidnight = new Date(2026, 4, 10, 0, 5, 0).toISOString()
  const twoDaysAgo = new Date(2026, 4, 8, 12, 0, 0).toISOString()
  assert.equal(formatFactDate(yesterdayAfternoon, localMorning, Intl.DateTimeFormat().resolvedOptions().timeZone), '昨天')
  assert.equal(formatFactDate(todayMidnight, localMorning, Intl.DateTimeFormat().resolvedOptions().timeZone), '今天')
  assert.equal(formatFactDate(twoDaysAgo, localMorning, Intl.DateTimeFormat().resolvedOptions().timeZone), '05/08')
})

test('近期事实加载失败时显示错误提示而非暂无事实记录', () => {
  const html = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(DashboardHighlights, {
    recentFacts: [],
    recentFactsError: '事实列表读取失败',
    onRetryRecentFacts: () => {},
  })))
  assert.match(html, /事实列表读取失败/)
  assert.match(html, /重新加载/)
  assert.doesNotMatch(html, /暂无事实记录/)
})

test('近期事实标题栏提供查看全部入口，单条事实不可点击', () => {
  const html = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(DashboardHighlights, {
    recentFacts: [{
      fact_id: 'f1',
      text: '单条合成事实',
      kind: 'STATE', schedule: null,
      valid_at: { value: '2026-01-01T00:00:00Z', precision: 'SECOND' },
      invalid_at: null,
      created_at: '2026-01-01T00:00:00Z',
      expired_at: null,
    }],
    serverTime: '2026-01-01T00:00:00Z',
  })))
  const buttons = html.match(/<button\b[^>]*type="button"[^>]*>.*?<\/button>/g) ?? []
  const viewAllButtons = buttons.filter((button) => button.includes('查看全部'))
  assert.equal(viewAllButtons.length, 2, '左右两张卡片标题栏各有一个查看全部按钮')
  assert.doesNotMatch(html, /<a\b/)
  assert.doesNotMatch(html, /<button\b[^>]*>[^<]*单条合成事实/)
})
