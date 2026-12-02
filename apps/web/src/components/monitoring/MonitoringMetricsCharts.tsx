import type {
  ConnectorMetricsBreakdown,
  MonitoringTrendBucket,
  StatusCountBreakdown,
} from '../../types/monitoring.ts'
import { Card, CardContent, CardHeader, CardTitle } from '../ui/Card.tsx'
import { formatRunDuration } from '../pipelines/runHelpers.ts'

export function StatusDistributionBar({
  counts,
}: {
  counts: StatusCountBreakdown
}) {
  const segments = [
    { label: 'Completed', count: counts.completed, color: 'bg-emerald-500' },
    {
      label: 'Active (Run/Retry/Recover)',
      count:
        counts.pending + counts.running + counts.retrying + counts.recovering,
      color: 'bg-sky-500',
    },
    { label: 'Cancelled', count: counts.cancelled, color: 'bg-amber-500' },
    {
      label: 'Intervention',
      count: counts.interventionRequired,
      color: 'bg-orange-600',
    },
    { label: 'Failed', count: counts.failed, color: 'bg-rose-500' },
  ]

  return (
    <Card className="dark:border-zinc-800 dark:bg-zinc-900">
      <CardHeader className="px-4 py-3 dark:border-zinc-800">
        <CardTitle className="dark:text-zinc-100">
          Run Status Distribution
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3 p-4">
        {counts.total === 0 ? (
          <p className="py-4 text-center text-xs text-zinc-500 dark:text-zinc-400">
            No runs recorded in the selected window yet.
          </p>
        ) : (
          <>
            <div
              role="img"
              aria-label={`Run status distribution across ${counts.total} total runs`}
              className="flex h-3 w-full overflow-hidden rounded-full bg-zinc-100 dark:bg-zinc-800"
            >
              {segments.map((seg) => {
                if (seg.count <= 0) return null
                const pct = (seg.count / counts.total) * 100
                return (
                  <div
                    key={seg.label}
                    style={{ width: `${pct}%` }}
                    title={`${seg.label}: ${seg.count} (${pct.toFixed(1)}%)`}
                    className={`${seg.color} transition-all`}
                  />
                )
              })}
            </div>
            <div className="grid grid-cols-2 gap-2 text-xs sm:grid-cols-3">
              {segments.map((seg) => (
                <div
                  key={seg.label}
                  className="flex items-center justify-between rounded border border-zinc-200/80 px-2.5 py-1.5 dark:border-zinc-800"
                >
                  <span className="flex items-center gap-1.5 text-zinc-600 dark:text-zinc-300">
                    <span
                      className={`inline-block h-2 w-2 rounded-full ${seg.color}`}
                      aria-hidden="true"
                    />
                    {seg.label}
                  </span>
                  <span className="font-mono font-semibold text-zinc-900 dark:text-zinc-100">
                    {seg.count}
                  </span>
                </div>
              ))}
            </div>
          </>
        )}
      </CardContent>
    </Card>
  )
}

