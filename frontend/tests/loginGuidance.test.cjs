const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const esbuild = require('esbuild')
const React = require('react')

const source = esbuild.buildSync({
  stdin: {
    contents: [
      "export { default as Login } from './pages/Login'",
      "export { SpacePicker } from './components/SpacePicker'",
      "export { default as Layout } from './components/Layout'",
      "export { SpaceSelectionDialog } from './components/SpaceSelectionDialog'",
      "export { SpaceCreationForm } from './components/SpaceCreationForm'",
      "export { useSpaces } from './hooks/queries'",
    ].join('\n'),
    resolveDir: path.resolve(__dirname, '../src'),
  },
  bundle: true, platform: 'node', format: 'cjs', write: false, jsx: 'automatic',
  define: { 'import.meta.env.VITE_API_BASE': '""' },
  loader: { '.css': 'empty' },
  external: ['react', 'react-dom', 'react/jsx-runtime', 'react-router-dom', 'lucide-react', '@tanstack/react-query',
    '../components/ui', '../components/ThemeToggle', '../store/auth', '../hooks/queries',
    './LoginMemoryGraph', './LoginParticles', './GlobalErrorBanner', './Sidebar', './Topbar', './Toast', './ui'],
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

function setup(state = 'ready') {
  const pageStates = { Login: [], SpacePicker: [], Layout: [], SpaceSelectionDialog: [], SpaceCreationForm: [] }
  const logins = [], requests = [], selected = []
  let cursor = 0, states
  let key = null, spaceId = null, epoch = 0, cleanup, spaceQuery, route = '/'
  let spaces = { isPending: true, isFetching: true }
  let creation = {}
  const loginField = { value: '', focus() {} }
  const currentSession = () => ({ key, spaceId, epoch })
  const isCurrentSession = (session) => session.epoch === epoch
  const useAuth = (selector = (auth) => auth) => selector({
    login(candidate) { logins.push(candidate); key = candidate; spaceId = null; epoch++ },
    logout() { key = null; spaceId = null; epoch++ },
    selectSpace(id) { selected.push(id); spaceId = id; epoch++ },
    spaceId, epoch,
  })
  useAuth.subscribe = () => {}
  const health = state === 'pending' ? { isPending: true } : state === 'error' ? { isError: true }
    : { data: { status: state } }
  const Navigate = () => null
  const Outlet = () => null
  const controls = Object.fromEntries(['Button', 'Spinner', 'ErrorState'].map(name => [
    name, Object.defineProperty(() => null, 'name', { value: name }),
  ]))
  let respond = async () => Response.json({ owner_id: 'synthetic-owner' })
  const moduleData = { exports: {} }
  vm.runInNewContext(source, {
    module: moduleData, exports: moduleData.exports,
    Headers, AbortController, AbortSignal, URLSearchParams, document: { body: {} },
    fetch: (url, init) => {
      requests.push({ url, method: init.method ?? 'GET', body: init.body,
        authorization: init.headers.get('Authorization'), signal: init.signal })
      return respond(url, init)
    },
    require(name) {
      if (name === 'react') return {
        ...React,
        useEffect: effect => { cleanup ??= effect() },
        useId: () => 'synthetic-element-id',
        useRef(initial) {
          const index = cursor++
          return states[index] ??= { current: initial }
        },
        useState(initial) {
          const index = cursor++
          const slots = states
          if (!(index in slots)) slots[index] = initial
          return [slots[index], value => { slots[index] = value }]
        },
      }
      if (name === '../store/auth') return { useAuth, currentSession, isCurrentSession }
      if (name === '../hooks/queries') return { useHealth: () => health, useSpaces: moduleData.exports.useSpaces }
      if (name === 'react-router-dom') return { Navigate, Outlet, useMatch: path => path === route }
      if (name === 'react-dom') return { createPortal: element => element }
      if (name === '@tanstack/react-query') return {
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
  function dialog() {
    const frame = nodes(render('Layout')).find(node => node.type === moduleData.exports.SpaceSelectionDialog)
    return frame ? render('SpaceSelectionDialog', frame.props) : null
  }
  return { logins, requests, selected, Navigate, Outlet, render, dialog, currentSession,
    setRoute(path) { route = path },
    creationForm() {
      const form = nodes(dialog()).find(node => node.type === moduleData.exports.SpaceCreationForm)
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
    picker: () => nodes(render('SpacePicker')).find(node => node.type === 'select'),
  }
}

test('验证前保持在登录页，验证成功后可以选择后续页的空间', async () => {
  const s = setup()
  assert(text(s.render()).includes('请使用此实例签发的 API Key 登录。'))
  assert.equal(s.submitButton().props.children, '进入控制台')
  assert.equal(s.input().props.placeholder, '输入 API Key')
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
  complete(Response.json({ owner_id: 'synthetic-owner' }))
  await pending
  assert.deepEqual(s.logins, ['synthetic-authorized-key'])
  assert.deepEqual(s.requests.map(({ url, authorization }) => [url, authorization]), [
    ['/v1/me', 'Bearer synthetic-authorized-key'],
  ])
  s.clear()
  assert.equal(s.keyValue(), '')
  assert.equal(s.input().props.type, 'password')
  nodes(s.render()).find(node => node.props?.className === 'login-toggle-key').props.onClick()
  assert.equal(s.input().props.type, 'text')
  nodes(s.render()).find(node => node.props?.className === 'login-toggle-key').props.onClick()
  assert.equal(s.input().props.type, 'password')

  const first = 'a'.repeat(32)
  const second = 'b'.repeat(32)
  const created_at = '2026-01-01T00:00:00Z'
  s.respond(async url => url === '/v1/spaces'
    ? Response.json({ items: [{ space_id: first, name: '空间10', created_at }], next_cursor: 'page_2' })
    : Response.json({ items: [{ space_id: second, name: '空间2', created_at }], next_cursor: null }))
  await s.loadSpaces()
  assert.deepEqual(s.requests.slice(1).map(({ url, authorization }) => [url, authorization]), [
    ['/v1/spaces', 'Bearer synthetic-authorized-key'],
    ['/v1/spaces?cursor=page_2', 'Bearer synthetic-authorized-key'],
  ])
  assert.equal(s.dialog().type, 'dialog')
  const list = nodes(s.dialog()).find(node => node.type === 'ul')
  assert.deepEqual(nodes(list).filter(node => node.type === 'button').map(text), ['空间2', '空间10'])
  assert.equal(nodes(s.dialog()).some(node => node.props?.title), false)
  assert(text(s.dialog()).endsWith('新建空间退出登录'))
  action(s.dialog(), '空间2').props.onClick()
  assert.deepEqual(s.selected, [second])
  assert.equal(s.dialog(), null)
  assert(nodes(s.render('Layout')).some(node => node.type === s.Outlet))
})

test('区分服务检查中与不可用', () => {
  assert(text(setup('pending').render()).includes('正在检查服务状态…'))
  for (const state of ['error', 'unready']) {
    const s = setup(state)
    assert(text(s.render()).includes('服务暂未就绪，请检查服务连接。'))
    assert.equal(s.input().props.placeholder, '输入 API Key')
  }
})

test('浏览器填入密钥但未触发 change 时，仍可提交输入框中的值', async () => {
  const s = setup()
  s.fillKey('synthetic-autofilled-key', { notify: false })
  assert.equal(Boolean(s.submitButton().props.disabled), false)
  assert.deepEqual(s.requests, [])
  await s.submit()
  assert.deepEqual(s.logins, ['synthetic-autofilled-key'])
  assert.equal(s.requests[0].authorization, 'Bearer synthetic-autofilled-key')
})

for (const [name, respond, message, invalidKey] of [
  ['密钥无效', async () => Response.json({ code: 'invalid_api_key', detail: 'denied' }, { status: 401 }),
    'API Key 无效或已撤销。', true],
  ['服务未就绪', async () => Response.json({ code: 'database_not_ready', detail: 'unavailable' }, { status: 503 }),
    '暂时无法验证 API Key，请检查服务连接后重试。', false],
  ['网络中断', async () => { throw new TypeError('offline') },
    '暂时无法验证 API Key，请检查服务连接后重试。', false],
  ['响应缺少账号', async () => Response.json({}),
    '暂时无法验证 API Key，请检查服务连接后重试。', false],
]) {
  test(`${name}时留在登录页并显示对应错误`, async () => {
    const s = setup()
    s.respond(respond)
    s.fillKey('synthetic-key')
    await s.submit()
    assert.deepEqual(s.logins, [])
    assert(text(s.render()).includes(message))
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
  complete(Response.json({ owner_id: 'synthetic-owner' }))
  await pending
  assert.deepEqual(s.logins, [])
})

test('空间选择器区分正在加载、空列表和读取失败', () => {
  const s = setup()
  assert(text(s.picker()).includes('读取空间中'))
  s.setSpaces({ data: [] })
  assert(text(s.picker()).includes('暂无记忆空间'))
  assert.equal(s.picker().props.disabled, true)
  s.setSpaces({ isError: true })
  assert(text(s.picker()).includes('读取空间失败'))
  assert(text(s.render('SpacePicker')).includes('重试读取空间'))
})

test('登录后先进入总览地址，弹窗展示空间加载和重试', () => {
  const s = setup()
  s.setRoute('/facts')
  const redirect = s.render('Layout')
  assert.equal(redirect.type, s.Navigate)
  assert.equal(redirect.props.to, '/')
  assert.equal(redirect.props.replace, true)

  s.setRoute('/')
  const shows = (prop, value) => nodes(s.dialog()).some(node => node.props?.[prop] === value)
  assert(text(s.dialog()).includes('选择记忆空间'))
  assert(shows('label', '正在读取记忆空间…'))
  assert.equal(nodes(s.render('Layout')).some(node => node.type === s.Outlet), false)

  let retries = 0
  s.setSpaces({ isError: true, refetch() { retries++ } })
  const error = nodes(s.dialog()).find(node => node.props?.message === '读取记忆空间失败。')
  error.props.onRetry()
  assert.equal(retries, 1)
  assert.equal(s.creationForm(), null)
})

test('首次登录且没有空间时直接创建，成功后进入总览', async () => {
  const s = setup()
  s.fillKey('synthetic-key')
  await s.submit()
  s.setSpaces({ data: [] })
  const spaceId = 'a'.repeat(32)
  s.respond(async () => Response.json({ space_id: spaceId, name: '首个空间' }, { status: 201 }))

  assert.equal(s.creationForm().type, 'form')
  assert.equal(action(s.creationForm(), '取消创建'), undefined)
  const nameInput = nodes(s.creationForm()).find(node => node.type === 'input')
  assert.equal(nameInput.props.placeholder, undefined)
  assert.equal(nameInput.props.autoComplete, 'off')
  assert.equal(nodes(s.creationForm()).some(node => node.props?.title), false)
  assert(text(s.creationForm()).endsWith('退出登录创建并进入'))
  nameInput.props.onChange({ target: { value: ' 首个空间 ' } })
  await s.creationForm().props.onSubmit({ preventDefault() {} })
  assert.deepEqual(s.selected, [spaceId])
  assert.equal(s.dialog(), null)
  assert(nodes(s.render('Layout')).some(node => node.type === s.Outlet))
  const request = s.requests.at(-1)
  assert.equal(request.url, '/v1/spaces')
  assert.equal(request.method, 'POST')
  assert.deepEqual(JSON.parse(request.body), { name: '首个空间' })
})

test('已有空间时可切到创建表单，失败保留名称，随后返回列表或退出', async () => {
  const s = setup()
  s.fillKey('synthetic-key')
  await s.submit()
  s.setSpaces({ data: [{ space_id: 'a'.repeat(32), name: '已有空间' }] })
  assert(action(s.dialog(), '已有空间'))
  assert.equal(s.creationForm(), null)
  action(s.dialog(), '新建空间').props.onClick()
  const actions = nodes(s.creationForm()).filter(node => ['button', 'submit'].includes(node.props?.type))
  assert.deepEqual(actions.map(text), ['取消创建', '创建并进入'])
  const nameInput = () => nodes(s.creationForm()).find(node => node.type === 'input')
  nameInput().props.onChange({ target: { value: '另一个空间' } })
  s.respond(async () => Response.json({ code: 'test_failure', detail: '创建失败' }, { status: 503 }))
  await s.creationForm().props.onSubmit({ preventDefault() {} })
  assert.equal(nameInput().props.value, '另一个空间')
  assert(text(s.creationForm()).includes('创建失败'))
  assert.deepEqual(s.selected, [])
  action(s.creationForm(), '取消创建').props.onClick()
  assert.equal(s.currentSession().key, 'synthetic-key')
  assert(action(s.dialog(), '已有空间'))
  action(s.dialog(), '退出登录').props.onClick()
  assert.equal(s.currentSession().key, null)
})

test('空间弹窗按拼音和英文字母排序，同名空间先显示较早创建的', async () => {
  const s = setup()
  s.fillKey('synthetic-key')
  await s.submit()
  const earlier = '2026-01-01T00:00:00Z'
  const later = '2026-01-02T00:00:00Z'
  const data = [
    { space_id: 'a'.repeat(32), name: '上海', created_at: earlier },
    { space_id: 'b'.repeat(32), name: '北京', created_at: later },
    { space_id: 'c'.repeat(32), name: 'Beta', created_at: earlier },
    { space_id: 'd'.repeat(32), name: '北京', created_at: earlier },
    { space_id: 'e'.repeat(32), name: 'Alpha', created_at: later },
  ]
  s.setSpaces({ data: Object.freeze(data) })
  const list = nodes(s.dialog()).find(node => node.type === 'ul')
  const rows = nodes(list).filter(node => node.type === 'li')
  assert.deepEqual(rows.filter(row => ['北京', '上海'].includes(text(row))).map(row => row.key), [
    data[3].space_id, data[1].space_id, data[0].space_id,
  ])
  assert.deepEqual(rows.map(text).filter(name => ['Alpha', 'Beta'].includes(name)), ['Alpha', 'Beta'])
})

test('空间分页返回无效的创建时间时报告错误', async () => {
  const s = setup()
  s.fillKey('synthetic-key')
  await s.submit()
  s.respond(async () => Response.json({
    items: [{ space_id: 'a'.repeat(32), name: '测试空间', created_at: 'invalid' }], next_cursor: null,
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
