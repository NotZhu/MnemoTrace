import { useLayoutEffect, useRef, type MouseEvent } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import {
  BrainCircuit,
  Clock,
  Database,
  LayoutDashboard,
  MessagesSquare,
  Search,
  Share2,
  SlidersHorizontal,
  UserRound,
} from 'lucide-react'

import { copy as t } from '../lib/copy'
import type { Copy } from '../lib/copy'
import { cx } from './ui'

const NAV: Array<{ to: string; key: keyof Copy['nav']; icon: typeof LayoutDashboard }> = [
  { to: '/dashboard', key: 'dashboard', icon: LayoutDashboard },
  { to: '/conversations', key: 'conversations', icon: MessagesSquare },
  { to: '/facts', key: 'facts', icon: Database },
  { to: '/timeline', key: 'timeline', icon: Clock },
  { to: '/ask', key: 'ask', icon: Search },
  { to: '/profile', key: 'profile', icon: UserRound },
  { to: '/graph', key: 'graph', icon: Share2 },
  { to: '/settings', key: 'spaceSettings', icon: SlidersHorizontal },
]

export function Sidebar({
  open,
  onClose,
  collapsed = false,
  onToggleCollapse,
}: {
  open: boolean
  onClose: () => void
  collapsed?: boolean
  onToggleCollapse?: () => void
}) {
  const sidebar = useRef<HTMLElement>(null)
  const closeButton = useRef<HTMLButtonElement>(null)
  const desktopToggle = useRef<HTMLButtonElement>(null)
  const restoreToggleFocus = useRef(false)
  const { pathname } = useLocation()
  const navigate = useNavigate()
  const showExpandToggle = collapsed && onToggleCollapse !== undefined

  const toggleCollapse = (event: MouseEvent<HTMLButtonElement>) => {
    restoreToggleFocus.current = document.activeElement === event.currentTarget
    onToggleCollapse?.()
  }

  useLayoutEffect(() => {
    if (!restoreToggleFocus.current) return
    restoreToggleFocus.current = false
    desktopToggle.current?.focus({ preventScroll: true })
  }, [collapsed])

  useLayoutEffect(() => {
    const panel = sidebar.current
    if (!panel) return
    const desktop = window.matchMedia('(min-width: 1024px)')
    const syncAvailability = () => {
      panel.inert = !desktop.matches && !open
    }
    syncAvailability()
    if (open && !desktop.matches) closeButton.current?.focus()
    desktop.addEventListener('change', syncAvailability)
    return () => desktop.removeEventListener('change', syncAvailability)
  }, [open])

  return (
    <>
      {open && <div className="fixed inset-0 z-30 bg-black/50 backdrop-blur-sm lg:hidden" onClick={onClose} />}
      <aside
        ref={sidebar}
        id="console-sidebar"
        onKeyDown={(event) => {
          if (open && event.key === 'Escape') {
            event.preventDefault()
            onClose()
          }
        }}
        className={cx(
          'fixed inset-y-0 left-0 z-40 flex w-72 flex-col overflow-hidden border-r border-line bg-ink-800 transition-[transform,width] duration-300 ease-[cubic-bezier(0.22,1,0.36,1)] will-change-[transform,width] lg:translate-x-0',
          collapsed && 'lg:w-[72px] lg:overflow-visible',
          open ? 'translate-x-0' : '-translate-x-full',
        )}
      >
        <div className="relative flex h-[72px] shrink-0 items-center justify-between px-4">
          <div className="flex min-w-0 items-center gap-2.5">
            <div className="relative grid h-10 w-10 shrink-0 place-items-center rounded-[13px] border border-control-line bg-icon-surface text-brand-cyan">
              {showExpandToggle && (
                <button
                  ref={desktopToggle}
                  type="button"
                  onClick={toggleCollapse}
                  aria-label={t.nav.expandSidebar}
                  aria-expanded={false}
                  aria-controls="console-sidebar"
                  data-tooltip={t.nav.expandSidebar}
                  data-tooltip-side="right"
                  className="sidebar-nav-tip peer absolute -inset-px z-10 hidden rounded-[13px] focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan lg:block"
                />
              )}
              <span aria-hidden="true" className="pointer-events-none peer-hover:invisible peer-focus-visible:invisible">
                <BrainCircuit className="h-6 w-6" strokeWidth={1.5} />
              </span>
              {showExpandToggle && (
                <span aria-hidden="true" className="pointer-events-none invisible absolute inset-0 grid place-items-center text-foreground peer-hover:visible peer-focus-visible:visible">
                  <SidebarToggleIcon collapsed showArrow />
                </span>
              )}
            </div>
            <div
              className={cx(
                'flex translate-x-[3px] translate-y-[2px] flex-col gap-1 whitespace-nowrap transition-opacity duration-200',
                collapsed ? 'lg:pointer-events-none lg:w-0 lg:overflow-hidden lg:opacity-0' : 'opacity-100',
              )}
            >
              <span className="brand-wordmark-en">{t.meta.brand}</span>
              <span className="brand-wordmark-zh">{t.meta.brandZh}</span>
            </div>
          </div>

          <button
            ref={closeButton}
            type="button"
            onClick={onClose}
            aria-label={t.nav.collapseSidebar}
            className="group grid h-9 w-9 shrink-0 place-items-center rounded-xl text-ghost transition-colors hover:bg-ink-700 hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan lg:hidden"
          >
            <SidebarToggleIcon collapsed={false} />
          </button>

          {onToggleCollapse && !collapsed && (
            <button
              ref={desktopToggle}
              type="button"
              onClick={toggleCollapse}
              aria-label={t.nav.collapseSidebar}
              aria-expanded={true}
              aria-controls="console-sidebar"
              className="group absolute right-4 top-1/2 hidden h-9 w-9 -translate-y-1/2 place-items-center rounded-xl text-ghost transition-colors hover:bg-ink-700 hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan lg:grid"
            >
              <SidebarToggleIcon collapsed={false} />
            </button>
          )}
        </div>

        <nav className={cx('mt-3 flex-1 space-y-1 overflow-y-auto overflow-x-hidden px-4 pb-4', collapsed && 'lg:overflow-visible')}>
          {NAV.map((item) => {
            const isActive = pathname === item.to || pathname.startsWith(`${item.to}/`)
            return (
              <button
                key={item.to}
                type="button"
                data-nav-to={item.to}
                aria-current={isActive ? 'page' : undefined}
                aria-label={t.nav[item.key]}
                data-tooltip={collapsed ? t.nav[item.key] : undefined}
                data-tooltip-side={collapsed ? 'right' : undefined}
                onClick={() => {
                  navigate(item.to)
                  onClose()
                }}
                className={cx(
                  'sidebar-nav-tip flex h-10 w-full items-center gap-3 overflow-hidden rounded-[13px] px-[11px] text-left text-sm font-medium transition-colors',
                  collapsed && 'lg:overflow-visible',
                  isActive
                    ? 'nav-selected'
                    : 'text-ghost hover:bg-ink-700 hover:text-foreground',
                )}
              >
                <item.icon className="h-[18px] w-[18px] shrink-0" />
                <span
                  className={cx(
                    'whitespace-nowrap transition-opacity duration-200',
                    collapsed ? 'lg:pointer-events-none lg:w-0 lg:overflow-hidden lg:opacity-0' : 'opacity-100',
                  )}
                >
                  {t.nav[item.key]}
                </span>
              </button>
            )
          })}
        </nav>
      </aside>
    </>
  )
}

export function Brand() {
  return (
    <div className="flex items-center gap-2.5">
      <span className="grid h-10 w-10 shrink-0 place-items-center rounded-[13px] border border-control-line bg-icon-surface text-brand-cyan" aria-hidden="true">
        <BrainCircuit className="h-6 w-6" strokeWidth={1.5} />
      </span>
      <div className="text-base font-medium leading-none text-brand-cyan">{t.meta.brand}</div>
    </div>
  )
}

export function SidebarToggleIcon({ collapsed, showArrow = false }: { collapsed: boolean; showArrow?: boolean }) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.8}
      strokeLinecap="round"
      strokeLinejoin="round"
      className="h-[19px] w-[19px]"
      aria-hidden="true"
    >
      <rect x="3" y="3" width="18" height="18" rx="5.5" />
      <line x1="8" y1="8" x2="8" y2="16" />
      <path
        d={collapsed ? 'M12.5 9.2L15.3 12L12.5 14.8' : 'M15.2 9.2L12.4 12L15.2 14.8'}
        className={showArrow ? undefined : 'opacity-0 transition-opacity duration-150 group-hover:opacity-100 group-focus-visible:opacity-100'}
      />
    </svg>
  )
}
