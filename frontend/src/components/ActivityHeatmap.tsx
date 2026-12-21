import { useEffect, useMemo, useRef, useState, type CSSProperties, type KeyboardEvent as ReactKeyboardEvent } from 'react'

import { copy as t } from '../lib/copy'

const DAYS_PER_WEEK = 7
const DAY_MS = 86_400_000
const YEAR_KEY_RE = /^(\d{4})-\d{2}-\d{2}$/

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

  return { columns, monthLabels, totalCount }
}

interface ActivityHeatmapProps {
  dailyCounts?: Readonly<Record<string, number>>
}

const LEGEND_LEVELS = [0, 1, 2, 3, 4] as const

export function ActivityHeatmap({ dailyCounts }: ActivityHeatmapProps) {
  const availableYears = useMemo(() => getAvailableYears(dailyCounts), [dailyCounts])
  const [selectedYear, setSelectedYear] = useState<number | null>(null)
  const [activeDate, setActiveDate] = useState<string | null>(null)
  const [focusedDate, setFocusedDate] = useState<string | null>(null)
  const scrollRef = useRef<HTMLDivElement>(null)
  const cellRefs = useRef<Map<string, HTMLButtonElement>>(new Map())
  const effectiveYear =
    selectedYear !== null && availableYears.includes(selectedYear)
      ? selectedYear
      : availableYears[0]!

  const { columns, monthLabels, totalCount } = useMemo(
    () => buildActivityHeatmap(dailyCounts, effectiveYear),
    [dailyCounts, effectiveYear],
  )

  const inRangeDates = useMemo(
    () => columns.flatMap((col) => col.filter((cell) => cell.inRange).map((cell) => cell.date)),
    [columns],
  )
  const effectiveFocusDate =
    focusedDate && inRangeDates.includes(focusedDate)
      ? focusedDate
      : (inRangeDates[inRangeDates.length - 1] ?? null)

  const focusCell = (date: string | undefined) => {
    if (!date) return
    setFocusedDate(date)
    cellRefs.current.get(date)?.focus()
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
    focusCell(targetDate)
  }

  useEffect(() => {
    setActiveDate(null)
    const el = scrollRef.current
    if (el) el.scrollLeft = el.scrollWidth
  }, [effectiveYear])

  useEffect(() => {
    if (!activeDate || typeof document === 'undefined') return
    const handlePointerDown = (event: PointerEvent) => {
      const target = event.target as HTMLElement | null
      if (!target?.closest('.activity-heat-cell')) setActiveDate(null)
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setActiveDate(null)
    }
    document.addEventListener('pointerdown', handlePointerDown)
    document.addEventListener('keydown', handleKeyDown)
    return () => {
      document.removeEventListener('pointerdown', handlePointerDown)
      document.removeEventListener('keydown', handleKeyDown)
    }
  }, [activeDate])

  const gridStyle = { '--heat-weeks': columns.length } as CSSProperties

  return (
    <section
      className="activity-heatmap flex flex-col gap-3.5 lg:flex-row lg:items-start"
      aria-label={t.dashboard.heatmapTitle}
    >
      <div className="card min-w-0 flex-1 px-[22px] py-5">
        <div className="mb-3.5 flex items-baseline justify-between gap-3">
          <h2 className="text-[13px] font-semibold text-foreground">{t.dashboard.heatmapTitle}</h2>
          <span className="text-xs tabular-nums text-ghost">
            {t.dashboard.heatmapTotal(totalCount)}
          </span>
        </div>

        <div ref={scrollRef} className="activity-heat-scroll">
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

              <div className="activity-heat-grid" role="grid" aria-label={t.dashboard.heatmapTitle}>
                {columns.map((col, colIdx) => {
                  const tooltipAlign =
                    colIdx < 5 ? 'left' : colIdx >= columns.length - 5 ? 'right' : undefined
                  return (
                    <div key={col[0]!.date} className="activity-heat-col" role="row">
                      {col.map((cell, dayIdx) => {
                        if (!cell.inRange) {
                          return <div key={cell.date} className="activity-heat-cell-pad" aria-hidden="true" />
                        }
                        const label = cell.count > 0
                          ? t.dashboard.heatmapDayActive(cell.date, cell.count)
                          : t.dashboard.heatmapDayEmpty(cell.date)
                        return (
                          <button
                            key={cell.date}
                            ref={(el) => {
                              if (el) cellRefs.current.set(cell.date, el)
                              else cellRefs.current.delete(cell.date)
                            }}
                            type="button"
                            role="gridcell"
                            tabIndex={cell.date === effectiveFocusDate ? 0 : -1}
                            aria-label={label}
                            className="activity-heat-cell"
                            data-level={cell.level}
                            data-tooltip={label}
                            data-tooltip-align={tooltipAlign}
                            data-tooltip-open={activeDate === cell.date ? 'true' : undefined}
                            onFocus={() => setFocusedDate(cell.date)}
                            onKeyDown={(event) => handleCellKeyDown(event, colIdx, dayIdx, cell.date)}
                            onClick={() => setActiveDate((current) => (current === cell.date ? null : cell.date))}
                            onBlur={() => setActiveDate((current) => (current === cell.date ? null : current))}
                          />
                        )
                      })}
                    </div>
                  )
                })}
              </div>
            </div>
          </div>
        </div>

        <div className="mt-3 flex items-center justify-end text-[11px] text-ghost">
          <span className="inline-flex items-center gap-1">
            <span>{t.dashboard.heatmapLess}</span>
            {LEGEND_LEVELS.map((lv) => (
              <i key={lv} className="activity-heat-swatch" data-level={lv} aria-hidden="true" />
            ))}
            <span>{t.dashboard.heatmapMore}</span>
          </span>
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
