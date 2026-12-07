import { useLayoutEffect, useRef } from 'react'
import { NavLink } from 'react-router-dom'
import {
  BrainCircuit,
  Clock,
  Database,
  LayoutDashboard,
  ListTodo,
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
  { to: '/operations', key: 'operations', icon: ListTodo },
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
          collapsed && 'lg:w-[72px]',
          open ? 'translate-x-0' : '-translate-x-full',
        )}
      >
        <div className="relative flex h-[88px] shrink-0 items-center justify-between px-4">
          <div className="flex min-w-0 items-center gap-2.5">
            <span
              aria-hidden="true"
              className={cx(
                'grid h-10 w-10 shrink-0 place-items-center rounded-[13px] border border-control-line bg-icon-surface text-brand-cyan',
                collapsed && 'lg:invisible',
              )}
            >
              <BrainCircuit className="h-6 w-6" strokeWidth={1.5} />
            </span>
            <span
              className={cx(
                'whitespace-nowrap text-base font-medium leading-none text-brand-cyan transition-opacity duration-200',
                collapsed ? 'lg:pointer-events-none lg:opacity-0' : 'opacity-100',
              )}
            >
              {t.meta.brand}
            </span>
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

          {onToggleCollapse && (
            <button
              type="button"
              onClick={onToggleCollapse}
              aria-label={collapsed ? t.nav.expandSidebar : t.nav.collapseSidebar}
              aria-expanded={!collapsed}
              className={cx(
                'group absolute top-1/2 hidden -translate-y-1/2 place-items-center transition-colors hover:bg-ink-700 focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan lg:grid',
                collapsed
                  ? 'left-4 h-10 w-10 rounded-[13px] border border-control-line bg-icon-surface text-brand-cyan hover:border-brand-cyan/60'
                  : 'right-4 h-9 w-9 rounded-xl text-ghost hover:text-foreground',
              )}
            >
              {collapsed ? (
                <>
                  <BrainCircuit aria-hidden="true" className="h-6 w-6 transition-opacity duration-200 group-hover:opacity-0 group-focus-visible:opacity-0" strokeWidth={1.5} />
                  <span className="pointer-events-none absolute inset-0 grid place-items-center text-foreground opacity-0 transition-opacity duration-200 group-hover:opacity-100 group-focus-visible:opacity-100">
                    <SidebarToggleIcon collapsed showArrow />
                  </span>
                </>
              ) : <SidebarToggleIcon collapsed={false} />}
            </button>
          )}
        </div>

        <nav className="mt-2 flex-1 space-y-1 overflow-y-auto overflow-x-hidden px-4 pb-4">
          {NAV.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              onClick={onClose}
              aria-label={t.nav[item.key]}
              className={({ isActive }) =>
                cx(
                  'flex h-10 items-center gap-3 overflow-hidden rounded-[13px] px-[11px] text-sm font-medium transition-colors',
                  isActive
                    ? 'nav-selected'
                    : 'text-ghost hover:bg-ink-700 hover:text-foreground',
                )
              }
            >
              <item.icon className="h-[18px] w-[18px] shrink-0" />
              <span
                className={cx(
                  'whitespace-nowrap transition-opacity duration-200',
                  collapsed ? 'lg:opacity-0' : 'opacity-100',
                )}
              >
                {t.nav[item.key]}
              </span>
            </NavLink>
          ))}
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
        className={cx(
          'transition-opacity duration-150',
          showArrow ? 'opacity-100' : 'opacity-0 group-hover:opacity-100 group-focus-visible:opacity-100',
        )}
      />
    </svg>
  )
}
