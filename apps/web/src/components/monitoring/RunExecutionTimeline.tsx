import { Clock } from 'lucide-react'
import type { TimelineEventEntry } from '../../types/monitoring.ts'
import { Badge } from '../ui/Badge.tsx'
import { Card, CardContent, CardHeader, CardTitle } from '../ui/Card.tsx'
import { formatPipelineTimestamp } from '../pipelines/pipelineHelpers.ts'
import { getLogSeverityDisplay } from '../pipelines/runHelpers.ts'

export function RunExecutionTimeline({
  events,
}: {
  events: TimelineEventEntry[]
}) {
  return (
    <Card className="dark:border-zinc-800 dark:bg-zinc-900">
      <CardHeader className="flex flex-row items-center justify-between px-4 py-3 dark:border-zinc-800">
        <div className="flex items-center gap-2">
          <Clock className="h-4 w-4 text-emerald-600" aria-hidden="true" />
          <CardTitle className="dark:text-zinc-100">
            Execution Lifecycle Timeline
          </CardTitle>
          <Badge tone="zinc">{events.length}</Badge>
        </div>
      </CardHeader>
      <CardContent className="p-4">
        {events.length === 0 ? (
          <p className="py-6 text-center text-xs text-zinc-500 dark:text-zinc-400">
            No persisted lifecycle events recorded for this run yet.
          </p>
        ) : (
          <ol className="relative space-y-4 border-l border-zinc-200 pl-5 dark:border-zinc-800">
            {events.map((ev) => {
              const sev = getLogSeverityDisplay(ev.severity)
              const dotColor =
                ev.severity === 'ERROR'
                  ? 'bg-rose-500'
                  : ev.severity === 'WARNING'
                    ? 'bg-amber-500'
                    : ev.severity === 'DEBUG'
                      ? 'bg-zinc-400'
                      : 'bg-emerald-500'
              return (
                <li key={ev.id} className="relative text-xs">
                  <span
                    className={`absolute top-1 -left-[25px] h-2.5 w-2.5 rounded-full ring-4 ring-white dark:ring-zinc-900 ${dotColor}`}
                    aria-hidden="true"
                  />
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-semibold text-zinc-900 dark:text-zinc-100">
                        {ev.title}
                      </span>
                      <Badge tone={sev.tone}>{ev.eventCode}</Badge>
                      {ev.phase && <Badge tone="zinc">{ev.phase}</Badge>}
                    </div>
                    <time
                      dateTime={ev.timestamp}
                      className="text-[11px] text-zinc-500 dark:text-zinc-400"
                    >
                      {formatPipelineTimestamp(ev.timestamp)}
                    </time>
                  </div>
                  <p className="mt-1 text-zinc-600 dark:text-zinc-300">
                    {ev.detail}
                  </p>
                </li>
              )
            })}
          </ol>
        )}
      </CardContent>
    </Card>
  )
}
