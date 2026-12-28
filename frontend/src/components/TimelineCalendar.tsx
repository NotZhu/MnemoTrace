import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { ChevronDown, ChevronLeft, ChevronRight, X } from 'lucide-react'

import type { FactItem } from '../lib/api'
import { copy as t } from '../lib/copy'
import { formatDateTime, splitStamp } from '../lib/format'
import type { TimelineItem } from './Timeline'
import { cx } from './ui'

interface ParsedDayItem extends TimelineItem {
  day: number
  hm: string
  full: string
}

function factDateOnly(fact: FactItem): string {
  return splitStamp(formatDateTime(fact.valid_at?.value ?? fact.created_at)).date
}

function monthKeyOf(year: number, month: number): string {
  return `${year}-${String(month).padStart(2, '0')}`
}

function parseMonthKey(key: string): { year: number; month: number } | null {
  const match = /^(\d{4})-(\d{2})$/.exec(key)
  if (!match) return null
  return { year: Number(match[1]), month: Number(match[2]) }
}

function parseItemTime(iso: string | null | undefined): {
  year: number
  month: number
  day: number
  hm: string
  full: string
} | null {
  const full = formatDateTime(iso)
  const { date, time } = splitStamp(full)
  const match = /^(\d{4})[/-](\d{2})[/-](\d{2})$/.exec(date)
  if (!match) return null
  const hm = /^\d{2}:\d{2}:\d{2}$/.test(time)
    ? (time === '00:00:00' ? '' : time.slice(0, 5))
    : time
  return {
    year: Number(match[1]),
    month: Number(match[2]),
    day: Number(match[3]),
    hm,
    full,
  }
}

