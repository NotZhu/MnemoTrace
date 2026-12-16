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

const { buildCategoryDistribution, CATEGORY_GROUPS, DashboardHighlights } = loadModule()

test('近期事实按服务端微秒时点判断生效和截止，提前记录截止不划线', () => {
  const serverTime = '2026-01-01T00:00:00.000001Z'
  const later = '2026-01-01T00:00:00.000002Z'
  function render(valid_at, invalid_at) {
    const recentFacts = [{
      fact_id: 'sample', text: '合成事实', valid_at, invalid_at,
      expired_at: invalid_at ? '2025-12-31T00:00:00Z' : null,
    }]
    return renderToStaticMarkup(createElement(MemoryRouter, null,
      createElement(DashboardHighlights, { recentFacts, serverTime })))
  }
  assert.doesNotMatch(render(serverTime, later), /line-through|尚未生效/)
  assert.match(render(null, serverTime), /line-through/)
  assert.match(render(later, null), /尚未生效/)
})

test('4 个大类完整无重复覆盖 14 个系统分类', () => {
  const members = CATEGORY_GROUPS.flatMap((g) => [...g.members])
  assert.equal(members.length, 14)
  assert.equal(new Set(members).size, 14)
})

test('按 4 个大类聚合计数、保留全部大类且进度条宽度与真实占比一致', () => {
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
      ['生活与日常', 16, 67, 67],
      ['工作与技术', 4, 17, 17],
      ['兴趣与文体', 4, 17, 17],
      ['个人与经历', 0, 0, 0],
    ],
  )
  const single = buildCategoryDistribution({ health: 6, fashion: 5, user_preferences: 5 })
  assert.equal(single[0].pct, 100)
  assert.equal(single[0].barWidth, 100)
})
