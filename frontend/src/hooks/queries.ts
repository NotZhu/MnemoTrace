import { useCallback, useEffect, useRef, useState } from 'react'
import {
  hashKey,
  useInfiniteQuery,
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
  type QueryKey,
} from '@tanstack/react-query'

import {
  api,
  ApiError,
  restoreConsoleSession,
  StaleSessionError,
  type AnswerRequest,
  type AnswerStatus,
  type FactItem,
  type FactState,
  type GraphQuery,
  type MessageItem,
  type RecallRequest,
  type RecallResponse,
  type RememberOptions,
  type Space,
  type SpacePatch,
} from '../lib/api'
import type { Category } from '../types'
import { copy as t } from '../lib/copy'
import { currentSession, isCurrentSession, useAuth, type AuthSession } from '../store/auth'

// 查询按空间标识隔离，认证周期变化时清除旧缓存。
const ns = () => useAuth.getState().spaceId ?? 'unselected'
export const qk = {
  space: () => ['space', ns()] as const,
  spaceStats: () => ['space-stats', ns()] as const,
  factsRoot: () => ['facts', ns()] as const,
  facts: (params: FactsFilterParams = {}) => ['facts', ns(), params] as const,
  factSources: (messageIds: readonly string[]) => ['fact-sources', ns(), ...messageIds] as const,
  timelineRoot: () => ['timeline', ns()] as const,
  graphRoot: () => ['graph', ns()] as const,
  graph: (params: GraphQuery = {}) => ['graph', ns(), params] as const,
  profile: () => ['profile', ns()] as const,
  profileFactsRoot: () => ['profile-facts', ns()] as const,
  profileFacts: (factIds: readonly string[]) => ['profile-facts', ns(), ...factIds] as const,
  health: () => ['health'] as const,
}

export interface FactsFilterParams {
  state?: FactState
  labels?: Category[]
  include_sensitive?: boolean
  q?: string
  limit?: number
}

function factsScope(params: FactsFilterParams) {
  return hashKey([{
    state: params.state ?? 'all',
    include_sensitive: params.include_sensitive ?? false,
    labels: params.labels?.length ? [...new Set(params.labels)].sort() : undefined,
  }])
}

function repeatsFactCursor(cursor: string | null, loadedCursors: readonly unknown[]) {
  return cursor !== null && loadedCursors.includes(cursor)
}

export function useFacts(params: FactsFilterParams = {}) {
  const spaceId = useAuth((s) => s.spaceId)
  const query = useInfiniteQuery({
    queryKey: qk.facts(params),
    enabled: !!spaceId,
    retry: false,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) => api.facts({ ...params, cursor: pageParam, limit: params.limit ?? 40 }, signal),
    getNextPageParam: (lastPage, _pages, _lastCursor, loadedCursors) => {
      const next = lastPage.next_cursor
      return repeatsFactCursor(next, loadedCursors) ? undefined : next ?? undefined
    },
    placeholderData: (previousData, previousQuery) => {
      const previousParams = previousQuery?.queryKey[2] as FactsFilterParams | undefined
      return previousQuery?.queryKey[1] === spaceId && previousParams
        && factsScope(previousParams) === factsScope(params) ? previousData : undefined
    },
  })
  const { pages = [], pageParams = [] } = query.data ?? {}
  const next = pages[pages.length - 1]?.next_cursor ?? null
  const paginationError = !query.isPlaceholderData && repeatsFactCursor(next, pageParams)
    ? t.facts.paginationError
    : null
  return { ...query, paginationError }
}

export function useTimeline() {
  const spaceId = useAuth((s) => s.spaceId)
  const query = useInfiniteQuery({
    queryKey: qk.timelineRoot(),
    enabled: !!spaceId,
    retry: false,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) => api.timeline({ cursor: pageParam, limit: 60 }, signal),
    getNextPageParam: (lastPage, _pages, _lastCursor, loadedCursors) => {
      const next = lastPage.next_cursor
      return repeatsFactCursor(next, loadedCursors) ? undefined : next ?? undefined
    },
  })
  const { pages = [], pageParams = [] } = query.data ?? {}
  const next = pages[pages.length - 1]?.next_cursor ?? null
  const paginationError = repeatsFactCursor(next, pageParams) ? t.facts.paginationError : null
  return { ...query, paginationError }
}

