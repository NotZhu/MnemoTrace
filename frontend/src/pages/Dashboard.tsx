import { ActivityHeatmap } from '../components/ActivityHeatmap'
import { DashboardHighlights } from '../components/DashboardHighlights'
import { ErrorState, PageHeader, Spinner, StatCard } from '../components/ui'
import { useFacts, useSpaceStats } from '../hooks/queries'
import { copy as t } from '../lib/copy'

export default function Dashboard() {
  const stats = useSpaceStats()
  const recentFacts = useFacts({ state: 'all', limit: 4 })
  const counts = stats.data
  const firstFactsPage = recentFacts.data?.pages?.[0]

  const totalFacts = counts ? counts.current_fact_count + counts.historical_fact_count : 0
  const liveShare = totalFacts > 0 ? Math.round((counts!.current_fact_count / totalFacts) * 100) : 0
  const historicalShare = totalFacts > 0 ? 100 - liveShare : 0

  return (
    <div className="flex flex-1 flex-col gap-5">
      <PageHeader title={t.dashboard.title} />

      {stats.isError && (
        <ErrorState
          message={stats.error.message}
          isRetrying={stats.isFetching}
          onRetry={() => { void stats.refetch() }}
        />
      )}

      {stats.isLoading && <Spinner fullArea />}
      {counts && (
        <>
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
            <StatCard
              label={t.dashboard.statLive}
              value={counts.current_fact_count}
              meta={totalFacts > 0 ? t.dashboard.statShare(liveShare) : t.dashboard.statEmptyFacts}
              progress={liveShare}
              description={t.dashboard.descLive}
            />
            <StatCard
              label={t.dashboard.statHistorical}
              value={counts.historical_fact_count}
              meta={totalFacts > 0 ? t.dashboard.statShare(historicalShare) : t.dashboard.statArchived}
              progress={historicalShare}
              description={t.dashboard.descHistorical}
            />
            <StatCard
              label={t.dashboard.statSessions}
              value={counts.session_count}
              meta={
                counts.session_count > 0
                  ? t.dashboard.statAvgFacts(Math.round(totalFacts / counts.session_count))
                  : t.dashboard.statEmptySessions
              }
              description={t.dashboard.descSessions}
            />
            <StatCard
              label={t.dashboard.statMessages}
              value={counts.message_count}
              meta={
                counts.session_count > 0
                  ? t.dashboard.statAvgMessages(Math.round(counts.message_count / counts.session_count))
                  : t.dashboard.statRawArchive
              }
              description={t.dashboard.descMessages}
            />
          </div>

          <ActivityHeatmap dailyCounts={counts.daily_fact_counts} />

          <DashboardHighlights
            recentFacts={firstFactsPage?.items ?? []}
            recentFactsLoading={recentFacts.isLoading}
            recentFactsError={recentFacts.isError ? recentFacts.error.message : null}
            recentFactsRetrying={recentFacts.isFetching}
            onRetryRecentFacts={() => { void recentFacts.refetch() }}
            labelCounts={counts.label_counts}
            serverTime={firstFactsPage?.evaluated_at}
          />
        </>
      )}
    </div>
  )
}
