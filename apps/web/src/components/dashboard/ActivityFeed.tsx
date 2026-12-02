import { Link } from 'react-router-dom'
import {
  AlertCircle,
  ArrowUpRight,
  CalendarClock,
  CheckCircle2,
  PlaySquare,
  ShieldAlert,
} from 'lucide-react'
import type { SyncRunRecord } from '../../types/run'
import type { SchedulerHealthResponse } from '../../types/schedule'
import { formatPipelineTimestamp } from '../pipelines/pipelineHelpers'
import { getRunStatusDisplay } from '../pipelines/runHelpers'
import {
  Card,
  CardDescription,
  CardHeader,
  CardTitle,
} from '../ui/Card'

interface ActivityFeedProps {
  runs: SyncRunRecord[]
  schedulerHealth: SchedulerHealthResponse | null
}

export function ActivityFeed({
  runs,
  schedulerHealth,
}: ActivityFeedProps) {
  return (
    <Card className="flex h-full flex-col dark:border-zinc-800 dark:bg-zinc-900">
      <CardHeader>
        <div>
          <CardTitle>Operational Feed</CardTitle>
          <CardDescription>Recent executions & scheduler telemetry</CardDescription>
        </div>
        <Link
          to="/activity-logs"
          className="inline-flex items-center gap-1 rounded text-xs font-medium text-emerald-700 transition-colors hover:text-emerald-800 focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none dark:text-emerald-400"
        >
          <span>Logs</span>
          <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
        </Link>
      </CardHeader>

      <div className="flex-1 space-y-3 px-5 py-4">
        {schedulerHealth && (
          <div className="rounded-md border border-zinc-200/80 bg-zinc-50/70 p-3 text-xs dark:border-zinc-800 dark:bg-zinc-950/60">
            <div className="flex items-center justify-between gap-2 font-medium text-zinc-900 dark:text-zinc-100">
              <span className="inline-flex items-center gap-1.5">
                <CalendarClock className="h-3.5 w-3.5 text-emerald-600" />
                Scheduler Worker
              </span>
              <span
                className={
                  schedulerHealth.workerRunning && schedulerHealth.databaseHealthy
                    ? 'text-emerald-700 dark:text-emerald-400'
                    : 'text-amber-700 dark:text-amber-400'
                }
              >
                {schedulerHealth.workerRunning ? 'Running' : 'Stopped / Stale'}
              </span>
            </div>
            <div className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-[11px] text-zinc-500 dark:text-zinc-400">
              <span>Enabled schedules: {schedulerHealth.enabledScheduleCount}</span>
              <span>Pending jobs: {schedulerHealth.pendingJobCount}</span>
              <span>Skipped: {schedulerHealth.skippedOccurrenceCount}</span>
            </div>
          </div>
        )}

        {runs.length === 0 ? (
          <p className="py-6 text-center text-xs text-zinc-500 dark:text-zinc-400">
            No execution activity recorded yet.
          </p>
        ) : (
          <ol className="relative space-y-3 before:absolute before:top-2 before:bottom-2 before:left-[13px] before:w-px before:bg-zinc-200/80 dark:before:bg-zinc-800">
            {runs.slice(0, 6).map((run) => {
              const disp = getRunStatusDisplay(run.status)
              const Icon =
                run.status === 'completed'
                  ? CheckCircle2
                  : run.status === 'intervention_required'
                    ? ShieldAlert
                    : run.status === 'failed'
                      ? AlertCircle
                      : PlaySquare
              const toneClass =
                run.status === 'completed'
                  ? 'border-emerald-200/80 bg-emerald-50 text-emerald-600 dark:border-emerald-900/60 dark:bg-emerald-950/40 dark:text-emerald-400'
                  : run.status === 'failed'
                    ? 'border-rose-200/80 bg-rose-50 text-rose-600 dark:border-rose-900/60 dark:bg-rose-950/40 dark:text-rose-400'
                    : run.status === 'intervention_required'
                      ? 'border-amber-200/80 bg-amber-50 text-amber-600 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-400'
                      : 'border-zinc-200/80 bg-zinc-100 text-zinc-600 dark:border-zinc-700 dark:bg-zinc-800 dark:text-zinc-300'

              return (
                <li key={run.id} className="relative flex gap-3 pl-0.5">
                  <span
                    className={`relative z-10 flex h-7 w-7 shrink-0 items-center justify-center rounded-full border ${toneClass}`}
                  >
                    <Icon className="h-3.5 w-3.5" aria-hidden="true" />
                  </span>
                  <div className="min-w-0 flex-1 pt-0.5">
                    <div className="flex items-baseline justify-between gap-2">
                      <Link
                        to={`/runs/${run.id}`}
                        className="truncate font-mono text-[11px] font-medium text-zinc-900 hover:text-emerald-700 dark:text-zinc-100"
                      >
                        {run.pipelineName || run.pipelineId.slice(0, 8)}
                      </Link>
                      <span className="shrink-0 text-[11px] text-zinc-400 tabular-nums">
                        {formatPipelineTimestamp(run.createdAt)}
                      </span>
                    </div>
                    <p className="mt-0.5 text-xs text-zinc-600 dark:text-zinc-400">
                      {disp.label} ({run.triggerType}) ·{' '}
                      {(
                        run.counters.rowsInserted + run.counters.rowsUpdated
                      ).toLocaleString()}{' '}
                      committed rows
                    </p>
                  </div>
                </li>
              )
            })}
          </ol>
        )}
      </div>
    </Card>
  )
}
