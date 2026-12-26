import { Calendar, List, LogOut } from 'lucide-react'
import { useRef, useState, type MouseEventHandler } from 'react'
import { useLocation } from 'react-router-dom'

import { copy as t } from '../lib/copy'
import { api } from '../lib/api'
import { useTimelineView } from '../store/timelineView'

import { SidebarToggleIcon } from './Sidebar'
import { ThemeToggle } from './ThemeToggle'

const ROUTE_TITLES: Record<string, string> = {
  '/dashboard': t.nav.dashboard,
  '/facts': t.nav.facts,
  '/timeline': t.nav.timeline,
  '/ask': t.nav.ask,
  '/profile': t.nav.profile,
  '/graph': t.nav.graph,
  '/settings': t.nav.spaceSettings,
}

export function Topbar({ navOpen, onMenu }: { navOpen: boolean; onMenu: MouseEventHandler<HTMLButtonElement> }) {
  const { pathname } = useLocation()
  const pageTitle = ROUTE_TITLES[pathname] ?? ''
  const isTimelinePage = pathname === '/timeline'
  const timelineMode = useTimelineView((s) => s.mode)
  const toggleTimelineMode = useTimelineView((s) => s.toggleMode)
  const logoutPending = useRef(false)
  const [isLoggingOut, setIsLoggingOut] = useState(false)
  const [logoutFailed, setLogoutFailed] = useState(false)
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
    <header className="z-20 shrink-0 border-b border-line bg-ink">
      <div className="mx-auto flex h-[var(--topbar-height)] max-w-[1600px] items-center gap-3 px-4 sm:px-6 lg:px-8">
        <button
          type="button"
          onClick={onMenu}
          aria-label={t.topbar.openNav}
          aria-expanded={navOpen}
          aria-controls="console-sidebar"
          className="group grid h-9 w-9 shrink-0 place-items-center rounded-xl text-ghost transition hover:bg-ink-700 hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan lg:hidden"
        >
          <SidebarToggleIcon collapsed />
        </button>

        {pageTitle && (
          <span className="truncate text-[17px] font-semibold tracking-[-0.02em] text-foreground">
            {pageTitle}
          </span>
        )}

        {isTimelinePage && (
          <button
            type="button"
            className="timeline-topbar-switch"
            data-mode={timelineMode}
            aria-label={timelineMode === 'calendar' ? t.timeline.switchToList : t.timeline.switchToCalendar}
            onClick={toggleTimelineMode}
          >
            <span className="timeline-switch-ic timeline-switch-ic-list" aria-hidden="true">
              <List className="h-[15px] w-[15px]" />
            </span>
            <span className="timeline-switch-ic timeline-switch-ic-cal" aria-hidden="true">
              <Calendar className="h-[15px] w-[15px]" />
            </span>
          </button>
        )}

        <div className="flex-1" />

        <ThemeToggle />

        {logoutFailed && <p role="alert" className="text-xs text-brand-rose">{t.topbar.logoutFailed}</p>}
        <button
          type="button"
          onClick={logout}
          disabled={isLoggingOut}
          className="flex items-center gap-1.5 rounded-xl border border-line bg-ink-800 px-3 py-2 text-sm text-ghost transition hover:border-brand-rose/40 hover:text-brand-rose"
        >
          <LogOut aria-hidden="true" className="h-4 w-4" />
          <span className="sr-only sm:not-sr-only">{isLoggingOut ? t.topbar.loggingOut : t.topbar.logout}</span>
        </button>
      </div>
    </header>
  )
}