interface FactSourcesResult {
  messages: MessageItem[]
  failedMessageIds: string[]
}

const FACT_SOURCE_CONCURRENCY = 4

export function useFactSources(messageIds: readonly string[], enabled: boolean) {
  const spaceId = useAuth((s) => s.spaceId)
  const uniqueIds = [...new Set(messageIds)]
  const canRead = enabled && !!spaceId && uniqueIds.length > 0
  const retryRequest = useRef<FactSourcesResult | null>(null)
  const query = useQuery({
    queryKey: qk.factSources(uniqueIds),
    enabled: canRead,
    staleTime: 0,
    retry: false,
    queryFn: async ({ signal, client, queryKey }): Promise<FactSourcesResult> => {
      // 只有按钮触发的这一次读取可以复用当前查询的部分结果。
      const requested = retryRequest.current
      retryRequest.current = null
      const partial = requested === client.getQueryData(queryKey) ? requested : null
      const pending = partial?.failedMessageIds ?? uniqueIds
      const messages = new Map(partial?.messages.map(message => [message.message_id, message]))
      const failed = new Set<string>()
      let next = 0
      async function readSources() {
        while (next < pending.length) {
          signal.throwIfAborted()
          const messageId = pending[next++]
          try {
            messages.set(messageId, await api.message(messageId, signal))
          } catch (error) {
            signal.throwIfAborted()
            if (error instanceof StaleSessionError) {
              next = pending.length
              throw error
            }
            if (!(error instanceof ApiError && error.status === 404)) failed.add(messageId)
          }
        }
      }
      await Promise.all(Array.from({ length: Math.min(FACT_SOURCE_CONCURRENCY, pending.length) }, readSources))
      signal.throwIfAborted()
      return {
        messages: uniqueIds.flatMap(messageId => messages.get(messageId) ?? []),
        failedMessageIds: pending.filter(messageId => failed.has(messageId)),
      }
    },
  })
  const validatingSources = canRead && !query.isFetchedAfterMount
  const retryFailed = async () => {
    if (!canRead || validatingSources || query.fetchStatus !== 'idle') return
    const partial = query.data?.failedMessageIds.length ? query.data : null
    retryRequest.current = partial
    try {
      await query.refetch({ cancelRefetch: false })
    } finally {
      if (retryRequest.current === partial) retryRequest.current = null
    }
  }
  return {
    ...query,
    data: validatingSources || query.error instanceof StaleSessionError ? undefined : query.data,
    error: validatingSources ? null : query.error,
    isLoading: validatingSources || query.isLoading,
    retryFailed,
  }
}

export function useHealth() {
  return useQuery({ queryKey: qk.health(), queryFn: ({ signal }) => api.health(signal), staleTime: 30_000, retry: false })
}

export function useSpaces() {
  const ownerId = useAuth(state => state.ownerId)
  const consoleSessionId = useAuth(state => state.consoleSessionId)
  return useQuery({
    queryKey: ['spaces', ownerId, consoleSessionId],
    queryFn: ({ signal }) => api.spaces(signal),
    enabled: Boolean(ownerId && consoleSessionId),
    staleTime: 30_000,
    retry: false,
  })
}

function graphScope(params: GraphQuery) {
  const { state: _state, ...scope } = params
  return hashKey([{ ...scope, include_sensitive: params.include_sensitive ?? false }])
}

export function useGraph(params: GraphQuery = {}, options: { keepPreviousData?: boolean } = {}) {
  const namespace = useAuth((s) => s.spaceId)
  return useQuery({
    queryKey: qk.graph(params), queryFn: ({ signal }) => api.graph(params, signal), enabled: !!namespace, retry: false,
    // 仅当前开关可借用旧图；搜索、隐私及身份变化必须清除旧响应。
    placeholderData: options.keepPreviousData ? (previousData, previousQuery) => {
      const previousParams = previousQuery?.queryKey[2] as GraphQuery | undefined
      return previousQuery?.queryKey[1] === namespace && previousParams
        && graphScope(previousParams) === graphScope(params) ? previousData : undefined
    } : undefined,
  })
}

