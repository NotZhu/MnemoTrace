const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const esbuild = require('esbuild')

const bundled = esbuild.buildSync({
  entryPoints: [path.resolve(__dirname, '../src/store/auth.ts')],
  bundle: true, platform: 'node', format: 'cjs', write: false,
  external: ['react'],
}).outputFiles[0].text

function loadAuth(saved, { unavailable = false } = {}) {
  const local = new Map(Object.entries(saved ?? {})), session = new Map()
  const writes = []
  const storage = (values, name) => ({
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => { writes.push([name, key, value]); values.set(key, value) },
    removeItem: key => values.delete(key),
  })
  const window = {}
  for (const [name, values] of [['localStorage', local], ['sessionStorage', session]]) {
    Object.defineProperty(window, name, { get() {
      if (unavailable) throw new Error('synthetic storage unavailable')
      return storage(values, name)
    } })
  }
  const reload = () => {
    const moduleData = { exports: {} }
    vm.runInNewContext(bundled, { module: moduleData, exports: moduleData.exports, require, window })
    return moduleData.exports
  }
  return { ...reload(), reload, local, session, writes }
}

const account = {
  console_session_id: 'a'.repeat(32), owner_id: 'synthetic-owner', default_space_id: 'b'.repeat(32),
}

test('清除旧凭证并等待 Cookie 检查，保留主题与空间偏好', () => {
  for (const version of [0, 1]) {
    const auth = loadAuth({
      'mnemotrace.auth': JSON.stringify({ state: { apiKey: 'synthetic-private-key' }, version }),
      'mnemotrace.theme': 'synthetic-theme',
      'mnemotrace.console.preferences': 'synthetic-preferences',
    })
    assert.equal(auth.useAuth.getState().status, 'checking')
    assert.equal(auth.currentSession().consoleSessionId, null)
    assert.equal(auth.local.has('mnemotrace.auth'), false)
    assert.equal(auth.local.get('mnemotrace.theme'), 'synthetic-theme')
    assert.equal(auth.local.get('mnemotrace.console.preferences'), 'synthetic-preferences')
    assert.equal(auth.writes.length, 0)
  }
})

test('会话元数据仅留在内存，刷新后先检查 Cookie', () => {
  const auth = loadAuth()
  auth.useAuth.getState().setSession(account)
  assert.equal(auth.currentSession().consoleSessionId, account.console_session_id)
  assert.equal(auth.writes.length, 0)
  assert.equal(auth.local.has('mnemotrace.auth'), false)
  assert.equal(auth.session.size, 0)
  assert.equal(auth.reload().useAuth.getState().status, 'checking')
})

test('退出清除内存凭证，重新登录不写入浏览器存储', () => {
  const auth = loadAuth()
  auth.useAuth.getState().setSession(account)
  auth.useAuth.getState().clearSession('anonymous')
  assert.equal(auth.currentSession().consoleSessionId, null)
  auth.useAuth.getState().setSession(account)
  assert.equal(auth.currentSession().consoleSessionId, account.console_session_id)
  assert.equal(auth.writes.length, 0)
})

test('浏览器禁止存储时仍可登录和退出', () => {
  const auth = loadAuth(undefined, { unavailable: true })
  assert.equal(auth.currentSession().consoleSessionId, null)
  auth.useAuth.getState().setSession(account)
  assert.equal(auth.currentSession().consoleSessionId, account.console_session_id)
  auth.useAuth.getState().clearSession('anonymous')
  assert.equal(auth.currentSession().consoleSessionId, null)
})
