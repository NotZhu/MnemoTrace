import { useEffect, useMemo, useRef, type CSSProperties } from 'react'
import { useNavigate } from 'react-router-dom'

import { ErrorState, Spinner } from './ui'
import type { FactItem } from '../lib/api'
import { copy as t } from '../lib/copy'
import { factTimestamp, factValidity } from '../lib/factValidity'
import type { Category } from '../types'

const MAX_RECENT_FACTS = 4

export interface CategoryGroupSpec {
  key: string
  label: string
  members: readonly Category[]
}

export const CATEGORY_GROUPS: readonly CategoryGroupSpec[] = [
  { key: 'personal', label: '个人与经历', members: ['personal_details', 'family', 'milestones'] },
  { key: 'work', label: '工作与技术', members: ['professional_details', 'technology'] },
  { key: 'health', label: '健康与运动', members: ['health', 'sports'] },
  { key: 'life', label: '生活与消费', members: ['food', 'travel', 'fashion', 'user_preferences'] },
  { key: 'interest', label: '兴趣与文娱', members: ['hobbies', 'music', 'entertainment'] },
]

export interface CategoryDistributionItem {
  key: string
  label: string
  count: number
  pct: number
  barWidth: number
}

/** 将 14 个细分标签按 5 个大类聚合；只要存在已分类事实就展示全部 5 类（0 条置底），进度条与真实占比一致。 */
export function buildCategoryDistribution(
  labelCounts: Readonly<Record<string, number>> | undefined,
): CategoryDistributionItem[] {
  if (!labelCounts) return []

  const grouped = CATEGORY_GROUPS.map((group) => {
    const count = group.members.reduce((sum, member) => {
      const value = labelCounts[member] ?? 0
      return sum + (Number.isFinite(value) && value > 0 ? value : 0)
    }, 0)
    return { key: group.key, label: group.label, count }
  })

  const total = grouped.reduce((sum, item) => sum + item.count, 0)
  if (total === 0) return []

  return grouped
    .sort((a, b) => b.count - a.count)
    .map((item) => {
      const pct = item.count === 0 ? 0 : Math.max(1, Math.round((item.count / total) * 100))
      return { ...item, pct, barWidth: pct }
    })
}

export function formatFactDate(iso: string | null | undefined, nowMs: number = Date.now()): string {
  if (!iso) return ''
  const parsed = Date.parse(iso)
  if (Number.isNaN(parsed)) return iso.slice(0, 10)

  const d = new Date(parsed)
  const now = new Date(nowMs)
  const sameYear = d.getFullYear() === now.getFullYear()
  const dayDiff = Math.round(
    (new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
      - new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()) / 86_400_000,
  )
  if (dayDiff === 0) return '今天'
  if (dayDiff === 1) return '昨天'
  const mm = String(d.getMonth() + 1).padStart(2, '0')
  const dd = String(d.getDate()).padStart(2, '0')
  return sameYear ? `${mm}/${dd}` : `${d.getFullYear()}/${mm}/${dd}`
}

interface DashboardHighlightsProps {
  recentFacts: readonly FactItem[]
  recentFactsLoading?: boolean
  recentFactsError?: string | null
  recentFactsRetrying?: boolean
  onRetryRecentFacts?: () => void
  labelCounts?: Readonly<Record<string, number>>
  serverTime?: string | null
}

