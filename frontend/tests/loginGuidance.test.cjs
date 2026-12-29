const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const esbuild = require('esbuild')
const React = require('react')
const { QueryClient, isCancelledError } = require('@tanstack/react-query')

const source = esbuild.buildSync({
  stdin: {
    contents: [
      "export { default as Login } from './pages/Login'",
      "export { SpacePicker } from './components/SpacePicker'",
      "export { default as Layout } from './components/Layout'",
      "export { SpaceCreationForm } from './components/SpaceCreationForm'",
      "export { useSpaces, qk } from './hooks/queries'",
    ].join('\n'),
    resolveDir: path.resolve(__dirname, '../src'),
  },
  bundle: true, platform: 'node', format: 'cjs', write: false, jsx: 'automatic',
  define: { 'import.meta.env.VITE_API_BASE': '""' },
  loader: { '.css': 'empty' },
  external: ['react', 'react-dom', 'react/jsx-runtime', 'react-router-dom', 'lucide-react', '@tanstack/react-query',
    '../components/ui', '../components/ThemeToggle', '../store/auth', '../hooks/queries',
    './LoginMemoryGraph', './LoginParticles', './GlobalErrorBanner', './Sidebar', './Topbar', './Toast', './Modal', './ui'],
}).outputFiles[0].text

function nodes(tree) {
  if (!tree || typeof tree !== 'object') return []
  return [tree, ...(Array.isArray(tree) ? tree : [].concat(tree.props?.children ?? [])).flatMap(nodes)]
}
function text(tree) {
  if (typeof tree === 'string') return tree
  if (!tree || typeof tree !== 'object') return ''
  return (Array.isArray(tree) ? tree : [].concat(tree.props?.children ?? [])).map(text).join('')
}

function action(tree, label) {
  return nodes(tree).find(node => node.props?.onClick && text(node) === label)
}

const DEFAULT_SPACE_ID = 'd'.repeat(32)
const account = {
  console_session_id: 'c'.repeat(32), owner_id: 'synthetic-owner', default_space_id: DEFAULT_SPACE_ID,
}

