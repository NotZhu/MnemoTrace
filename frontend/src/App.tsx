import { useEffect } from 'react'
import { Navigate, Route, Routes } from 'react-router-dom'

import Layout from './components/Layout'
import { Button } from './components/ui'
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

  if (status === 'checking' || status === 'unavailable') {
    return (
      <main className="grid min-h-screen place-items-center px-4">
        {status === 'checking' ? (
          <p role="status" className="text-sm text-ghost">正在检查登录状态…</p>
        ) : (
          <div className="space-y-4 text-center">
            <p role="alert">暂时无法确认登录状态，请重试。</p>
            <Button onClick={() => void restoreConsoleSession()}>重试</Button>
          </div>
        )}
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
