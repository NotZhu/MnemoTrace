import { currentSession, isCurrentSession, useAuth } from '../store/auth'
import { copy as t } from '../lib/copy'
import { isValidApiKey } from './apiKey'
import type { components, operations } from '../../../clients/typescript/src/generated/openapi'
import type { AuditReport,
  AgentStatus,
  OperationResult,
  DialogueMessage,
  Focus,
  Category,
  GraphResponse,
  MemoryDump,
  Policy,
  PolicyResponse,
  ProcessingStatus,
  RecallResult,
  RememberResult,
  SessionReport,
  SessionsIndex,
  ProfileResult,
} from '../types'

// 默认从控制台同源请求 API，开发环境由 Vite 代理。可用 VITE_API_BASE 覆盖。
const BASE = (import.meta.env.VITE_API_BASE ?? '').replace(/\/$/, '')

type Account = components['schemas']['AccountResponse']
type Space = components['schemas']['SpaceResponse']
type SpacePage = components['schemas']['SpacePage']
type Readiness = operations['ready_readyz_get']['responses'][200]['content']['application/json']

export function apiBaseUrl(): string {
  if (typeof window === 'undefined') return BASE || 'http://127.0.0.1:8100'
  if (!BASE) return window.location.origin
  return new URL(BASE, window.location.origin).toString().replace(/\/$/, '')
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public detail?: { code?: string; stored_raw?: boolean; episode_ids?: string[]; operation_id?: string; task?: OperationResult | null },
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

export class MemoryRevisionChangedError extends ApiError {
  constructor(message = '记录已变化，请重新加载') {
    super(409, message)
    this.name = 'MemoryRevisionChangedError'
  }
}

export class StaleSessionError extends ApiError {
  constructor() {
    super(409, t.errors.spaceChanged)
    this.name = 'StaleSessionError'
  }
}

function requestSession(publicRequest = false) {
  const session = currentSession()
  if (!publicRequest && session.key !== null && !isValidApiKey(session.key)) {
    useAuth.getState().logout()
    throw new ApiError(400, t.errors.invalidApiKey)
  }
  const check = () => {
    if (!publicRequest && !isCurrentSession(session)) throw new StaleSessionError()
  }
  // 成功和失败都先检查归属；旧网络错误也不能成为新登录的失败提示。
  const wait = async <T>(pending: Promise<T>): Promise<T> => {
    let value: T
    try {
      value = await pending
    } catch (error) {
      check()
      throw error
    }
    check()
    return value
  }
  return { session, check, wait }
}

let scopeRequests = new AbortController()
useAuth.subscribe((state, previous) => {
  if (state.epoch === previous.epoch) return
  scopeRequests.abort()
  scopeRequests = new AbortController()
})

type RequestAccess = 'session' | 'public' | { candidateKey: string }

async function request<T>(
  path: string,
  init: RequestInit = {},
  access: RequestAccess = 'session',
): Promise<T> {
  const publicRequest = access === 'public'
  const guard = requestSession(publicRequest)
  const { spaceId } = guard.session
  if (access === 'session' && path.startsWith('/v1/') && !path.startsWith('/v1/spaces')) {
    if (!spaceId) throw new ApiError(422, '请先选择记忆空间')
    if (typeof init.body === 'string') {
      init = { ...init, body: JSON.stringify({ ...JSON.parse(init.body), space_id: spaceId }) }
    } else {
      path += (path.includes('?') ? '&' : '?') + new URLSearchParams({ space_id: spaceId })
    }
  }
  const signal = publicRequest ? init.signal
    : init.signal ? AbortSignal.any([init.signal, scopeRequests.signal]) : scopeRequests.signal
  const headers = new Headers(init.headers)
  headers.set('Content-Type', 'application/json')
  const key = access === 'session' ? guard.session.key : publicRequest ? null : access.candidateKey
  if (key) headers.set('Authorization', `Bearer ${key}`)

  const res = await guard.wait(fetch(`${BASE}${path}`, { ...init, headers, signal }))
  // 旧请求的迟到响应不能退出新账号，也不能驱动新账号的写后回调。
  guard.check()

  if (res.status === 401) {
    // key 已过期/错误 — 丢弃它，让应用回到登录页。
    if (access === 'session') useAuth.getState().logout()
    throw new ApiError(401, t.errors.unauthorized)
  }
  if (!res.ok) {
    let code: string | undefined
    let failure: { code?: string; stored_raw?: boolean; episode_ids?: string[]; operation_id?: string; task?: OperationResult | null } | undefined
    let detail = t.errors.requestFailed(res.status)
    try {
      const body = await guard.wait(res.json())
      if (typeof body?.code === 'string' && typeof body.detail === 'string') {
        code = body.code
        detail = body.detail
        failure = { code }
      } else if (body?.detail) {
        code = body.detail.code
        if (typeof body.detail === 'object') failure = body.detail
        detail = typeof body.detail === 'string' ? body.detail : body.detail.message ?? JSON.stringify(body.detail)
      }
    } catch (error) {
      if (error instanceof StaleSessionError) throw error
      /* 非 JSON 的错误响应体 */
    }
    guard.check()
    if (res.status === 409 && code === 'memory_revision_changed') throw new MemoryRevisionChangedError(detail)
    if (failure?.stored_raw) detail += ' 原文已保存，恢复模型后请重试整合，无需重新提交原文。'
    throw new ApiError(res.status, detail, failure)
  }
  if (res.status === 204) return undefined as T
  const data = (await guard.wait(res.json())) as T
  guard.check()
  return data
}

const json = (body: unknown) => JSON.stringify(body)
const qs = (params: object) => {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params as Record<string, string | number | boolean | string[] | null | undefined>)) {
    if (Array.isArray(value)) {
      for (const item of value) search.append(key, item)
    } else if (value !== undefined && value !== null && value !== '') search.set(key, String(value))
  }
  const s = search.toString()
  return s ? `?${s}` : ''
}