function setup(state = 'ready', now = Date.now()) {
  const document = Object.assign(new EventTarget(), { body: {} })
  const queryClient = new QueryClient()
  const pageStates = { Login: [], SpacePicker: [], Layout: [], SpaceCreationForm: [] }
  const logins = [], requests = [], selected = []
  let cursor = 0, states
  let consoleSessionId = null, spaceId = null, epoch = 0, cleanup, spaceQuery
  let spaces = { isPending: true, isFetching: true }
  let creation = {}
  const loginField = { value: '', focus() {} }
  const currentSession = () => ({ consoleSessionId, ownerId: account.owner_id, spaceId, epoch })
  const isCurrentSession = (session) => session.epoch === epoch
  const useAuth = (selector = (auth) => auth) => selector({
    setSession(session) {
      logins.push(session)
      consoleSessionId = session.console_session_id
      spaceId = session.default_space_id
      epoch++
    },
    clearSession() { consoleSessionId = null; spaceId = null; epoch++ },
    selectSpace(id) { selected.push(id); spaceId = id; epoch++ },
    ...currentSession(),
  })
  useAuth.subscribe = () => {}
  useAuth.getState = () => useAuth()
  const health = state === 'pending' ? { isPending: true } : state === 'error' ? { isError: true }
    : { data: { status: state } }
  const Outlet = () => null
  const controls = Object.fromEntries(['Button', 'Spinner', 'ErrorState'].map(name => [
    name, Object.defineProperty(() => null, 'name', { value: name }),
  ]))
  let respond = async () => Response.json(account)
  const moduleData = { exports: {} }
  vm.runInNewContext(source, {
    module: moduleData, exports: moduleData.exports,
    Headers, AbortController, AbortSignal, URLSearchParams, document, window: new EventTarget(),
    Date: class extends Date { static now() { return now } },
    fetch: (url, init) => {
      requests.push({ url, method: init.method ?? 'GET', body: init.body,
        authorization: init.headers.get('Authorization'),
        sessionId: init.headers.get('X-MnemoTrace-Console-Session'), signal: init.signal })
      return respond(url, init)
    },
    require(name) {
      if (name === 'react') return {
        ...React,
        useEffect: effect => { cleanup ??= effect() },
        useId: () => 'synthetic-element-id',
        useMemo: factory => factory(),
        useRef(initial) {
          const index = cursor++
          return states[index] ??= { current: initial }
        },
        useState(initial) {
          const index = cursor++
          const slots = states
          if (!(index in slots)) slots[index] = initial
          return [slots[index], value => { slots[index] = typeof value === 'function' ? value(slots[index]) : value }]
        },
      }
      if (name === 'react-dom') return { createPortal: (node) => node }
      if (name === '../store/auth') return { useAuth, currentSession, isCurrentSession }
      if (name === '../hooks/queries') return {
        useCurrentSpace: () => ({ data: { timezone: 'UTC' } }), useHealth: () => health, useSpaces: moduleData.exports.useSpaces,
        get qk() { return moduleData.exports.qk },
      }
      if (name === 'react-router-dom') return { Outlet, useLocation: () => ({ pathname: '/' }), useMatch: () => null }
      if (name === '@tanstack/react-query') return {
        useQueryClient: () => queryClient,
        useQuery(options) { spaceQuery = options; return spaces },
        useMutation: ({ mutationFn }) => ({
          ...creation,
          async mutateAsync(name) {
            creation = { isPending: true }
            try {
              const result = await mutationFn(name)
              creation = {}
              return result
            } catch (error) {
              creation = { isError: true, error }
              throw error
            }
          },
        }),
      }
      if (name === './Modal') return { Modal: ({ open, children }) => (open ? children : null) }
      if (name === './ui' || name === '../components/ui') return controls
      if (['../components/ThemeToggle', './LoginMemoryGraph', './LoginParticles',
        './GlobalErrorBanner', './Sidebar', './Topbar', './Toast'].includes(name)) {
        return new Proxy({}, { get: () => () => null })
      }
      return require(name)
    },
  })
  function render(page = 'Login', props) {
    cursor = 0
    states = pageStates[page]
    const tree = moduleData.exports[page](props)
    if (page === 'Login') {
      const input = nodes(tree).find(node => node.type === 'input')
      if (input.props.value !== undefined) loginField.value = input.props.value
      input.ref.current = loginField
    }
    return tree
  }
  const find = predicate => nodes(render()).find(predicate)
  return { logins, requests, selected, Outlet, render, currentSession, queryClient, document,
    creationForm() {
      const form = nodes(render('SpacePicker')).find(node => node.type === moduleData.exports.SpaceCreationForm)
      return form ? render('SpaceCreationForm', form.props) : null
    },
    respond(fn) { respond = fn },
    unmount: () => cleanup(),
    input: () => find(node => node.type === 'input'),
    submitButton: () => find(node => node.props?.type === 'submit'),
    fillKey(value, { notify = true } = {}) {
      const input = find(node => node.type === 'input')
      loginField.value = value
      if (notify) input.props.onChange({ target: loginField })
    },
    keyValue: () => loginField.value,
    submit: () => find(node => node.type === 'form').props.onSubmit({ preventDefault() {} }),
    clear: () => find(node => node.props?.className === 'login-clear-key').props.onClick(),
    async loadSpaces() {
      render('SpacePicker')
      const data = await spaceQuery.queryFn({ signal: new AbortController().signal })
      spaces = { data }
    },
    setSpaces(result) { spaces = result },
    picker: () => nodes(render('SpacePicker')).find(node => node.type === 'button' && node.props['aria-haspopup'] === 'listbox'),
  }
}

for (const [date, ny, sydney] of [
  ['2026-01-15', 'UTC-5', 'UTC+11'],
  ['2026-07-15', 'UTC-4', 'UTC+10'],
]) {
  test(`新建空间按 ${date} 的时区偏移展示和搜索`, () => {
    const s = setup('ready', Date.parse(date))
    const form = () => s.render('SpaceCreationForm', {})
    action(form(), '默认时区').props.onClick()
    const options = () => nodes(form()).filter(node => node.props?.role === 'option').map(text)
    assert.ok(options().includes('纽约 · America/New_York' + ny))
    assert.ok(options().includes('悉尼 · Australia/Sydney' + sydney))
    assert.ok(options().includes('协调世界时 · UTCUTC+0'))
    const search = nodes(form()).find(node => node.props?.className === 'space-tz-search')
    search.props.onChange({ target: { value: ny } })
    assert.deepEqual(options(), ['纽约 · America/New_York' + ny])
    s.unmount()
  })
}

