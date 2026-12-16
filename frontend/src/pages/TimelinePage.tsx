import { Button, ErrorState, PageHeader, Spinner } from '../components/ui'
import { PageEmptyState } from '../components/PageEmptyState'
import { Timeline } from '../components/Timeline'
import { useTimeline } from '../hooks/queries'
import { copy as t } from '../lib/copy'
import { factTimestamp, factValidity } from '../lib/factValidity'

export default function TimelinePage() {
  const list = useTimeline()
  const items = list.data?.pages.flatMap((page) => {
    const evaluatedAt = factTimestamp(page.evaluated_at)
    return page.items.map((entry) => ({
      entry,
      validity: factValidity(entry.fact, evaluatedAt),
    }))
  }) ?? []
  const listError = list.error?.message ?? list.paginationError
  const hasMore = Boolean(list.hasNextPage && !list.isFetchNextPageError)

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <PageHeader title={t.timeline.title} />
      {listError && (
        <ErrorState
          message={listError}
          isRetrying={list.isFetching}
          onRetry={() => {
            void (list.isFetchNextPageError && !list.paginationError ? list.fetchNextPage() : list.refetch())
          }}
        />
      )}

      {list.isLoading ? (
        <Spinner fullArea />
      ) : list.data ? (
        <div className="flex flex-1 flex-col">
          {items.length ? (
            <>
              <Timeline items={items} />
              {hasMore && (
                <div className="mt-4 flex justify-center">
                  <Button
                    variant="ghost"
                    className="h-8 rounded-[10px] px-3.5 py-0 text-xs"
                    loading={list.isFetchingNextPage}
                    disabled={list.isFetching || Boolean(listError)}
                    onClick={() => { void list.fetchNextPage() }}
                  >
                    {t.facts.loadMore}
                  </Button>
                </div>
              )}
            </>
          ) : !listError ? (
            <PageEmptyState title={t.timeline.emptyTitle} />
          ) : null}
        </div>
      ) : null}
    </div>
  )
}
