const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const esbuild = require('esbuild')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')

const source = esbuild.buildSync({
  entryPoints: [path.resolve(__dirname, '../src/pages/Profile.tsx')],
  bundle: true, platform: 'node', format: 'cjs', write: false, jsx: 'automatic',
  external: ['react-router-dom', 'react', 'react/jsx-runtime', 'lucide-react', '../components/Toast', '../hooks/queries', '../lib/api'],
}).outputFiles[0].text
const moduleData = { exports: {} }
vm.runInNewContext(source, {
  module: moduleData, exports: moduleData.exports,
  require: name => {
    if (name === '../components/Toast' || name === '../hooks/queries') return {}
    if (name === '../lib/api') return { ApiError: class ApiError extends Error {} }
    return require(name)
  },
})
const { ProfileTag, computeProfilePillDelays } = moduleData.exports
const render = (count, text = '咖啡') => renderToStaticMarkup(
  React.createElement(ProfileTag, { entry: { text, fact_ids: Array.from({length: count}, (_, i) => String(i)) } }),
)

test('单条关联事实隐藏次数，多个事实显示乘号和明确含义', () => {
  const single = render(1)
  assert.doesNotMatch(single, /×1|关联 1 条事实/)
  const multiple = render(2)
  assert.match(multiple, /×2/)
  assert.match(multiple, /关联 2 条事实/)
  assert.doesNotMatch(multiple, /button|data-reinforcement|data-manual/)
})

test('画像文字经过 React 转义', () => {
  const html = render(1, '<img src=x onerror=alert(1)>')
  assert.doesNotMatch(html, /<img/)
  assert.match(html, /&lt;img/)
})

test('画像胶囊中心交错延迟从视觉中心向外扩散并跨栏目接力', () => {
  const [first, second] = computeProfilePillDelays([5, 4])
  assert.equal(first.length, 5)
  assert.equal(second.length, 4)
  // 首栏目以中心项（索引 2）为 0ms 起点，向两侧递增且左右微差交错
  assert.equal(first[2], 0)
  assert.ok(first[1] > first[2] && first[0] > first[1])
  assert.ok(first[3] > first[2] && first[4] > first[3])
  assert.notEqual(first[1], first[3])
  // 第二栏目接力启动，且同样以中心项最早弹出
  assert.ok(second[1] > first[2] && second[1] <= Math.max(...first) + 32)
  assert.ok(second[0] > second[1] && second[2] > second[1] && second[3] > second[2])
  // 大量条目场景下延迟受上限约束
  const huge = computeProfilePillDelays([30, 30, 30])
  assert.ok(huge.flat().every(ms => ms <= 680))
})
