import { LogOut, Menu } from 'lucide-react'
import { useRef, useState } from 'react'

import { useSpaces } from '../hooks/queries'
import { useAuth } from '../store/auth'
import { copy as t } from '../lib/copy'
import { api } from '../lib/api'

import { ThemeToggle } from './ThemeToggle'

export function Topbar({ onMenu }: { onMenu: () => void }) {
  const spaceId = useAuth((s) => s.spaceId)
  const logoutPending = useRef(false)
  const [isLoggingOut, setIsLoggingOut] = useState(false)
  const [logoutFailed, setLogoutFailed] = useState(false)
  const spaces = useSpaces()
  const currentSpace = spaceId ? spaces.data?.find((space) => space.space_id === spaceId) : undefined
  const logout = async () => {
    if (logoutPending.current) return
    logoutPending.current = true
    setIsLoggingOut(true)
    setLogoutFailed(false)
    try {
      await api.logoutConsoleSession()
    } catch {
      setLogoutFailed(true)
    } finally {
      logoutPending.current = false
      setIsLoggingOut(false)
    }
  }

  return (
    <header className="sticky top-0 z-20 border-b border-line bg-ink">
      <div className="mx-auto flex h-[72px] max-w-[1600px] items-center gap-3 px-4 sm:px-6 lg:px-8">
        <button onClick={onMenu} aria-label="打开导航" className="rounded-lg p-2 text-ghost hover:text-slate-100 lg:hidden">
          <Menu className="h-5 w-5" />
        </button>

        {currentSpace && (
          <span className="min-w-0 truncate text-base font-medium text-foreground" title={currentSpace.name}>
            {currentSpace.name}
          </span>
        )}
        <div className="flex-1" />

        <ThemeToggle />

        {logoutFailed && <p role="alert" className="text-xs text-brand-rose">暂时无法确认退出，请重试。</p>}
        <button
          onClick={logout}
          disabled={isLoggingOut}
          className="flex items-center gap-1.5 rounded-xl border border-line bg-ink-800 px-3 py-2 text-sm text-ghost transition hover:border-brand-rose/40 hover:text-brand-rose"
          title={t.topbar.logoutTitle}
        >
          <LogOut className="h-4 w-4" />
          <span className="hidden sm:inline">{isLoggingOut ? '正在退出…' : t.topbar.logout}</span>
        </button>
      </div>
    </header>
  )
}
