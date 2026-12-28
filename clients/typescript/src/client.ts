import type {
  AccountResponse,
  AnswerEvent,
  AnswerOptions,
  AnswerRequest,
  AnswerStatus,
  FactChangeListQuery,
  FactChangePage,
  FactListQuery,
  FactPage,
  GraphQuery,
  GraphResponse,
  MessagePage,
  MessageResponse,
  OperationFactChangePage,
  OperationHandle,
  OperationListQuery,
  OperationPage,
  OperationResponse,
  OperationSummary,
  PageQuery,
  RecallEvidence,
  RecallRequest,
  RecallResponse,
  RememberAndWaitOptions,
  RememberRequest,
  RememberOptions,
  RememberSubmission,
  SessionResponse,
  SpaceResponse,
  TerminalOperation,
  TimelineMonths,
  TimelineMonthsQuery,
  TimelinePage,
  TimelineQuery,
  WaitOperationOptions,
} from './types'

const REQUEST_TIMEOUT_MS = 45_000
const SUBMIT_TIMEOUT_MS = 15_000
const SUBMIT_RETRY_DELAYS_MS: readonly (number | undefined)[] = [500, 1_000]
const WAIT_TIMEOUT_MS = 240_000
const POLL_INTERVAL_MS = 1_000
const ANSWER_STATUSES: ReadonlySet<string> = new Set<AnswerStatus>([
  'answered', 'no_evidence', 'model_not_configured', 'model_failed', 'empty',
])

export interface MnemoTraceClientOptions {
  baseUrl: string
  apiKey: string
  fetch?: typeof globalThis.fetch
}

export class MnemoTraceError extends Error {
  constructor(
    message: string,
    public readonly code: string,
    public readonly status?: number,
    public readonly requestId?: string,
    public readonly cause?: MnemoTraceError,
  ) {
    super(message)
    this.name = 'MnemoTraceError'
  }
}

export class OperationWaitTimeout extends MnemoTraceError {
  constructor(public readonly handle: OperationHandle) {
    super('等待任务完成超时', 'operation_wait_timeout')
    this.name = 'OperationWaitTimeout'
  }
}

interface RequestOptions {
  method?: 'POST' | 'PATCH'
  body?: string
  idempotencyKey?: string
  timeoutMs?: number
}

function isResourceId(id: unknown): id is string {
  return typeof id === 'string' && id.length === 32 && !/[^0-9a-f]/.test(id)
}

function isSessionId(id: unknown): id is string {
  return typeof id === 'string' && /^[a-zA-Z0-9_-]{1,128}$/.test(id)
}

function requireSessionId(id: string): string {
  if (!isSessionId(id)) throw new TypeError('会话 ID 格式无效')
  return id
}

function requireResourceId(id: string): string {
  if (!isResourceId(id)) {
    throw new TypeError('请使用 HTTP v1 返回的资源标识')
  }
  return id
}

function spacePath(spaceId: string): string {
  return `/v1/spaces/${requireResourceId(spaceId)}`
}

function operationPath({ spaceId, operationId }: OperationHandle): string {
  return `${spacePath(spaceId)}/operations/${requireResourceId(operationId)}`
}

function withQuery(
  path: string,
  query: Record<string, string | number | boolean | readonly string[] | null | undefined>,
): string {
  const params = new URLSearchParams()
  for (const [name, value] of Object.entries(query)) {
    if (Array.isArray(value)) {
      for (const item of value) params.append(name, item)
    } else if (value != null) {
      params.set(name, String(value))
    }
  }
  const search = params.toString()
  return search ? `${path}?${search}` : path
}

function validateTimeout(timeoutMs: number): void {
  if (!Number.isInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > 2_147_483_647) {
    throw new RangeError('超时须为 1 至 2147483647 毫秒的整数')
  }
}

function sleep(ms: number): Promise<void> {
  return new Promise(resolve => setTimeout(resolve, Math.ceil(ms)))
}

function isTerminal(operation: OperationResponse): operation is TerminalOperation {
  return operation.status === 'succeeded' || operation.status === 'failed'
}

