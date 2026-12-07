export { useMemoryPages } from './memoryPages'
import { useRef } from 'react'
import {
  hashKey,
  useInfiniteQuery,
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
  type FactState,
  type GraphQuery,
  type MemoriesQuery,
  type MessageItem,
  type OperationStatus,
  type RecallOptions,
  type RememberOptions,
  type SpacePatch,
} from '../lib/api'
import type { Category } from '../types'
import { copy as t } from '../lib/copy'
import { currentSession, isCurrentSession, useAuth } from '../store/auth'

// 查询按空间标识隔离，认证周期变化时清除旧缓存。
const ns = () => useAuth.getState().spaceId ?? 'unselected'
export const qk = {
  space: () => ['space', ns()] as const,
  spaceStats: () => ['space-stats', ns()] as const,
  factsRoot: () => ['facts', ns()] as const,
  facts: (params: FactsFilterParams = {}) => ['facts', ns(), params] as const,
  factSources: (messageIds: readonly string[]) => ['fact-sources', ns(), ...messageIds] as const,
  memoriesRoot: () => ['memories', ns()] as const,
  memories: (params: MemoriesQuery = {}) => ['memories', ns(), params] as const,
  sessionsRoot: () => ['sessions', ns()] as const,
  sessionMessages: (sessionId: string) => ['sessions', ns(), sessionId, 'messages'] as const,
  operationsRoot: () => ['operations', ns()] as const,
  operations: (params: { status?: OperationStatus; session_id?: string } = {}) => ['operations', ns(), params] as const,
  operation: (operationId: string) => ['operation', ns(), operationId] as const,
  operationFactChanges: (operationId: string, includeSensitive = false) =>
    ['operation-fact-changes', ns(), operationId, includeSensitive] as const,
  graphRoot: () => ['graph', ns()] as const,
  graph: (params: GraphQuery = {}) => ['graph', ns(), params] as const,
  profile: () => ['profile', ns()] as const,
  health: () => ['health'] as const,
}

export interface FactsFilterParams {
  state?: FactState
  labels?: Category[]
  include_sensitive?: boolean
  q?: string
}

