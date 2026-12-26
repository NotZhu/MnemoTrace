import { useLayoutEffect, useRef, type CSSProperties, type MouseEvent } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'

import { copy as t } from '../lib/copy'
import type { Copy } from '../lib/copy'
import { BrandLogo } from './BrandLogo'
import { cx } from './ui'

const SIDEBAR_COLLAPSED_KEY = 'mnemotrace.console.sidebarCollapsed'

export function readSidebarCollapsed(): boolean {
  try {
    return typeof window !== 'undefined' && window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === '1'
  } catch {
    return false
  }
}

export function writeSidebarCollapsed(collapsed: boolean): void {
  try {
    if (typeof window !== 'undefined') {
      window.localStorage.setItem(SIDEBAR_COLLAPSED_KEY, collapsed ? '1' : '0')
    }
  } catch { /* 存储不可用时保留本次会话状态。 */ }
}

type NavIconKey = 'dashboard' | 'facts' | 'timeline' | 'ask' | 'profile' | 'graph' | 'spaceSettings'

const NAV: Array<{ to: string; key: NavIconKey & keyof Copy['nav'] }> = [
  { to: '/dashboard', key: 'dashboard' },
  { to: '/facts', key: 'facts' },
  { to: '/timeline', key: 'timeline' },
  { to: '/ask', key: 'ask' },
  { to: '/profile', key: 'profile' },
  { to: '/graph', key: 'graph' },
  { to: '/settings', key: 'spaceSettings' },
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
        <div className="relative flex h-[var(--topbar-height)] shrink-0 items-center justify-between px-4">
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
                <BrandLogo className="h-6 w-6" />
              </span>
              {showExpandToggle && (
                <span aria-hidden="true" className="pointer-events-none invisible absolute inset-0 grid place-items-center text-foreground peer-hover:visible peer-focus-visible:visible">
                  <SidebarToggleIcon collapsed showArrow />
                </span>
              )}
            </div>
            <span
              className={cx(
                'brand-wordmark-en translate-x-[3px] translate-y-[1px] whitespace-nowrap transition-opacity duration-200',
                collapsed ? 'lg:pointer-events-none lg:w-0 lg:overflow-hidden lg:opacity-0' : 'opacity-100',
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
                  'sidebar-nav-item sidebar-nav-tip flex h-10 w-full items-center gap-3 overflow-hidden rounded-[13px] px-[11px] text-left text-sm font-medium transition-colors',
                  collapsed && 'lg:overflow-visible',
                  isActive
                    ? 'nav-selected'
                    : 'text-ghost hover:bg-ink-700 hover:text-foreground',
                )}
              >
                <SidebarNavIcon name={item.key} />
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

function SidebarNavIcon({ name }: { name: NavIconKey }) {
  const baseProps = {
    viewBox: '0 0 24 24',
    fill: 'none',
    stroke: 'currentColor',
    strokeWidth: 2,
    strokeLinecap: 'round' as const,
    strokeLinejoin: 'round' as const,
    'aria-hidden': true,
  }

  switch (name) {
    case 'dashboard':
      return (
        <svg {...baseProps} className="sidebar-nav-icon nav-ic-dash h-[18px] w-[18px] shrink-0 overflow-visible">
          <rect width="7" height="9" x="3" y="3" rx="1" style={{ '--nav-delay': '0ms' } as CSSProperties} />
          <rect width="7" height="5" x="14" y="3" rx="1" style={{ '--nav-delay': '55ms' } as CSSProperties} />
          <rect width="7" height="9" x="14" y="12" rx="1" style={{ '--nav-delay': '110ms' } as CSSProperties} />
          <rect width="7" height="5" x="3" y="16" rx="1" style={{ '--nav-delay': '165ms' } as CSSProperties} />
        </svg>
      )
    case 'facts':
      return (
        <svg {...baseProps} className="sidebar-nav-icon nav-ic-db h-[18px] w-[18px] shrink-0 overflow-visible">
          <ellipse cx="12" cy="5" rx="9" ry="3" />
          <path d="M3 5V19A9 3 0 0 0 21 19V5" />
          <path d="M3 12A9 3 0 0 0 21 12" />
        </svg>
      )
    case 'timeline':
      return (
        <svg {...baseProps} className="sidebar-nav-icon nav-ic-clock h-[18px] w-[18px] shrink-0 overflow-visible">
          <circle cx="12" cy="12" r="10" />
          <polyline className="nav-clock-hand" points="12 6 12 12 16 14" />
        </svg>
      )
    case 'ask':
      return (
        <svg {...baseProps} className="sidebar-nav-icon nav-ic-search h-[18px] w-[18px] shrink-0 overflow-visible">
          <circle cx="11" cy="11" r="8" />
          <path d="m21 21-4.3-4.3" />
        </svg>
      )
    case 'profile':
      return (
        <svg {...baseProps} className="sidebar-nav-icon nav-ic-user h-[18px] w-[18px] shrink-0 overflow-visible">
          <circle className="nav-user-head" cx="12" cy="8" r="5" />
          <path d="M20 21a8 8 0 0 0-16 0" />
        </svg>
      )
    case 'graph':
      return (
        <svg {...baseProps} className="sidebar-nav-icon nav-ic-graph h-[18px] w-[18px] shrink-0 overflow-visible">
          <line x1="8.59" x2="15.42" y1="13.51" y2="17.49" />
          <line x1="15.41" x2="8.59" y1="6.51" y2="10.49" />
          <circle cx="6" cy="12" r="3" style={{ '--nav-delay': '0ms' } as CSSProperties} />
          <circle cx="18" cy="5" r="3" style={{ '--nav-delay': '80ms' } as CSSProperties} />
          <circle cx="18" cy="19" r="3" style={{ '--nav-delay': '160ms' } as CSSProperties} />
        </svg>
      )
    case 'spaceSettings':
      return (
        <svg {...baseProps} className="sidebar-nav-icon nav-ic-sliders h-[18px] w-[18px] shrink-0 overflow-visible">
          <line x1="21" x2="3" y1="4" y2="4" />
          <line className="nav-sl-1" x1="14" x2="14" y1="2" y2="6" />
          <line x1="21" x2="3" y1="12" y2="12" />
          <line className="nav-sl-2" x1="8" x2="8" y1="10" y2="14" />
          <line x1="21" x2="3" y1="20" y2="20" />
          <line className="nav-sl-3" x1="16" x2="16" y1="18" y2="22" />
        </svg>
      )
  }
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