function refreshAfterWrite(client: QueryClient, roots: readonly QueryKey[]) {
  const session = currentSession()
  if (session.spaceId === null || roots.some(key => key[1] !== session.spaceId)) return
  // Invalidation reuses pending first loads. Cancel them even when no data has been committed yet.
  void Promise.all(roots.map(queryKey => client.cancelQueries({ queryKey }))).then(() => {
    if (!isCurrentSession(session)) return
    return Promise.all(roots.map(queryKey => client.invalidateQueries({ queryKey })))
  })
}

/** 使写入可能影响的空间查询失效。 */
function useInvalidateMemory() {
  const qc = useQueryClient()
  return useCallback(() => refreshAfterWrite(qc, [
    qk.factsRoot(), qk.timelineRoot(), qk.graphRoot(), qk.profile(), qk.profileFactsRoot(), qk.spaceStats(),
  ]), [qc])
}

export interface ProfileFactsResult {
  facts: FactItem[]
  failedFactIds: string[]
}

export function useProfileFacts(factIds: readonly string[], enabled: boolean) {
  const spaceId = useAuth((s) => s.spaceId)
  const uniqueIds = [...new Set(factIds)]
  const canRead = enabled && !!spaceId && uniqueIds.length > 0
  const retryRequest = useRef<ProfileFactsResult | null>(null)
  const query = useQuery({
    queryKey: qk.profileFacts(uniqueIds),
    enabled: canRead,
    staleTime: 30_000,
    retry: false,
    queryFn: async ({ signal, client, queryKey }): Promise<ProfileFactsResult> => {
      const requested = retryRequest.current
      retryRequest.current = null
      const partial = requested === client.getQueryData(queryKey) ? requested : null
      const pending = partial?.failedFactIds ?? uniqueIds
      const facts = new Map(partial?.facts.map(fact => [fact.fact_id, fact]))
      const failed = new Set<string>()
      let next = 0
      async function readFacts() {
        while (next < pending.length) {
          signal.throwIfAborted()
          const factId = pending[next++]
          try {
            facts.set(factId, await api.fact(factId, signal))
          } catch (error) {
            signal.throwIfAborted()
            if (error instanceof StaleSessionError) {
              next = pending.length
              throw error
            }
            if (!(error instanceof ApiError && error.status === 404)) failed.add(factId)
          }
        }
      }
      await Promise.all(Array.from({ length: Math.min(FACT_SOURCE_CONCURRENCY, pending.length) }, readFacts))
      signal.throwIfAborted()
      return {
        facts: uniqueIds.flatMap(factId => facts.get(factId) ?? []),
        failedFactIds: pending.filter(factId => failed.has(factId)),
      }
    },
  })
  const retryFailed = async () => {
    if (!canRead || query.fetchStatus !== 'idle') return
    const partial = query.data?.failedFactIds.length ? query.data : null
    retryRequest.current = partial
    try {
      await query.refetch({ cancelRefetch: false })
    } finally {
      if (retryRequest.current === partial) retryRequest.current = null
    }
  }
  return {
    ...query,
    data: query.error instanceof StaleSessionError ? undefined : query.data,
    retryFailed,
  }
}

export function useProfile() {
  const enabled = !!useAuth((s) => s.spaceId)
  return useQuery({
    queryKey: qk.profile(), queryFn: ({ signal }) => api.profile(signal), enabled, retry: false,
    refetchInterval: ({ state }) => state.status !== 'error'
      && ['queued', 'running'].includes(state.data?.refresh_status ?? '') ? 1000 : false,
  })
}

export function useRefreshProfile() {
  const client = useQueryClient()
  const controller = useRef<AbortController | null>(null)
  useEffect(() => () => controller.current?.abort(), [])
  return useMutation({
    retry: false,
    mutationFn: () => {
      controller.current = new AbortController()
      return api.refreshProfile(controller.current.signal)
    },
    onMutate: () => currentSession(),
    // 提交响应丢失时也先核对持久状态，再允许用户重新请求刷新。
    onSettled: async (_data, _error, _variables, session) => {
      if (!session || !isCurrentSession(session)) return
      const queryKey = qk.profile()
      await client.cancelQueries({ queryKey })
      if (isCurrentSession(session)) await client.invalidateQueries({ queryKey })
    },
  })
}