function factsScope(params: FactsFilterParams) {
  return hashKey([{
    state: params.state ?? 'current',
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
    queryFn: ({ pageParam, signal }) => api.facts({ ...params, cursor: pageParam, limit: 40 }, signal),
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
  const epoch = useAuth(state => state.epoch)
  return useQuery({
    queryKey: ['spaces', epoch],
    queryFn: ({ signal }) => api.spaces(signal),
    retry: false,
  })
}

function memoriesScope(params: MemoriesQuery) {
  // 只放行搜索词和请求条数变化；新筛选字段默认参与比较，避免跨可见范围借用整份响应。
  const { q: _q, facts_limit: _factsLimit, episodes_limit: _episodesLimit, ...scope } = params
  return hashKey([{
    ...scope,
    include_sensitive: params.include_sensitive ?? false,
    categories: params.categories?.length ? [...new Set(params.categories)].sort() : undefined,
  }])
}

export function useMemories(params: MemoriesQuery = {}, options: { keepPreviousData?: boolean } = {}) {
  const namespace = useAuth((s) => s.spaceId)
  return useQuery({
    queryKey: qk.memories(params), queryFn: () => api.memories(params), enabled: !!namespace, retry: false,
    placeholderData: options.keepPreviousData ? (previousData, previousQuery) => {
      const previousParams = previousQuery?.queryKey[2] as MemoriesQuery | undefined
      return previousQuery?.queryKey[1] === namespace && previousParams
        && memoriesScope(previousParams) === memoriesScope(params) ? previousData : undefined
    } : undefined,
  })
}

export function useSessions() {
  const spaceId = useAuth((s) => s.spaceId)
  return useInfiniteQuery({
    queryKey: qk.sessionsRoot(),
    enabled: !!spaceId,
    retry: false,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) => api.sessions({ cursor: pageParam, limit: 30 }, signal),
    getNextPageParam: (page) => page.next_cursor ?? undefined,
  })
}

export function useSessionMessages(sessionId: string) {
  const spaceId = useAuth((s) => s.spaceId)
  return useInfiniteQuery({
    queryKey: qk.sessionMessages(sessionId),
    enabled: !!spaceId,
    retry: false,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) => api.sessionMessages(sessionId, { cursor: pageParam, limit: 30 }, signal),
    getNextPageParam: (page) => page.next_cursor ?? undefined,
  })
}

function graphScope(params: GraphQuery) {
  const { live_only: _liveOnly, ...scope } = params
  return hashKey([{ ...scope, include_sensitive: params.include_sensitive ?? false }])
}

export function useGraph(params: GraphQuery = {}, options: { keepPreviousData?: boolean } = {}) {
  const namespace = useAuth((s) => s.spaceId)
  return useQuery({
    queryKey: qk.graph(params), queryFn: () => api.graph(params), enabled: !!namespace, retry: false,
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
  return () => refreshAfterWrite(qc, [
    qk.factsRoot(), qk.memoriesRoot(), qk.sessionsRoot(), qk.operationsRoot(), qk.graphRoot(), qk.profile(), qk.spaceStats(),
  ])
}

export function useProfile() {
  const enabled = !!useAuth((s) => s.spaceId)
  return useQuery({ queryKey: qk.profile(), queryFn: api.profile, enabled, retry: false,
    refetchInterval: query => ['pending', 'running', 'retry_wait'].includes(query.state.data?.refresh_state ?? '') ? 1000 : false })
}


export function useRetryOperation() {
  const invalidate = useInvalidateMemory()
  return useMutation({ mutationFn: (id: string) => api.retryOperation(id), onSuccess: invalidate })
}

export function useRefreshProfile() {
  const invalidate = useInvalidateMemory()
  return useMutation({ mutationFn: () => api.refreshProfile(), onSuccess: invalidate })
}


export function useRemember() {
  const invalidate = useInvalidateMemory()
  return useMutation({
    mutationFn: (req: string | ({ value: Parameters<typeof api.remember>[0] } & RememberOptions)) =>
      typeof req === 'string' ? api.remember(req) : api.remember(req.value, req),
    onSuccess: invalidate,
  })
}

export function useRecall() {
  return useMutation({
    mutationFn: (req: string | ({ query: string } & RecallOptions)) =>
      typeof req === 'string' ? api.recall(req) : api.recall(req.query, req),
  })
}

export function useDeleteFact() {
  const invalidate = useInvalidateMemory()
  return useMutation({ mutationFn: (id: string) => api.deleteFact(id), onSuccess: invalidate })
}

export function useCurrentSpace() {
  const enabled = !!useAuth((s) => s.spaceId)
  return useQuery({
    queryKey: qk.space(),
    queryFn: ({ signal }) => api.space(signal),
    enabled,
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
  return useMutation({
    mutationFn: (patch: SpacePatch) => api.updateSpace(patch),
    onSuccess: (updated) => {
      const session = currentSession()
      if (session.spaceId !== updated.space_id) return
      qc.setQueryData(['space', updated.space_id], updated)
      void qc.invalidateQueries({ queryKey: ['spaces'] })
    },
  })
}

export function usePurgeSpace() {
  const invalidate = useInvalidateMemory()
  return useMutation({
    mutationFn: (idempotencyKey: string) => api.purgeSpace(idempotencyKey),
    onSuccess: invalidate,
  })
}

export function useDeleteSpace() {
  return useMutation({
    mutationFn: async () => {
      const session = currentSession()
      await api.deleteSpace()
      return session
    },
    onSuccess: async (session) => {
      if (!isCurrentSession(session)) return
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

export function useOperationList(params: { status?: OperationStatus; session_id?: string } = {}) {
  const spaceId = useAuth((s) => s.spaceId)
  return useInfiniteQuery({
    queryKey: qk.operations(params),
    enabled: !!spaceId,
    retry: false,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) => api.operations({ ...params, cursor: pageParam, limit: 30 }, signal),
    getNextPageParam: (lastPage, allPages) => {
      const next = lastPage.next_cursor
      if (!next) return undefined
      if (allPages.slice(0, -1).some(page => page.next_cursor === next)) {
        throw new ApiError(502, t.errors.invalidResponse)
      }
      return next
    },
    refetchInterval: (query) => query.state.data?.pages.some(page =>
      page.items.some(item => item.status === 'queued' || item.status === 'running'),
    ) ? 2_000 : false,
  })
}

export function useOperationDetail(operationId: string | null) {
  const spaceId = useAuth((s) => s.spaceId)
  return useQuery({
    queryKey: qk.operation(operationId ?? ''),
    queryFn: ({ signal }) => api.operation(operationId!, signal),
    enabled: !!spaceId && !!operationId,
    retry: false,
    refetchInterval: (query) =>
      query.state.data && ['queued', 'running'].includes(query.state.data.status) ? 2_000 : false,
  })
}

export function useOperationFactChanges(operationId: string | null, includeSensitive = false) {
  const spaceId = useAuth((s) => s.spaceId)
  return useInfiniteQuery({
    queryKey: qk.operationFactChanges(operationId ?? '', includeSensitive),
    enabled: !!spaceId && !!operationId,
    retry: false,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      api.operationFactChanges(operationId!, { cursor: pageParam, limit: 20, include_sensitive: includeSensitive }, signal),
    getNextPageParam: (lastPage, allPages) => {
      const next = lastPage.next_cursor
      if (!next) return undefined
      if (allPages.slice(0, -1).some(page => page.next_cursor === next)) {
        throw new ApiError(502, t.errors.invalidResponse)
      }
      return next
    },
  })
}
