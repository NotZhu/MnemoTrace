import { useOutletContext } from 'react-router-dom'
import { useMemo, useState } from 'react'

import { Button, ErrorState, PageHeader, Spinner } from '../components/ui'
import { PageEmptyState } from '../components/PageEmptyState'
import { Timeline } from '../components/Timeline'
import { TimelineCalendar } from '../components/TimelineCalendar'
import { useTimeline, useTimelineMonth, useTimelineMonths } from '../hooks/queries'
import { copy as t } from '../lib/copy'
import { factTimestamp, factValidity } from '../lib/factValidity'
import { monthKeyOf, parseMonthKey } from '../lib/temporal'
import { useAuth } from '../store/auth'
import { useTimelineView } from '../store/timelineView'

export default function TimelinePage() {
  const zone = useOutletContext<string>()
  const spaceId = useAuth((s) => s.spaceId)
  const viewMode = useTimelineView((s) => s.mode)
  const setMode = useTimelineView(s => s.setMode)
  const calendar = viewMode === 'calendar'
  const [target, setTarget] = useState<{ spaceId: typeof spaceId; year: number; month: number } | null>(null)
  const list = useTimeline(!calendar)
  const index = useTimelineMonths(calendar, zone)
  const months = index.data ?? []
  const active = target && target.spaceId === spaceId ? target : parseMonthKey(months[0] ?? '')
  const hasRecords = !!active && months.includes(monthKeyOf(active.year, active.month))
  const details = useTimelineMonth(calendar && hasRecords ? active : null, zone)
  const isMonthReady = hasRecords
    ? details.isSuccess && !details.isFetching
    : index.isSuccess && !index.isFetching
  const items = useMemo(() => {
    const monthPages = hasRecords && details.data ? [details.data] : []
    const pages = calendar ? monthPages : list.data?.pages ?? []
    return pages.flatMap((page) => {
      const evaluatedAt = factTimestamp(page.evaluated_at)
      return page.items.map((entry) => ({ entry, validity: factValidity(entry.fact, evaluatedAt) }))
    })
  }, [calendar, hasRecords, details.data, list.data])
  const listError = list.error?.message ?? list.paginationError
  const hasOlder = Boolean(list.hasNextPage && !list.isFetchNextPageError)
  const calendarError = index.error?.message ?? (hasRecords ? details.error?.message : undefined)
  const activeError = calendar ? calendarError : listError
  const loading = calendar ? index.isLoading : list.isLoading
  const populated = calendar ? months.length > 0 : items.length > 0

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <PageHeader title={t.timeline.title} />
      {calendar && <p className="mb-2 text-xs text-ghost">日历仅展示日期明确的记忆，计划按成立日显示。
        <button className="text-brand-cyan" onClick={() => setMode('list')}>查看完整时间线</button>
      </p>}

      {activeError && (
        <ErrorState
          message={activeError}
          isRetrying={calendar ? index.isFetching || details.isFetching : list.isFetching}
          onRetry={() => {
            if (calendar) {
              void (index.error ? index.refetch() : details.refetch())
            } else if (list.isFetchNextPageError && !list.paginationError) {
              void list.fetchNextPage()
            } else {
              void list.refetch()
            }
          }}
        />
      )}

      {loading ? (
        <Spinner fullArea />
      ) : (
        <div className="flex flex-1 flex-col">
          {populated ? (
            calendar && active ? (
              <TimelineCalendar
                zone={zone}
                key={spaceId}
                year={active.year}
                month={active.month}
                items={items}
                allMonths={months}
                isFetchingMonth={details.isFetching}
                isMonthReady={isMonthReady}
                onChangeMonth={(y, m) => setTarget({ spaceId, year: y, month: m })}
              />
            ) : (
              <Timeline
                zone={zone}
                items={items}
                bottomAction={hasOlder ? (
                  <Button
                    variant="subtle"
                    size="sm"
                    loading={list.isFetchingNextPage}
                    disabled={list.isFetching || Boolean(listError)}
                    onClick={() => { void list.fetchNextPage() }}
                  >
                    {t.facts.loadMore}
                  </Button>
                ) : undefined}
              />
            )
          ) : !activeError ? (
            <PageEmptyState title={t.timeline.emptyTitle} />
          ) : null}
        </div>
      )}
    </div>
  )
}