test('时区选择器消耗 Escape，保留空间名称并将焦点还给触发按钮', () => {
  const s = setup()
  const form = () => s.render('SpaceCreationForm', {})
  const tree = form()
  nodes(tree).find(node => node.type === 'input').props.onChange({ target: { value: '测试空间' } })
  const trigger = action(tree, '默认时区')
  let focused = false
  trigger.ref.current = { closest: () => null, getBoundingClientRect: () => ({}), focus() { focused = true } }
  trigger.props.onClick()
  assert.equal(action(form(), '默认时区').props['aria-expanded'], true)
  const escape = () => Object.assign(new Event('keydown', { cancelable: true }), { key: 'Escape' })
  assert.equal(s.document.dispatchEvent(escape()), false)
  assert.equal(focused, true)
  const closed = form()
  assert.equal(action(closed, '默认时区').props['aria-expanded'], false)
  assert.equal(nodes(closed).find(node => node.type === 'input').props.value, '测试空间')
  s.unmount()
  assert.equal(s.document.dispatchEvent(escape()), true)
})

test('验证前保持在登录页，验证成功后直接进入账号默认空间', async () => {
  const s = setup()
  assert(text(s.render()).includes('请使用此实例签发的 API Key 登录。'))
  assert.equal(s.submitButton().props.children, '进入控制台')
  assert.equal(s.input().props.placeholder, '输入你的 API Key')
  assert.equal(s.input().props.required, true)
  assert.equal(Boolean(s.input().props.autoFocus), false)
  s.fillKey('   ')
  await s.submit()
  assert.deepEqual(s.logins, [])
  assert.deepEqual(s.requests, [])
  assert(text(s.render()).includes('请输入 API Key。'))
  let complete
  s.respond(() => new Promise(resolve => { complete = resolve }))
  s.fillKey(' synthetic-authorized-key ')
  const pending = s.submit()
  assert.deepEqual(s.logins, [])
  await s.submit()
  assert.equal(s.requests.length, 1)
  assert.equal(s.input().props.disabled, true)
  assert(text(s.render()).includes('正在验证 API Key'))
  complete(Response.json(account))
  await pending
  assert.deepEqual(s.logins, [account])
  assert.equal(s.requests[0].method, 'POST')
  assert.deepEqual(s.requests.map(({ url, authorization }) => [url, authorization]), [
    ['/v1/console/session', 'Bearer synthetic-authorized-key'],
  ])
  s.clear()
  assert.equal(s.keyValue(), '')
  assert.equal(s.input().props.type, 'text')
  assert.equal(s.input().props['data-masked'], 'true')
  nodes(s.render()).find(node => node.props?.className === 'login-toggle-key').props.onClick()
  assert.equal(s.input().props['data-masked'], undefined)
  nodes(s.render()).find(node => node.props?.className === 'login-toggle-key').props.onClick()
  assert.equal(s.input().props['data-masked'], 'true')

  assert.equal(s.currentSession().spaceId, DEFAULT_SPACE_ID)
  assert.deepEqual(s.selected, [])
  const layout = nodes(s.render('Layout'))
  assert(layout.some(node => node.type === s.Outlet))
  assert.equal(layout.some(node => node.type === 'dialog' || node.type?.name === 'SpacePicker'), false)
})

test('区分服务检查中与不可用', () => {
  assert(text(setup('pending').render()).includes('正在检查服务状态…'))
  for (const state of ['error', 'unready']) {
    const s = setup(state)
    assert(text(s.render()).includes('服务暂未就绪，请检查服务连接。'))
    assert.equal(s.input().props.placeholder, '输入你的 API Key')
  }
})

test('浏览器填入密钥但未触发 change 时，仍可提交输入框中的值', async () => {
  const s = setup()
  s.fillKey('synthetic-autofilled-key', { notify: false })
  assert.equal(Boolean(s.submitButton().props.disabled), false)
  assert.deepEqual(s.requests, [])
  await s.submit()
  assert.deepEqual(s.logins, [account])
  assert.equal(s.requests[0].authorization, 'Bearer synthetic-autofilled-key')
})

