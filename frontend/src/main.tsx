import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryCache, QueryClient, QueryClientProvider, type Query } from '@tanstack/react-query'
import { BrowserRouter } from 'react-router-dom'

import App from './App'
import { copy as t } from './lib/copy'
import { currentSession, useAuth } from './store/auth'
import { StaleSessionError, MemoryRevisionChangedError } from './lib/api'
import { useQueryErrors } from './store/queryErrors'
import './index.css'

type QueryIdentity = Pick<Query, 'queryKey' | 'queryHash'>
const queryEpochs = new WeakMap<QueryIdentity, number>()

function isCurrentQuery(query: QueryIdentity) {
  const { consoleSessionId, spaceId, epoch } = currentSession()
  return consoleSessionId !== null && (query.queryKey[0] === 'spaces' || query.queryKey[1] === spaceId)
    && queryEpochs.get(query) === epoch
    && queryClient.getQueryCache().get(query.queryHash) === query
}

const queryClient = new QueryClient({
  queryCache: new QueryCache({
    onError: (error, query) => {
      if (error instanceof StaleSessionError || !isCurrentQuery(query)) return
      if (error instanceof MemoryRevisionChangedError) {
        useQueryErrors.getState().resolve(query.queryHash)
        return
      }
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
  // 会话或空间变化时移除旧周期的查询、缓存与重试入口。
  const privateQueries = { predicate: (query: Query) => query.queryKey[0] !== 'health' }
  void queryClient.cancelQueries(privateQueries)
  queryClient.removeQueries(privateQueries)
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
