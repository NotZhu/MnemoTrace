import { isSessionId } from './sessionId'
import { currentSession, isCurrentSession, useAuth, type ConsoleAccount } from '../store/auth'
import { copy as t } from '../lib/copy'
import { isValidApiKey } from './apiKey'
import { readSseEvents } from './sse'
import type { components, operations } from '../../../clients/typescript/src/generated/openapi'
import type { Category, GraphView } from '../types'

type ProfileResponse = components['schemas']['ProfileResponse']
type RefreshAccepted = components['schemas']['ProfileRefreshAccepted']
type GraphResponse = components['schemas']['GraphResponse']

// 默认从控制台同源请求 API，开发环境由 Vite 代理。可用 VITE_API_BASE 覆盖。
const BASE = (import.meta.env.VITE_API_BASE ?? '').replace(/\/$/, '')
const CONSOLE_SESSION = '/v1/console/session'
const CONSOLE_SESSION_HEADER = 'X-MnemoTrace-Console-Session'

type Account = components['schemas']['AccountResponse']
export type Space = components['schemas']['SpaceResponse']
export type SpaceStats = components['schemas']['SpaceStatsResponse']
export type SpacePatch = components['schemas']['SpacePatch']
type SpacePage = components['schemas']['SpacePage']
type SessionPage = components['schemas']['SessionPage']
type MessagePage = components['schemas']['MessagePage']
type Readiness = operations['ready_readyz_get']['responses'][200]['content']['application/json']
export type OperationStatus = components['schemas']['OperationStatus']
export type RememberStage = components['schemas']['RememberStage']
export type OperationSummary = components['schemas']['OperationSummary']
export type OperationDetail = components['schemas']['OperationResponse']
export type OperationPage = components['schemas']['OperationPage']
export type FactChange = components['schemas']['FactChangeResponse']
export type OperationFactChangePage = components['schemas']['OperationFactChangePage']
export type FactState = components['schemas']['FactState']
export type FactItem = components['schemas']['FactResponse']
export type FactPage = components['schemas']['FactPage']
export type TimelineEntry = components['schemas']['TimelineEntryResponse']
export type TimelinePage = components['schemas']['TimelinePage']
export type MessageItem = components['schemas']['MessageResponse']
export type FactSource = components['schemas']['Source']
export type GraphRecallOptions = components['schemas']['GraphOptions']
export type RecallFilterRequest = components['schemas']['RecallFilterRequest']
export type RecallRequest = components['schemas']['RecallRequest']
export type RecallEvidence = components['schemas']['EvidenceResponse']
export type RecallResponse = components['schemas']['RecallResponse']
export type RecallDegradedReason = NonNullable<RecallResponse['degraded_reason']>
export type AnswerRequest = components['schemas']['AnswerRequest']
export type AnswerStatus = 'answered' | 'no_evidence' | 'model_not_configured' | 'model_failed' | 'empty'

export interface AnswerStreamHandlers {
  onEvidence: (result: RecallResponse) => void
  onDelta: (text: string) => void
  onDone: (status: AnswerStatus) => void
}

