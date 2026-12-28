import { type ReactNode, useMemo, useState } from 'react'

import type { TimelineEntry } from '../lib/api'
import { copy as t } from '../lib/copy'
import type { FactValidity } from '../lib/factValidity'
import { formatTemporal, temporalStamp, timelineText } from '../lib/format'
import { calendarDate, monthKeyOf } from '../lib/temporal'
import { cx } from './ui'

export interface TimelineItem {
  entry: TimelineEntry
  validity: FactValidity
}

interface TimelineDayGroup {
  key: string
  dateLabel: string
  day: string | null
  weekday: string | null
  items: Array<TimelineItem & { stamp: ReturnType<typeof temporalStamp> }>
}

interface TimelineMonthGroup {
  renderKey: string
  key: string
  year: string | null
  month: number | null
  days: TimelineDayGroup[]
}

function groupByMonthAndDay(items: TimelineItem[], zone: string): TimelineMonthGroup[] {
  const groups: TimelineMonthGroup[] = []

  for (const item of items) {
    const stamp = temporalStamp(item.entry.fact.valid_at, zone)
    const parts = stamp.calendar
    const monthKey = parts ? monthKeyOf(parts.year, parts.month) : stamp.full
    let monthGroup = groups[groups.length - 1]
    if (!monthGroup || monthGroup.key !== monthKey) {
      monthGroup = {
        key: monthKey,
        renderKey: item.entry.fact.fact_id,
        year: parts?.year ?? null,
        month: parts ? Number(parts.month) : null,
        days: [],
      }
      groups.push(monthGroup)
    }

    const dayKey = parts ? monthKey + '-' + parts.day : stamp.full || item.entry.fact.fact_id
    let dayGroup = monthGroup.days[monthGroup.days.length - 1]
    if (!dayGroup || dayGroup.key !== dayKey) {
      dayGroup = {
        key: dayKey,
        dateLabel: stamp.full,
        day: parts?.day ?? null,
        weekday: parts ? t.timeline.weekdays[calendarDate(parts).getUTCDay()] : null,
        items: [],
      }
      monthGroup.days.push(dayGroup)
    }
    dayGroup.items.push({ ...item, stamp })
  }

  return groups
}

export function Timeline({
  zone,
  items,
  bottomAction,
}: {
  zone: string
  items: TimelineItem[]
  bottomAction?: ReactNode
}) {
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => new Set())
  const groups = useMemo(() => groupByMonthAndDay(items, zone), [items, zone])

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
          key={group.renderKey}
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
                  <span className="timeline-l2-day-wd">{dayGroup.dateLabel}</span>
                )}
              </div>

              <ul className="timeline-l2-list">
                {dayGroup.items.map(({ entry, validity, stamp }) => {
                  const { fact, superseded } = entry
                  const invalidAt = formatTemporal(fact.invalid_at, zone)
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
                            {timelineText(fact, zone)}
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
                                <span className="shrink-0 font-mono text-[11px] tabular-nums text-ghost/80">{formatTemporal(old.valid_at, zone)}</span>
                                <span className="min-w-0 break-words">{timelineText(old, zone)}</span>
                              </div>
                            ))}
                            <div className="timeline-diff-add flex items-baseline gap-2.5 px-3 py-1.5">
                              <span aria-hidden="true" className="w-2.5 shrink-0 font-mono font-bold text-brand-mint">+</span>
                              <span className="shrink-0 font-mono text-[11px] tabular-nums text-ghost/80">{formatTemporal(fact.valid_at, zone)}</span>
                              <span className="min-w-0 break-words">{timelineText(fact, zone)}</span>
                            </div>
                          </div>
                        )}
                      </div>

                      <time
                        dateTime={fact.valid_at?.value}
                        data-tooltip={stamp.full || undefined}
                        data-tooltip-align="right"
                        className="mt-0.5 shrink-0 text-[11.5px] tabular-nums text-ghost/75"
                      >
                        {stamp.timeText}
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
