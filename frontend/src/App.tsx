import { useEffect } from 'react'
import { Navigate, Route, Routes } from 'react-router-dom'

import Layout from './components/Layout'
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
  const apiKey = useAuth((s) => s.apiKey)
  const epoch = useAuth((s) => s.epoch)

  // 文档语言固定为中文，旧的语言偏好不参与界面渲染。
  useEffect(() => {
    document.documentElement.lang = 'zh-CN'
    document.title = t.meta.title
  }, [])

  if (!apiKey) {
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
