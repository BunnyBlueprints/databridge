import { useCallback, useEffect, useRef, useState } from 'react'
import {
  AlertCircle,
  ChevronLeft,
  ChevronRight,
  Loader2,
  RefreshCw,
  Search,
  ShieldCheck,
} from 'lucide-react'
import { formatPipelineTimestamp } from '../components/pipelines/pipelineHelpers.ts'
import { Badge } from '../components/ui/Badge.tsx'
import { Button } from '../components/ui/Button.tsx'
import { Card, CardContent } from '../components/ui/Card.tsx'
import {
  AuthApiClientError,
  listSecurityAuditEvents,
} from '../services/authService.ts'
import type { AuditOutcome, SecurityAuditEventRecord } from '../types/auth.ts'

const PAGE_LIMIT = 30

const COMMON_EVENT_TYPES = [
  'auth.login.success',
  'auth.login.failure',
  'auth.logout',
  'auth.password_changed',
  'auth.admin_bootstrap',
  'user.created',
  'user.updated',
  'user.role_changed',
  'user.disabled',
  'user.enabled',
  'user.password_reset',
  'user.sessions_revoked',
  'authz.denied',
  'connection.created',
  'connection.updated',
  'connection.credentials_changed',
  'connection.deleted',
  'pipeline.run_requested',
  'pipeline.cursor_reset',
  'run.cancelled',
  'run.recovered',
  'schedule.created',
  'schedule.updated',
  'schedule.deleted',
  'schedule.enabled',
  'schedule.disabled',
  'monitoring.retention_cleanup',
]

function outcomeTone(outcome: AuditOutcome): 'emerald' | 'rose' | 'amber' {
  if (outcome === 'success') return 'emerald'
  if (outcome === 'denied') return 'amber'
  return 'rose'
}