export function DashboardHighlights({
  recentFacts,
  recentFactsLoading = false,
  recentFactsError = null,
  recentFactsRetrying = false,
  onRetryRecentFacts,
  labelCounts,
  serverTime,
}: DashboardHighlightsProps) {
  const navigate = useNavigate()
  const strumTimers = useRef<Map<HTMLElement, number>>(new Map())

  useEffect(() => {
    const timers = strumTimers.current
    return () => {
      timers.forEach((id) => window.clearTimeout(id))
      timers.clear()
    }
  }, [])

  const strumCategoryRow = (row: HTMLDivElement) => {
    if (typeof window === 'undefined') return
    const prev = strumTimers.current.get(row)
    if (prev !== undefined) window.clearTimeout(prev)
    row.classList.add('is-strumming')
    const id = window.setTimeout(() => {
      row.classList.remove('is-strumming')
      strumTimers.current.delete(row)
    }, 280)
    strumTimers.current.set(row, id)
  }
  const visibleFacts = useMemo(
    () => recentFacts.slice(0, MAX_RECENT_FACTS),
    [recentFacts],
  )
  const categories = useMemo(
    () => buildCategoryDistribution(labelCounts),
    [labelCounts],
  )
  const evaluatedAt = serverTime ? factTimestamp(serverTime) : BigInt(Date.now()) * 1000n

  return (
    <section className="grid flex-1 grid-cols-1 items-stretch gap-4 lg:grid-cols-[minmax(0,1.45fr)_minmax(0,1fr)]">
      {/* 左卡：近期事实 */}
      <div className="card flex min-h-[220px] flex-col px-[22px] py-5">
        <div className="mb-3 flex items-center justify-between gap-3">
          <h2 className="text-[13px] font-semibold text-foreground">{t.dashboard.recentFactsTitle}</h2>
          <button
            type="button"
            onClick={() => navigate('/facts')}
            className="text-xs text-ghost transition-colors hover:text-foreground"
          >
            {t.dashboard.categoryDistAll}
          </button>
        </div>

        {recentFactsError && visibleFacts.length === 0 ? (
          <div className="flex flex-1 items-center justify-center py-4">
            <ErrorState
              message={recentFactsError}
              isRetrying={recentFactsRetrying}
              onRetry={onRetryRecentFacts}
            />
          </div>
        ) : recentFactsLoading && visibleFacts.length === 0 ? (
          <Spinner fullArea />
        ) : visibleFacts.length === 0 ? (
          <div className="flex flex-1 items-center justify-center py-6 text-xs text-ghost">
            {t.dashboard.recentFactsEmpty}
          </div>
        ) : (
          <div className="flex flex-col">
            {recentFactsError && (
              <div className="mb-3">
                <ErrorState
                  message={recentFactsError}
                  isRetrying={recentFactsRetrying}
                  onRetry={onRetryRecentFacts}
                />
              </div>
            )}
            {visibleFacts.map((fact) => {
              const validity = factValidity(fact, evaluatedAt)
              const dateText = formatFactDate(fact.created_at)
              return (
                <div
                  key={fact.fact_id}
                  className="border-b border-line/45 py-1 first:pt-0 last:border-b-0 last:pb-0"
                >
                  <div className="py-2">
                    <p
                      className={`truncate text-[13.5px] leading-[1.45] text-foreground ${
                        validity === 'expired' ? 'line-through opacity-60' : ''
                      }`}
                    >
                      {validity === 'upcoming' && (
                        <span className="mr-2 text-xs text-ghost">{t.facts.validity.upcoming}</span>
                      )}
                      {fact.text}
                    </p>
                    {dateText && (
                      <span className="mt-1 block text-[11.5px] tabular-nums text-ghost">{dateText}</span>
                    )}
                  </div>
                </div>
              )
            })}
          </div>
        )}
      </div>

      {/* 右卡：记忆分类分布 */}
      <div className="card flex min-h-[220px] flex-col px-[22px] py-5">
        <div className="mb-4 flex items-center justify-between gap-3">
          <h2 className="text-[13px] font-semibold text-foreground">{t.dashboard.categoryDistTitle}</h2>
          <button
            type="button"
            onClick={() => navigate('/facts')}
            className="text-xs text-ghost transition-colors hover:text-foreground"
          >
            {t.dashboard.categoryDistAll}
          </button>
        </div>

        {categories.length === 0 ? (
          <div className="flex flex-1 items-center justify-center py-6 text-xs text-ghost">
            {t.dashboard.categoryDistEmpty}
          </div>
        ) : (
          <div className="flex flex-1 flex-col justify-between gap-4">
            {categories.map((item, index) => (
              <div
                key={item.key}
                className="category-row"
                onMouseEnter={item.count > 0 ? (event) => strumCategoryRow(event.currentTarget) : undefined}
              >
                <div className="mb-1.5 flex items-baseline justify-between gap-2 text-[13px]">
                  <span className={`truncate ${item.count > 0 ? 'text-foreground' : 'text-ghost'}`}>
                    {item.label}
                  </span>
                  <span className="shrink-0 text-xs tabular-nums text-ghost">
                    {t.dashboard.categoryDistCount(item.count)}
                  </span>
                </div>
                <div
                  className="h-[5px] overflow-hidden rounded-full"
                  style={{ background: 'rgb(var(--memory-border) / 34%)' }}
                >
                  <div
                    className="category-bar-fill h-full rounded-full"
                    style={{
                      width: `${item.barWidth}%`,
                      background: 'rgb(var(--memory-accent))',
                      '--bar-delay': `${index * 70}ms`,
                    } as CSSProperties}
                  />
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    </section>
  )
}