export function apiBaseUrl(): string {
  if (typeof window === 'undefined') return BASE || 'http://127.0.0.1:8000'
  if (!BASE) return window.location.origin
  return new URL(BASE, window.location.origin).toString().replace(/\/$/, '')
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public detail?: { code?: string; stored_raw?: boolean; episode_ids?: string[]; operation_id?: string },
  ) {
    super(message)
    this.name = 'ApiError'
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

function selectedSpaceStorageKey(ownerId: string): string {
  return `mnemotrace.selected-space:${JSON.stringify([apiBaseUrl(), ownerId])}`
}

function readSelectedSpace(ownerId: string): string | null {
  if (typeof window === 'undefined') return null
  try {
    const spaceId = window.sessionStorage.getItem(selectedSpaceStorageKey(ownerId))
    return isValidResourceId(spaceId) ? spaceId : null
  } catch {
    return null
  }
}

let scopeRequests = new AbortController()
useAuth.subscribe((state, previous) => {
  if (state.epoch === previous.epoch) return
  scopeRequests.abort()
  scopeRequests = new AbortController()
  if (typeof window !== 'undefined' && state.ownerId && isValidResourceId(state.spaceId)
    && (state.ownerId !== previous.ownerId || state.spaceId !== previous.spaceId)) {
    try {
      window.sessionStorage.setItem(selectedSpaceStorageKey(state.ownerId), state.spaceId)
    } catch { /* 浏览器禁用存储时，本次选择仍保留在页面内存中。 */ }
  }
})

type RequestAccess = 'session' | 'public' | 'restore' | { candidateKey: string }

async function request<T>(
  path: string,
  init: RequestInit = {},
  access: RequestAccess = 'session',
): Promise<T> {
  const publicRequest = access === 'public'
  const guard = requestSession(publicRequest)
  const { consoleSessionId } = guard.session
  if (access === 'session' && !consoleSessionId) throw new ApiError(401, t.errors.unauthorized)
  const signal = publicRequest ? init.signal
    : init.signal ? AbortSignal.any([init.signal, scopeRequests.signal]) : scopeRequests.signal
  const headers = new Headers(init.headers)
  if (init.body !== undefined && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }
  if (access === 'session' && consoleSessionId) headers.set(CONSOLE_SESSION_HEADER, consoleSessionId)
  if (typeof access === 'object') headers.set('Authorization', `Bearer ${access.candidateKey}`)

  if (BASE && typeof window !== 'undefined' && new URL(BASE, window.location.origin).origin !== window.location.origin) {
    throw new ApiError(400, '控制台 API 需要通过同源地址访问')
  }
  const res = await guard.wait(fetch(`${BASE}${path}`, {
    ...init, headers, signal, credentials: publicRequest ? 'omit' : 'same-origin',
    mode: 'same-origin',
  }))
  // 旧请求的迟到响应不能退出新账号，也不能驱动新账号的写后回调。
  guard.check()

  if (res.status === 401) {
    if (access === 'session') useAuth.getState().clearSession('anonymous')
    throw new ApiError(401, t.errors.unauthorized)
  }
  if (!res.ok) {
    let code: string | undefined
    let failure: { code?: string; stored_raw?: boolean; episode_ids?: string[]; operation_id?: string } | undefined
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
    if (access === 'session' && res.status === 409 && code === 'console_session_changed') {
      void restoreConsoleSession()
      throw new StaleSessionError()
    }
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

const RESOURCE_ID = /^[a-f0-9]{32}$/
const CURSOR_TOKEN = /^[A-Za-z0-9_-]+$/
const IDEMPOTENCY_KEY = /^[!-~]{1,128}$/
const OPERATION_STATUSES = new Set<OperationStatus>(['queued', 'running', 'succeeded', 'failed'])
const ANSWER_STATUSES = new Set<AnswerStatus>(['answered', 'no_evidence', 'model_not_configured', 'model_failed', 'empty'])
const DEGRADED_REASONS = new Set<RecallDegradedReason>(['embedding_timeout', 'reranker_timeout'])

function isValidResourceId(id: string | null | undefined): id is string {
  return typeof id === 'string' && RESOURCE_ID.test(id)
}

function isValidCursor(cursor: unknown): cursor is string | null {
  return cursor === null || (typeof cursor === 'string' && CURSOR_TOKEN.test(cursor))
}

function isSpaceOption(space: Space): boolean {
  return isValidResourceId(space?.space_id)
    && typeof space.name === 'string' && space.name.trim().length > 0
}

function isSpaceDetail(space: Space): boolean {
  return isSpaceOption(space)
    && typeof space.memory_decay === 'boolean'
    && typeof space.profile_auto_refresh === 'boolean'
    && typeof space.session_summary_enabled === 'boolean'
    && typeof space.created_at === 'string'
    && Number.isFinite(Date.parse(space.created_at))
}

function isOperationItem(item: OperationSummary): boolean {
  return isValidResourceId(item?.operation_id)
    && isSessionId(item.session_id)
    && OPERATION_STATUSES.has(item.status)
    && typeof item.attempts === 'number' && Number.isInteger(item.attempts) && item.attempts >= 0
    && typeof item.created_at === 'string' && Number.isFinite(Date.parse(item.created_at))
    && typeof item.updated_at === 'string' && Number.isFinite(Date.parse(item.updated_at))
}

function isOptionalDateTime(value: string | null | undefined): boolean {
  return value === null || (typeof value === 'string' && Number.isFinite(Date.parse(value)))
}

function isFactItem(item: FactItem): boolean {
  return isValidResourceId(item?.fact_id)
    && typeof item.text === 'string'
    && isOptionalDateTime(item.valid_at)
    && isOptionalDateTime(item.invalid_at)
    && typeof item.recorded_at === 'string' && Number.isFinite(Date.parse(item.recorded_at))
    && isOptionalDateTime(item.expired_at)
    && typeof item.sensitive === 'boolean'
    && Array.isArray(item.source_message_ids) && item.source_message_ids.every(id => isValidResourceId(id))
    && Array.isArray(item.labels) && item.labels.every(label => typeof label === 'string')
}

function isMessageItem(item: MessageItem): boolean {
  return isValidResourceId(item?.message_id)
    && isSessionId(item.session_id)
    && (item.role === 'user' || item.role === 'assistant')
    && typeof item.content === 'string'
    && isOptionalDateTime(item.event_time)
    && typeof item.recorded_at === 'string' && Number.isFinite(Date.parse(item.recorded_at))
}

// 实体标识是非空字符串，保留服务端原值用于匹配关系端点。
function isEntityId(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0
}

function isRelationItem(value: RecallEvidence['relation']): boolean {
  if (value === null) return true
  return typeof value === 'object'
    && isEntityId(value.subject_entity_id)
    && typeof value.predicate === 'string'
    && isEntityId(value.object_entity_id)
}

function isEvidenceItem(item: RecallEvidence): boolean {
  return isValidResourceId(item?.fact_id)
    && typeof item.text === 'string'
    && isOptionalDateTime(item.valid_at)
    && isOptionalDateTime(item.invalid_at)
    && Array.isArray(item.source_message_ids) && item.source_message_ids.every(id => isValidResourceId(id))
    && isRelationItem(item.relation)
}

function isRecallResponse(payload: unknown): payload is RecallResponse {
  const value = payload as Partial<RecallResponse> | null
  return value != null
    && Array.isArray(value.evidence) && value.evidence.every(item => isEvidenceItem(item))
    && (value.degraded_reason === null
      || (value.degraded_reason !== undefined && DEGRADED_REASONS.has(value.degraded_reason)))
    && typeof value.source_messages_truncated === 'boolean'
    && (value.source_messages === null || (Array.isArray(value.source_messages)
      && value.source_messages.every(isMessageItem)))
    && typeof value.rerank_applied === 'boolean'
    && typeof value.truncated === 'boolean'
}

function requireSelectedSpaceId(): string {
  const { spaceId } = requestSession().session
  if (!isValidResourceId(spaceId)) throw new ApiError(422, '请先选择记忆空间')
  return spaceId
}

export interface OperationsQuery {
  status?: OperationStatus
  session_id?: string
  cursor?: string | null
  limit?: number
}

export interface OperationFactChangesQuery {
  cursor?: string | null
  limit?: number
  include_sensitive?: boolean
}

export interface FactsQuery {
  state?: FactState
  include_sensitive?: boolean
  labels?: Category[]
  q?: string
  cursor?: string | null
  limit?: number
}

export interface TimelineQuery {
  include_sensitive?: boolean
  cursor?: string | null
  limit?: number
}

export type GraphQuery = NonNullable<operations['getGraph']['parameters']['query']>

export function graphView(data: GraphResponse): GraphView {
  if (!Array.isArray(data?.nodes) || !Array.isArray(data.edges) || typeof data.has_more !== 'boolean'
    || typeof data.evaluated_at !== 'string' || !isOptionalDateTime(data.evaluated_at)
    || data.nodes.some(node => !isEntityId(node?.entity_id) || typeof node.name !== 'string'
      || !node.name.trim() || !['space_user', 'named'].includes(node.kind))) {
    throw new ApiError(502, t.errors.invalidResponse)
  }
  const ids = new Set(data.nodes.map(node => node.entity_id))
  if (ids.size !== data.nodes.length || data.edges.some(edge => !isValidResourceId(edge?.fact_id)
    || !ids.has(edge.subject_entity_id) || !ids.has(edge.object_entity_id)
    || typeof edge.predicate !== 'string' || !edge.predicate.trim() || typeof edge.text !== 'string'
    || !isOptionalDateTime(edge.valid_at) || !isOptionalDateTime(edge.invalid_at)
    || !['current', 'history', 'future'].includes(edge.status))) {
    throw new ApiError(502, t.errors.invalidResponse)
  }
  return {
    has_more: data.has_more,
    nodes: data.nodes.map(node => ({ id: node.entity_id, name: node.name, type: node.kind === 'space_user' ? '空间用户' : '实体' })),
    edges: data.edges.map(edge => ({
      source: edge.subject_entity_id, target: edge.object_entity_id, predicate: edge.predicate,
      fact_id: edge.fact_id, fact_text: edge.text, status: edge.status, live: edge.status === 'current',
      valid_at_h: edge.valid_at ? new Date(edge.valid_at).toLocaleString() : undefined,
      invalid_at_h: edge.invalid_at ? new Date(edge.invalid_at).toLocaleString() : null,
    })),
  }
}

interface SessionPageQuery {
  limit?: number
  cursor?: string | null
}

export interface RememberOptions {
  body: components['schemas']['RememberRequest']
  idempotencyKey: string
  signal?: AbortSignal
}

export function newMessageId() {
  return globalThis.crypto?.randomUUID?.() ?? `msg-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`
}

function validateAccount(account: Account): void {
  if (typeof account?.owner_id !== 'string' || !account.owner_id.trim()
    || !isValidResourceId(account.default_space_id)) {
    throw new ApiError(502, t.errors.invalidResponse)
  }
}

async function requestConsoleSession(access: RequestAccess, init?: RequestInit): Promise<ConsoleAccount> {
  const account = await request<ConsoleAccount>(CONSOLE_SESSION, init, access)
  validateAccount(account)
  if (!isValidResourceId(account.console_session_id)) throw new ApiError(502, t.errors.invalidResponse)
  return account
}

async function requestSpace(spaceId: string, init: RequestInit = {}, access: RequestAccess = 'session'): Promise<Space> {
  const space = await request<Space>(`/v1/spaces/${spaceId}`, init, access)
  if (!isSpaceDetail(space) || space.space_id !== spaceId) throw new ApiError(502, t.errors.invalidResponse)
  return space
}

async function restoreSelectedSpace(account: ConsoleAccount): Promise<string> {
  const remembered = readSelectedSpace(account.owner_id)
  if (!remembered || remembered === account.default_space_id) return account.default_space_id
  try {
    await requestSpace(remembered, {
      headers: { [CONSOLE_SESSION_HEADER]: account.console_session_id },
    }, 'restore')
    return remembered
  } catch (error) {
    if (error instanceof ApiError && (error.status === 403 || error.status === 404)) return account.default_space_id
    throw error
  }
}

let sessionCheck: Promise<void> | null = null

export function restoreConsoleSession(): Promise<void> {
  if (sessionCheck) return sessionCheck
  useAuth.getState().clearSession('checking')
  const session = currentSession()
  sessionCheck = requestConsoleSession('restore').then(async account => {
    if (!isCurrentSession(session)) return
    const spaceId = await restoreSelectedSpace(account)
    if (isCurrentSession(session)) useAuth.getState().setSession(account, spaceId)
  }).catch((failure: unknown) => {
    if (!isCurrentSession(session)) return
    const invalid = failure instanceof ApiError && failure.status === 401
    useAuth.getState().clearSession(invalid ? 'anonymous' : 'unavailable')
  }).finally(() => { sessionCheck = null })
  return sessionCheck
}

async function logoutConsoleSession(): Promise<void> {
  const session = currentSession()
  try {
    await request<void>(CONSOLE_SESSION, { method: 'DELETE' })
    if (isCurrentSession(session)) useAuth.getState().clearSession('anonymous')
  } catch (failure) {
    if (!isCurrentSession(session)) return
    if (failure instanceof ApiError && failure.status < 500) throw failure
    // 提交结果未知时，查询当前 Cookie 对应的会话，再决定是否提示重试。
    const account = await requestConsoleSession('restore').catch((checkFailure: unknown) => {
      if (!isCurrentSession(session) || (checkFailure instanceof ApiError && checkFailure.status === 401)) return null
      throw checkFailure
    })
    if (!isCurrentSession(session)) return
    if (account?.console_session_id === session.consoleSessionId) throw failure
    if (account) useAuth.getState().setSession(account)
    else useAuth.getState().clearSession('anonymous')
  }
}

export const api = {
  async loginConsoleSession(candidateKey: string, signal?: AbortSignal): Promise<ConsoleAccount> {
    if (!isValidApiKey(candidateKey)) {
      throw new ApiError(400, t.errors.invalidApiKey, { code: 'invalid_api_key_format' })
    }
    return requestConsoleSession({ candidateKey }, { method: 'POST', signal })
  },
  logoutConsoleSession,
  async currentAccount(): Promise<Account> {
    const account = await request<Account>('/v1/me')
    validateAccount(account)
    return account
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
  async space(signal?: AbortSignal): Promise<Space> {
    return requestSpace(requireSelectedSpaceId(), { signal })
  },
  async spaceStats(signal?: AbortSignal): Promise<SpaceStats> {
    const spaceId = requireSelectedSpaceId()
    const stats = await request<SpaceStats>(`/v1/spaces/${spaceId}/stats`, { signal })
    if (!stats || ![
      stats.current_fact_count, stats.historical_fact_count, stats.session_count, stats.message_count,
    ].every(count => Number.isSafeInteger(count) && count >= 0)) {
      throw new ApiError(502, t.errors.invalidResponse)
    }
    return stats
  },
  async updateSpace(patch: SpacePatch): Promise<Space> {
    const spaceId = requireSelectedSpaceId()
    const space = await request<Space>(`/v1/spaces/${spaceId}`, { method: 'PATCH', body: json(patch) })
    if (!isSpaceDetail(space)) throw new ApiError(502, t.errors.invalidResponse)
    return space
  },
  async purgeSpace(idempotencyKey: string): Promise<void> {
    const spaceId = requireSelectedSpaceId()
    if (!IDEMPOTENCY_KEY.test(idempotencyKey)) throw new ApiError(400, t.errors.invalidResponse)
    await request<void>(`/v1/spaces/${spaceId}/purge`, {
      method: 'POST',
      headers: { 'Idempotency-Key': idempotencyKey },
    })
  },
  async deleteSpace(): Promise<void> {
    const spaceId = requireSelectedSpaceId()
    await request<void>(`/v1/spaces/${spaceId}`, { method: 'DELETE' })
  },
  async operations(params: OperationsQuery = {}, signal?: AbortSignal): Promise<OperationPage> {
    const spaceId = requireSelectedSpaceId()
    if (params.session_id !== undefined && !isSessionId(params.session_id)) {
      throw new ApiError(422, t.operations.invalidSessionFilter)
    }
    const page = await request<OperationPage>(`/v1/spaces/${spaceId}/operations${qs(params)}`, { signal })
    if (!Array.isArray(page?.items) || !isValidCursor(page.next_cursor) || page.items.some(item => !isOperationItem(item))) {
      throw new ApiError(502, t.errors.invalidResponse)
    }
    return page
  },
  async operation(operationId: string, signal?: AbortSignal): Promise<OperationDetail> {
    const spaceId = requireSelectedSpaceId()
    if (!isValidResourceId(operationId)) throw new ApiError(422, t.errors.invalidResponse)
    const detail = await request<OperationDetail>(`/v1/spaces/${spaceId}/operations/${operationId}`, { signal })
    if (!isOperationItem(detail) || detail.operation_id !== operationId) {
      throw new ApiError(502, t.errors.invalidResponse)
    }
    return detail
  },
  async operationFactChanges(
    operationId: string,
    params: OperationFactChangesQuery = {},
    signal?: AbortSignal,
  ): Promise<OperationFactChangePage> {
    const spaceId = requireSelectedSpaceId()
    if (!isValidResourceId(operationId)) throw new ApiError(422, t.errors.invalidResponse)
    const page = await request<OperationFactChangePage>(
      `/v1/spaces/${spaceId}/operations/${operationId}/fact-changes${qs(params)}`,
      { signal },
    )
    if (!Array.isArray(page?.items) || !isValidCursor(page.next_cursor) || !OPERATION_STATUSES.has(page.status)) {
      throw new ApiError(502, t.errors.invalidResponse)
    }
    return page
  },
  async sessions(params: SessionPageQuery = {}, signal?: AbortSignal): Promise<SessionPage> {
    const spaceId = requireSelectedSpaceId()
    const page = await request<SessionPage>(`/v1/spaces/${spaceId}/sessions${qs(params)}`, { signal })
    if (!Array.isArray(page?.items) || !isValidCursor(page.next_cursor)
      || (page.next_cursor !== null && page.next_cursor === params.cursor)
      || page.items.some(item => !isSessionId(item?.session_id)
        || typeof item.created_at !== 'string' || !Number.isFinite(Date.parse(item.created_at)))) {
      throw new ApiError(502, t.errors.invalidResponse)
    }
    return page
  },
  async sessionMessages(sessionId: string, params: SessionPageQuery = {}, signal?: AbortSignal): Promise<MessagePage> {
    const spaceId = requireSelectedSpaceId()
    if (!isSessionId(sessionId)) throw new ApiError(422, t.errors.invalidResponse)
    const page = await request<MessagePage>(`/v1/spaces/${spaceId}/sessions/${sessionId}/messages${qs(params)}`, { signal })
    if (!Array.isArray(page?.items) || !isValidCursor(page.next_cursor)
      || (page.next_cursor !== null && page.next_cursor === params.cursor)
      || page.items.some(item => !isValidResourceId(item?.message_id)
        || item.session_id !== sessionId || (item.role !== 'user' && item.role !== 'assistant')
        || typeof item.content !== 'string'
        || typeof item.recorded_at !== 'string' || !Number.isFinite(Date.parse(item.recorded_at)))) {
      throw new ApiError(502, t.errors.invalidResponse)
    }
    return page
  },
  async facts(params: FactsQuery = {}, signal?: AbortSignal): Promise<FactPage> {
    const spaceId = requireSelectedSpaceId()
    const trimmedQ = params.q?.trim()
    const query = {
      state: params.state,
      include_sensitive: params.include_sensitive,
      labels: params.labels?.length ? params.labels : undefined,
      q: trimmedQ ? trimmedQ : undefined,
      cursor: params.cursor,
      limit: params.limit,
    }
    const page = await request<FactPage>(`/v1/spaces/${spaceId}/facts${qs(query)}`, { signal })
    if (!Array.isArray(page?.items) || !isValidCursor(page.next_cursor)
      || typeof page.evaluated_at !== 'string' || !Number.isFinite(Date.parse(page.evaluated_at))
      || page.items.some(item => !isFactItem(item))) {
      throw new ApiError(502, t.errors.invalidResponse)
    }
    return page
  },
  async timeline(params: TimelineQuery = {}, signal?: AbortSignal): Promise<TimelinePage> {
    const spaceId = requireSelectedSpaceId()
    const page = await request<TimelinePage>(`/v1/spaces/${spaceId}/timeline${qs(params)}`, { signal })
    if (!Array.isArray(page?.items) || !isValidCursor(page.next_cursor)
      || typeof page.evaluated_at !== 'string' || !Number.isFinite(Date.parse(page.evaluated_at))
      || page.items.some(item => !item || !isFactItem(item.fact) || item.fact.valid_at === null
        || !Array.isArray(item.superseded) || item.superseded.some(old => !isFactItem(old)))) {
      throw new ApiError(502, t.errors.invalidResponse)
    }
    return page
  },
  async fact(factId: string, signal?: AbortSignal): Promise<FactItem> {
    const spaceId = requireSelectedSpaceId()
    if (!isValidResourceId(factId)) throw new ApiError(422, t.errors.invalidResponse)
    const fact = await request<FactItem>(`/v1/spaces/${spaceId}/facts/${factId}`, { signal })
    if (!isFactItem(fact) || fact.fact_id !== factId) {
      throw new ApiError(502, t.errors.invalidResponse)
    }
    return fact
  },
  async message(messageId: string, signal?: AbortSignal): Promise<MessageItem> {
    const spaceId = requireSelectedSpaceId()
    if (!isValidResourceId(messageId)) throw new ApiError(422, t.errors.invalidResponse)
    const message = await request<MessageItem>(`/v1/spaces/${spaceId}/messages/${messageId}`, { signal })
    if (!isMessageItem(message) || message.message_id !== messageId) {
      throw new ApiError(502, t.errors.invalidResponse)
    }
    return message
  },
  async deleteFact(factId: string): Promise<void> {
    const spaceId = requireSelectedSpaceId()
    if (!isValidResourceId(factId)) throw new ApiError(422, t.errors.invalidResponse)
    await request<void>(`/v1/spaces/${spaceId}/facts/${factId}`, { method: 'DELETE' })
  },
  health: (signal?: AbortSignal) => request<Readiness>('/readyz', { signal }, 'public'),

  async graph(params: GraphQuery = {}, signal?: AbortSignal): Promise<GraphView> {
    const spaceId = requireSelectedSpaceId()
    const query = { ...params, q: params.q?.trim() }
    return graphView(await request<GraphResponse>(`/v1/spaces/${spaceId}/graph${qs(query)}`, { signal }))
  },

  async remember({ body, idempotencyKey, signal }: RememberOptions): Promise<OperationDetail> {
    const spaceId = requireSelectedSpaceId()
    if (body.session_id != null && !isSessionId(body.session_id)) throw new ApiError(422, t.operations.invalidSessionFilter)
    const result = await request<OperationDetail>(`/v1/spaces/${spaceId}/remember`, {
      method: 'POST',
      headers: { 'Idempotency-Key': idempotencyKey },
      body: json(body),
      signal,
    })
    if (!isOperationItem(result) || (body.session_id != null && body.session_id !== result.session_id)) {
      throw new ApiError(502, t.errors.invalidResponse)
    }
    return result
  },

  async recall(body: RecallRequest, signal?: AbortSignal): Promise<RecallResponse> {
    const spaceId = requireSelectedSpaceId()
    const result = await request<RecallResponse>(`/v1/spaces/${spaceId}/recall`, {
      method: 'POST',
      body: json(body),
      signal,
    })
    if (!isRecallResponse(result)) throw new ApiError(502, t.errors.invalidResponse)
    return result
  },

  async answerStream(
    body: AnswerRequest,
    handlers: AnswerStreamHandlers,
    signal?: AbortSignal,
  ): Promise<void> {
    const guard = requestSession()
    const { spaceId, consoleSessionId } = guard.session
    if (!consoleSessionId) throw new ApiError(401, t.errors.unauthorized)
    if (!isValidResourceId(spaceId)) throw new ApiError(422, '请先选择记忆空间')
    if (BASE && typeof window !== 'undefined' && new URL(BASE, window.location.origin).origin !== window.location.origin) {
      throw new ApiError(400, '控制台 API 需要通过同源地址访问')
    }
    const combinedSignal = signal
      ? AbortSignal.any([signal, scopeRequests.signal])
      : scopeRequests.signal
    const headers = new Headers({
      'Content-Type': 'application/json',
      Accept: 'text/event-stream',
      [CONSOLE_SESSION_HEADER]: consoleSessionId,
    })
    const res = await guard.wait(fetch(`${BASE}/v1/spaces/${spaceId}/answer`, {
      method: 'POST',
      headers,
      body: json(body),
      signal: combinedSignal,
      credentials: 'same-origin',
      mode: 'same-origin',
    }))
    guard.check()
    if (res.status === 401) {
      useAuth.getState().clearSession('anonymous')
      throw new ApiError(401, t.errors.unauthorized)
    }
    if (!res.ok) {
      let code: string | undefined
      let detail = t.errors.requestFailed(res.status)
      try {
        const errBody = await guard.wait(res.json())
        if (typeof errBody?.code === 'string' && typeof errBody.detail === 'string') {
          code = errBody.code
          detail = errBody.detail
        } else if (typeof errBody?.detail === 'string') {
          detail = errBody.detail
        }
      } catch (error) {
        if (error instanceof StaleSessionError) throw error
      }
      guard.check()
      if (res.status === 409 && code === 'console_session_changed') {
        void restoreConsoleSession()
        throw new StaleSessionError()
      }
      throw new ApiError(res.status, detail, code ? { code } : undefined)
    }
    const contentType = res.headers.get('content-type')?.split(';', 1)[0].trim().toLowerCase()
    if (contentType !== 'text/event-stream' || !res.body) {
      await res.body?.cancel().catch(() => {})
      throw new ApiError(502, t.errors.invalidResponse)
    }
    let sawEvidence = false
    for await (const frame of readSseEvents(res.body)) {
      guard.check()
      let parsed: unknown
      try {
        parsed = JSON.parse(frame.data)
      } catch {
        throw new ApiError(502, t.errors.invalidResponse)
      }
      if (frame.event === 'evidence') {
        if (sawEvidence || !isRecallResponse(parsed)) {
          throw new ApiError(502, t.errors.invalidResponse)
        }
        sawEvidence = true
        handlers.onEvidence(parsed)
      } else if (!sawEvidence) {
        throw new ApiError(502, t.errors.invalidResponse)
      } else if (frame.event === 'delta') {
        const text = (parsed as { text?: unknown })?.text
        if (typeof text !== 'string') throw new ApiError(502, t.errors.invalidResponse)
        handlers.onDelta(text)
      } else if (frame.event === 'done') {
        const status = (parsed as { answer_status?: unknown })?.answer_status
        if (typeof status !== 'string' || !ANSWER_STATUSES.has(status as AnswerStatus)) {
          throw new ApiError(502, t.errors.invalidResponse)
        }
        handlers.onDone(status as AnswerStatus)
        return
      } else {
        throw new ApiError(502, t.errors.invalidResponse)
      }
    }
    guard.check()
    throw new ApiError(502, t.errors.invalidResponse)
  },

  async profile(signal?: AbortSignal): Promise<ProfileResponse> {
    const data = await request<ProfileResponse>(`/v1/spaces/${requireSelectedSpaceId()}/profile`, { signal })
    if (!data || !['idle', 'queued', 'running', 'succeeded', 'failed'].includes(data.refresh_status)
      || !isOptionalDateTime(data.updated_at) || !isOptionalDateTime(data.next_retry_at)
      || (data.refresh_error !== null && typeof data.refresh_error?.code !== 'string')
      || (data.profile !== null && Object.keys(t.profile.sections).some(key => {
        const items = data.profile?.[key as keyof typeof t.profile.sections]
        return !Array.isArray(items) || items.some(item => typeof item?.text !== 'string' || !item.text.trim()
          || !Array.isArray(item.fact_ids) || !item.fact_ids.length || !item.fact_ids.every(isValidResourceId))
      }))) throw new ApiError(502, t.errors.invalidResponse)
    return data
  },
  async refreshProfile(signal?: AbortSignal): Promise<RefreshAccepted> {
    const data = await request<RefreshAccepted>(`/v1/spaces/${requireSelectedSpaceId()}/profile/refresh`,
      { method: 'POST', signal })
    if (!['queued', 'running'].includes(data?.refresh_status)) throw new ApiError(502, t.errors.invalidResponse)
    return data
  },
}