export function SecurityAuditPage() {
  const [events, setEvents] = useState<SecurityAuditEventRecord[]>([])
  const [totalEvents, setTotalEvents] = useState(0)
  const [offset, setOffset] = useState(0)
  const [searchQuery, setSearchQuery] = useState('')
  const [debouncedSearch, setDebouncedSearch] = useState('')
  const [eventTypeFilter, setEventTypeFilter] = useState('')
  const [outcomeFilter, setOutcomeFilter] = useState<AuditOutcome | ''>('')
  const [startDate, setStartDate] = useState('')
  const [endDate, setEndDate] = useState('')

  const [isLoading, setIsLoading] = useState(true)
  const [isRefreshing, setIsRefreshing] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const abortRef = useRef<AbortController | null>(null)
  const loadedOnceRef = useRef(false)

  useEffect(() => {
    const timer = globalThis.setTimeout(() => {
      setDebouncedSearch(searchQuery.trim())
      setOffset(0)
    }, 180)
    return () => globalThis.clearTimeout(timer)
  }, [searchQuery])

  const loadEvents = useCallback(async () => {
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    if (!loadedOnceRef.current) {
      setIsLoading(true)
    } else {
      setIsRefreshing(true)
    }
    setError(null)
    try {
      const startAt = startDate
        ? new Date(`${startDate}T00:00:00.000Z`).toISOString()
        : undefined
      const endAt = endDate
        ? new Date(`${endDate}T23:59:59.999Z`).toISOString()
        : undefined
      const res = await listSecurityAuditEvents(
        {
          eventType: eventTypeFilter || undefined,
          outcome: outcomeFilter || undefined,
          startAt,
          endAt,
          q: debouncedSearch || undefined,
          limit: PAGE_LIMIT,
          offset,
        },
        { signal: controller.signal },
      )
      if (controller.signal.aborted) return
      loadedOnceRef.current = true
      setEvents(res.items)
      setTotalEvents(res.total)
    } catch (err) {
      if (err instanceof AuthApiClientError && err.isAborted) return
      setError(
        err instanceof Error
          ? err.message
          : 'Unable to load security audit events.',
      )
    } finally {
      if (!controller.signal.aborted) {
        setIsLoading(false)
        setIsRefreshing(false)
      }
    }
  }, [debouncedSearch, eventTypeFilter, outcomeFilter, startDate, endDate, offset])

  useEffect(() => {
    void loadEvents()
    return () => abortRef.current?.abort()
  }, [loadEvents])

  const totalPages = Math.max(1, Math.ceil(totalEvents / PAGE_LIMIT))
  const currentPage = Math.floor(offset / PAGE_LIMIT) + 1

  return (
    <div className="space-y-5">
      <div className="flex flex-col gap-3 border-b border-zinc-200/80 pb-5 dark:border-zinc-800 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-zinc-950 dark:text-zinc-100 sm:text-2xl">
            Security Audit Trail
          </h1>
          <p className="mt-1 text-sm text-zinc-500 dark:text-zinc-400">
            Durable authentication, RBAC denial, credential mutation, and
            administrative security events (separate from pipeline execution logs).
          </p>
        </div>
        <Button
          variant="secondary"
          size="sm"
          disabled={isLoading || isRefreshing}
          onClick={() => void loadEvents()}
          className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
        >
          <RefreshCw
            className={`h-3.5 w-3.5 ${isRefreshing ? 'animate-spin' : ''}`}
            aria-hidden="true"
          />
          <span>Refresh</span>
        </Button>
      </div>

      {error && (
        <div
          role="alert"
          className="flex items-center gap-2 rounded-md border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
        >
          <AlertCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{error}</span>
        </div>
      )}

      <Card className="dark:border-zinc-800 dark:bg-zinc-900">
        <CardContent className="grid grid-cols-1 gap-3 p-4 md:grid-cols-5">
          <div className="relative md:col-span-2">
            <Search
              className="pointer-events-none absolute top-2.5 left-3 h-3.5 w-3.5 text-zinc-400"
              aria-hidden="true"
            />
            <input
              type="search"
              aria-label="Search audit events"
              placeholder="Search actor, event type, or resource ID…"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              className="h-8 w-full rounded-md border border-zinc-200 bg-white pr-3 pl-8 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
            />
          </div>

          <select
            aria-label="Filter by event type"
            value={eventTypeFilter}
            onChange={(e) => {
              setEventTypeFilter(e.target.value)
              setOffset(0)
            }}
            className="h-8 rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-800 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
          >
            <option value="">All Event Types</option>
            {COMMON_EVENT_TYPES.map((evt) => (
              <option key={evt} value={evt}>
                {evt}
              </option>
            ))}
          </select>

          <select
            aria-label="Filter by outcome"
            value={outcomeFilter}
            onChange={(e) => {
              setOutcomeFilter(e.target.value as AuditOutcome | '')
              setOffset(0)
            }}
            className="h-8 rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-800 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
          >
            <option value="">All Outcomes</option>
            <option value="success">Success</option>
            <option value="failure">Failure</option>
            <option value="denied">Denied</option>
          </select>

          <div className="flex items-center gap-1.5">
            <input
              type="date"
              aria-label="Start date"
              value={startDate}
              onChange={(e) => {
                setStartDate(e.target.value)
                setOffset(0)
              }}
              className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2 text-[11px] dark:border-zinc-700 dark:bg-zinc-950"
            />
            <input
              type="date"
              aria-label="End date"
              value={endDate}
              onChange={(e) => {
                setEndDate(e.target.value)
                setOffset(0)
              }}
              className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2 text-[11px] dark:border-zinc-700 dark:bg-zinc-950"
            />
          </div>
        </CardContent>
      </Card>

      <Card className="dark:border-zinc-800 dark:bg-zinc-900">
        <CardContent className="overflow-x-auto p-0">
          {isLoading ? (
            <div className="flex items-center justify-center gap-2 py-12 text-xs text-zinc-500">
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
              <span>Loading security audit events…</span>
            </div>
          ) : events.length === 0 ? (
            <div className="flex flex-col items-center justify-center gap-2 py-12 text-center text-xs text-zinc-500">
              <ShieldCheck className="h-6 w-6 text-zinc-400" aria-hidden="true" />
              <span>No security audit events match the active filters.</span>
            </div>
          ) : (
            <table className="w-full border-collapse text-left text-xs">
              <thead>
                <tr className="border-b border-zinc-100 bg-zinc-50/70 text-[11px] font-medium tracking-wider text-zinc-500 uppercase dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-400">
                  <th className="px-4 py-2.5">Timestamp</th>
                  <th className="px-3 py-2.5">Event Type</th>
                  <th className="px-3 py-2.5">Outcome</th>
                  <th className="px-3 py-2.5">Actor</th>
                  <th className="px-3 py-2.5">Target Resource</th>
                  <th className="px-4 py-2.5">Sanitized Context</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-zinc-100 dark:divide-zinc-800">
                {events.map((ev) => (
                  <tr key={ev.id} className="align-top hover:bg-zinc-50/60 dark:hover:bg-zinc-950/60">
                    <td className="px-4 py-2.5 whitespace-nowrap text-zinc-600 dark:text-zinc-400">
                      {formatPipelineTimestamp(ev.createdAt)}
                    </td>
                    <td className="px-3 py-2.5 font-mono text-[11px] font-medium text-zinc-950 dark:text-zinc-100">
                      {ev.eventType}
                    </td>
                    <td className="px-3 py-2.5">
                      <Badge tone={outcomeTone(ev.outcome)}>{ev.outcome}</Badge>
                    </td>
                    <td className="px-3 py-2.5">
                      <div className="text-zinc-900 dark:text-zinc-100">
                        {ev.actorEmail ?? ev.actorType}
                      </div>
                      <div className="text-[11px] text-zinc-500">
                        {ev.actorType}
                      </div>
                    </td>
                    <td className="px-3 py-2.5 font-mono text-[11px] text-zinc-600 dark:text-zinc-400">
                      {ev.targetResourceType
                        ? `${ev.targetResourceType}${ev.targetResourceId ? `:${ev.targetResourceId}` : ''}`
                        : '—'}
                    </td>
                    <td className="px-4 py-2.5 font-mono text-[11px] text-zinc-600 dark:text-zinc-400">
                      {Object.keys(ev.context).length > 0
                        ? JSON.stringify(ev.context)
                        : '—'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </CardContent>
      </Card>

      {totalEvents > PAGE_LIMIT && (
        <div className="flex items-center justify-between text-xs text-zinc-600 dark:text-zinc-400">
          <span>
            Page {currentPage} of {totalPages} ({totalEvents} events)
          </span>
          <div className="flex items-center gap-2">
            <Button
              variant="secondary"
              size="sm"
              disabled={offset === 0}
              onClick={() => setOffset((p) => Math.max(0, p - PAGE_LIMIT))}
            >
              <ChevronLeft className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Previous</span>
            </Button>
            <Button
              variant="secondary"
              size="sm"
              disabled={offset + PAGE_LIMIT >= totalEvents}
              onClick={() => setOffset((p) => p + PAGE_LIMIT)}
            >
              <span>Next</span>
              <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
            </Button>
          </div>
        </div>
      )}
    </div>
  )
}