function isSpaceOption(space: Space): boolean {
  return typeof space?.space_id === 'string' && /^[a-f0-9]{32}$/.test(space.space_id)
    && typeof space.name === 'string' && space.name.trim().length > 0
}

export type OutcomeKind = 'decision' | 'finding' | 'lesson' | 'open_question'

export interface MemoriesQuery {
  categories?: Category[]
  outcome_kind?: OutcomeKind
  expected_revision?: string
  evaluated_at?: number
  facts_limit?: number
  facts_offset?: number
  episodes_limit?: number
  episodes_offset?: number
  status?: 'live' | 'superseded'
  q?: string
  include_sensitive?: boolean
  // 服务器端对两类事实的划分：会话结论 vs. 逐轮属性。放在服务器侧意味着
  // facts_page.total 已经是过滤后的计数。
  kind?: 'outcomes' | 'attributes'
}

export interface RecallOptions {
  answer?: boolean
  n_digests?: number
  as_of?: number
  redact_sensitive?: boolean
}

export interface GraphQuery {
  q?: string
  live_only?: boolean
  include_sensitive?: boolean
  limit?: number
}

export interface SessionsQuery {
  limit?: number
  offset?: number
  q?: string
}

export interface RememberOptions {
  session_id?: string
  wait?: boolean
  message_id?: string
  event_time?: number | null
  signal?: AbortSignal
}

export function newMessageId() {
  return globalThis.crypto?.randomUUID?.() ?? `msg-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`
}

