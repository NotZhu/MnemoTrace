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
        currentSession: () => ({ consoleSessionId, epoch: 1, spaceId: consoleSessionId ? 'space-test' : null }),
        isCurrentSession: session => session.epoch === 1,
        useAuth: { subscribe() {}, getState: () => ({ clearSession: () => { loggedOut = true } }) },
      }
    },
    fetch: async (url, init) => {
      lastRequest = { url, init }
      // Native Headers validates the export path too, just as browser fetch does.
      authorization = new Headers(init.headers).get('Authorization')
      requests++
      return { ok: true, status: 200, json: async () => ({ ok: true }) }
    },
  })
  return { api: moduleData.exports.api, requests: () => requests,
    loggedOut: () => loggedOut, authorization: () => authorization, lastRequest: () => lastRequest }
}

test('召回请求保留调用方的问答开关', async () => {
  const c = client('synthetic-key')
  for (const answer of [true, false]) {
    await c.api.recall('Synthetic question', { answer })
    assert.equal(c.lastRequest().url, '/v1/recall')
    assert.equal(JSON.parse(c.lastRequest().init.body).answer, answer)
  }
})

test('画像刷新发送空间请求体，读取画像使用缓存接口', async () => {
  const c = client('synthetic-key')
  await c.api.refreshProfile()
  assert.equal(c.lastRequest().url, '/v1/profile/refresh')
  assert.equal(c.lastRequest().init.method, 'POST')
  assert.deepEqual(JSON.parse(c.lastRequest().init.body), {space_id: 'space-test'})
  await c.api.profile()
  assert.equal(c.lastRequest().url, '/v1/profile?space_id=space-test')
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
  await authenticated.api.memories()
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