for (const [name, respond, message, invalidKey] of [
  ['密钥无效', async () => Response.json({ code: 'invalid_api_key', detail: 'denied' }, { status: 401 }),
    'API Key 无效或已撤销。', true],
  ['来源不匹配', async () => Response.json({ code: 'invalid_console_origin', detail: '来源无效' }, { status: 403 }),
    '登录地址不匹配，请使用配置的控制台地址。', false],
  ['其他请求拒绝', async () => Response.json({ code: 'forbidden', detail: '请求被拒绝' }, { status: 403 }),
    '暂时无法验证 API Key，请检查服务连接后重试。', false],
  ['服务未就绪', async () => Response.json({ code: 'database_not_ready', detail: 'unavailable' }, { status: 503 }),
    '暂时无法验证 API Key，请检查服务连接后重试。', false],
  ['网络中断', async () => { throw new TypeError('offline') },
    '暂时无法验证 API Key，请检查服务连接后重试。', false],
  ['响应缺少账号', async () => Response.json({}),
    '暂时无法验证 API Key，请检查服务连接后重试。', false],
  ['响应缺少默认空间', async () => Response.json({ owner_id: 'synthetic-owner' }),
    '暂时无法验证 API Key，请检查服务连接后重试。', false],
  ['响应的默认空间标识无效', async () => Response.json({ ...account, default_space_id: '../../spaces' }),
    '暂时无法验证 API Key，请检查服务连接后重试。', false],
]) {
  test(`${name}时留在登录页并显示对应错误`, async () => {
    const s = setup()
    s.respond(respond)
    s.fillKey('synthetic-key')
    await s.submit()
    assert.deepEqual(s.logins, [])
    assert(text(s.render()).includes(message))
    assert.equal(s.keyValue(), 'synthetic-key')
    assert.equal(s.input().props['aria-invalid'], invalidKey)
    assert.equal(s.input().props.disabled, false)
  })
}

test('密钥格式错误时在本地提示，卸载后迟到的验证结果不能登录', async () => {
  const s = setup()
  s.fillKey('合成凭据')
  await s.submit()
  assert.equal(s.requests.length, 0)
  assert.equal(s.input().props['aria-invalid'], true)

  let complete
  s.respond(() => new Promise(resolve => { complete = resolve }))
  s.fillKey('synthetic-key')
  const pending = s.submit()
  s.unmount()
  assert.equal(s.requests[0].signal.aborted, true)
  complete(Response.json(account))
  await pending
  assert.deepEqual(s.logins, [])
})

test('空间选择器区分正在加载、空列表和读取失败', () => {
  const s = setup()
  assert(text(s.picker()).includes('读取空间中'))
  assert.equal(s.picker().props.disabled, true)
  s.setSpaces({ data: [] })
  assert(text(s.picker()).includes('暂无记忆空间'))
  s.setSpaces({ isError: true })
  assert(text(s.picker()).includes('读取空间失败'))
  assert(text(s.render('SpacePicker')).includes('重试读取空间'))
})

test('空间下拉框从接口分页读取，按名称和创建时间展示并直接切换', async () => {
  const s = setup()
  s.fillKey('synthetic-key')
  await s.submit()
  const earlier = '2026-01-01T00:00:00Z'
  const later = '2026-01-02T00:00:00Z'
  const existing = { timezone: 'UTC', space_id: DEFAULT_SPACE_ID, name: '北京', created_at: later }
  const other = { timezone: 'UTC', space_id: 'a'.repeat(32), name: '北京', created_at: earlier }
  const last = { timezone: 'UTC', space_id: 'b'.repeat(32), name: '上海', created_at: earlier }
  s.respond(async url => url === '/v1/spaces'
    ? Response.json({ items: [existing, last], next_cursor: 'page_2' })
    : Response.json({ items: [other], next_cursor: null }))
  await s.loadSpaces()
  assert.deepEqual(s.requests.slice(1).map(({ url, sessionId }) => [url, sessionId]), [
    ['/v1/spaces', account.console_session_id],
    ['/v1/spaces?cursor=page_2', account.console_session_id],
  ])
  s.picker().props.onClick()
  const options = nodes(s.render('SpacePicker')).filter(node => node.type === 'button' && node.props.role === 'option')
  assert.deepEqual(options.map(node => node.key), [other.space_id, existing.space_id, last.space_id])
  assert.equal(options[1].props['aria-selected'], true)
  options[1].props.onClick()
  assert.deepEqual(s.selected, [])
  s.picker().props.onClick()
  const nextOptions = nodes(s.render('SpacePicker')).filter(node => node.type === 'button' && node.props.role === 'option')
  nextOptions[0].props.onClick()
  assert.deepEqual(s.selected, [other.space_id])
  assert.equal(s.currentSession().spaceId, other.space_id)
})

