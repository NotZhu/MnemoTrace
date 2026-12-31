const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const esbuild = require('esbuild')
const compiled = esbuild.buildSync({
  entryPoints: [path.resolve(__dirname, '../src/vendor/quartz/model.ts')],
  bundle: true, platform: 'node', format: 'cjs', write: false,
}).outputFiles[0].text
const mod = {exports: {}}
vm.runInNewContext(compiled, {module: mod, exports: mod.exports, setTimeout, clearTimeout, setInterval, clearInterval, performance})
const {createQuartzModel, createQuartzSimulation, configureQuartzForces} = mod.exports
const settings = {nodeScale: 1, lineWidth: 0.8, repelForce: 0.5, centerForce: 0.2, linkDistance: 30, linkForce: 0.6, textFadeThreshold: 0, showRelations: false}
const node = id => ({id, name: `合成实体 ${id}`, type: 'entity'})
const edge = (source, target, live = true) => ({source, target, live, predicate: 'related_to', fact_text: '合成事实'})

test('图谱的生产依赖在禁止动态代码生成时仍能初始化渲染检查并同步 uniform', () => {
  // 使用真实图谱入口和 Pixi，避免 GPU 替身掩盖生产 CSP 与依赖的冲突。
  const source = esbuild.buildSync({
    stdin: {
      contents: "export {createQuartzGraph} from './src/vendor/quartz/graph'; export {AbstractRenderer, GlUniformGroupSystem, UniformGroup} from 'pixi.js'",
      resolveDir: path.resolve(__dirname, '..'),
    },
    bundle: true, platform: 'browser', format: 'cjs', minify: true, write: false,
  }).outputFiles[0].text
  const moduleData = {exports: {}}
  const context = vm.createContext({
    module: moduleData, exports: moduleData.exports,
    navigator: {userAgent: ''}, performance, setTimeout, clearTimeout, setInterval, clearInterval,
  }, {codeGeneration: {strings: false, wasm: false}})
  assert.throws(() => vm.runInContext('new Function("return 1")', context), /Code generation/)
  vm.runInContext(source, context)
  const {AbstractRenderer, GlUniformGroupSystem, UniformGroup} = moduleData.exports
  AbstractRenderer.prototype._unsafeEvalCheck.call({})
  const group = new UniformGroup({uAlpha: {value: 0.75, type: 'f32'}})
  const uniforms = {uAlpha: {type: 'f32', size: 1, location: 'alpha', value: 0}}
  const sync = GlUniformGroupSystem.prototype._generateUniformsSync(group, uniforms)
  const calls = []
  sync(uniforms, group.uniforms, {gl: {uniform1f: (...args) => calls.push(args)}}, {textureCount: 0})
  assert.deepEqual(calls, [['alpha', 0.75]])
})

test('D3 只修改图谱副本，重复/历史关系完整保留，弹簧按实体对合并', () => {
  const data = {nodes: ['a','b','c'].map(node), edges: [edge('a','b'), edge('b','a',false), edge('a','a'), edge('a','missing'), edge('b','c')]}
  const before = JSON.stringify(data)
  const model = createQuartzModel(data)
  assert.equal(model.links.length, 4)
  assert.equal(model.forceLinks.length, 2)
  assert.equal(model.links[1].record.live, false)
  assert.equal(model.links[2].source, model.links[2].target)
  assert.notEqual(model.links[0].record, data.edges[0])
  const simulation = createQuartzSimulation(model, settings)
  simulation.tick(300).stop()
  assert.equal(JSON.stringify(data), before)
  for (const n of model.nodes) assert.ok(Number.isFinite(n.x) && Number.isFinite(n.y))
})

test('新数据保留已有实体坐标，新增实体由 D3 初始化，旧的拖动固定状态不泄漏', () => {
  const previous = [{...node('a'), x: 90, y: -20, vx: 1, vy: 2, fx: 90, fy: -20, radius: 4}]
  const model = createQuartzModel({nodes: [node('a'), node('b')], edges: [edge('a','b')]}, previous)
  assert.equal(model.nodes[0].x, 90)
  assert.equal(model.nodes[0].y, -20)
  assert.equal(model.nodes[0].fx, undefined)
  assert.notEqual(model.nodes[0], previous[0])
  const simulation = createQuartzSimulation(model, settings)
  simulation.stop()
  assert.ok(Number.isFinite(model.nodes[1].x) && Number.isFinite(model.nodes[1].y))
  assert.equal(previous[0].x, 90)
})