export const api = {
  async verifyApiKey(candidateKey: string, signal?: AbortSignal): Promise<void> {
    if (!isValidApiKey(candidateKey)) {
      throw new ApiError(400, t.errors.invalidApiKey, { code: 'invalid_api_key_format' })
    }
    const account = await request<Account>('/v1/me', { signal }, { candidateKey })
    if (typeof account?.owner_id !== 'string' || !account.owner_id.trim()) {
      throw new ApiError(502, t.errors.invalidResponse)
    }
  },
  async spaces(signal?: AbortSignal): Promise<Space[]> {
    const guard = requestSession()
    const spaces: Space[] = []
    const seenCursors = new Set<string>()
    let cursor: string | null = null
    do {
      const page: SpacePage = await request(`/v1/spaces${qs({ cursor })}`, { signal })
      guard.check()
      signal?.throwIfAborted()
      if (!Array.isArray(page?.items) || page.items.some(item =>
        !isSpaceOption(item) || typeof item.created_at !== 'string' || !Number.isFinite(Date.parse(item.created_at)),
      )) {
        throw new ApiError(502, t.errors.invalidResponse)
      }
      cursor = page.next_cursor
      if (cursor !== null) {
        if (typeof cursor !== 'string' || !/^[A-Za-z0-9_-]+$/.test(cursor) || seenCursors.has(cursor)) {
          throw new ApiError(502, t.errors.invalidResponse)
        }
        seenCursors.add(cursor)
      }
      spaces.push(...page.items)
    } while (cursor !== null)
    return spaces
  },
  async createSpace(name: string): Promise<Space> {
    const space = await request<Space>('/v1/spaces', { method: 'POST', body: json({ name }) })
    if (!isSpaceOption(space)) throw new ApiError(502, t.errors.invalidResponse)
    return space
  },
  processingStatus: (sessionId?: string, signal?: AbortSignal, afterId?: string) =>
    request<ProcessingStatus>(`/v1/processing${qs({session_id: sessionId, after_id: afterId})}`, { signal }),
  retryOperation: (id: string, signal?: AbortSignal) => request<OperationResult>(`/v1/operations/${encodeURIComponent(id)}/retry`, {
    method: 'POST', body: json({}), signal,
  }),
  health: (signal?: AbortSignal) => request<Readiness>('/readyz', { signal }, 'public'),

  memories: (params: MemoriesQuery = {}, options: Pick<RequestInit, 'signal'> = {}) =>
    request<MemoryDump>(`/v1/memories${qs(params)}`, options),
  audit: (limit = 60) => request<AuditReport>(`/v1/audit?limit=${limit}`),
  sessions: (params: SessionsQuery = {}) => request<SessionsIndex>(`/v1/sessions${qs(params)}`),
  agentStatus: (sessionId?: string, signal?: AbortSignal) =>
    request<AgentStatus>(`/v1/agent/status${qs({ session_id: sessionId })}`, { signal }),
  sessionReport: (sessionId: string, includeSensitive = false, offset?: number, signal?: AbortSignal) =>
    request<SessionReport>(`/v1/sessions/report${qs({ session_id: sessionId, include_sensitive: includeSensitive, offset })}`, { signal }),
  graph: (params: GraphQuery = {}) => request<GraphResponse>(`/v1/graph${qs(params)}`),
  focus: () => request<Focus>('/v1/focus'),

  remember: (value: string | DialogueMessage[], options: RememberOptions = {}) =>
    request<RememberResult>('/v1/remember', {
      method: 'POST',
      body: json({
        messages: typeof value === 'string' ? [{
          message_id: options.message_id ?? newMessageId(),
          role: 'user', content: value, event_time: options.event_time,
        }] : value,
        session_id: options.session_id ?? 'default',
        wait: options.wait ?? false,
      }),
      signal: options.signal,
    }),

  recall: (query: string, options: RecallOptions = {}) =>
    request<RecallResult>('/v1/recall', {
      method: 'POST',
      body: json({
        query,
        lean: true,
        answer: options.answer,
        n_digests: options.n_digests ?? 20,
        as_of: options.as_of,
        redact_sensitive: options.redact_sensitive ?? false,
      }),
    }),

  setFactSensitive: (id: string, sensitive: boolean) =>
    request<{ ok: boolean; id: string; sensitive: boolean }>(`/v1/facts/${encodeURIComponent(id)}/sensitivity`, {
      method: 'PATCH',
      body: JSON.stringify({ sensitive }),
    }),
  deleteFact: (id: string) =>
    request<{ ok: boolean }>(`/v1/facts/${id}`, { method: 'DELETE' }),

  setFocus: (focus: Partial<Focus>) =>
    request<{ ok: boolean; focus: Focus }>('/v1/focus', { method: 'PUT', body: json(focus) }),

  profile: () => request<ProfileResult>('/v1/profile'),
  refreshProfile: () => request<OperationResult>('/v1/profile/refresh', { method: 'POST', body: '{}' }),

  policy: () => request<PolicyResponse>('/v1/policy'),

  setPolicy: (patch: Partial<Policy>) =>
    request<{ ok: boolean } & PolicyResponse>('/v1/policy', { method: 'PUT', body: json(patch) }),

  forget: () =>
    request<{ ok: boolean; message: string }>('/v1/forget', { method: 'POST', body: json({ confirm: true }) }),



  /** 触发浏览器下载记忆导出（默认安全；保留 Bearer 请求头）。 */
  async exportDownload(filenameHint = 'me', includeSensitive = false): Promise<void> {
    const guard = requestSession()
    const { key, spaceId } = guard.session
    if (!spaceId) throw new ApiError(422, '请先选择记忆空间')
    const qs = new URLSearchParams({ include_sensitive: String(includeSensitive), space_id: spaceId })
    const res = await guard.wait(fetch(`${BASE}/v1/export?${qs}`, {
      signal: scopeRequests.signal,
      headers: key ? { Authorization: `Bearer ${key}` } : undefined,
    }))
    guard.check()
    if (!res.ok) throw new ApiError(res.status, t.errors.exportFailed(res.status))
    const blob = await guard.wait(res.blob())
    guard.check()
    const url = URL.createObjectURL(blob)
    let a: HTMLAnchorElement | undefined
    try {
      a = document.createElement('a')
      a.href = url
      a.download = `mnemotrace_${filenameHint}_export.json`
      document.body.appendChild(a)
      guard.check()
      a.click()
    } finally {
      try { a?.remove() } finally { URL.revokeObjectURL(url) }
    }
  },
}