function invalidResponse(response: Response): MnemoTraceError {
  return new MnemoTraceError(
    '服务返回了不符合 HTTP v1 契约的响应',
    'invalid_response',
    response.status,
    response.headers.get('X-Request-ID') ?? undefined,
  )
}

function requestTimeout(): MnemoTraceError {
  return new MnemoTraceError('HTTP 请求超时', 'request_timeout')
}

function validateOperation(operation: OperationSummary, response: Response): void {
  if (!operation || !isResourceId(operation.operation_id) || !isSessionId(operation.session_id)
    || !['queued', 'running', 'succeeded', 'failed'].includes(operation.status)
    || !Number.isInteger(operation.attempts) || operation.attempts < 0) {
    throw invalidResponse(response)
  }
}

function isEvidenceTime(value: unknown): value is RecallEvidence['valid_at'] {
  if (value === null) return true
  if (typeof value !== 'object' || !('value' in value) || !('precision' in value)) return false
  return typeof value.value === 'string'
    && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/.test(value.value)
    && Number.isFinite(Date.parse(value.value))
    && new Date(value.value).toISOString() === value.value.replace('Z', '.000Z')
    && typeof value.precision === 'string'
    && ['YEAR', 'MONTH', 'WEEK', 'DAY', 'HOUR', 'MINUTE', 'SECOND'].includes(value.precision)
}

function hasFactTime(value: unknown): boolean {
  const item = value as Partial<RecallEvidence> | null
  if (!item) return false
  if (item.kind !== 'STATE' && item.kind !== 'PLAN' && item.kind !== 'EVENT') return false
  if (item.schedule !== null) {
    if (item.kind !== 'PLAN' || !item.schedule || typeof item.schedule !== 'object') return false
    const { start, end, deadline } = item.schedule
    if (![start, end, deadline].every(isEvidenceTime) || (!start && !deadline)
      || (end && (!start || start.value >= end.value))) return false
  }
  return isEvidenceTime(item.valid_at) && isEvidenceTime(item.invalid_at)
    && (!item.valid_at || !item.invalid_at || item.valid_at.value < item.invalid_at.value)
}

function isChangePage(page: FactChangePage): boolean {
  return Array.isArray(page?.items) && page.items.every(change =>
    change && (change.before === null || hasFactTime(change.before)) && hasFactTime(change.after)
    && Array.isArray(change.cutoff_triggers) && change.cutoff_triggers.every(trigger =>
      trigger?.valid_end && isEvidenceTime(trigger.valid_end)))
}

function isRecallEvidence(value: unknown): value is RecallEvidence {
  const item = value as Partial<RecallEvidence> | null
  if (!item || !isResourceId(item.fact_id) || typeof item.text !== 'string'
    || !Array.isArray(item.source_message_ids) || !item.source_message_ids.every(isResourceId)) {
    return false
  }
  const relation = item.relation
  return hasFactTime(item)
    && (relation === null || (typeof relation === 'object'
      && typeof relation.subject_entity_id === 'string'
      && typeof relation.predicate === 'string'
      && typeof relation.object_entity_id === 'string'))
}

function isSourceMessage(message: MessageResponse): boolean {
  return isResourceId(message?.message_id) && isSessionId(message.session_id)
    && (message.role === 'user' || message.role === 'assistant')
    && typeof message.content === 'string'
    && (message.sent_at === null || (typeof message.sent_at === 'string'
      && Number.isFinite(Date.parse(message.sent_at))))
    && typeof message.created_at === 'string' && Number.isFinite(Date.parse(message.created_at))
}

function isRecallResponse(value: unknown): value is RecallResponse {
  const result = value as Partial<RecallResponse> | null
  return result != null && Array.isArray(result.evidence) && result.evidence.every(isRecallEvidence)
    && Array.isArray(result.degraded_reasons)
    && result.degraded_reasons.every(reason => reason === 'embedding_timeout'
      || reason === 'reranker_timeout' || reason === 'date_parser_unavailable')
    && typeof result.source_messages_truncated === 'boolean'
    && (result.source_messages === null || (Array.isArray(result.source_messages)
      && result.source_messages.every(isSourceMessage)))
    && typeof result.rerank_applied === 'boolean' && typeof result.truncated === 'boolean'
}