test('空间新建表单在菜单点击新建后打开，失败保留名称，成功后进入新空间', async () => {
  const s = setup()
  s.fillKey('synthetic-key')
  await s.submit()
  const key = ['spaces', account.owner_id, account.console_session_id]
  const original = [{ timezone: 'UTC', space_id: DEFAULT_SPACE_ID, name: 'default' }]
  s.queryClient.setQueryData(key, original)
  s.setSpaces({ data: original })
  s.picker().props.onClick()
  action(s.render('SpacePicker'), '新建空间').props.onClick()
  assert.equal(nodes(s.render('SpacePicker')).some(node => node.type === 'dialog'), false)
  assert.equal(s.creationForm().type, 'form')
  const nameInput = () => nodes(s.creationForm()).find(node => node.type === 'input')
  assert.equal(nameInput().props.placeholder, undefined)
  assert.equal(nameInput().props.autoComplete, 'off')
  assert.equal(nodes(s.creationForm()).some(node => node.props?.title), false)
  nameInput().props.onChange({ target: { value: ' 另一个空间 ' } })
  s.respond(async () => Response.json({ code: 'test_failure', detail: '创建失败' }, { status: 503 }))
  await s.creationForm().props.onSubmit({ preventDefault() {} })
  assert.equal(nameInput().props.value, ' 另一个空间 ')
  assert(text(s.creationForm()).includes('创建失败'))
  assert.deepEqual(s.selected, [])

  const spaceId = 'a'.repeat(32)
  const created = {
    timezone: 'UTC', space_id: spaceId, name: '另一个空间', created_at: '2026-06-01T09:00:00Z',
    memory_decay: false, profile_auto_refresh: false, session_summary_enabled: false,
  }
  let finishOldList
  const pending = s.queryClient.fetchQuery({
    queryKey: key, queryFn: () => new Promise(resolve => { finishOldList = resolve }),
  }).catch(error => { if (!isCancelledError(error)) throw error })
  s.respond(async () => Response.json(created, { status: 201 }))
  await s.creationForm().props.onSubmit({ preventDefault() {} })
  assert.deepEqual(s.selected, [spaceId])
  finishOldList(original)
  await pending
  assert.deepEqual(Array.from(s.queryClient.getQueryData(key)), [...original, created])
  assert.equal(s.queryClient.getQueryState(key).isInvalidated, true)
  const request = s.requests.at(-1)
  assert.equal(request.url, '/v1/spaces')
  assert.equal(request.method, 'POST')
  assert.deepEqual(JSON.parse(request.body), { name: '另一个空间' })

  assert.equal(s.creationForm(), null)
  s.picker().props.onClick()
  action(s.render('SpacePicker'), '新建空间').props.onClick()
  action(s.creationForm(), '取消').props.onClick()
  assert.equal(s.creationForm(), null)
})

test('空间分页返回无效的创建时间时报告错误', async () => {
  const s = setup()
  s.fillKey('synthetic-key')
  await s.submit()
  s.respond(async () => Response.json({
    items: [{ timezone: 'UTC', space_id: 'a'.repeat(32), name: '测试空间', created_at: 'invalid' }], next_cursor: null,
  }))
  await assert.rejects(s.loadSpaces(), { status: 502 })
})

test('空间分页返回相同的游标时报告错误', async () => {
  const s = setup()
  s.fillKey('synthetic-key')
  await s.submit()
  s.respond(async () => Response.json({ items: [], next_cursor: 'repeated' }))
  await assert.rejects(s.loadSpaces(), { status: 502 })
  assert.equal(s.requests.length, 3)
})

