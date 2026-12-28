import { calendarDate, localParts } from '../lib/temporal'
import {
  memo,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from 'react'

import { copy as t } from '../lib/copy'

const DAYS_PER_WEEK = 7
const DAY_MS = 86_400_000
const YEAR_KEY_RE = /^(\d{4})-\d{2}-\d{2}$/
const MONTHS_PER_YEAR = 12
const TREND_VIEW_WIDTH = 900
const TREND_VIEW_HEIGHT = 118
const TREND_PAD_TOP = 24
const TREND_PAD_BOTTOM = 10
const CELL_FLIP_DURATION_MS = 440

export interface HeatmapCell {
  date: string
  count: number
  level: 0 | 1 | 2 | 3 | 4
  inRange: boolean
}

export interface MonthLabel {
  colIndex: number
  month: number
}

export interface HeatmapModel {
  columns: HeatmapCell[][]
  monthLabels: MonthLabel[]
  totalCount: number
  activeDays: number
  longestStreak: number
  monthlyCounts: number[]
}

export interface TrendPoint {
  x: number
  y: number
  month: number
  value: number
}

/**
 * 使用 Fritsch-Carlson 单调三次样条生成平滑 SVG 路径，确保零值与极值处不出现下穿底线的过冲。
 */
export function buildMonotoneSplinePath(points: readonly Pick<TrendPoint, 'x' | 'y'>[]): string {
  const n = points.length
  if (n === 0) return ''
  if (n === 1) return `M ${points[0]!.x.toFixed(1)} ${points[0]!.y.toFixed(1)}`

  const dx: number[] = []
  const dy: number[] = []
  const slopes: number[] = []
  for (let i = 0; i < n - 1; i++) {
    const segDx = points[i + 1]!.x - points[i]!.x
    const segDy = points[i + 1]!.y - points[i]!.y
    dx.push(segDx)
    dy.push(segDy)
    slopes.push(segDx !== 0 ? segDy / segDx : 0)
  }

  const tangents: number[] = [slopes[0]!]
  for (let i = 1; i < n - 1; i++) {
    if (slopes[i - 1]! * slopes[i]! <= 0) {
      tangents.push(0)
    } else {
      tangents.push((slopes[i - 1]! + slopes[i]!) / 2)
    }
  }
  tangents.push(slopes[n - 2]!)

  for (let i = 0; i < n - 1; i++) {
    const m = slopes[i]!
    if (Math.abs(m) < 1e-6) {
      tangents[i] = 0
      tangents[i + 1] = 0
    } else {
      const a = tangents[i]! / m
      const b = tangents[i + 1]! / m
      const sumSq = a * a + b * b
      if (sumSq > 9) {
        const tau = 3 / Math.sqrt(sumSq)
        tangents[i] = tau * a * m
        tangents[i + 1] = tau * b * m
      }
    }
  }

  let path = `M ${points[0]!.x.toFixed(1)} ${points[0]!.y.toFixed(1)}`
  for (let i = 0; i < n - 1; i++) {
    const h = dx[i]! / 3
    const c1x = points[i]!.x + h
    const c1y = points[i]!.y + h * tangents[i]!
    const c2x = points[i + 1]!.x - h
    const c2y = points[i + 1]!.y - h * tangents[i + 1]!
    path += ` C ${c1x.toFixed(1)} ${c1y.toFixed(1)}, ${c2x.toFixed(1)} ${c2y.toFixed(1)}, ${points[i + 1]!.x.toFixed(1)} ${points[i + 1]!.y.toFixed(1)}`
  }
  return path
}

function utcDateKey(timestampMs: number): string {
  return new Date(timestampMs).toISOString().slice(0, 10)
}

function mondayIndex(timestampMs: number): number {
  return (new Date(timestampMs).getUTCDay() + 6) % 7
}

function heatLevel(count: number, maxCount: number): 0 | 1 | 2 | 3 | 4 {
  if (count <= 0) return 0
  if (maxCount <= 4) {
    return (count >= 4 ? 4 : count) as 1 | 2 | 3 | 4
  }
  const ratio = count / maxCount
  if (ratio <= 0.25) return 1
  if (ratio <= 0.5) return 2
  if (ratio <= 0.75) return 3
  return 4
}

/** 仅提取空间内真正有记录的年份并按倒序排列；空间为空时回退到当年。 */
export function getAvailableYears(
  dailyCounts: Readonly<Record<string, number>> | undefined,
  nowMs: number = Date.now(),
): number[] {
  const activeYears = new Set<number>()
  if (dailyCounts) {
    for (const [dateKey, count] of Object.entries(dailyCounts)) {
      if (count <= 0) continue
      const match = YEAR_KEY_RE.exec(dateKey)
      if (match) activeYears.add(Number(match[1]))
    }
  }
  if (activeYears.size === 0) {
    return [new Date(nowMs).getUTCFullYear()]
  }
  return [...activeYears].sort((a, b) => b - a)
}

/** 按 GitHub 风格生成指定自然年（1月1日–12月31日）的周对齐热力图矩阵与月份标签。 */
export function buildActivityHeatmap(
  dailyCounts: Readonly<Record<string, number>> | undefined,
  year: number,
): HeatmapModel {
  const startUtcMs = Date.UTC(year, 0, 1)
  const endUtcMs = Date.UTC(year, 11, 31)

  const gridStartUtcMs = startUtcMs - mondayIndex(startUtcMs) * DAY_MS
  const gridEndUtcMs = endUtcMs + (6 - mondayIndex(endUtcMs)) * DAY_MS
  const totalSlots = Math.round((gridEndUtcMs - gridStartUtcMs) / DAY_MS) + 1
  const weeks = Math.round(totalSlots / DAYS_PER_WEEK)

  const rawSlots: Array<{ date: string; count: number; inRange: boolean; month: number; dayOfMonth: number }> = []
  let maxCount = 0
  let totalCount = 0
  let activeDays = 0
  let currentStreak = 0
  let longestStreak = 0
  const monthlyCounts = Array<number>(MONTHS_PER_YEAR).fill(0)
  for (let i = 0; i < totalSlots; i++) {
    const ts = gridStartUtcMs + i * DAY_MS
    const inRange = ts >= startUtcMs && ts <= endUtcMs
    const date = utcDateKey(ts)
    const d = new Date(ts)
    const count = inRange ? Math.max(0, dailyCounts?.[date] ?? 0) : 0
    rawSlots.push({
      date,
      count,
      inRange,
      month: d.getUTCMonth(),
      dayOfMonth: d.getUTCDate(),
    })
    if (inRange) {
      if (count > maxCount) maxCount = count
      totalCount += count
      monthlyCounts[d.getUTCMonth()]! += count
      if (count > 0) {
        activeDays += 1
        currentStreak += 1
        if (currentStreak > longestStreak) longestStreak = currentStreak
      } else {
        currentStreak = 0
      }
    }
  }

  const columns: HeatmapCell[][] = []
  const colMonths: number[] = []
  for (let w = 0; w < weeks; w++) {
    const col: HeatmapCell[] = []
    let monthOfCol = -1
    let firstInRangeMonth = -1
    for (let d = 0; d < DAYS_PER_WEEK; d++) {
      const slot = rawSlots[w * DAYS_PER_WEEK + d]!
      col.push({
        date: slot.date,
        count: slot.count,
        level: slot.inRange ? heatLevel(slot.count, maxCount) : 0,
        inRange: slot.inRange,
      })
      if (slot.inRange) {
        if (firstInRangeMonth === -1) firstInRangeMonth = slot.month
        if (slot.dayOfMonth === 1 && monthOfCol === -1) monthOfCol = slot.month
      }
    }
    columns.push(col)
    colMonths.push(monthOfCol !== -1 ? monthOfCol : firstInRangeMonth)
  }

  const monthLabels: MonthLabel[] = []
  let lastLabelCol = -99
  for (let w = 0; w < weeks; w++) {
    const month = colMonths[w]!
    if (month === -1) continue
    const isStart = w === 0
    const changed = w > 0 && month !== colMonths[w - 1]
    const skipCrowdedFirst = isStart && weeks > 2 && (colMonths[1] !== month || colMonths[2] !== month)
    if ((isStart && !skipCrowdedFirst) || (changed && w - lastLabelCol >= 3)) {
      monthLabels.push({ colIndex: w, month })
      lastLabelCol = w
    }
  }

  return { columns, monthLabels, totalCount, activeDays, longestStreak, monthlyCounts }
}

interface ActivityHeatmapProps {
  zone: string
  dailyCounts?: Readonly<Record<string, number>>
}

const LEGEND_LEVELS = [0, 1, 2, 3, 4] as const
type ActivityViewMode = 'heat' | 'trend'

interface CellTooltipState {
  cell: HTMLButtonElement
  text: string
  align: 'left' | 'center' | 'right'
  position: { left: number; top: number } | null
}

function cellTooltipPosition(cell: HTMLButtonElement, wrap: HTMLDivElement, align: CellTooltipState['align']) {
  const wrapRect = wrap.getBoundingClientRect()
  const cellRect = cell.getBoundingClientRect()
  const center = cellRect.left + cellRect.width / 2
  if (center < wrapRect.left || center > wrapRect.right) return null
  const anchorX = align === 'left' ? cellRect.left : align === 'right' ? cellRect.right : center
  return { left: anchorX - wrapRect.left, top: cellRect.top - wrapRect.top }
}

interface ActivityHeatGridProps {
  columns: HeatmapCell[][]
  monthLabels: MonthLabel[]
  activeDate: string | null
  setActiveDate: (date: string | null) => void
  showCellTooltip: (cell: HTMLButtonElement, text: string, colIdx: number) => void
  clearTooltip: () => void
}

const ActivityHeatGrid = memo(function ActivityHeatGrid({
  columns,
  monthLabels,
  activeDate,
  setActiveDate,
  showCellTooltip,
  clearTooltip,
}: ActivityHeatGridProps) {
  const [focusedDate, setFocusedDate] = useState<string | null>(null)
  const gridRef = useRef<HTMLDivElement>(null)
  const flipTimersRef = useRef<Map<HTMLButtonElement, number>>(new Map())

  const inRangeDates = useMemo(
    () => columns.flatMap((col) => col.filter((cell) => cell.inRange).map((cell) => cell.date)),
    [columns],
  )
  const effectiveFocusDate =
    focusedDate && inRangeDates.includes(focusedDate)
      ? focusedDate
      : (inRangeDates[inRangeDates.length - 1] ?? null)

  const triggerCellFlip = (cellEl: HTMLButtonElement) => {
    cellEl.classList.add('is-flipping')
    const prevTimer = flipTimersRef.current.get(cellEl)
    if (prevTimer !== undefined) window.clearTimeout(prevTimer)
    const nextTimer = window.setTimeout(() => {
      cellEl.classList.remove('is-flipping')
      flipTimersRef.current.delete(cellEl)
    }, CELL_FLIP_DURATION_MS)
    flipTimersRef.current.set(cellEl, nextTimer)
  }

  const handleCellKeyDown = (event: ReactKeyboardEvent<HTMLButtonElement>, colIdx: number, dayIdx: number, date: string) => {
    let targetDate: string | undefined
    if (event.key === 'ArrowLeft') {
      targetDate = columns[colIdx - 1]?.[dayIdx]?.inRange ? columns[colIdx - 1]![dayIdx]!.date : undefined
    } else if (event.key === 'ArrowRight') {
      targetDate = columns[colIdx + 1]?.[dayIdx]?.inRange ? columns[colIdx + 1]![dayIdx]!.date : undefined
    } else if (event.key === 'ArrowUp') {
      const idx = inRangeDates.indexOf(date)
      targetDate = idx > 0 ? inRangeDates[idx - 1] : undefined
    } else if (event.key === 'ArrowDown') {
      const idx = inRangeDates.indexOf(date)
      targetDate = idx >= 0 && idx < inRangeDates.length - 1 ? inRangeDates[idx + 1] : undefined
    } else if (event.key === 'Home') {
      targetDate = inRangeDates[0]
    } else if (event.key === 'End') {
      targetDate = inRangeDates[inRangeDates.length - 1]
    } else {
      return
    }
    event.preventDefault()
    if (targetDate) gridRef.current?.querySelector<HTMLButtonElement>(`[data-date="${targetDate}"]`)?.focus()
  }

  useEffect(() => {
    const timers = flipTimersRef.current
    return () => {
      timers.forEach((timerId) => window.clearTimeout(timerId))
      timers.clear()
    }
  }, [])

  const gridStyle = { '--heat-weeks': columns.length } as CSSProperties

  return (
    <div className="activity-heat-inner" style={gridStyle}>
      <div className="activity-heat-months" aria-hidden="true">
        {monthLabels.map((item) => (
          <span
            key={`${item.colIndex}-${item.month}`}
            className="activity-heat-month"
            style={{ gridColumnStart: item.colIndex + 1 }}
          >
            {t.dashboard.heatmapMonth(item.month)}
          </span>
        ))}
      </div>

      <div className="activity-heat-body">
        <div className="activity-heat-weekdays" aria-hidden="true">
          {t.dashboard.heatmapWeekdays.map((label, idx) => (
            <span key={idx}>{label}</span>
          ))}
        </div>

        <div
          ref={gridRef}
          className="activity-heat-grid"
          role="grid"
          aria-label={t.dashboard.heatmapTitle}
          onPointerLeave={() => {
            if (!activeDate) clearTooltip()
          }}
        >
          {columns.map((col, colIdx) => (
            <div key={col[0]!.date} className="activity-heat-col" role="row">
              {col.map((cell, dayIdx) => {
                if (!cell.inRange) {
                  return <div key={cell.date} className="activity-heat-cell-pad" aria-hidden="true" />
                }
                const isLocked = activeDate === cell.date
                const label = cell.count > 0
                  ? t.dashboard.heatmapDayActive(cell.date, cell.count)
                  : t.dashboard.heatmapDayEmpty(cell.date)
                return (
                  <button
                    key={cell.date}
                    type="button"
                    role="gridcell"
                    tabIndex={cell.date === effectiveFocusDate ? 0 : -1}
                    aria-label={label}
                    aria-pressed={isLocked}
                    className={`activity-heat-cell${isLocked ? ' is-locked' : ''}`}
                    data-date={cell.date}
                    data-level={cell.level}
                    onFocus={(event) => {
                      setFocusedDate(cell.date)
                      if (!activeDate) showCellTooltip(event.currentTarget, label, colIdx)
                    }}
                    onBlur={() => {
                      if (!activeDate) clearTooltip()
                    }}
                    onPointerEnter={(event) => {
                      if (!isLocked) triggerCellFlip(event.currentTarget)
                      if (!activeDate) showCellTooltip(event.currentTarget, label, colIdx)
                    }}
                    onKeyDown={(event) => handleCellKeyDown(event, colIdx, dayIdx, cell.date)}
                    onClick={(event) => {
                      if (activeDate === cell.date) {
                        setActiveDate(null)
                        clearTooltip()
                      } else {
                        setActiveDate(cell.date)
                        showCellTooltip(event.currentTarget, label, colIdx)
                      }
                    }}
                  />
                )
              })}
            </div>
          ))}
        </div>
      </div>
    </div>
  )
})

export function ActivityHeatmap({ dailyCounts, zone }: ActivityHeatmapProps) {
  const localToday = calendarDate(localParts(Date.now(), zone)).getTime()
  const availableYears = useMemo(
    () => getAvailableYears(dailyCounts, localToday),
    [dailyCounts, localToday],
  )
  const [selectedYear, setSelectedYear] = useState<number | null>(null)
  const [viewMode, setViewMode] = useState<ActivityViewMode>('heat')
  const [activeDate, setActiveDate] = useState<string | null>(null)
  const [hoveredMonthIndex, setHoveredMonthIndex] = useState<number | null>(null)
  const [tooltip, setTooltip] = useState<CellTooltipState | null>(null)
  const [lockedPanelHeight, setLockedPanelHeight] = useState<number | null>(null)
  const wrapRef = useRef<HTMLDivElement>(null)
  const scrollRef = useRef<HTMLDivElement>(null)
  const effectiveYear =
    selectedYear !== null && availableYears.includes(selectedYear)
      ? selectedYear
      : availableYears[0]!

  const { columns, monthLabels, totalCount, activeDays, longestStreak, monthlyCounts } = useMemo(
    () => buildActivityHeatmap(dailyCounts, effectiveYear),
    [dailyCounts, effectiveYear],
  )

  const trendChart = useMemo(() => {
    const maxMonthly = Math.max(...monthlyCounts, 1)
    const stepX = TREND_VIEW_WIDTH / (MONTHS_PER_YEAR - 1)
    const baselineY = TREND_VIEW_HEIGHT - TREND_PAD_BOTTOM
    const points: TrendPoint[] = monthlyCounts.map((value, month) => ({
      x: month * stepX,
      y: totalCount === 0
        ? baselineY
        : baselineY - (value / maxMonthly) * (baselineY - TREND_PAD_TOP),
      month,
      value,
    }))
    const linePath = buildMonotoneSplinePath(points)
    return { points, linePath, baselineY }
  }, [monthlyCounts, totalCount])

  const clearTooltip = useCallback(() => setTooltip(null), [])

  const showCellTooltip = useCallback((cellEl: HTMLButtonElement, text: string, colIdx: number) => {
    const wrap = wrapRef.current
    if (!wrap) return
    const align: CellTooltipState['align'] =
      colIdx < 6 ? 'left' : colIdx >= columns.length - 6 ? 'right' : 'center'
    setTooltip({ cell: cellEl, text, align, position: cellTooltipPosition(cellEl, wrap, align) })
  }, [columns.length])

  const handleHeatScroll = () => {
    const wrap = wrapRef.current
    if (!tooltip || !wrap) return
    const position = cellTooltipPosition(tooltip.cell, wrap, tooltip.align)
    if (position?.left === tooltip.position?.left && position?.top === tooltip.position?.top) return
    setTooltip(current => current === tooltip ? { ...tooltip, position } : current)
  }

  const handleToggleMode = () => {
    if (viewMode === 'heat' && wrapRef.current) {
      setLockedPanelHeight(wrapRef.current.getBoundingClientRect().height)
    }
    setTooltip(null)
    setViewMode((current) => (current === 'heat' ? 'trend' : 'heat'))
  }

  const handleTrendPointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const rect = event.currentTarget.getBoundingClientRect()
    if (rect.width <= 0) return
    const ratio = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width))
    setHoveredMonthIndex(Math.round(ratio * (MONTHS_PER_YEAR - 1)))
  }

  useEffect(() => {
    setActiveDate(null)
    setTooltip(null)
    setHoveredMonthIndex(null)
    const el = scrollRef.current
    if (el) el.scrollLeft = el.scrollWidth
  }, [effectiveYear, viewMode])

  useEffect(() => {
    if (!activeDate || typeof document === 'undefined') return
    const handlePointerDown = (event: PointerEvent) => {
      const target = event.target as HTMLElement | null
      if (!target?.closest('.activity-heat-cell')) {
        setActiveDate(null)
        setTooltip(null)
      }
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setActiveDate(null)
        setTooltip(null)
      }
    }
    document.addEventListener('pointerdown', handlePointerDown)
    document.addEventListener('keydown', handleKeyDown)
    return () => {
      document.removeEventListener('pointerdown', handlePointerDown)
      document.removeEventListener('keydown', handleKeyDown)
    }
  }, [activeDate])

  const hoveredPoint = hoveredMonthIndex !== null ? trendChart.points[hoveredMonthIndex] ?? null : null
  const toggleAriaLabel = viewMode === 'heat' ? t.dashboard.heatmapSwitchToTrend : t.dashboard.heatmapSwitchToGrid

  return (
    <section
      className="activity-heatmap flex flex-col gap-3.5 lg:flex-row lg:items-start"
      aria-label={t.dashboard.heatmapTitle}
    >
      <div className="card min-w-0 flex-1 px-[22px] py-5">
        <div className="mb-3.5 flex items-center justify-between gap-3">
          <div className="flex items-baseline gap-2.5">
            <h2 className="text-[13px] font-semibold text-foreground">{t.dashboard.heatmapTitle}</h2>
            <span className="text-xs tabular-nums text-ghost">
              {t.dashboard.heatmapTotal(totalCount)}
            </span>
          </div>

          <button
            type="button"
            className="activity-mode-btn"
            data-mode={viewMode}
            aria-label={toggleAriaLabel}
            aria-pressed={viewMode === 'trend'}
            onClick={handleToggleMode}
          >
            <span className="activity-mode-ic activity-mode-ic-trend" aria-hidden="true">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <path d="M3 17l5-6 4 3 6-8 3 2" />
              </svg>
            </span>
            <span className="activity-mode-ic activity-mode-ic-heat" aria-hidden="true">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <rect x="3" y="3" width="7" height="7" rx="1.5" />
                <rect x="14" y="3" width="7" height="7" rx="1.5" />
                <rect x="3" y="14" width="7" height="7" rx="1.5" />
                <rect x="14" y="14" width="7" height="7" rx="1.5" />
              </svg>
            </span>
          </button>
        </div>

        {viewMode === 'heat' ? (
          <div ref={wrapRef} className="relative">
            <div ref={scrollRef} className="activity-heat-scroll" onScroll={handleHeatScroll}>
              <ActivityHeatGrid
                key={effectiveYear}
                columns={columns}
                monthLabels={monthLabels}
                activeDate={activeDate}
                setActiveDate={setActiveDate}
                showCellTooltip={showCellTooltip}
                clearTooltip={clearTooltip}
              />
            </div>

            {tooltip?.position && (
              <div
                className="activity-heat-tooltip"
                data-align={tooltip.align}
                style={tooltip.position}
                aria-hidden="true"
              >
                {tooltip.text}
              </div>
            )}
          </div>
        ) : (
          <div
            className="activity-trend-box"
            style={{ height: lockedPanelHeight ?? 120 }}
          >
            <div
              className="activity-trend-plot"
              role="img"
              aria-label={t.dashboard.heatmapTrendAriaLabel}
              onPointerMove={handleTrendPointerMove}
              onPointerLeave={() => setHoveredMonthIndex(null)}
            >
              <svg
                className="activity-trend-svg"
                viewBox={`0 0 ${TREND_VIEW_WIDTH} ${TREND_VIEW_HEIGHT}`}
                preserveAspectRatio="none"
                aria-hidden="true"
              >
                <line
                  x1="0"
                  y1={trendChart.baselineY}
                  x2={TREND_VIEW_WIDTH}
                  y2={trendChart.baselineY}
                  stroke="rgb(var(--memory-border) / 36%)"
                  vectorEffect="non-scaling-stroke"
                />
                <path
                  d={trendChart.linePath}
                  fill="none"
                  stroke="rgb(var(--memory-focus))"
                  strokeWidth="1.6"
                  vectorEffect="non-scaling-stroke"
                />
              </svg>

              {hoveredPoint && (
                <>
                  <span
                    className="activity-trend-dot"
                    aria-hidden="true"
                    style={{
                      left: `${(hoveredPoint.x / TREND_VIEW_WIDTH) * 100}%`,
                      top: `${(hoveredPoint.y / TREND_VIEW_HEIGHT) * 100}%`,
                    }}
                  />
                  <span
                    className="activity-trend-num tabular-nums"
                    aria-hidden="true"
                    style={{
                      left: `${Math.max(3, Math.min(97, (hoveredPoint.x / TREND_VIEW_WIDTH) * 100))}%`,
                      top: `${(hoveredPoint.y / TREND_VIEW_HEIGHT) * 100}%`,
                    }}
                  >
                    {t.dashboard.heatmapTrendCount(hoveredPoint.value)}
                  </span>
                </>
              )}
            </div>

            <div className="activity-trend-axis tabular-nums" aria-hidden="true">
              {monthlyCounts.map((_, monthIndex) => (
                <span
                  key={monthIndex}
                  data-active={hoveredMonthIndex === monthIndex ? 'true' : undefined}
                  data-edge={monthIndex === 0 ? 'start' : monthIndex === MONTHS_PER_YEAR - 1 ? 'end' : undefined}
                  style={{ left: `${(monthIndex / (MONTHS_PER_YEAR - 1)) * 100}%` }}
                >
                  {t.dashboard.heatmapMonth(monthIndex)}
                </span>
              ))}
            </div>
          </div>
        )}

        <div className="mt-3 flex flex-wrap items-center justify-between gap-x-4 gap-y-2 text-[11.5px] text-ghost">
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 tabular-nums">
            <span>
              {t.dashboard.heatmapActiveDays}
              <strong className="ml-1.5 font-medium text-foreground">
                {t.dashboard.heatmapDaysUnit(activeDays)}
              </strong>
            </span>
            <span>
              {t.dashboard.heatmapLongestStreak}
              <strong className="ml-1.5 font-medium text-foreground">
                {t.dashboard.heatmapDaysUnit(longestStreak)}
              </strong>
            </span>
          </div>
          {viewMode === 'heat' && (
            <span className="ml-auto inline-flex items-center gap-1 text-[11px]">
              <span>{t.dashboard.heatmapLess}</span>
              {LEGEND_LEVELS.map((lv) => (
                <i key={lv} className="activity-heat-swatch" data-level={lv} aria-hidden="true" />
              ))}
              <span>{t.dashboard.heatmapMore}</span>
            </span>
          )}
        </div>
      </div>

      <div className="activity-year-rail" role="group" aria-label={t.dashboard.heatmapSwitchYear}>
        {availableYears.map((year) => (
          <button
            key={year}
            type="button"
            className="activity-year-btn"
            aria-pressed={effectiveYear === year}
            onClick={() => setSelectedYear(year)}
          >
            {year}
          </button>
        ))}
      </div>
    </section>
  )
}
