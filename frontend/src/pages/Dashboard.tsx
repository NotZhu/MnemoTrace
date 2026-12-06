import { Database, History, MessageSquare, MessagesSquare } from 'lucide-react'

import { ErrorState, PageHeader, Spinner, StatCard } from '../components/ui'
import { useSpaceStats } from '../hooks/queries'
import { copy as t } from '../lib/copy'

export default function Dashboard() {
  const stats = useSpaceStats()
  const counts = stats.data

  return (
    <div className="space-y-6">
      <PageHeader title={t.dashboard.title} />

      {stats.isError && (
        <ErrorState
          message={stats.error.message}
          isRetrying={stats.isFetching}
          onRetry={() => { void stats.refetch() }}
        />
      )}

      {stats.isLoading && <Spinner label={t.dashboard.loading} />}
      {counts && (
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
          <StatCard label={t.dashboard.statLive} value={counts.current_fact_count} accent="mint"
            icon={<Database className="h-5 w-5" aria-hidden="true" />} />
          <StatCard label={t.dashboard.statHistorical} value={counts.historical_fact_count} accent="amber"
            icon={<History className="h-5 w-5" aria-hidden="true" />} />
          <StatCard label={t.dashboard.statSessions} value={counts.session_count} accent="violet"
            icon={<MessagesSquare className="h-5 w-5" aria-hidden="true" />} />
          <StatCard label={t.dashboard.statMessages} value={counts.message_count}
            icon={<MessageSquare className="h-5 w-5" aria-hidden="true" />} />
        </div>
      )}
    </div>
  )
}
