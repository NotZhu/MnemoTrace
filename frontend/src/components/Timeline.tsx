import { useEffect, useMemo, useRef, useState } from 'react'

import type { FactItem, TimelineEntry } from '../lib/api'
import { copy as t } from '../lib/copy'
import type { FactValidity } from '../lib/factValidity'
import { formatDateTime, splitStamp } from '../lib/format'
import { cx } from './ui'

export interface TimelineItem {
  entry: TimelineEntry
  validity: FactValidity
}

interface ParsedStamp {
  full: string
  date: string
  year: string | null
  month: number | null
  day: string | null
  weekday: string | null
  hm: string
}

interface TimelineDayGroup {
  key: string
  date: string
  day: string | null
  weekday: string | null
  items: Array<TimelineItem & { stamp: ParsedStamp }>
}

interface TimelineMonthGroup {
  key: string
  year: string | null
  month: number | null
  showYear: boolean
  days: TimelineDayGroup[]
}

function factDateOnly(fact: FactItem): string {
  return splitStamp(formatDateTime(fact.valid_at ?? fact.created_at)).date
}

function parseStamp(iso: string | null | undefined): ParsedStamp {
  const full = formatDateTime(iso)
  const { date, time } = splitStamp(full)
  const match = /^(\d{4})[/-](\d{2})[/-](\d{2})$/.exec(date)
  const hm = /^\d{2}:\d{2}:\d{2}$/.test(time)
    ? (time === '00:00:00' ? '' : time.slice(0, 5))
    : time
  if (!match) {
    return { full, date, year: null, month: null, day: null, weekday: null, hm }
  }
  const year = match[1]
  const month = Number(match[2])
  const day = match[3]
  const weekday = t.timeline.weekdays[new Date(Number(year), month - 1, Number(day)).getDay()] ?? null
  return {
    full,
    date,
    year,
    month,
    day,
    weekday,
    hm,
  }
}

function groupByMonthAndDay(items: TimelineItem[]): TimelineMonthGroup[] {
  const groups: TimelineMonthGroup[] = []
  let lastYear: string | null = null

  for (const item of items) {
    const stamp = parseStamp(item.entry.fact.valid_at ?? item.entry.fact.created_at)
    const monthKey = stamp.year && stamp.month ? `${stamp.year}-${stamp.month}` : 'other'
    let monthGroup = groups[groups.length - 1]
    if (!monthGroup || monthGroup.key !== monthKey) {
      const showYear = Boolean(stamp.year && stamp.year !== lastYear)
      if (stamp.year) lastYear = stamp.year
      monthGroup = {
        key: monthKey,
        year: stamp.year,
        month: stamp.month,
        showYear,
        days: [],
      }
      groups.push(monthGroup)
    }

    const dayKey = stamp.date || item.entry.fact.fact_id
    let dayGroup = monthGroup.days[monthGroup.days.length - 1]
    if (!dayGroup || dayGroup.key !== dayKey) {
      dayGroup = {
        key: dayKey,
        date: stamp.date,
        day: stamp.day,
        weekday: stamp.weekday,
        items: [],
      }
      monthGroup.days.push(dayGroup)
    }
    dayGroup.items.push({ ...item, stamp })
  }

  return groups
}

function dotClass(validity: FactValidity): string {
  if (validity === 'current') return 'timeline-live-dot'
  if (validity === 'upcoming') return 'timeline-upcoming-dot'
  return 'timeline-old-dot'
}

const MONTH_ACTIVATION_TOP = 140
const SCROLL_TOP_TOLERANCE = 1
const MONTH_SCROLL_IDLE_MS = 150

function pageScrollLimit(): number {
  const page = document.scrollingElement
  return page ? Math.max(0, page.scrollHeight - page.clientHeight) : 0
}