test('使用 Quartz 的 D3 受力配置，支持参数调整', () => {
  const model = createQuartzModel({nodes: ['a','b'].map(node), edges: [edge('a','b')]})
  const simulation = createQuartzSimulation(model, settings)
  assert.equal(simulation.force('charge').strength()(model.nodes[0]), -50)
  assert.equal(simulation.force('charge').distanceMax(), 280)
  assert.equal(simulation.force('center'), undefined)
  assert.ok(Math.abs(simulation.force('x').strength()(model.nodes[0]) - 0.02) < 1e-10)
  assert.equal(simulation.force('link').distance()(model.forceLinks[0]), 30)
  assert.equal(simulation.force('link').strength()(model.forceLinks[0]), 0.6)
  assert.equal(simulation.force('collide').iterations(), 3)
  configureQuartzForces(simulation, model, {...settings, repelForce: 1.2, centerForce: 0.4, linkDistance: 120, linkForce: 0.3, nodeScale: 1.5})
  assert.equal(simulation.force('charge').strength()(model.nodes[0]), -120)
  assert.equal(simulation.force('charge').distanceMax(), 360)
  assert.equal(simulation.force('link').distance()(model.forceLinks[0]), 120)
  assert.equal(simulation.force('link').strength()(model.forceLinks[0]), 0.3)
  assert.equal(simulation.force('radial'), undefined)
  assert.ok(Math.abs(simulation.force('y').strength()(model.nodes[0]) - 0.04) < 1e-10)
  assert.equal(simulation.force('collide').radius()(model.nodes[0]), model.nodes[0].radius * 1.5 + 8)
  simulation.stop()
})

test('拖拽高连接星团靠近不相连小孤岛时，不会将孤岛反向弹飞到远处', () => {
  const data = {
    nodes: [node('u'), ...Array.from({length: 64}, (_, i) => node(`n${i}`)), node('i1'), node('i2')],
    edges: [
      ...Array.from({length: 64}, (_, i) => ({...edge('u', `n${i}`), fact_id: `e${i}`})),
      {...edge('i1', 'i2'), fact_id: 'island'},
    ],
  }
  const starSettings = {...settings, nodeScale: 1.4, repelForce: 1, centerForce: 0.2, linkDistance: 110}
  const model = createQuartzModel(data)
  const simulation = createQuartzSimulation(model, starSettings)
  simulation.tick(300).stop()
  const hub = model.nodes[0]
  const islandA = model.nodes[65]
  const beforeX = islandA.x, beforeY = islandA.y
  // 将大星团中心拖到孤岛位置并保持 120 帧，模拟持续拖拽靠近
  hub.fx = beforeX
  hub.fy = beforeY
  simulation.alphaTarget(0.3).alpha(0.3).tick(120).stop()
  const displacement = Math.hypot(islandA.x - beforeX, islandA.y - beforeY)
  assert.ok(displacement < 600, `孤岛应仅温和避让而非被质心弹飞（实际位移 ${Math.round(displacement)}px）`)
})

test('空图、孤立点、自环、缺失端点及 120 节点均能运行，相同输入结果确定', () => {
  const cases = [
    {nodes: [], edges: []},
    {nodes: [node('single')], edges: [edge('single','single'), edge('single','missing')]},
    {nodes: Array.from({length: 120}, (_, i) => node(String(i))), edges: Array.from({length: 119}, (_, i) => edge('0',String(i+1)))},
  ]
  for (const data of cases) {
    function run() {
      const model = createQuartzModel(data)
      const simulation = createQuartzSimulation(model, settings)
      simulation.tick(300).stop()
      for (const n of model.nodes) assert.ok(Number.isFinite(n.x) && Number.isFinite(n.y))
      return JSON.stringify(model.nodes.map(n => [n.x,n.y]))
    }
    assert.equal(run(), run())
  }
})