export function TimelineCalendar({
  year,
  month,
  items,
  allMonths,
  isFetchingMonth,
  isMonthReady,
  onChangeMonth,
}: {
  year: number
  month: number
  items: TimelineItem[]
  allMonths: readonly string[]
  isFetchingMonth: boolean
  isMonthReady: boolean
  onChangeMonth: (year: number, month: number) => void
}) {
  const [ymMenuOpen, setYmMenuOpen] = useState(false)
  const [popoverYear, setPopoverYear] = useState(year)
  const [activeDay, setActiveDay] = useState<number | null>(null)
  const [daySceneOpen, setDaySceneOpen] = useState(false)
  const [pendingJump, setPendingJump] = useState<'earliest' | 'latest' | null>(null)
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => new Set())
  const ymMenuRef = useRef<HTMLDivElement | null>(null)
  const monthSceneRef = useRef<HTMLDivElement>(null)
  const daySceneRef = useRef<HTMLDivElement>(null)
  const monthPickerRef = useRef<HTMLButtonElement>(null)
  const activeDateRef = useRef<HTMLButtonElement>(null)
  const backButtonRef = useRef<HTMLButtonElement>(null)
  const wasDayOpen = useRef(false)

  useLayoutEffect(() => {
    const monthScene = monthSceneRef.current
    const dayScene = daySceneRef.current
    if (!monthScene || !dayScene) return
    monthScene.inert = daySceneOpen
    dayScene.inert = !daySceneOpen

    // 只在视图切换时移动焦点，首次渲染和切换相邻日期时保留当前焦点。
    if (wasDayOpen.current === daySceneOpen) return
    wasDayOpen.current = daySceneOpen
    const target = daySceneOpen ? backButtonRef.current : activeDateRef.current ?? monthPickerRef.current
    target?.focus({ preventScroll: true })
  }, [daySceneOpen])

  // 按时间升序排列全量有记忆月份，便于跨月/跨年连续跳转。
  const sortedMonthsAsc = useMemo(() => {
    const unique = new Set<string>()
    for (const key of allMonths) {
      if (parseMonthKey(key)) unique.add(key)
    }
    return [...unique].sort((a, b) => a.localeCompare(b))
  }, [allMonths])

  const activeMonthSet = useMemo(() => new Set(sortedMonthsAsc), [sortedMonthsAsc])

  // 仅列有记忆的年份（降序，与总览页一致）。
  const activeYears = useMemo(() => {
    const years = new Set<number>()
    for (const key of sortedMonthsAsc) {
      const parsed = parseMonthKey(key)
      if (parsed) years.add(parsed.year)
    }
    if (years.size === 0) years.add(year)
    return [...years].sort((a, b) => b - a)
  }, [sortedMonthsAsc, year])

  // 将当前月事实按日聚合。
  const dayMap = useMemo(() => {
    const map = new Map<number, ParsedDayItem[]>()
    for (const item of items) {
      const parsed = parseItemTime(item.entry.fact.valid_at?.value ?? item.entry.fact.created_at)
      if (!parsed || parsed.year !== year || parsed.month !== month) continue
      const list = map.get(parsed.day) ?? []
      list.push({ ...item, day: parsed.day, hm: parsed.hm, full: parsed.full })
      map.set(parsed.day, list)
    }
    return map
  }, [items, year, month])

  const activeDaysInMonth = useMemo(
    () => [...dayMap.keys()].sort((a, b) => a - b),
    [dayMap],
  )

  const currentMonthKey = monthKeyOf(year, month)
  const prevActiveMonth = useMemo(() => {
    for (let i = sortedMonthsAsc.length - 1; i >= 0; i--) {
      if (sortedMonthsAsc[i] < currentMonthKey) return parseMonthKey(sortedMonthsAsc[i])
    }
    return null
  }, [sortedMonthsAsc, currentMonthKey])

  const nextActiveMonth = useMemo(() => {
    for (let i = 0; i < sortedMonthsAsc.length; i++) {
      if (sortedMonthsAsc[i] > currentMonthKey) return parseMonthKey(sortedMonthsAsc[i])
    }
    return null
  }, [sortedMonthsAsc, currentMonthKey])

  // 跨月跳转在目标月成功加载后完成，失败时保留方向供重试。
  useEffect(() => {
    if (!pendingJump || !isMonthReady) return
    setPendingJump(null)
    if (activeDaysInMonth.length === 0) {
      setDaySceneOpen(false)
      return
    }
    const targetDay = pendingJump === 'latest'
      ? activeDaysInMonth[activeDaysInMonth.length - 1]
      : activeDaysInMonth[0]
    setActiveDay(targetDay)
    setDaySceneOpen(true)
  }, [pendingJump, isMonthReady, activeDaysInMonth])

  // 点击外部关闭年月浮层。
  useEffect(() => {
    if (!ymMenuOpen) return
    const handlePointerDown = (event: MouseEvent) => {
      if (!ymMenuRef.current?.contains(event.target as Node)) {
        setYmMenuOpen(false)
      }
    }
    document.addEventListener('mousedown', handlePointerDown)
    return () => document.removeEventListener('mousedown', handlePointerDown)
  }, [ymMenuOpen])

  const canPrevMemoryDay = activeDay !== null && (
    activeDaysInMonth.some((d) => d < activeDay) || prevActiveMonth !== null
  )
  const canNextMemoryDay = activeDay !== null && (
    activeDaysInMonth.some((d) => d > activeDay) || nextActiveMonth !== null
  )

  const jumpMemoryDay = (delta: -1 | 1) => {
    if (activeDay === null || isFetchingMonth) return
    const idx = activeDaysInMonth.indexOf(activeDay)
    if (delta === -1) {
      if (idx > 0) {
        setActiveDay(activeDaysInMonth[idx - 1])
        return
      }
      if (prevActiveMonth) {
        setActiveDay(null)
        setPendingJump('latest')
        onChangeMonth(prevActiveMonth.year, prevActiveMonth.month)
      }
      return
    }
    if (idx >= 0 && idx < activeDaysInMonth.length - 1) {
      setActiveDay(activeDaysInMonth[idx + 1])
      return
    }
    if (nextActiveMonth) {
      setActiveDay(null)
      setPendingJump('earliest')
      onChangeMonth(nextActiveMonth.year, nextActiveMonth.month)
    }
  }

  const enterDay = (day: number) => {
    setYmMenuOpen(false)
    setActiveDay(day)
    setDaySceneOpen(true)
  }

  const leaveDay = () => {
    if (!daySceneOpen) return
    setPendingJump(null)
    setDaySceneOpen(false)
  }

  // 键盘导航：Esc 关闭浮层或返回月历，左右方向键在单日视图中跳相邻有记忆的日子。
  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        if (daySceneOpen) leaveDay()
        else if (ymMenuOpen) setYmMenuOpen(false)
      } else if (daySceneOpen && event.key === 'ArrowLeft') {
        jumpMemoryDay(-1)
      } else if (daySceneOpen && event.key === 'ArrowRight') {
        jumpMemoryDay(1)
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  })

  const toggleHistory = (factId: string) => {
    setExpanded((previous) => {
      const next = new Set(previous)
      if (next.has(factId)) next.delete(factId)
      else next.add(factId)
      return next
    })
  }

  const stepCalendarMonth = (delta: -1 | 1) => {
    setYmMenuOpen(false)
    const nextDate = new Date(year, month - 1 + delta, 1)
    onChangeMonth(nextDate.getFullYear(), nextDate.getMonth() + 1)
  }

  // 构建当月 7 列日历格（周一至周日）。
  const cells = useMemo(() => {
    const daysInMonth = new Date(year, month, 0).getDate()
    const firstDay = new Date(year, month - 1, 1).getDay()
    const firstWeekday = firstDay === 0 ? 7 : firstDay
    const result: Array<{ pad: true; key: string } | { pad: false; key: string; day: number; list: ParsedDayItem[] }> = []
    for (let i = 1; i < firstWeekday; i++) result.push({ pad: true, key: `pad-start-${i}` })
    for (let d = 1; d <= daysInMonth; d++) {
      result.push({ pad: false, key: `day-${d}`, day: d, list: dayMap.get(d) ?? [] })
    }
    let endPad = 0
    while (result.length < 42) result.push({ pad: true, key: `pad-end-${++endPad}` })
    return result
  }, [year, month, dayMap])

  const activeDayItems = activeDay !== null ? (dayMap.get(activeDay) ?? []) : []
  const activeWeekday = activeDay !== null
    ? (t.timeline.weekdays[new Date(year, month - 1, activeDay).getDay()] ?? '')
    : ''

  return (
    <div className={cx('cal-stage', daySceneOpen && 'is-day')}>
      <div ref={monthSceneRef} className="cal-month-scene">
        <div className="cal-month-top">
          <div ref={ymMenuRef} className="cal-ym-triggers">
            <button
              type="button"
              ref={monthPickerRef}
              className="cal-ym-btn"
              aria-expanded={ymMenuOpen}
              aria-label={t.timeline.selectYearMonth}
              onClick={() => {
                setYmMenuOpen((open) => {
                  const next = !open
                  if (next) setPopoverYear(year)
                  return next
                })
              }}
            >
              <span>{year}</span>
              <span className="cal-ym-slash" aria-hidden="true">/</span>
              <span>{String(month).padStart(2, '0')}</span>
              <ChevronDown className="cal-year-chev h-3.5 w-3.5" aria-hidden="true" />
            </button>

            {ymMenuOpen && (
              <div className="cal-ym-pop" role="dialog" aria-label={t.timeline.selectYearMonth}>
                <div className="cal-ym-years" role="listbox" aria-label={t.timeline.selectYear}>
                  {activeYears.map((y) => (
                    <button
                      key={y}
                      type="button"
                      role="option"
                      aria-selected={y === popoverYear}
                      className={cx('cal-ym-ybtn', y === popoverYear && 'active')}
                      onClick={() => setPopoverYear(y)}
                    >
                      {y}
                    </button>
                  ))}
                </div>
                <div className="cal-ym-months">
                  {Array.from({ length: 12 }, (_, i) => {
                    const m = i + 1
                    const has = activeMonthSet.has(monthKeyOf(popoverYear, m))
                    const isCur = popoverYear === year && m === month
                    return (
                      <button
                        key={m}
                        type="button"
                        className={cx('cal-ym-mcell', has && 'has', isCur && 'active')}
                        onClick={() => {
                          setYmMenuOpen(false)
                          onChangeMonth(popoverYear, m)
                        }}
                      >
                        {String(m).padStart(2, '0')}月
                      </button>
                    )
                  })}
                </div>
              </div>
            )}
          </div>

          <div className="cal-sq-group">
            <button
              type="button"
              className="cal-sq-btn"
              aria-label={t.timeline.prevMonth}
              onClick={() => stepCalendarMonth(-1)}
            >
              <ChevronLeft className="h-4 w-4" aria-hidden="true" />
            </button>
            <button
              type="button"
              className="cal-sq-btn"
              aria-label={t.timeline.nextMonth}
              onClick={() => stepCalendarMonth(1)}
            >
              <ChevronRight className="h-4 w-4" aria-hidden="true" />
            </button>
          </div>
        </div>

        <div className="cal-weekdays" aria-hidden="true">
          {t.timeline.calendarWeekdays.map((label) => (
            <span key={label}>{label}</span>
          ))}
        </div>

        <div className={cx('cal-grid', isFetchingMonth && 'cal-grid-loading')}>
          {cells.map((cell) => {
            if (cell.pad) return <div key={cell.key} className="cal-day-cell pad" aria-hidden="true" />
            const count = cell.list.length
            const hasFacts = count > 0
            return (
              <button
                key={cell.key}
                type="button"
                ref={hasFacts && cell.day === activeDay ? activeDateRef : undefined}
                disabled={!hasFacts}
                tabIndex={hasFacts ? 0 : -1}
                className={cx('cal-day-cell', hasFacts && 'has-facts')}
                onClick={hasFacts ? () => enterDay(cell.day) : undefined}
              >
                <div className="cal-day-top">
                  <span className="cal-day-num">{cell.day}</span>
                  {hasFacts && <span className="cal-day-count">{count}</span>}
                </div>
                <div className="cal-day-peek">{hasFacts ? cell.list[0].entry.fact.text : ''}</div>
              </button>
            )
          })}
        </div>
      </div>

      {/* 居中斜线日期（YYYY/MM/DD 周X）+ 右上角极简收起 × + 右下角固定有记忆日直跳 */}
      <div ref={daySceneRef} className={cx('cal-day-scene', daySceneOpen && 'open')}>
        <div className="cal-day-nav">
          <div aria-hidden="true" />

          <div className="cal-day-title">
            {activeDay !== null && (
              <>
                <span className="cal-day-title-date">
                  {year}
                  <span className="cal-day-title-slash" aria-hidden="true">/</span>
                  {String(month).padStart(2, '0')}
                  <span className="cal-day-title-slash" aria-hidden="true">/</span>
                  {String(activeDay).padStart(2, '0')}
                </span>
                <span className="cal-day-title-wd">{activeWeekday}</span>
              </>
            )}
          </div>

          <div className="justify-self-end">
            <button
              type="button"
              ref={backButtonRef}
              className="cal-day-close-btn"
              aria-label={t.timeline.backToCalendar}
              onClick={leaveDay}
            >
              <X className="h-4 w-4" aria-hidden="true" />
            </button>
          </div>
        </div>

        <div className="cal-day-scroll">
          <ul className="cal-day-facts">
            {activeDayItems.map(({ entry, validity, hm, full }) => {
              const { fact, superseded } = entry
              const invalidAt = formatDateTime(fact.invalid_at?.value)
              const validityLabel = t.facts.validity[validity]
              const isExpired = validity === 'expired'
              const isUpcoming = validity === 'upcoming'
              const isOpen = expanded.has(fact.fact_id)
              const hasHistory = superseded.length > 0

              return (
                <li key={fact.fact_id} data-validity={validity} className="cal-day-fact-row">
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
                      <span
                        className={cx(
                          'break-words text-[14.5px] leading-[1.72]',
                          isExpired
                            ? 'text-ghost/75 line-through'
                            : isUpcoming
                              ? 'text-ghost/75'
                              : 'text-foreground',
                        )}
                        data-tooltip={isExpired && invalidAt ? `${validityLabel} · ${invalidAt}` : undefined}
                      >
                        {fact.text}
                      </span>
                      {hasHistory && (
                        <button
                          type="button"
                          aria-expanded={isOpen}
                          onClick={() => toggleHistory(fact.fact_id)}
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
                    dateTime={fact.valid_at?.value ?? fact.created_at ?? undefined}
                    data-tooltip={full || undefined}
                    data-tooltip-align="right"
                    className="mt-1 shrink-0 text-[12px] tabular-nums text-ghost/78"
                  >
                    {hm}
                  </time>
                </li>
              )
            })}
          </ul>
        </div>

        <div className="cal-day-corner-nav cal-sq-group">
          <button
            type="button"
            className="cal-sq-btn"
            disabled={!canPrevMemoryDay || isFetchingMonth}
            aria-label={t.timeline.prevMemoryDay}
            onClick={() => jumpMemoryDay(-1)}
          >
            <ChevronLeft className="h-4 w-4" aria-hidden="true" />
          </button>
          <button
            type="button"
            className="cal-sq-btn"
            disabled={!canNextMemoryDay || isFetchingMonth}
            aria-label={t.timeline.nextMemoryDay}
            onClick={() => jumpMemoryDay(1)}
          >
            <ChevronRight className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
      </div>
    </div>
  )
}