test('已登录路由与侧栏导航按序排列，收起时保留同一 Logo 样式', () => {
  const routeBundle = esbuild.buildSync({
    stdin: {
      contents: [
        "export { default as App } from './App'",
        "export { Sidebar } from './components/Sidebar'",
      ].join('\n'),
      resolveDir: path.resolve(__dirname, '../src'),
    },
    bundle: true, platform: 'node', format: 'cjs', write: false, jsx: 'automatic',
    external: ['react', 'react/jsx-runtime', 'react-router-dom', 'lucide-react',
      './components/Layout', './components/ui', './lib/api', './store/auth', './pages/*', './ui', './BrandLogo'],
  }).outputFiles[0].text
  const Routes = () => null, Route = () => null, Navigate = () => null, Dashboard = () => null
  const useLocation = () => ({ pathname: '/dashboard' })
  const navigated = []
  const useNavigate = () => to => navigated.push(to)
  const BrandLogo = () => null
  let epoch = 1
  let consoleSessionId = 's1'
  const mod = { exports: {} }
  vm.runInNewContext(routeBundle, {
    module: mod, exports: mod.exports, document: { documentElement: {} },
    require(name) {
      if (name === 'react') return { ...React, useEffect() {}, useLayoutEffect() {}, useRef: current => ({ current }) }
      if (name === 'react-router-dom') return { Routes, Route, Navigate, useLocation, useNavigate }
      if (name === './store/auth') return { useAuth: selector => selector({ status: 'authenticated', epoch, consoleSessionId }) }
      if (name === './lib/api') return { restoreConsoleSession() {} }
      if (name === './components/ui') return { Button() {} }
      if (name === './pages/Dashboard') return Dashboard
      if (name === './ui') return { cx: (...parts) => parts.filter(Boolean).join(' ') }
      if (name === './BrandLogo') return { BrandLogo }
      if (name === 'lucide-react') {
        return new Proxy({}, { get: () => () => null })
      }
      if (name === './components/Layout' || name.startsWith('./pages/')) {
        return new Proxy(() => null, { get: () => () => null })
      }
      return require(name)
    },
  })
  const firstTree = mod.exports.App()
  const oldLayoutKey = firstTree.props.children[0].props.element.key
  epoch = 2
  const sameSessionTree = mod.exports.App()
  assert.equal(sameSessionTree.props.children[0].props.element.key, oldLayoutKey)
  consoleSessionId = 's2'
  const secondTree = mod.exports.App()
  assert.notEqual(secondTree.props.children[0].props.element.key, oldLayoutKey)

  const appRoutes = nodes(secondTree).filter(node => node.type === Route)
  const childPaths = appRoutes.filter(route => route.props.path && !['/login', '*'].includes(route.props.path)).map(route => route.props.path)
  assert.deepEqual(childPaths, [
    'dashboard', 'facts', 'timeline', 'ask', 'profile', 'graph', 'settings',
  ])
  assert(appRoutes.some(route => route.props.path === 'dashboard' && route.props.element.type === Dashboard))
  assert.equal(appRoutes.some(route => route.props.index), false)
  const redirects = appRoutes.filter(route => ['/login', '*'].includes(route.props.path))
  assert.equal(redirects.length, 2)
  for (const redirect of redirects) {
    assert.equal(redirect.props.element.type, Navigate)
    assert.equal(redirect.props.element.props.to, '/dashboard')
    assert.equal(redirect.props.element.props.replace, true)
  }
  let closedCount = 0
  const renderSidebar = collapsed => nodes(mod.exports.Sidebar({
    open: false, onClose() { closedCount += 1 }, collapsed, onToggleCollapse() {},
  }))
  const expanded = renderSidebar(false)
  const navButtons = expanded.filter(node => node.type === 'button' && node.props?.['data-nav-to'])
  assert.deepEqual(navButtons.map(button => [button.props['data-nav-to'], text(button)]), [
    ['/dashboard', '总览'],
    ['/facts', '事实管理'],
    ['/timeline', '时间线'],
    ['/ask', '记忆问答'],
    ['/profile', '用户画像'],
    ['/graph', '关系图谱'],
    ['/settings', '空间设置'],
  ])
  navButtons[1].props.onClick()
  assert.deepEqual(navigated, ['/facts'])
  assert.equal(closedCount, 1)
  const logoStyle = tree => {
    const logos = tree.filter(node => node.type === BrandLogo)
    assert.equal(logos.length, 1)
    return tree.find(node => node.props?.children === logos[0]).props.className
  }
  assert.equal(logoStyle(renderSidebar(true)), logoStyle(expanded))
})
