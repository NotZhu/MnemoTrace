import { useEffect } from 'react'
import { Navigate, Route, Routes } from 'react-router-dom'

import Layout from './components/Layout'
import { Sidebar } from './components/Sidebar'
import { Button, Spinner } from './components/ui'
import { restoreConsoleSession } from './lib/api'
import { useAuth } from './store/auth'
import { copy as t } from './lib/copy'
import Login from './pages/Login'
import Dashboard from './pages/Dashboard'
import Conversations from './pages/Conversations'
import Facts from './pages/Facts'
import TimelinePage from './pages/TimelinePage'
import Ask from './pages/Ask'
import Operations from './pages/Operations'
import Profile from './pages/Profile'
import GraphPage from './pages/GraphPage'
import SpaceSettings from './pages/SpaceSettings'

export default function App() {
  const status = useAuth((s) => s.status)
  const epoch = useAuth((s) => s.epoch)

  // 文档语言固定为中文，旧的语言偏好不参与界面渲染。
  useEffect(() => {
    document.documentElement.lang = 'zh-CN'
    document.title = t.meta.title
    if (useAuth.getState().status === 'checking') void restoreConsoleSession()
  }, [])

  if (status === 'checking') {
    const isLoginPath = typeof window !== 'undefined' && window.location?.pathname === '/login'
    if (isLoginPath) {
      return (
        <main className="grid min-h-screen place-items-center px-4">
          <Spinner />
        </main>
      )
    }
    return (
      <div className="min-h-screen">
        <Sidebar open={false} onClose={() => {}} />
        <div className="flex min-h-screen flex-col lg:pl-64">
          <header className="sticky top-0 z-20 border-b border-line bg-ink">
            <div className="mx-auto flex h-[72px] max-w-[1600px] items-center px-4 sm:px-6 lg:px-8" />
          </header>
          <main className="mx-auto flex w-full max-w-[1600px] flex-1 flex-col px-4 py-6 sm:px-6 sm:py-8 lg:px-8">
            <Spinner fullArea />
          </main>
        </div>
      </div>
    )
  }

  if (status === 'unavailable') {
    return (
      <main className="grid min-h-screen place-items-center px-4">
        <div className="space-y-4 text-center">
          <p role="alert">暂时无法确认登录状态，请重试。</p>
          <Button onClick={() => void restoreConsoleSession()}>重试</Button>
        </div>
      </main>
    )
  }

  if (status === 'anonymous') {
    return (
      <Routes>
        <Route path="/login" element={<Login />} />
        <Route path="*" element={<Navigate to="/login" replace />} />
      </Routes>
    )
  }

  return (
    <Routes>
      <Route element={<Layout key={epoch} />}>
        <Route path="dashboard" element={<Dashboard />} />
        <Route path="conversations" element={<Conversations />} />
        <Route path="facts" element={<Facts />} />
        <Route path="timeline" element={<TimelinePage />} />
        <Route path="ask" element={<Ask />} />
        <Route path="operations" element={<Operations />} />
        <Route path="profile" element={<Profile />} />
        <Route path="graph" element={<GraphPage />} />
        <Route path="settings" element={<SpaceSettings />} />
      </Route>
      <Route path="/login" element={<Navigate to="/dashboard" replace />} />
      <Route path="*" element={<Navigate to="/dashboard" replace />} />
    </Routes>
  )
}
