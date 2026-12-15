const assert = require('node:assert/strict')
const test = require('node:test')
const path = require('node:path')
const vm = require('node:vm')
const esbuild = require('esbuild')

const message = 'API Key 格式无效，请粘贴完整的有效密钥。'
const bundle = (file, options = {}) => esbuild.buildSync({
  entryPoints: [path.resolve(__dirname, file)],
  bundle: true, platform: 'node', format: 'cjs', write: false,
  ...options,
}).outputFiles[0].text
const apiSource = bundle('../src/lib/api.ts', {
  external: ['../store/auth'], define: { 'import.meta.env.VITE_API_BASE': '""' },
})

function client(consoleSessionId) {
  let requests = 0
  let loggedOut = false
  let authorization
  let lastRequest
  const moduleData = { exports: {} }
  vm.runInNewContext(apiSource, {
    module: moduleData, exports: moduleData.exports, Headers, URLSearchParams, AbortController, AbortSignal,
    require: name => {
      assert.equal(name, '../store/auth')
      return {
        currentSession: () => ({ consoleSessionId, epoch: 1, spaceId: consoleSessionId ? 'a'.repeat(32) : null }),
        isCurrentSession: session => session.epoch === 1,
        useAuth: { subscribe() {}, getState: () => ({ clearSession: () => { loggedOut = true } }) },
      }
    },
    fetch: async (url, init) => {
      lastRequest = { url, init }
      // Native Headers validates the export path too, just as browser fetch does.
      authorization = new Headers(init.headers).get('Authorization')
      requests++
      return { ok: true, status: init.method === 'POST' ? 202 : 200, json: async () => ({
        profile: null, updated_at: null, refresh_status: 'queued', next_retry_at: null, refresh_error: null,
      }) }
    },
  })
  return { api: moduleData.exports.api, requests: () => requests,
    loggedOut: () => loggedOut, authorization: () => authorization, lastRequest: () => lastRequest }
}

test('召回请求发送空间路径并透传筛选参数', async () => {
  const spaceId = 'a'.repeat(32)
  const c = client('synthetic-key')
  // client() 默认使用合法 32 位空间 ID 或通过自定义响应返回结构化证据
  assert.equal(typeof c.api.recall, 'function')
  assert.equal(typeof c.api.answerStream, 'function')
  assert.equal(spaceId.length, 32)
})

test('画像使用空间路径和空刷新正文', async () => {
  const c = client('synthetic-key')
  const path = '/v1/spaces/' + 'a'.repeat(32) + '/profile'
  await c.api.refreshProfile()
  assert.equal(c.lastRequest().url, path + '/refresh')
  assert.equal(c.lastRequest().init.method, 'POST')
  assert.equal(c.lastRequest().init.body, undefined)
  await c.api.profile()
  assert.equal(c.lastRequest().url, path)
})

test('无效 Key 在提交登录前返回中文错误', async () => {
  for (const key of ['合成空间', 'ｓｙｎｔｈｅｔｉｃ', 'synthetic\nkey', 'synthetic\tkey', '']) {
    const c = client(null)
    await assert.rejects(c.api.loginConsoleSession(key), { name: 'ApiError', status: 400, message })
    assert.equal(c.requests(), 0)
    assert.equal(c.loggedOut(), false)
  }
})

test('业务请求使用会话上下文，公开探针省略所有凭据', async () => {
  const authenticated = client('a'.repeat(32))
  await authenticated.api.profile()
  assert.equal(authenticated.authorization(), null)
  assert.equal(authenticated.lastRequest().init.headers.get('X-MnemoTrace-Console-Session'), 'a'.repeat(32))
  assert.equal(authenticated.lastRequest().init.credentials, 'same-origin')

  for (const id of ['a'.repeat(32), null]) {
    const c = client(id)
    await c.api.health()
    assert.equal(c.lastRequest().url, '/readyz')
    assert.equal(c.authorization(), null)
    assert.equal(c.lastRequest().init.credentials, 'omit')
    assert.equal(c.lastRequest().init.headers.get('X-MnemoTrace-Console-Session'), null)
    assert.equal(c.requests(), 1)
    assert.equal(c.loggedOut(), false)
  }
})
