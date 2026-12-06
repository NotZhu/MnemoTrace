import assert from 'node:assert/strict'
import { MnemoTraceClient, MnemoTraceError } from '../../clients/typescript/dist/index.js'

const [consoleOrigin = 'http://127.0.0.1:3000', apiOrigin = 'http://127.0.0.1:8000'] = process.argv.slice(2)
const apiKey = process.env.MNEMOTRACE_CONSOLE_TEST_KEY
assert.ok(apiKey, '需要为独立测试账号设置 MNEMOTRACE_CONSOLE_TEST_KEY')

const navigation = { Accept: 'text/html' }
const authorization = { Authorization: `Bearer ${apiKey}` }
const page = await fetch(`${consoleOrigin}/facts`, { headers: navigation })
assert.equal(page.status, 200)
assert.match(page.headers.get('content-type'), /^text\/html/)
assert.equal(page.headers.get('cache-control'), 'no-cache')
assert.match(page.headers.get('vary'), /\bAccept\b/i)
const html = await page.text()

for (const path of ['/', '/login']) {
  const entry = await fetch(`${consoleOrigin}${path}`)
  assert.equal(entry.status, 200, path)
  assert.equal(await entry.text(), html)
}
for (const path of ['/', '/login', '/facts']) {
  const head = await fetch(`${consoleOrigin}${path}`, { method: 'HEAD', headers: navigation })
  assert.equal(head.status, 200, path)
  assert.equal(await head.text(), '', path)
  const post = await fetch(`${consoleOrigin}${path}`, { method: 'POST', headers: navigation })
  assert.equal(post.status, 404, path)
}
const bundle = html.match(/src="(\/assets\/[^"\s]+\.js)"/)?.[1]
assert.ok(bundle, 'HTML 必须引用 Vite 构建的 JavaScript')
for (const [path, cacheControl] of [
  ['/theme-init.js', 'no-cache'],
  [bundle, 'public, max-age=31536000, immutable'],
]) {
  const asset = await fetch(`${consoleOrigin}${path}`)
  assert.equal(asset.status, 200, path)
  assert.match(asset.headers.get('content-type'), /javascript/)
  assert.equal(asset.headers.get('x-content-type-options'), 'nosniff')
  assert.equal(asset.headers.get('cache-control'), cacheControl)
  const tag = asset.headers.get('etag')
  assert.ok(tag, path)
  const revalidated = await fetch(`${consoleOrigin}${path}`, { headers: { 'If-None-Match': tag } })
  assert.equal(revalidated.status, 304, path)
}
for (const path of ['/assets/missing', '/licenses/missing', '/missing.css', '/docs', '/%2e%2e/pyproject.toml']) {
  assert.equal((await fetch(`${consoleOrigin}${path}`, { headers: navigation })).status, 404, path)
}
for (const path of ['/v1', '/v1/missing']) {
  const missing = await fetch(`${consoleOrigin}${path}`, { headers: navigation })
  assert.equal(missing.status, 404, path)
  assert.match(missing.headers.get('content-type'), /^application\/problem\+json/)
}
const invalidLimit = await fetch(`${consoleOrigin}/v1/spaces?limit=0`, { headers: authorization })
assert.equal(invalidLimit.status, 422)
const oversized = await fetch(`${consoleOrigin}/v1/me`, {
  method: 'PATCH', headers: authorization, body: new Uint8Array(65537),
})
assert.equal(oversized.status, 413)
assert.equal((await oversized.json()).code, 'request_too_large')
assert.equal((await fetch(`${consoleOrigin}/v1/me`, { method: 'POST' })).status, 405)
const redirect = await fetch(`${consoleOrigin}/v1/me/`, { redirect: 'manual' })
assert.equal(redirect.status, 307)
assert.equal(redirect.headers.get('location'), '/v1/me')
assert.equal((await fetch(`${apiOrigin}/facts`, { headers: navigation })).status, 404)
const readiness = await fetch(`${consoleOrigin}/readyz`)
assert.equal(readiness.status, 200)
assert.deepEqual(await readiness.json(), { status: 'ready' })
const schema = await fetch(`${apiOrigin}/openapi.json`)
assert.equal(schema.status, 200)
assert.ok((await schema.json()).paths['/v1/me'])

const client = new MnemoTraceClient({ baseUrl: apiOrigin, apiKey })
const account = await client.getCurrentAccount()
const invalidClient = new MnemoTraceClient({ baseUrl: apiOrigin, apiKey: 'invalid-test-key' })
await assert.rejects(invalidClient.getCurrentAccount(), error => error instanceof MnemoTraceError && error.status === 401)
assert.equal((await fetch(`${apiOrigin}/v1/me`)).status, 401)

const sessionUrl = `${consoleOrigin}/v1/console/session`
const wrongOrigin = await fetch(sessionUrl, { method: 'POST', headers: { ...authorization, Origin: apiOrigin } })
assert.equal(wrongOrigin.status, 403)
const login = await fetch(sessionUrl, { method: 'POST', headers: { ...authorization, Origin: consoleOrigin } })
assert.equal(login.status, 200)
assert.equal(login.headers.get('cache-control'), 'no-store')
const setCookie = login.headers.get('set-cookie')
assert.ok(setCookie, '登录须经代理返回会话 Cookie')
assert.ok(setCookie.startsWith('mnemotrace_console_session='), '回环 HTTP 须使用开发 Cookie')
assert.ok(/; HttpOnly/i.test(setCookie), '会话 Cookie 须带 HttpOnly')
assert.ok(/; SameSite=lax/i.test(setCookie), '会话 Cookie 须带 SameSite=lax')
const cookie = setCookie.split(';', 1)[0]
const session = await login.json()
const restored = await fetch(sessionUrl, { headers: { Cookie: cookie } })
assert.equal(restored.status, 200)
assert.deepEqual(await restored.json(), session)
const sessionHeaders = { Cookie: cookie, 'X-MnemoTrace-Console-Session': session.console_session_id }
const consoleAccount = await fetch(`${consoleOrigin}/v1/me`, { headers: sessionHeaders })
assert.equal(consoleAccount.status, 200)
assert.deepEqual(await consoleAccount.json(), account)
const consoleFacts = await fetch(`${consoleOrigin}/v1/spaces/${account.default_space_id}/facts`, { headers: sessionHeaders })
assert.equal(consoleFacts.status, 200)
assert.deepEqual((await consoleFacts.json()).items, [])
const logout = await fetch(sessionUrl, {
  method: 'DELETE',
  headers: { ...sessionHeaders, Origin: consoleOrigin },
})
assert.equal(logout.status, 204)

console.log('Compose console, session and SDK checks passed.')