test('节点大小按关联度拉开层次，不同事实适度加权，自环/重复事实不夸大且超大枢纽封顶', () => {
  const data = {nodes: ['a','b','c','iso'].map(node), edges: [edge('a','b'),edge('a','c')]}
  const model = createQuartzModel(data)
  const repeated = createQuartzModel({...data, edges: [...data.edges, edge('b','a'), edge('a','a')]})
  assert.ok(model.nodes[0].radius > model.nodes[1].radius)
  assert.ok(model.nodes[1].radius > model.nodes[3].radius)
  assert.deepEqual(model.nodes.map(n => n.radius), repeated.nodes.map(n => n.radius))

  // 同一对实体存在多条不同事实时适度加权（帮助一对多星型图区分重点实体）
  const multiFact = createQuartzModel({
    nodes: ['user', 'key', 'leaf'].map(node),
    edges: [
      {...edge('user', 'key'), fact_id: 'f1', predicate: 'uses', fact_text: '事实 1'},
      {...edge('user', 'key'), fact_id: 'f2', predicate: 'owns', fact_text: '事实 2'},
      {...edge('user', 'key'), fact_id: 'f3', predicate: 'likes', fact_text: '事实 3'},
      {...edge('user', 'leaf'), fact_id: 'f4', predicate: 'mentions', fact_text: '事实 4'},
    ],
  })
  assert.ok(multiFact.nodes[1].radius > multiFact.nodes[2].radius, '多条不同事实关联的实体应略大于单条事实实体')

  // 单对实体的额外事实数受上限约束（1 条基准 + 最多 4 条额外事实）
  const pairWithFacts = (count) => createQuartzModel({
    nodes: ['u', 'v'].map(node),
    edges: Array.from({length: count}, (_, i) => ({...edge('u', 'v'), fact_id: `p${i}`, predicate: `p${i}`})),
  })
  assert.ok(pairWithFacts(5).nodes[0].radius > pairWithFacts(4).nodes[0].radius)
  assert.equal(pairWithFacts(7).nodes[0].radius, pairWithFacts(5).nodes[0].radius)

  // 超大枢纽软封顶，防止中心节点吞屏
  const hugeStar = createQuartzModel({
    nodes: Array.from({length: 301}, (_, i) => node(String(i))),
    edges: Array.from({length: 300}, (_, i) => ({...edge('0', String(i + 1)), fact_id: `h${i}`})),
  })
  assert.equal(hugeStar.nodes[0].radius, 13.5)
})

const React = require('react')
const wrapperSource = esbuild.buildSync({
  entryPoints: [path.resolve(__dirname, '../src/components/ForceGraph.tsx')],
  bundle: true, platform: 'node', format: 'cjs', write: false, jsx: 'automatic',
  external: ['react', 'react/jsx-runtime', 'lucide-react', '../vendor/quartz/graph', '../store/preferences'],
  supported: {'dynamic-import': false},
}).outputFiles[0].text

function wrapperHarness() {
  const states = [], effects = [], calls = []
  let stateIndex = 0, effectIndex = 0, pending = [], created = 0, resolveGraph, rejectGraph, observer
  const creation = new Promise((resolve, reject) => {resolveGraph = resolve; rejectGraph = reject})
  const preferenceState = {graph:{...settings},activeScope:'synthetic-wrapper',setGraph(patch) {this.graph={...this.graph,...patch}},resetGraph() {this.graph={...settings}}}
  const usePreferences = selector => selector(preferenceState)
  usePreferences.getState = () => preferenceState
  const graph = Object.fromEntries(['resize','setData','setLiveOnly','setSelected','configure','destroy','setFocus','zoomBy','panBy','fit','reset'].map(name =>
    [name, (...args) => calls.push({name,args})]))
  const hooks = {
    ...React,
    useId: () => 'synthetic-id',
    useRef: initial => hooks.useState({current: initial})[0],
    useState(initial) {
      const i = stateIndex++
      if (!(i in states)) states[i] = typeof initial === 'function' ? initial() : initial
      return [states[i], next => {states[i] = typeof next === 'function' ? next(states[i]) : next}]
    },
    useEffect(callback, deps) {
      const i = effectIndex++, previous = effects[i]
      if (!previous || deps.some((value,j) => !Object.is(value, previous.deps[j]))) pending.push(() => {
        previous?.cleanup?.(); effects[i] = {deps, cleanup: callback()}
      })
    },
  }
  const moduleData = {exports: {}}
  vm.runInNewContext(wrapperSource, {
    module: moduleData, exports: moduleData.exports, AbortController,
    ResizeObserver: class {constructor(callback) {observer = callback} observe() {} disconnect() {calls.push({name:'disconnect'})}},
    require(name) {
      if (name === 'react') return hooks
      if (name === '../store/preferences') return {usePreferences,flushPreferences(){}}
      if (name === '../vendor/quartz/graph') return {createQuartzGraph() {created++; return creation}}
      return require(name)
    },
  })
  function findNode(tree, predicate) {
    if (!tree || typeof tree !== 'object') return
    if (predicate(tree)) return tree
    for (const child of [].concat(tree.props?.children ?? [])) {const found = findNode(child, predicate); if (found) return found}
  }
  function render(props = {data: {nodes: [node('a')], edges: []}, selectedId: null}) {
    stateIndex = effectIndex = 0; pending = []
    const tree = moduleData.exports.ForceGraph(props)
    findNode(tree, item => item.props?.className === 'graph-canvas').ref.current = {clientWidth: 900, clientHeight: 500}
    pending.forEach(callback => callback())
    return tree
  }
  return {render, findNode, calls, graph,
    created: () => created,
    async flush() {for (let i=0;i<8;i++) await Promise.resolve()},
    resolve: () => resolveGraph(graph),
    reject: error => rejectGraph(error),
    resize: () => observer([{contentRect:{width:700,height:400}}]),
    unmount: () => effects.forEach(effect => effect.cleanup?.()),
  }
}

