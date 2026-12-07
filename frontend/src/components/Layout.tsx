import { useRef, useState, type MouseEvent } from 'react'
import { Outlet, useMatch } from 'react-router-dom'

import { GlobalErrorBanner } from './GlobalErrorBanner'
import { Sidebar } from './Sidebar'
import { Topbar } from './Topbar'
import { Toaster } from './Toast'

export default function Layout() {
  const [navOpen, setNavOpen] = useState(false)
  const [navCollapsed, setNavCollapsed] = useState(false)
  const navTrigger = useRef<HTMLButtonElement | null>(null)
  const isGraphPage = Boolean(useMatch('/graph'))
  const isAskPage = Boolean(useMatch('/ask'))
  const showGlobalError = isAskPage

  const openNavigation = (event: MouseEvent<HTMLButtonElement>) => {
    navTrigger.current = event.currentTarget
    setNavOpen(true)
  }
  const closeNavigation = () => {
    if (!navOpen) return
    setNavOpen(false)
    navTrigger.current?.focus()
  }

  return (
    <div className={isGraphPage ? 'h-dvh overflow-hidden' : 'min-h-screen'}>
      <Sidebar
        open={navOpen}
        onClose={closeNavigation}
        collapsed={navCollapsed}
        onToggleCollapse={() => setNavCollapsed((value) => !value)}
      />
      <div className={`${navCollapsed ? 'lg:pl-[72px]' : 'lg:pl-72'} transition-[padding] duration-300 ease-[cubic-bezier(0.22,1,0.36,1)] ${isGraphPage ? 'flex h-full min-h-0 flex-col' : 'flex min-h-screen flex-col'}`}>
        <Topbar navOpen={navOpen} onMenu={openNavigation} />
        <main className={`mx-auto max-w-[1600px] px-4 py-6 sm:px-6 sm:py-8 lg:px-8 ${isGraphPage ? 'min-h-0 w-full flex-1' : 'flex w-full flex-1 flex-col'}`}>
          {showGlobalError && <GlobalErrorBanner />}
          {/* 保留页面的独立错误与草稿；顶部提示不替代卡片内的失败反馈。 */}
          <Outlet />
        </main>
      </div>
      <Toaster />
    </div>
  )
}
