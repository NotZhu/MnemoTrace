import { useMemo, useState } from 'react'

import { Button, ErrorState, PageHeader, Spinner } from '../components/ui'
import { PageEmptyState } from '../components/PageEmptyState'
import { Timeline } from '../components/Timeline'
import { TimelineCalendar } from '../components/TimelineCalendar'
import { useTimeline, useTimelineMonth, useTimelineMonths } from '../hooks/queries'
import { copy as t } from '../lib/copy'
import { factTimestamp, factValidity } from '../lib/factValidity'
import { useAuth } from '../store/auth'
import { useTimelineView } from '../store/timelineView'

export default function TimelinePage() {
  const spaceId = useAuth((s) => s.spaceId)
  const viewMode = useTimelineView((s) => s.mode)
  const calendar = viewMode === 'calendar'
  const [target, setTarget] = useState<{ spaceId: typeof spaceId; year: number; month: number } | null>(null)
  const list = useTimeline(!calendar)
  const index = useTimelineMonths(calendar)
  const months = index.data ?? []
  const [year, month] = (months[0] ?? '1970-01').split('-').map(Number)
  const active = target && target.spaceId === spaceId ? target : { year, month }
  const key = `${active.year}-${String(active.month).padStart(2, '0')}`
  const hasRecords = months.includes(key)
  const details = useTimelineMonth(active.year, active.month, calendar && hasRecords)
  const isMonthReady = hasRecords
    ? details.isSuccess && !details.isFetching
    : index.isSuccess && !index.isFetching
  const items = useMemo(() => {
    const pages = calendar ? (hasRecords && details.data ? [details.data] : []) : list.data?.pages ?? []
    return pages.flatMap((page) => {
      const evaluatedAt = factTimestamp(page.evaluated_at)
      return page.items.map((entry) => ({ entry, validity: factValidity(entry.fact, evaluatedAt) }))
    })
  }, [calendar, hasRecords, details.data, list.data])
  const listError = list.error?.message ?? list.paginationError
  const hasOlder = Boolean(list.hasNextPage && !list.isFetchNextPageError)
  const activeError = calendar ? index.error?.message ?? (hasRecords && details.error?.message) : listError
  const loading = calendar ? index.isLoading : list.isLoading
  const populated = calendar ? months.length > 0 : items.length > 0

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <PageHeader title={t.timeline.title} />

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
            viewMode === 'calendar' ? (
              <TimelineCalendar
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