test('选择、显示设置和窗口尺寸变化复用同一画布，卸载时清理', async () => {
  const h = wrapperHarness(), data = {nodes:[node('a')],edges:[]}
  h.render({data,selectedId:null}); await h.flush()
  assert.equal(h.created(),1)
  h.resolve(); await h.flush()
  h.render({data,selectedId:'a'}); await h.flush()
  assert.equal(h.created(),1)
  assert.equal(h.calls.filter(c=>c.name==='setSelected').at(-1).args[0],'a')
  h.resize()
  assert.equal(h.calls.filter(c=>c.name==='resize').at(-1).args.join(','),'700,400')
  h.unmount()
  assert.equal(h.calls.filter(c=>c.name==='destroy').length,1)
  assert.equal(h.calls.filter(c=>c.name==='disconnect').length,1)
})

test('异步 WebGL 初始化完成前离开页面，迟到的画布会被销毁', async () => {
  const h = wrapperHarness()
  h.render(); await h.flush()
  h.unmount(); h.resolve(); await h.flush()
  assert.equal(h.calls.filter(c=>c.name==='destroy').length,1)
  assert.equal(h.calls.filter(c=>c.name==='resize').length,0)
})

test('仅当前切换复用同一控制器，异步初始化期间变化使用最新显隐值',async()=>{
  const h=wrapperHarness(),data={nodes:[node('a'),node('b')],edges:[edge('a','b',false)]}
  h.render({data,liveOnly:false});await h.flush()
  h.render({data,liveOnly:true});await h.flush()
  h.resolve();await h.flush()
  assert.equal(h.created(),1)
  assert.equal(h.calls.filter(c=>c.name==='setLiveOnly').at(-1).args[0],true)
  const dataCalls=h.calls.filter(c=>c.name==='setData').length
  h.render({data,liveOnly:false});await h.flush()
  assert.equal(h.created(),1)
  assert.equal(h.calls.filter(c=>c.name==='setLiveOnly').at(-1).args[0],false)
  assert.equal(h.calls.filter(c=>c.name==='setData').length,dataCalls,'开关不传入另一份布局数据')
  h.unmount()
})

test('数据请求和空结果复用画布，同一范围保留视图，新搜索重置适配',async()=>{
  const h=wrapperHarness(), data={nodes:[node('a'),node('b')],edges:[edge('a','b',true)]}
  h.render({data,dataScope:'search-a'});await h.flush()
  h.resolve();await h.flush()
  const subset={nodes:[node('a')],edges:[]}
  h.render({data:subset,dataScope:'search-a'});await h.flush()
  assert.equal(h.calls.filter(c=>c.name==='setData').at(-1).args[1].preserveView,true)
  h.render({data:{nodes:[],edges:[]},dataScope:'search-b'});await h.flush()
  assert.equal(h.calls.filter(c=>c.name==='setData').at(-1).args[1].preserveView,false)
  assert.equal(h.created(),1)
  h.unmount()
  assert.equal(h.calls.filter(c=>c.name==='destroy').length,1)
})

