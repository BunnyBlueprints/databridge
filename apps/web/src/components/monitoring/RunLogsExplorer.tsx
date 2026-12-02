import { useCallback, useEffect, useRef, useState } from 'react'
import {
  AlertCircle,
  ChevronDown,
  ChevronRight,
  Loader2,
  RefreshCw,
  Search,
  Terminal,
} from 'lucide-react'
import { listRunLogs } from '../../services/monitoringService.ts'
import { RunApiClientError } from '../../services/runService.ts'
import type {
  ExecutionLogSeverity,
  SyncExecutionLogRecord,
} from '../../types/monitoring.ts'
import { Badge } from '../ui/Badge.tsx'
import { Button } from '../ui/Button.tsx'
import { Card, CardContent, CardHeader, CardTitle } from '../ui/Card.tsx'
import { formatPipelineTimestamp } from '../pipelines/pipelineHelpers.ts'
import {
  ACTIVE_RUN_POLL_INTERVAL_MS,
  getLogSeverityDisplay,
} from '../pipelines/runHelpers.ts'

export interface RunLogsExplorerProps {
  runId: string
  isActiveRun: boolean
}

const LOG_PAGE_SIZE = 50

export function RunLogsExplorer({ runId, isActiveRun }: RunLogsExplorerProps) {
  const [logs, setLogs] = useState<SyncExecutionLogRecord[]>([])
  const [total, setTotal] = useState(0)
  const [severity, setSeverity] = useState<ExecutionLogSeverity | ''>('')
  const [eventCode, setEventCode] = useState('')
  const [searchQuery, setSearchQuery] = useState('')
  const [offset, setOffset] = useState(0)
  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({})
  const [isLoading, setIsLoading] = useState(true)
  const [isRefreshing, setIsRefreshing] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const abortRef = useRef<AbortController | null>(null)
  const loadedOnceRef = useRef(false)

  const loadLogs = useCallback(
    async (opts?: { silent?: boolean }) => {
      abortRef.current?.abort()
      const controller = new AbortController()
      abortRef.current = controller

      if (!loadedOnceRef.current && !opts?.silent) {
        setIsLoading(true)
      } else {
        setIsRefreshing(true)
      }

      try {
        const res = await listRunLogs(
          runId,
          {
            severity: severity || undefined,
            eventCode: eventCode.trim() || undefined,
            q: searchQuery.trim() || undefined,
            limit: LOG_PAGE_SIZE,
            offset,
          },
          { signal: controller.signal },
        )
        if (controller.signal.aborted) return
        loadedOnceRef.current = true
        setLogs(res.items)
        setTotal(res.total)
        setError(null)
      } catch (err) {
        if (err instanceof RunApiClientError && err.isAborted) return
        setError(
          err instanceof Error
            ? err.message
            : 'Unable to load structured execution logs.',
        )
      } finally {
        if (!controller.signal.aborted) {
          setIsLoading(false)
          setIsRefreshing(false)
        }
      }
    },
    [runId, severity, eventCode, searchQuery, offset],
  )

  useEffect(() => {
    void loadLogs()
    return () => {
      abortRef.current?.abort()
    }
  }, [loadLogs])

  // Poll automatically ONLY while the run is active; stop immediately once terminal
  useEffect(() => {
    if (!isActiveRun) return
    const timer = globalThis.setInterval(() => {
      void loadLogs({ silent: true })
    }, ACTIVE_RUN_POLL_INTERVAL_MS)
    return () => globalThis.clearInterval(timer)
  }, [isActiveRun, loadLogs])

  const toggleExpand = (id: string) => {
    setExpandedIds((prev) => ({ ...prev, [id]: !prev[id] }))
  }

  return (
    <Card className="dark:border-zinc-800 dark:bg-zinc-900">
      <CardHeader className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 dark:border-zinc-800">
        <div className="flex items-center gap-2">
          <Terminal className="h-4 w-4 text-emerald-600" aria-hidden="true" />
          <CardTitle className="dark:text-zinc-100">
            Structured Execution Logs
          </CardTitle>
          <Badge tone="zinc">{total}</Badge>
          {isActiveRun && (
            <Badge tone="emerald" dot>
              Streaming logs
            </Badge>
          )}
        </div>
        <Button
          variant="secondary"
          size="sm"
          disabled={isRefreshing}
          onClick={() => void loadLogs({ silent: true })}
          className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
        >
          <RefreshCw
            className={`h-3.5 w-3.5 ${isRefreshing ? 'animate-spin' : ''}`}
            aria-hidden="true"
          />
          <span>Refresh Logs</span>
        </Button>
      </CardHeader>

      <div className="flex flex-wrap items-center gap-2 border-b border-zinc-200 bg-zinc-50/70 px-4 py-2.5 dark:border-zinc-800 dark:bg-zinc-950/50">
        <div className="relative min-w-[200px] flex-1">
          <Search
            className="pointer-events-none absolute top-2 left-2.5 h-3.5 w-3.5 text-zinc-400"
            aria-hidden="true"
          />
          <input
            aria-label="Search execution logs"
            type="text"
            value={searchQuery}
            onChange={(e) => {
              setOffset(0)
              setSearchQuery(e.target.value)
            }}
            placeholder="Search log messages or event codes…"
            className="h-7 w-full rounded-md border border-zinc-200 bg-white pr-2.5 pl-8 text-xs text-zinc-900 placeholder:text-zinc-400 focus:border-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
          />
        </div>

        <select
          aria-label="Filter logs by severity"
          value={severity}
          onChange={(e) => {
            setOffset(0)
            setSeverity(e.target.value as ExecutionLogSeverity | '')
          }}
          className="h-7 rounded-md border border-zinc-200 bg-white px-2 text-xs text-zinc-700 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
        >
          <option value="">All Severities</option>
          <option value="DEBUG">DEBUG</option>
          <option value="INFO">INFO</option>
          <option value="WARNING">WARNING</option>
          <option value="ERROR">ERROR</option>
        </select>

        <input
          aria-label="Filter logs by event code"
          type="text"
          value={eventCode}
          onChange={(e) => {
            setOffset(0)
            setEventCode(e.target.value)
          }}
          placeholder="Event code (exact)…"
          className="h-7 w-44 rounded-md border border-zinc-200 bg-white px-2.5 font-mono text-xs text-zinc-900 placeholder:text-zinc-400 focus:border-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
        />
      </div>

      <CardContent className="p-0">
        {error && (
          <div
            role="alert"
            className="m-4 flex items-center gap-2 rounded border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
          >
            <AlertCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
            <span>{error}</span>
          </div>
        )}

        {isLoading ? (
          <div className="flex items-center justify-center gap-2 py-8 text-xs text-zinc-500">
            <Loader2 className="h-4 w-4 animate-spin text-emerald-600" />
            <span>Loading execution logs…</span>
          </div>
        ) : logs.length === 0 ? (
          <div className="px-4 py-8 text-center text-xs text-zinc-500 dark:text-zinc-400">
            No structured logs match the active filters.
          </div>
        ) : (
          <div className="divide-y divide-zinc-200/80 dark:divide-zinc-800">
            {logs.map((entry) => {
              const sevDisplay = getLogSeverityDisplay(entry.severity)
              const hasCtx = Object.keys(entry.context).length > 0
              const expanded = Boolean(expandedIds[entry.id])
              return (
                <div key={entry.id} className="px-4 py-2.5 text-xs">
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
                      <span className="font-mono text-[11px] text-zinc-500 dark:text-zinc-400">
                        #{entry.sequenceNo}
                      </span>
                      <Badge tone={sevDisplay.tone}>{sevDisplay.label}</Badge>
                      <span className="font-mono text-[11px] font-semibold text-zinc-800 dark:text-zinc-200">
                        {entry.eventCode}
                      </span>
                      {entry.phase && (
                        <Badge tone="zinc">{entry.phase}</Badge>
                      )}
                      <span className="text-zinc-700 dark:text-zinc-300">
                        {entry.message}
                      </span>
                    </div>
                    <div className="flex items-center gap-2">
                      <span className="text-[11px] text-zinc-500 dark:text-zinc-400">
                        {formatPipelineTimestamp(entry.eventAt)}
                      </span>
                      {hasCtx && (
                        <button
                          type="button"
                          onClick={() => toggleExpand(entry.id)}
                          aria-expanded={expanded}
                          className="inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[11px] font-medium text-emerald-700 hover:bg-emerald-50 dark:text-emerald-400 dark:hover:bg-emerald-950/40"
                        >
                          {expanded ? (
                            <ChevronDown className="h-3 w-3" />
                          ) : (
                            <ChevronRight className="h-3 w-3" />
                          )}
                          <span>Context</span>
                        </button>
                      )}
                    </div>
                  </div>
                  {expanded && hasCtx && (
                    <pre className="mt-2 overflow-x-auto rounded border border-zinc-200 bg-zinc-50 p-2 font-mono text-[11px] text-zinc-700 dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-300">
                      {JSON.stringify(entry.context, null, 2)}
                    </pre>
                  )}
                </div>
              )
            })}
          </div>
        )}

        {total > LOG_PAGE_SIZE && (
          <div className="flex items-center justify-between border-t border-zinc-200 px-4 py-2.5 text-xs dark:border-zinc-800">
            <span className="text-zinc-500 dark:text-zinc-400">
              Showing {offset + 1}–{Math.min(offset + LOG_PAGE_SIZE, total)} of{' '}
              {total}
            </span>
            <div className="flex items-center gap-2">
              <Button
                variant="secondary"
                size="sm"
                disabled={offset === 0}
                onClick={() => setOffset(Math.max(0, offset - LOG_PAGE_SIZE))}
                className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
              >
                Previous
              </Button>
              <Button
                variant="secondary"
                size="sm"
                disabled={offset + LOG_PAGE_SIZE >= total}
                onClick={() => setOffset(offset + LOG_PAGE_SIZE)}
                className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
              >
                Next
              </Button>
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  )
}