export function useRemember() {
  const invalidate = useInvalidateMemory()
  return useMutation({
    mutationFn: (req: RememberOptions) => api.remember(req),
    onSuccess: invalidate,
  })
}

export function useRecall() {
  return useMutation({
    mutationFn: (req: RecallRequest) => api.recall(req),
  })
}

export type AnswerStreamPhase = 'idle' | 'recalling' | 'streaming' | 'done' | 'stopped' | 'error'

export function useAnswerStream() {
  const spaceId = useAuth((s) => s.spaceId)
  const controllerRef = useRef<AbortController | null>(null)
  const runIdRef = useRef(0)
  const [phase, setPhase] = useState<AnswerStreamPhase>('idle')
  const [evidence, setEvidence] = useState<RecallResponse | null>(null)
  const [answer, setAnswer] = useState('')
  const [answerStatus, setAnswerStatus] = useState<AnswerStatus | null>(null)
  const [error, setError] = useState<Error | null>(null)

  const reset = useCallback(() => {
    runIdRef.current += 1
    controllerRef.current?.abort()
    controllerRef.current = null
    setPhase('idle')
    setEvidence(null)
    setAnswer('')
    setAnswerStatus(null)
    setError(null)
  }, [])

  const stop = useCallback(() => {
    const controller = controllerRef.current
    if (!controller) return
    controllerRef.current = null
    controller.abort()
    setPhase((prev) => (prev === 'recalling' || prev === 'streaming' ? 'stopped' : prev))
  }, [])

  useEffect(() => {
    reset()
  }, [spaceId, reset])

  useEffect(() => () => {
    controllerRef.current?.abort()
    controllerRef.current = null
  }, [])

  const start = useCallback(async (req: AnswerRequest) => {
    controllerRef.current?.abort()
    const controller = new AbortController()
    controllerRef.current = controller
    const runId = ++runIdRef.current
    setPhase('recalling')
    setEvidence(null)
    setAnswer('')
    setAnswerStatus(null)
    setError(null)
    try {
      await api.answerStream(
        req,
        {
          onEvidence(result) {
            if (runId !== runIdRef.current) return
            setEvidence(result)
            setPhase('streaming')
          },
          onDelta(text) {
            if (runId !== runIdRef.current) return
            setAnswer((prev) => prev + text)
          },
          onDone(status) {
            if (runId !== runIdRef.current) return
            setAnswerStatus(status)
            setPhase('done')
          },
        },
        controller.signal,
      )
    } catch (err) {
      if (runId !== runIdRef.current) return
      if (controller.signal.aborted || (err instanceof DOMException && err.name === 'AbortError')) {
        return
      }
      if (err instanceof StaleSessionError) return
      setError(err instanceof Error ? err : new Error(String(err)))
      setPhase('error')
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null
    }
  }, [])

  return { phase, evidence, answer, answerStatus, error, start, stop, reset }
}

export function useDeleteFact(options?: { invalidateDelayMs?: number }) {
  const invalidate = useInvalidateMemory()
  const pendingTimers = useRef<Set<number>>(new Set())
  const session = useRef(currentSession()).current

  useEffect(() => {
    const timers = pendingTimers.current
    return () => {
      if (timers.size === 0) return
      timers.forEach((timer) => window.clearTimeout(timer))
      timers.clear()
      if (isCurrentSession(session)) invalidate()
    }
  }, [invalidate, session])

  return useMutation({
    mutationFn: (id: string) => api.deleteFact(id),
    onSuccess: () => {
      if (!isCurrentSession(session)) return
      const delayMs = options?.invalidateDelayMs ?? 0
      const reducedMotion = typeof window !== 'undefined'
        && typeof window.matchMedia === 'function'
        && window.matchMedia('(prefers-reduced-motion: reduce)').matches
      if (delayMs <= 0 || reducedMotion || typeof window === 'undefined') {
        invalidate()
        return
      }
      const timer = window.setTimeout(() => {
        pendingTimers.current.delete(timer)
        if (isCurrentSession(session)) invalidate()
      }, delayMs)
      pendingTimers.current.add(timer)
    },
  })
}

