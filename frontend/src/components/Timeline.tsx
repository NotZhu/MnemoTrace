import { useState } from 'react'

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
  hm: string
}

interface TimelineMonthGroup {
  key: string
  year: string | null
  month: number | null
  showYear: boolean
  items: Array<TimelineItem & { stamp: ParsedStamp }>
}

function factDateOnly(fact: FactItem): string {
  return splitStamp(formatDateTime(fact.valid_at ?? fact.recorded_at)).date
}

function parseStamp(iso: string | null | undefined): ParsedStamp {
  const full = formatDateTime(iso)
  const { date, time } = splitStamp(full)
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(date)
  const hm = /^\d{2}:\d{2}:\d{2}$/.test(time)
    ? (time === '00:00:00' ? '' : time.slice(0, 5))
    : time
  if (!match) {
    return { full, date, year: null, month: null, day: null, hm }
  }
  return {
    full,
    date,
    year: match[1],
    month: Number(match[2]),
    day: match[3],
    hm,
  }
}

function groupByMonth(items: TimelineItem[]): TimelineMonthGroup[] {
  const groups: TimelineMonthGroup[] = []
  let lastYear: string | null = null

  for (const item of items) {
    const stamp = parseStamp(item.entry.fact.valid_at ?? item.entry.fact.recorded_at)
    const key = stamp.year && stamp.month ? `${stamp.year}-${stamp.month}` : 'other'
    let group = groups[groups.length - 1]
    if (!group || group.key !== key) {
      const showYear = Boolean(stamp.year && stamp.year !== lastYear)
      if (stamp.year) lastYear = stamp.year
      group = {
        key,
        year: stamp.year,
        month: stamp.month,
        showYear,
        items: [],
      }
      groups.push(group)
    }
    group.items.push({ ...item, stamp })
  }

  return groups
}

function dotClass(validity: FactValidity): string {
  if (validity === 'current') return 'timeline-live-dot'
  if (validity === 'upcoming') return 'timeline-upcoming-dot'
  return 'timeline-old-dot'
}

export function Timeline({ items }: { items: TimelineItem[] }) {
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => new Set())
  const groups = groupByMonth(items)

  const toggle = (factId: string) => {
    setExpanded((previous) => {
      const next = new Set(previous)
      if (next.has(factId)) next.delete(factId)
      else next.add(factId)
      return next
    })
  }

  return (
    <div className="relative space-y-5">
      {groups.map((group) => (
        <section key={group.key} aria-label={group.year && group.month ? `${group.year} 年 ${group.month} 月` : undefined}>
          {group.month !== null && (
            <div className="mb-2 flex items-center gap-4">
              <span className="w-[62px] shrink-0 text-right text-sm font-medium tabular-nums text-brand-cyan">
                {group.month}月
              </span>
              <span aria-hidden="true" className="w-3 shrink-0" />
              <div className="flex min-w-0 flex-1 items-center gap-3">
                {group.showYear && group.year && (
                  <span className="shrink-0 text-base font-medium leading-none tracking-tight tabular-nums text-brand-cyan">
                    {group.year}年
                  </span>
                )}
                <div aria-hidden="true" className="h-px flex-1 border-t border-control-line/70" />
              </div>
            </div>
          )}
          <ul>
            {group.items.map(({ entry, validity, stamp }, index) => {
              const { fact, superseded } = entry
              const prevStamp = index > 0 ? group.items[index - 1].stamp : null
              const sameDay = Boolean(prevStamp && stamp.date && prevStamp.date === stamp.date)
              const sameMinute = Boolean(sameDay && prevStamp && prevStamp.hm === stamp.hm)
              const invalidAt = formatDateTime(fact.invalid_at)
              const validityLabel = t.facts.validity[validity]
              const isExpired = validity === 'expired'
              const isOpen = expanded.has(fact.fact_id)
              const hasHistory = superseded.length > 0

              return (
                <li key={fact.fact_id} className="relative flex items-start gap-4 py-2">
                  <time
                    dateTime={fact.valid_at ?? fact.recorded_at ?? undefined}
                    data-tooltip={stamp.full || undefined}
                    className="w-[62px] shrink-0 pt-0.5 text-right tabular-nums leading-tight"
                  >
                    {!sameDay ? (
                      <>
                        {stamp.day ? (
                          <span className="block text-sm font-medium text-slate-100">
                            {stamp.day}日
                          </span>
                        ) : (
                          <span className="block text-xs text-brand-cyan">{stamp.date}</span>
                        )}
                        {stamp.hm && <span className="mt-0.5 block text-xs text-brand-cyan">{stamp.hm}</span>}
                      </>
                    ) : !sameMinute && stamp.hm ? (
                      <span className="block text-xs text-brand-cyan">{stamp.hm}</span>
                    ) : null}
                  </time>
                  <div className="relative flex w-3 shrink-0 justify-center self-stretch">
                    {index < group.items.length - 1 && (
                      <span
                        aria-hidden="true"
                        className="timeline-rail absolute -bottom-[17px] left-1/2 top-[19px] w-px -translate-x-1/2"
                      />
                    )}
                    <span
                      role="img"
                      aria-label={validityLabel}
                      data-tooltip={isExpired && invalidAt ? `${validityLabel} · ${invalidAt}` : validityLabel}
                      className={cx(
                        'relative z-10 mt-[5px] h-2.5 w-2.5 shrink-0 rounded-full',
                        dotClass(validity),
                      )}
                    />
                  </div>
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1">
                      <span
                        className={cx(
                          'break-words text-sm leading-relaxed',
                          isExpired ? 'text-ghost line-through opacity-80' : 'text-slate-100',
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
                          className="rounded-md px-1.5 py-0.5 text-xs text-ghost/80 transition hover:bg-selected hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-cyan"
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
                </li>
              )
            })}
          </ul>
        </section>
      ))}
    </div>
  )
}