export class MnemoTraceClient {
  readonly #baseUrl: string
  readonly #apiKey: string
  readonly #fetch: typeof globalThis.fetch

  constructor({ baseUrl, apiKey, fetch: fetchImpl }: MnemoTraceClientOptions) {
    const url = new URL(baseUrl)
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password
      || url.search || url.hash) {
      throw new TypeError('baseUrl 须为不含凭据、查询或片段的 HTTP(S) 地址')
    }
    if (typeof apiKey !== 'string' || !apiKey.trim()) {
      throw new TypeError('apiKey 须为非空字符串')
    }
    this.#baseUrl = url.href.replace(/\/+$/, '')
    this.#apiKey = apiKey
    this.#fetch = fetchImpl ?? globalThis.fetch.bind(globalThis)
  }

  async getCurrentAccount(): Promise<AccountResponse> {
    return this.#requestAccount()
  }

  async getSpace(spaceId: string): Promise<SpaceResponse> {
    const { data, response } = await this.#request<SpaceResponse>(spacePath(spaceId))
    if (!data || data.space_id !== spaceId || typeof data.timezone !== 'string'
      || !data.timezone.trim() || typeof data.name !== 'string') throw invalidResponse(response)
    try {
      new Intl.DateTimeFormat('en', { timeZone: data.timezone })
    } catch {
      throw invalidResponse(response)
    }
    return data
  }

  async setDefaultSpace(spaceId: string): Promise<AccountResponse> {
    return this.#requestAccount({
      method: 'PATCH',
      body: JSON.stringify({ default_space_id: requireResourceId(spaceId) }),
    })
  }

  async #requestAccount(options?: RequestOptions): Promise<AccountResponse> {
    const { data, response } = await this.#request<AccountResponse>('/v1/me', options)
    if (!data || typeof data.owner_id !== 'string' || !data.owner_id.trim()
      || !isResourceId(data.default_space_id)) {
      throw invalidResponse(response)
    }
    return data
  }

  async createSession(spaceId: string): Promise<SessionResponse> {
    const { data, response } = await this.#request<SessionResponse>(`${spacePath(spaceId)}/sessions`, {
      method: 'POST',
    })
    if (!isSessionId(data?.session_id)) throw invalidResponse(response)
    return data
  }

  async remember(
    spaceId: string,
    request: RememberRequest,
    { idempotencyKey, submitTimeoutMs = SUBMIT_TIMEOUT_MS }: RememberOptions,
  ): Promise<RememberSubmission> {
    if (typeof idempotencyKey !== 'string' || idempotencyKey.length < 1
      || idempotencyKey.length > 128 || /[^!-~]/.test(idempotencyKey)) {
      throw new TypeError('idempotencyKey 须包含 1 至 128 个可见 ASCII 字符')
    }
    const path = `${spacePath(spaceId)}/remember`
    const sessionId = request.session_id
    if (sessionId != null) requireSessionId(sessionId)
    const body = JSON.stringify(request)
    validateTimeout(submitTimeoutMs)
    const deadline = performance.now() + submitTimeoutMs
    let outcomeUnknown = false

    for (let attempt = 0; ; attempt++) {
      try {
        const { data: operation, response } = await this.#request<OperationResponse>(path, {
          method: 'POST',
          body,
          idempotencyKey,
          timeoutMs: deadline - performance.now(),
        })
        validateOperation(operation, response)
        const handle = { spaceId, operationId: operation.operation_id }
        if (response.status !== 202 || (sessionId != null && operation.session_id !== sessionId)
          || response.headers.get('Location') !== operationPath(handle)) {
          throw invalidResponse(response)
        }
        return { handle, operation }
      } catch (error) {
        if (!(error instanceof MnemoTraceError)) throw error
        const uncertain = error.code === 'transport_error' || error.code === 'request_timeout'
          || (error.status === 503 && error.code === 'commit_outcome_unknown')
        const queueFull = error.status === 503 && error.code === 'remember_queue_full'
        outcomeUnknown ||= uncertain
        const delay = SUBMIT_RETRY_DELAYS_MS[attempt]
        if ((uncertain || queueFull) && delay !== undefined && deadline - performance.now() > delay) {
          await sleep(delay)
          continue
        }
        if (outcomeUnknown) {
          throw new MnemoTraceError(
            '提交结果不明，可用原幂等键和原参数恢复',
            'submit_outcome_unknown',
            error.status,
            error.requestId,
            error,
          )
        }
        throw error
      }
    }
  }

  async getOperation(handle: OperationHandle): Promise<OperationResponse> {
    return this.#getOperation(handle, REQUEST_TIMEOUT_MS)
  }

  async listOperations(spaceId: string, options: OperationListQuery = {}): Promise<OperationPage> {
    const { session_id, ...filters } = options
    const path = withQuery(`${spacePath(spaceId)}/operations`, {
      ...filters,
      session_id: session_id == null ? session_id : requireSessionId(session_id),
    })
    const { data, response } = await this.#request<OperationPage>(path)
    if (!Array.isArray(data.items)) throw invalidResponse(response)
    for (const item of data.items) validateOperation(item, response)
    return data
  }

  async listOperationFactChanges(
    handle: OperationHandle,
    options: FactChangeListQuery = {},
  ): Promise<OperationFactChangePage> {
    const path = withQuery(`${operationPath(handle)}/fact-changes`, options)
    const { data, response } = await this.#request<OperationFactChangePage>(path)
    if (!isChangePage(data)) throw invalidResponse(response)
    return data
  }

  async waitOperation(
    handle: OperationHandle,
    { timeoutMs = WAIT_TIMEOUT_MS }: WaitOperationOptions = {},
  ): Promise<TerminalOperation> {
    validateTimeout(timeoutMs)
    const deadline = performance.now() + timeoutMs
    while (true) {
      const remaining = deadline - performance.now()
      if (remaining <= 0) throw new OperationWaitTimeout(handle)

      let operation: OperationResponse
      try {
        operation = await this.#getOperation(handle, remaining)
      } catch (error) {
        if (error instanceof MnemoTraceError && error.code === 'request_timeout') {
          throw new OperationWaitTimeout(handle)
        }
        throw error
      }
      if (isTerminal(operation)) return operation

      const untilRetry = operation.next_retry_at
        ? Date.parse(operation.next_retry_at) - Date.now()
        : 0
      const delay = untilRetry > 0 ? untilRetry : POLL_INTERVAL_MS
      await sleep(Math.min(delay, Math.max(0, deadline - performance.now())))
    }
  }

  async rememberAndWait(
    spaceId: string,
    request: RememberRequest,
    { timeoutMs = WAIT_TIMEOUT_MS, ...submit }: RememberAndWaitOptions,
  ): Promise<TerminalOperation> {
    validateTimeout(timeoutMs)
    const { handle, operation } = await this.remember(spaceId, request, submit)
    return isTerminal(operation) ? operation : this.waitOperation(handle, { timeoutMs })
  }

  async recall(spaceId: string, request: RecallRequest): Promise<RecallResponse> {
    const { data, response } = await this.#request<RecallResponse>(`${spacePath(spaceId)}/recall`, {
      method: 'POST',
      body: JSON.stringify(request),
    })
    if (!isRecallResponse(data)) throw invalidResponse(response)
    return data
  }

  async *answer(
    spaceId: string,
    request: AnswerRequest,
    options: AnswerOptions = {},
  ): AsyncGenerator<AnswerEvent> {
    const path = `${spacePath(spaceId)}/answer`
    const headers = new Headers({
      Authorization: `Bearer ${this.#apiKey}`,
      'Content-Type': 'application/json',
      Accept: 'text/event-stream',
    })
    let response: Response
    try {
      response = await this.#fetch(this.#baseUrl + path, {
        method: 'POST',
        headers,
        body: JSON.stringify(request),
        signal: options.signal,
        redirect: 'error',
      })
    } catch (error) {
      if (error instanceof MnemoTraceError) throw error
      throw new MnemoTraceError('HTTP 请求传输失败', 'transport_error')
    }
    if (!response.ok) {
      const data: unknown = await response.json().catch(() => undefined)
      const problem = data as { code?: unknown; request_id?: unknown } | null | undefined
      throw new MnemoTraceError(
        `HTTP 请求失败（${response.status}）`,
        typeof problem?.code === 'string' ? problem.code : 'http_error',
        response.status,
        typeof problem?.request_id === 'string'
          ? problem.request_id
          : response.headers.get('X-Request-ID') ?? undefined,
      )
    }
    const contentType = response.headers.get('content-type')?.split(';', 1)[0].trim().toLowerCase()
    if (contentType !== 'text/event-stream' || !response.body) {
      await response.body?.cancel().catch(() => {})
      throw invalidResponse(response)
    }
    const reader = response.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    let skipLf = false
    let reachedEof = false
    let sawEvidence = false
    let eventName = ''
    let dataLines: string[] = []
    let terminal: Extract<AnswerEvent, { event: 'done' }>
    const parseEvent = (name: string, payload: string): AnswerEvent => {
      let parsed: unknown
      try {
        parsed = JSON.parse(payload)
      } catch {
        throw invalidResponse(response)
      }
      if (!sawEvidence && name === 'evidence' && isRecallResponse(parsed)) {
        sawEvidence = true
        return { event: 'evidence', data: parsed }
      }
      if (!sawEvidence) throw invalidResponse(response)
      const text = (parsed as { text?: unknown } | null)?.text
      if (name === 'delta' && typeof text === 'string') {
        return { event: 'delta', data: { text } }
      }
      const status = (parsed as { answer_status?: unknown } | null)?.answer_status
      if (name === 'done' && typeof status === 'string' && ANSWER_STATUSES.has(status)) {
        return { event: 'done', data: { answer_status: status as AnswerStatus } }
      }
      throw invalidResponse(response)
    }
    try {
      stream: while (true) {
        const { done, value } = await reader.read()
        reachedEof = done
        const text = decoder.decode(value, { stream: !done })
        let start = skipLf && text.startsWith('\n') ? 1 : 0
        if (text) skipLf = text.endsWith('\r')
        for (const match of text.matchAll(/\r\n?|\n/g)) {
          const end = match.index
          if (end < start) continue
          const line = buffer + text.slice(start, end)
          buffer = ''
          start = end + match[0].length
          if (line === '') {
            const event = dataLines.length > 0 ? parseEvent(eventName, dataLines.join('\n')) : null
            eventName = ''
            dataLines = []
            if (event?.event === 'done') {
              terminal = event
              break stream
            }
            if (event) yield event
            continue
          }
          const colon = line.indexOf(':')
          const field = colon === -1 ? line : line.slice(0, colon)
          const raw = colon === -1 ? '' : line.slice(colon + 1)
          const fieldValue = raw.startsWith(' ') ? raw.slice(1) : raw
          if (field === 'event') eventName = fieldValue
          if (field === 'data') dataLines.push(fieldValue)
        }
        if (done) throw invalidResponse(response)
        buffer += text.slice(start)
      }
    } catch (error) {
      if (error instanceof MnemoTraceError) throw error
      throw new MnemoTraceError('HTTP 请求传输失败', 'transport_error')
    } finally {
      if (!reachedEof) await reader.cancel().catch(() => {})
      reader.releaseLock()
    }
    yield terminal
  }

  async getMessage(spaceId: string, messageId: string): Promise<MessageResponse> {
    const path = `${spacePath(spaceId)}/messages/${requireResourceId(messageId)}`
    const { data, response } = await this.#request<MessageResponse>(path)
    if (!isSourceMessage(data) || data.message_id !== messageId) throw invalidResponse(response)
    return data
  }

  async listFactChanges(
    spaceId: string, factId: string, options: FactChangeListQuery = {},
  ): Promise<FactChangePage> {
    const path = withQuery(`${spacePath(spaceId)}/facts/${requireResourceId(factId)}/changes`, options)
    const { data, response } = await this.#request<FactChangePage>(path)
    if (!isChangePage(data)) throw invalidResponse(response)
    return data
  }

  async getGraph(spaceId: string, options: GraphQuery = {}): Promise<GraphResponse> {
    const path = withQuery(`${spacePath(spaceId)}/graph`, options)
    const { data, response } = await this.#request<GraphResponse>(path)
    if (!Array.isArray(data?.edges) || !data.edges.every(hasFactTime)) throw invalidResponse(response)
    return data
  }

  async listFacts(spaceId: string, options: FactListQuery = {}): Promise<FactPage> {
    const path = withQuery(`${spacePath(spaceId)}/facts`, options)
    const { data, response } = await this.#request<FactPage>(path)
    if (!Array.isArray(data?.items) || !data.items.every(isRecallEvidence)) throw invalidResponse(response)
    return data
  }

  async listTimelineMonths(spaceId: string, options: TimelineMonthsQuery = {}): Promise<TimelineMonths> {
    const path = withQuery(`${spacePath(spaceId)}/timeline/months`, options)
    const { data } = await this.#request<TimelineMonths>(path)
    return data
  }

  async listTimeline(spaceId: string, options: TimelineQuery = {}): Promise<TimelinePage> {
    const path = withQuery(`${spacePath(spaceId)}/timeline`, options)
    const { data, response } = await this.#request<TimelinePage>(path)
    if (!Array.isArray(data?.items) || !data.items.every(row =>
      isRecallEvidence(row?.fact) && row.fact.valid_at && Array.isArray(row.superseded)
      && row.superseded.every(isRecallEvidence))) throw invalidResponse(response)
    return data
  }

  async listSessionMessages(
    spaceId: string, sessionId: string, options: PageQuery = {},
  ): Promise<MessagePage> {
    const path = withQuery(`${spacePath(spaceId)}/sessions/${requireSessionId(sessionId)}/messages`, options)
    const { data, response } = await this.#request<MessagePage>(path)
    if (!Array.isArray(data?.items) || data.items.some(item => !isSourceMessage(item) || item.session_id !== sessionId)) {
      throw invalidResponse(response)
    }
    return data
  }

  async #getOperation(handle: OperationHandle, timeoutMs: number): Promise<OperationResponse> {
    const { data, response } = await this.#request<OperationResponse>(operationPath(handle), {
      timeoutMs,
    })
    validateOperation(data, response)
    if (data.operation_id !== handle.operationId) throw invalidResponse(response)
    return data
  }

  async #request<T>(
    path: string,
    { method, body, idempotencyKey, timeoutMs = REQUEST_TIMEOUT_MS }: RequestOptions = {},
  ): Promise<{ data: T; response: Response }> {
    if (timeoutMs <= 0) throw requestTimeout()
    const headers = new Headers({ Authorization: `Bearer ${this.#apiKey}` })
    if (body !== undefined) headers.set('Content-Type', 'application/json')
    if (idempotencyKey !== undefined) headers.set('Idempotency-Key', idempotencyKey)
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    const timeout = new Promise<never>((_, reject) => {
      timer = setTimeout(() => {
        reject(requestTimeout())
        controller.abort()
      }, Math.ceil(timeoutMs))
    })
    try {
      return await Promise.race([timeout, this.#fetchJson<T>(path, {
        method,
        headers,
        body,
        signal: controller.signal,
        redirect: 'error',
      })])
    } finally {
      clearTimeout(timer)
    }
  }

  async #fetchJson<T>(path: string, init: RequestInit): Promise<{ data: T; response: Response }> {
    try {
      const response = await this.#fetch(this.#baseUrl + path, init)
      const data: unknown = await response.json().catch((error: unknown) => {
        if (error instanceof SyntaxError) return undefined
        throw error
      })
      if (!response.ok) {
        const problem = data as { code?: unknown; request_id?: unknown } | null | undefined
        throw new MnemoTraceError(
          `HTTP 请求失败（${response.status}）`,
          typeof problem?.code === 'string' ? problem.code : 'http_error',
          response.status,
          typeof problem?.request_id === 'string'
            ? problem.request_id
            : response.headers.get('X-Request-ID') ?? undefined,
        )
      }
      if (data == null) throw invalidResponse(response)
      return { data: data as T, response }
    } catch (error) {
      if (error instanceof MnemoTraceError) throw error
      throw new MnemoTraceError('HTTP 请求传输失败', 'transport_error')
    }
  }
}
