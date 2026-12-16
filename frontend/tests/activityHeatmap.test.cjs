const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const esbuild = require('esbuild')

const bundled = esbuild.buildSync({
  entryPoints: [path.resolve(__dirname, '../src/components/ActivityHeatmap.tsx')],
  bundle: true,
  platform: 'node',
  format: 'cjs',
  write: false,
  external: ['react', 'react/jsx-runtime'],
}).outputFiles[0].text

function loadModule() {
  const moduleData = { exports: {} }
  const customRequire = (id) => {
    if (id === 'react') return { useMemo: (fn) => fn(), useState: (init) => [init, () => {}] }
    if (id === 'react/jsx-runtime') return { jsx: () => null, jsxs: () => null, Fragment: Symbol('Fragment') }
    return require(id)
  }
  vm.runInNewContext(bundled, { module: moduleData, exports: moduleData.exports, require: customRequire })
  return moduleData.exports
}

const { buildActivityHeatmap, getAvailableYears } = loadModule()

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
})
