import { type ReactNode, useMemo, useState } from 'react'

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
  days: TimelineDayGroup[]
}

function factDateOnly(fact: FactItem): string {
  return splitStamp(formatDateTime(fact.valid_at?.value ?? fact.created_at)).date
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
  return { full, date, year, month, day, weekday, hm }
}

function monthKeyFromParts(year: string, month: number): string {
  return `${year}-${String(month).padStart(2, '0')}`
}

function groupByMonthAndDay(items: TimelineItem[]): TimelineMonthGroup[] {
  const groups: TimelineMonthGroup[] = []

  for (const item of items) {
    const stamp = parseStamp(item.entry.fact.valid_at?.value ?? item.entry.fact.created_at)
    const monthKey = stamp.year && stamp.month ? monthKeyFromParts(stamp.year, stamp.month) : 'other'
    let monthGroup = groups[groups.length - 1]
    if (!monthGroup || monthGroup.key !== monthKey) {
      monthGroup = {
        key: monthKey,
        year: stamp.year,
        month: stamp.month,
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

export function Timeline({
  items,
  bottomAction,
}: {
  items: TimelineItem[]
  bottomAction?: ReactNode
}) {
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => new Set())
  const groups = useMemo(() => groupByMonthAndDay(items), [items])

  const toggle = (factId: string) => {
    setExpanded((previous) => {
      const next = new Set(previous)
      if (next.has(factId)) next.delete(factId)
      else next.add(factId)
      return next
    })
  }

  return (
    <div className="timeline-l2-wrap">
      {groups.map((group) => (
        <section
          key={group.key}
          className="timeline-l2-month-sec"
          aria-label={group.year && group.month ? `${group.year} 年 ${group.month} 月` : undefined}
        >
          {group.month !== null && (
            <div className="timeline-l2-month-bar tabular-nums">
              <span>{group.year ? `${group.year}年 ${group.month}月` : `${group.month}月`}</span>
              <i aria-hidden="true" />
            </div>
          )}

          {group.days.map((dayGroup) => (
            <div key={dayGroup.key} className="timeline-l2-day-row">
              <div className="timeline-l2-date tabular-nums">
                {dayGroup.day ? (
                  <>
                    <span className="timeline-l2-day-big">{dayGroup.day}</span>
                    {dayGroup.weekday && <span className="timeline-l2-day-wd">{dayGroup.weekday}</span>}
                  </>
                ) : (
                  <span className="timeline-l2-day-wd">{dayGroup.date}</span>
                )}
              </div>

              <ul className="timeline-l2-list">
                {dayGroup.items.map(({ entry, validity, stamp }) => {
                  const { fact, superseded } = entry
                  const invalidAt = formatDateTime(fact.invalid_at?.value)
                  const validityLabel = t.facts.validity[validity]
                  const isExpired = validity === 'expired'
                  const isUpcoming = validity === 'upcoming'
                  const isOpen = expanded.has(fact.fact_id)
                  const hasHistory = superseded.length > 0

                  return (
                    <li
                      key={fact.fact_id}
                      data-timeline-fact={fact.fact_id}
                      data-validity={validity}
                      className="timeline-l2-item"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
                          <span
                            className={cx(
                              'break-words text-[13.5px] leading-relaxed',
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
                        dateTime={fact.valid_at?.value ?? fact.created_at ?? undefined}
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
        </section>
      ))}

      {bottomAction && <div className="timeline-load-more mt-4">{bottomAction}</div>}
    </div>
  )
}