export function useCurrentSpace() {
  const qc = useQueryClient()
  const spaceId = useAuth((s) => s.spaceId)
  const ownerId = useAuth((s) => s.ownerId)
  const consoleSessionId = useAuth((s) => s.consoleSessionId)
  const cached = spaceId && ownerId && consoleSessionId
    ? qc.getQueryData<Space[]>(['spaces', ownerId, consoleSessionId])?.find((item) => item.space_id === spaceId)
    : undefined
  return useQuery<Space>({
    queryKey: qk.space(),
    queryFn: ({ signal }) => api.space(signal),
    enabled: Boolean(spaceId),
    placeholderData: cached,
    retry: false,
  })
}

export function useSpaceStats() {
  const enabled = !!useAuth((s) => s.spaceId)
  return useQuery({
    queryKey: qk.spaceStats(),
    queryFn: ({ signal }) => api.spaceStats(signal),
    enabled,
    retry: false,
    staleTime: 0,
  })
}

export function useUpdateSpace() {
  const qc = useQueryClient()
  const epoch = useAuth((s) => s.epoch)
  const mutationKey = ['update-space', epoch] as const
  const pendingSave = { mutationKey, exact: true }
  const isPending = useIsMutating(pendingSave) > 0
  const { mutateAsync } = useMutation({
    mutationKey,
    retry: false,
    mutationFn: ({ patch, session }: { patch: SpacePatch; session: AuthSession }) => {
      if (!isCurrentSession(session)) throw new StaleSessionError()
      return api.updateSpace(patch)
    },
    onMutate: async ({ patch, session }) => {
      const queryKey = ['space', session.spaceId] as const
      await qc.cancelQueries({ queryKey, exact: true })
      if (!isCurrentSession(session)) throw new StaleSessionError()
      const previous = qc.getQueryData<Space>(queryKey)
      if (previous) {
        qc.setQueryData<Space>(queryKey, { ...previous, ...patch })
      }
      return previous
    },
    onError: async (error, { session }, previous) => {
      if (!isCurrentSession(session)) return
      const queryKey = ['space', session.spaceId] as const
      if (previous) qc.setQueryData(queryKey, previous)
      // 超时或服务故障可能发生在提交之后，重新读取空间以确认持久状态。
      if (!(error instanceof ApiError) || error.status === 408 || error.status >= 500) {
        await Promise.all([
          qc.invalidateQueries({ queryKey, exact: true }),
          qc.invalidateQueries({ queryKey: ['spaces'] }),
        ])
      }
    },
    onSuccess: async (updated, { session }) => {
      if (!isCurrentSession(session)) return
      const queryKey = ['space', updated.space_id] as const
      await qc.cancelQueries({ queryKey, exact: true })
      if (!isCurrentSession(session)) return
      qc.setQueryData(queryKey, updated)
      void qc.invalidateQueries({ queryKey: ['spaces'] })
    },
  })
  return {
    isPending,
    async save(patch: SpacePatch) {
      const session = currentSession()
      if (session.epoch !== epoch || !session.spaceId || qc.isMutating(pendingSave)) return
      return mutateAsync({ patch, session })
    },
  }
}

export function usePurgeSpace() {
  const invalidate = useInvalidateMemory()
  return useMutation({
    mutationFn: (idempotencyKey: string) => api.purgeSpace(idempotencyKey),
    onSuccess: invalidate,
  })
}

export function useDeleteSpace() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async () => {
      const session = currentSession()
      await api.deleteSpace()
      return session
    },
    onSuccess: async (session) => {
      if (!isCurrentSession(session)) return
      void qc.invalidateQueries({ queryKey: ['spaces'] })
      try {
        const account = await api.currentAccount()
        if (isCurrentSession(session)) useAuth.getState().selectSpace(account.default_space_id)
      } catch {
        // 删除已经提交，重新读取会话以恢复有效的默认空间。
        if (isCurrentSession(session)) void restoreConsoleSession()
      }
    },
  })
}
