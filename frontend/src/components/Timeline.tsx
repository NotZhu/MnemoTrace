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

function factDateOnly(fact: FactItem): string {
  return splitStamp(formatDateTime(fact.valid_at ?? fact.recorded_at)).date
}

function dotClass(validity: FactValidity): string {
  if (validity === 'current') return 'timeline-live-dot'
  if (validity === 'upcoming') return 'timeline-upcoming-dot'
  return 'timeline-old-dot'
}

export function Timeline({ items }: { items: TimelineItem[] }) {
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => new Set())

  const toggle = (factId: string) => {
    setExpanded((previous) => {
      const next = new Set(previous)
      if (next.has(factId)) next.delete(factId)
      else next.add(factId)
      return next
    })
  }

  return (
    <div className="relative">
      <ul className="space-y-1">
        {items.map(({ entry, validity }, index) => {
          const { fact, superseded } = entry
          const { date, time } = splitStamp(formatDateTime(fact.valid_at ?? fact.recorded_at))
          const invalidAt = formatDateTime(fact.invalid_at)
          const validityLabel = t.facts.validity[validity]
          const isExpired = validity === 'expired'
          const isOpen = expanded.has(fact.fact_id)
          const hasHistory = superseded.length > 0
          return (
            <li key={fact.fact_id} className="relative flex items-start gap-4 py-2.5">
              {index < items.length - 1 && (
                <span
                  aria-hidden="true"
                  className="timeline-rail absolute -bottom-3 left-[109px] top-[28px] w-px -translate-x-1/2"
                />
              )}
              <time className="w-[88px] shrink-0 pt-0.5 text-right tabular-nums leading-tight text-brand-cyan">
                <span className="block text-[11.5px]">{date}</span>
                {time && <span className="block text-[10px] text-brand-cyan/55">{time}</span>}
              </time>
              <span
                role="img"
                aria-label={validityLabel}
                title={isExpired && invalidAt ? `${validityLabel} · ${invalidAt}` : validityLabel}
                className={cx(
                  'relative z-10 mt-[5px] h-2.5 w-2.5 shrink-0 rounded-full',
                  dotClass(validity),
                )}
              />
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1">
                  <span
                    className={cx(
                      'break-words text-sm leading-relaxed',
                      isExpired ? 'text-ghost line-through opacity-80' : 'text-slate-100',
                    )}
                    title={isExpired && invalidAt ? `${validityLabel} · ${invalidAt}` : undefined}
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
    </div>
  )
}