export function TrendActivityChart({
  buckets,
  windowHours,
}: {
  buckets: MonitoringTrendBucket[]
  windowHours: number
}) {
  const maxRuns = Math.max(1, ...buckets.map((b) => b.totalRuns))

  return (
    <Card className="dark:border-zinc-800 dark:bg-zinc-900">
      <CardHeader className="flex flex-row items-center justify-between px-4 py-3 dark:border-zinc-800">
        <CardTitle className="dark:text-zinc-100">
          Execution Volume & Outcome Trend ({windowHours <= 48 ? `${windowHours}h` : `${Math.round(windowHours / 24)}d`})
        </CardTitle>
        <span className="text-[11px] text-zinc-500 dark:text-zinc-400">
          {buckets.length} bucket{buckets.length === 1 ? '' : 's'}
        </span>
      </CardHeader>
      <CardContent className="p-4">
        {buckets.length === 0 ? (
          <p className="py-6 text-center text-xs text-zinc-500 dark:text-zinc-400">
            No execution buckets recorded in this window.
          </p>
        ) : (
          <div className="space-y-3">
            <div
              role="img"
              aria-label="Execution trend bar chart by time bucket"
              className="flex h-36 items-end gap-1.5 overflow-x-auto border-b border-zinc-200 pb-2 dark:border-zinc-800"
            >
              {buckets.map((b) => {
                const heightPct = Math.max(8, Math.round((b.totalRuns / maxRuns) * 100))
                const label = b.bucketStart.slice(5, 16).replace('T', ' ')
                const compPct =
                  b.totalRuns > 0 ? Math.round((b.completedRuns / b.totalRuns) * 100) : 0
                const failPct =
                  b.totalRuns > 0 ? Math.round((b.failedRuns / b.totalRuns) * 100) : 0
                return (
                  <div
                    key={b.bucketStart}
                    className="group flex min-w-[24px] flex-1 flex-col items-center justify-end gap-1"
                    title={`${label}: ${b.totalRuns} runs (${b.completedRuns} completed, ${b.failedRuns} failed, ${b.rowsProcessed} rows, avg ${formatRunDuration(b.avgDurationMs)})`}
                  >
                    <span className="font-mono text-[10px] text-zinc-500 dark:text-zinc-400">
                      {b.totalRuns}
                    </span>
                    <div
                      style={{ height: `${heightPct}%` }}
                      className="flex w-full max-w-[32px] flex-col justify-end overflow-hidden rounded-t bg-zinc-200 dark:bg-zinc-800"
                    >
                      {failPct > 0 && (
                        <div
                          style={{ height: `${failPct}%` }}
                          className="w-full bg-rose-500"
                        />
                      )}
                      {compPct > 0 && (
                        <div
                          style={{ height: `${compPct}%` }}
                          className="w-full bg-emerald-500"
                        />
                      )}
                    </div>
                    <span className="truncate text-[10px] text-zinc-500 dark:text-zinc-400">
                      {b.bucketStart.slice(5, 10)}
                    </span>
                  </div>
                )
              })}
            </div>
            <div className="flex flex-wrap items-center gap-4 text-[11px] text-zinc-500 dark:text-zinc-400">
              <span className="flex items-center gap-1.5">
                <span className="inline-block h-2 w-2 rounded-sm bg-emerald-500" />
                Completed
              </span>
              <span className="flex items-center gap-1.5">
                <span className="inline-block h-2 w-2 rounded-sm bg-rose-500" />
                Failed / Intervention
              </span>
              <span className="flex items-center gap-1.5">
                <span className="inline-block h-2 w-2 rounded-sm bg-zinc-300 dark:bg-zinc-700" />
                Other (Active / Cancelled)
              </span>
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  )
}

export function ConnectorBreakdownList({
  items,
}: {
  items: ConnectorMetricsBreakdown[]
}) {
  if (items.length === 0) return null
  return (
    <Card className="dark:border-zinc-800 dark:bg-zinc-900">
      <CardHeader className="px-4 py-3 dark:border-zinc-800">
        <CardTitle className="dark:text-zinc-100">
          Connector Flow Breakdown
        </CardTitle>
      </CardHeader>
      <CardContent className="p-0">
        <div className="divide-y divide-zinc-200/80 dark:divide-zinc-800">
          {items.map((item, idx) => (
            <div
              key={`${item.sourceConnectorType ?? 'src'}-${item.destinationConnectorType ?? 'dst'}-${idx}`}
              className="flex flex-wrap items-center justify-between gap-2 px-4 py-2.5 text-xs"
            >
              <span className="font-medium text-zinc-900 dark:text-zinc-100">
                {item.sourceConnectorType ?? 'Unknown'} →{' '}
                {item.destinationConnectorType ?? 'Unknown'}
              </span>
              <div className="flex flex-wrap items-center gap-3 font-mono text-zinc-600 dark:text-zinc-300">
                <span>Runs: {item.totalRuns}</span>
                <span className="text-emerald-600 dark:text-emerald-400">
                  OK: {item.completedRuns}
                </span>
                <span className="text-rose-600 dark:text-rose-400">
                  Err: {item.failedRuns}
                </span>
                <span>Rows: {item.rowsProcessed.toLocaleString()}</span>
              </div>
            </div>
          ))}
        </div>
      </CardContent>
    </Card>
  )
}
