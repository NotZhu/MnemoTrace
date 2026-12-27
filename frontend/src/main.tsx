import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryCache, QueryClient, QueryClientProvider, type Query } from '@tanstack/react-query'
import { BrowserRouter } from 'react-router-dom'

import App from './App'
import { copy as t } from './lib/copy'
import { currentSession, useAuth } from './store/auth'
import { StaleSessionError } from './lib/api'
import { useQueryErrors } from './store/queryErrors'
import './index.css'

type QueryIdentity = Pick<Query, 'queryKey' | 'queryHash'>
const queryEpochs = new WeakMap<QueryIdentity, number>()

function isCurrentQuery(query: QueryIdentity) {
  const { consoleSessionId, ownerId, spaceId, epoch } = currentSession()
  if (consoleSessionId === null || queryClient.getQueryCache().get(query.queryHash) !== query) {
    return false
  }
  if (query.queryKey[0] === 'spaces') {
    return query.queryKey[1] === ownerId && query.queryKey[2] === consoleSessionId
  }
  return query.queryKey[1] === spaceId && queryEpochs.get(query) === epoch
}

const queryClient = new QueryClient({
  queryCache: new QueryCache({
    onError: (error, query) => {
      if (error instanceof StaleSessionError || !isCurrentQuery(query)) return
      const message = error instanceof TypeError
        ? t.errors.network
        : error instanceof Error ? error.message : String(error)
      useQueryErrors.getState().report(query.queryHash, message)
    },
    onSuccess: (_data, query) => {
      if (!isCurrentQuery(query)) return
      useQueryErrors.getState().resolve(query.queryHash)
    },
  }),
  defaultOptions: {
    queries: { refetchOnWindowFocus: false, staleTime: 10_000 },
  },
})

queryClient.getQueryCache().subscribe((event) => {
  if (event.type === 'added') queryEpochs.set(event.query, currentSession().epoch)
  if (event.type === 'removed') useQueryErrors.getState().resolve(event.query.queryHash)
})

useAuth.subscribe((state, previous) => {
  if (state.epoch === previous.epoch) return
  const sameSession = state.status === 'authenticated'
    && previous.status === 'authenticated'
    && state.ownerId !== null
    && state.ownerId === previous.ownerId
    && state.consoleSessionId !== null
    && state.consoleSessionId === previous.consoleSessionId
  // 会话变化时清除全部私有缓存；同一会话内仅切换空间时保留账号级 spaces 列表缓存，避免切空间闪白加载。
  const staleQueries = {
    predicate: (query: Query) => {
      if (query.queryKey[0] === 'health') return false
      if (
        sameSession
        && query.queryKey[0] === 'spaces'
        && query.queryKey[1] === state.ownerId
        && query.queryKey[2] === state.consoleSessionId
      ) {
        return false
      }
      return true
    },
  }
  void queryClient.cancelQueries(staleQueries)
  queryClient.removeQueries(staleQueries)
  useQueryErrors.getState().clear()
})

// 跟随 Vite base 配置计算路由前缀；根路径 '/' 规范化为空字符串。
const basename = import.meta.env.BASE_URL.replace(/\/$/, '')

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter basename={basename}>
        <App />
      </BrowserRouter>
    </QueryClientProvider>
  </StrictMode>,
)