export function Timeline({ items }: { items: TimelineItem[] }) {
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => new Set())
  const groups = useMemo(() => groupByMonthAndDay(items), [items])
  const navGroups = useMemo(() => groups.filter((group) => group.month !== null), [groups])
  const [activeMonthKey, setActiveMonthKey] = useState<string | null>(null)
  const sectionRefs = useRef<Map<string, HTMLElement>>(new Map())
  const monthScrollTarget = useRef<number | null>(null)

  const effectiveActiveKey =
    activeMonthKey && navGroups.some((group) => group.key === activeMonthKey)
      ? activeMonthKey
      : (navGroups[0]?.key ?? null)

  const toggle = (factId: string) => {
    setExpanded((previous) => {
      const next = new Set(previous)
      if (next.has(factId)) next.delete(factId)
      else next.add(factId)
      return next
    })
  }

  const jumpToMonth = (key: string) => {
    const section = sectionRefs.current.get(key)
    if (!section) return
    const margin = Number.parseFloat(window.getComputedStyle(section).scrollMarginTop) || 0
    const currentTop = window.scrollY
    const targetTop = Math.min(pageScrollLimit(), Math.max(0, currentTop + section.getBoundingClientRect().top - margin))
    monthScrollTarget.current = Math.abs(currentTop - targetTop) > SCROLL_TOP_TOLERANCE ? targetTop : null
    setActiveMonthKey(key)
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches
    window.scrollTo({ top: targetTop, behavior: reduced ? 'auto' : 'smooth' })
  }

  useEffect(() => {
    if (typeof window === 'undefined' || navGroups.length === 0) return
    let scrollIdleTimer: number | undefined
    const updateActive = () => {
      const limit = pageScrollLimit()
      if (limit > SCROLL_TOP_TOLERANCE && window.scrollY >= limit - SCROLL_TOP_TOLERANCE) {
        setActiveMonthKey(navGroups[navGroups.length - 1]!.key)
        return
      }
      let current = navGroups[0]!.key
      for (const group of navGroups) {
        const el = sectionRefs.current.get(group.key)
        if (!el) continue
        if (el.getBoundingClientRect().top > MONTH_ACTIVATION_TOP) break
        current = group.key
      }
      setActiveMonthKey(current)
    }
    const handleScroll = () => {
      window.clearTimeout(scrollIdleTimer)
      const target = monthScrollTarget.current
      if (target === null) {
        updateActive()
        return
      }
      if (Math.abs(window.scrollY - target) <= SCROLL_TOP_TOLERANCE) {
        monthScrollTarget.current = null
        return
      }
      // 平滑滚动若被用户打断，从停下的位置恢复导航高亮。
      scrollIdleTimer = window.setTimeout(() => {
        if (monthScrollTarget.current !== target) return
        monthScrollTarget.current = null
        updateActive()
      }, MONTH_SCROLL_IDLE_MS)
    }
    window.addEventListener('scroll', handleScroll, { passive: true })
    return () => {
      window.removeEventListener('scroll', handleScroll)
      window.clearTimeout(scrollIdleTimer)
      monthScrollTarget.current = null
    }
  }, [navGroups])

  return (
    <div className="timeline-layout">
      <div className="min-w-0 space-y-7">
        {groups.map((group) => (
          <section
            key={group.key}
            ref={(el) => {
              if (el) sectionRefs.current.set(group.key, el)
              else sectionRefs.current.delete(group.key)
            }}
            className="timeline-month-sec"
            aria-label={group.year && group.month ? `${group.year} 年 ${group.month} 月` : undefined}
          >
            {group.month !== null && (
              <div className="mb-3.5 flex items-center gap-3">
                <span className="shrink-0 text-[13px] font-semibold leading-none tabular-nums text-brand-cyan">
                  {group.month}月
                </span>
                <div aria-hidden="true" className="h-px min-w-0 flex-1 bg-line/60" />
                {group.showYear && group.year && (
                  <span className="shrink-0 text-[13.5px] font-medium leading-none tracking-tight tabular-nums text-brand-cyan">
                    {group.year}年
                  </span>
                )}
              </div>
            )}

            <div className="space-y-3">
              {group.days.map((dayGroup) => (
                <div key={dayGroup.key} className="timeline-day-row">
                  <div className="timeline-date-tile tabular-nums">
                    {dayGroup.day ? (
                      <>
                        {dayGroup.weekday && <span className="timeline-date-weekday">{dayGroup.weekday}</span>}
                        <strong className="timeline-date-num">{dayGroup.day}</strong>
                      </>
                    ) : (
                      <span className="timeline-date-fallback">{dayGroup.date}</span>
                    )}
                  </div>

                  <ul className="timeline-day-card">
                    {dayGroup.items.map(({ entry, validity, stamp }) => {
                      const { fact, superseded } = entry
                      const invalidAt = formatDateTime(fact.invalid_at)
                      const validityLabel = t.facts.validity[validity]
                      const isExpired = validity === 'expired'
                      const isOpen = expanded.has(fact.fact_id)
                      const hasHistory = superseded.length > 0

                      return (
                        <li key={fact.fact_id} className="timeline-day-item">
                          <span
                            role="img"
                            aria-label={validityLabel}
                            data-tooltip={isExpired && invalidAt ? `${validityLabel} · ${invalidAt}` : validityLabel}
                            className={cx(
                              'mt-[6px] h-[8.5px] w-[8.5px] shrink-0 rounded-full',
                              dotClass(validity),
                            )}
                          />

                          <div className="min-w-0 flex-1">
                            <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
                              <span
                                className={cx(
                                  'break-words text-[13.5px] leading-relaxed',
                                  isExpired ? 'text-ghost line-through opacity-75' : 'text-foreground',
                                )}
                                data-tooltip={isExpired && invalidAt ? `${validityLabel} · ${invalidAt}` : undefined}
                              >
                                {fact.text}
                              </span>
                              {hasHistory && (
                                <button
                                  type="button"
                                  aria-expanded={isOpen}
                                  onClick={() => toggle(fact.fact_id)}
                                  className="rounded-md px-1.5 py-0.5 text-[11.5px] text-ghost/80 transition hover:bg-selected hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
                                >
                                  {isOpen
                                    ? t.timeline.hideHistory(superseded.length)
                                    : t.timeline.showHistory(superseded.length)}
                                </button>
                              )}
                            </div>

                            {hasHistory && isOpen && (
                              <div className="timeline-diff mt-2 max-w-2xl overflow-hidden rounded-[10px] text-xs leading-relaxed">
                                {[...superseded].reverse().map((old) => (
                                  <div key={old.fact_id} className="timeline-diff-del flex items-baseline gap-2.5 px-3 py-1.5">
                                    <span aria-hidden="true" className="w-2.5 shrink-0 font-mono font-bold text-brand-rose">−</span>
                                    <span className="shrink-0 font-mono text-[11px] tabular-nums text-ghost/80">{factDateOnly(old)}</span>
                                    <span className="min-w-0 break-words">{old.text}</span>
                                  </div>
                                ))}
                                <div className="timeline-diff-add flex items-baseline gap-2.5 px-3 py-1.5">
                                  <span aria-hidden="true" className="w-2.5 shrink-0 font-mono font-bold text-brand-mint">+</span>
                                  <span className="shrink-0 font-mono text-[11px] tabular-nums text-ghost/80">{factDateOnly(fact)}</span>
                                  <span className="min-w-0 break-words">{fact.text}</span>
                                </div>
                              </div>
                            )}
                          </div>

                          <time
                            dateTime={fact.valid_at ?? fact.created_at ?? undefined}
                            data-tooltip={stamp.full || undefined}
                            data-tooltip-align="right"
                            className="mt-0.5 shrink-0 text-[11.5px] tabular-nums text-ghost/75"
                          >
                            {stamp.hm}
                          </time>
                        </li>
                      )
                    })}
                  </ul>
                </div>
              ))}
            </div>
          </section>
        ))}
      </div>

      {navGroups.length > 0 && (
        <aside className="timeline-rail-host">
          <nav className="timeline-tick-rail" aria-label={t.timeline.navLabel}>
            {navGroups.map((group) => {
              const isActive = effectiveActiveKey === group.key
              return (
                <div key={group.key} className="contents">
                  {group.showYear && group.year && (
                    <div className="timeline-tick-year tabular-nums">{group.year}</div>
                  )}
                  <button
                    type="button"
                    className="timeline-tick-btn tabular-nums"
                    data-active={isActive ? 'true' : 'false'}
                    aria-current={isActive ? 'true' : undefined}
                    onClick={() => jumpToMonth(group.key)}
                  >
                    <span className="timeline-tick-label">{group.month}月</span>
                    <span className="timeline-tick-bar" aria-hidden="true" />
                  </button>
                </div>
              )
            })}
          </nav>
        </aside>
      )}
    </div>
  )
}