test('关闭加载提示时不在空态后叠加 Spinner，默认有图初始化期间显示且报错浮于顶层', async () => {
  const hidden = wrapperHarness()
  let tree = hidden.render({data: {nodes: [], edges: []}, showLoading: false})
  await hidden.flush()
  tree = hidden.render({data: {nodes: [], edges: []}, showLoading: false})
  assert.equal(hidden.findNode(tree, item => item.type?.name === 'Spinner'), undefined)
  hidden.reject(new Error('synthetic webgl error'))
  await hidden.flush()
  tree = hidden.render({data: {nodes: [], edges: []}, showLoading: false})
  assert.ok(hidden.findNode(tree, item => typeof item.props?.className === 'string' && item.props.className.includes('z-20') && item.props.className.includes('text-center')))
  assert.equal(hidden.findNode(tree, item => item.type?.name === 'Spinner'), undefined)
  hidden.unmount()

  const shown = wrapperHarness()
  let visibleTree = shown.render({data: {nodes: [node('a')], edges: []}})
  await shown.flush()
  visibleTree = shown.render({data: {nodes: [node('a')], edges: []}})
  assert.ok(shown.findNode(visibleTree, item => item.type?.name === 'Spinner'))
  shown.resolve()
  await shown.flush()
  visibleTree = shown.render({data: {nodes: [node('a')], edges: []}})
  assert.equal(shown.findNode(visibleTree, item => item.type?.name === 'Spinner'), undefined)
  assert.ok(shown.findNode(visibleTree, item => item.props?.className === 'graph-toolbar graph-glass'))
  shown.unmount()
})

test('无可见节点、未就绪或渲染失败时隐藏右下角视图工具条', async () => {
  const h = wrapperHarness()
  const liveData = { nodes: [node('a'), node('b')], edges: [edge('a', 'b', true)] }
  const historyOnlyData = { nodes: [node('a'), node('b')], edges: [edge('a', 'b', false)] }

  // 未就绪时不展示
  let tree = h.render({ data: liveData, liveOnly: true })
  await h.flush()
  assert.equal(h.findNode(tree, item => item.props?.role === 'toolbar'), undefined)

  // 空数据就绪后也不展示
  h.resolve()
  await h.flush()
  tree = h.render({ data: { nodes: [], edges: [] }, liveOnly: true })
  assert.equal(h.findNode(tree, item => item.props?.role === 'toolbar'), undefined)

  // 有可见节点且就绪时展示，全部被仅当前过滤掉时收起
  tree = h.render({ data: liveData, liveOnly: true })
  assert.ok(h.findNode(tree, item => item.props?.role === 'toolbar'))
  tree = h.render({ data: historyOnlyData, liveOnly: true })
  assert.equal(h.findNode(tree, item => item.props?.role === 'toolbar'), undefined)
  h.unmount()
})

const minimapCompiled = esbuild.buildSync({
  entryPoints: [path.resolve(__dirname, '../src/vendor/quartz/minimap.ts')],
  bundle: true, platform: 'node', format: 'cjs', write: false,
}).outputFiles[0].text
const minimapMod = { exports: {} }
vm.runInNewContext(minimapCompiled, { module: minimapMod, exports: minimapMod.exports })
const { computeMinimapLayout, worldToMinimap, minimapToWorld } = minimapMod.exports

test('小地图投影与点击反算互为逆变换，空图安全返回空布局', () => {
  const data = { nodes: ['a', 'b', 'c'].map(node), edges: [edge('a', 'b'), edge('b', 'c')] }
  const model = createQuartzModel(data)
  model.nodes[0].x = -120; model.nodes[0].y = -60
  model.nodes[1].x = 40; model.nodes[1].y = 10
  model.nodes[2].x = 180; model.nodes[2].y = 90
  assert.equal(computeMinimapLayout(model.nodes, new Set(), 152, 100), null)
  const layout = computeMinimapLayout(model.nodes, new Set(['a', 'b', 'c']), 152, 100)
  assert.ok(layout && layout.scale > 0)
  const projected = worldToMinimap(40, 10, layout)
  const restored = minimapToWorld(projected.x, projected.y, layout)
  assert.ok(Math.abs(restored.x - 40) < 1e-6)
  assert.ok(Math.abs(restored.y - 10) < 1e-6)
})
