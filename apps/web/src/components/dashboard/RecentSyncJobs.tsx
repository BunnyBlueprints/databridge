import { useMemo, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import {
  ArrowRight,
  ArrowUpDown,
  Search,
  X,
} from 'lucide-react'
import type { ConnectorType } from '../../types/dashboard'
import type { SyncRunRecord } from '../../types/run'
import { formatPipelineTimestamp } from '../pipelines/pipelineHelpers'
import { formatRunDuration, getRunStatusDisplay } from '../pipelines/runHelpers'
import { Badge } from '../ui/Badge'
import {
  Card,
  CardDescription,
  CardHeader,
  CardTitle,
} from '../ui/Card'
import { ConnectorIcon } from '../ui/ConnectorIcon'

interface RecentSyncJobsProps {
  runs: SyncRunRecord[]
  isLoading?: boolean
}

type StatusFilter = 'All' | 'Completed' | 'Failed' | 'Active' | 'Intervention'
type SortField = 'pipeline' | 'committed' | 'duration' | 'created'
type SortDirection = 'asc' | 'desc'

const STATUS_FILTERS: StatusFilter[] = [
  'All',
  'Completed',
  'Active',
  'Failed',
  'Intervention',
]

export function RecentSyncJobs({
  runs,
  isLoading = false,
}: RecentSyncJobsProps) {
  const navigate = useNavigate()
  const [searchQuery, setSearchQuery] = useState('')
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('All')
  const [sortField, setSortField] = useState<SortField>('created')
  const [sortDirection, setSortDirection] = useState<SortDirection>('desc')

  const filteredAndSorted = useMemo(() => {
    const q = searchQuery.trim().toLowerCase()
    const filtered = runs.filter((run) => {
      if (statusFilter === 'Completed' && run.status !== 'completed') return false
      if (
        statusFilter === 'Active' &&
        !['pending', 'running', 'retrying', 'recovering'].includes(run.status)
      ) {
        return false
      }
      if (
        statusFilter === 'Failed' &&
        !['failed', 'cancelled'].includes(run.status)
      ) {
        return false
      }
      if (
        statusFilter === 'Intervention' &&
        run.status !== 'intervention_required'
      ) {
        return false
      }
      if (!q) return true
      return (
        (run.pipelineName ?? '').toLowerCase().includes(q) ||
        run.sourceObjectKey.toLowerCase().includes(q) ||
        run.destinationObjectKey.toLowerCase().includes(q) ||
        (run.sourceConnectorType ?? '').toLowerCase().includes(q) ||
        (run.destinationConnectorType ?? '').toLowerCase().includes(q)
      )
    })

    return [...filtered].sort((a, b) => {
      let cmp = 0
      switch (sortField) {
        case 'pipeline':
          cmp = (a.pipelineName ?? '').localeCompare(b.pipelineName ?? '')
          break
        case 'committed':
          cmp =
            a.counters.rowsInserted +
            a.counters.rowsUpdated -
            (b.counters.rowsInserted + b.counters.rowsUpdated)
          break
        case 'duration':
          cmp = (a.durationMs ?? -1) - (b.durationMs ?? -1)
          break
        case 'created':
          cmp = Date.parse(a.createdAt) - Date.parse(b.createdAt)
          break
      }
      return sortDirection === 'asc' ? cmp : -cmp
    })
  }, [runs, searchQuery, statusFilter, sortField, sortDirection])

  const handleSort = (field: SortField) => {
    if (sortField === field) {
      setSortDirection((prev) => (prev === 'asc' ? 'desc' : 'asc'))
    } else {
      setSortField(field)
      setSortDirection('desc')
    }
  }

  return (
    <Card className="flex h-full flex-col dark:border-zinc-800 dark:bg-zinc-900">
      <CardHeader className="flex-col items-stretch gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <CardTitle>Recent Sync Runs</CardTitle>
          <CardDescription>
            Latest manual and scheduled pipeline executions
          </CardDescription>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="relative flex-1 sm:w-56 sm:flex-initial">
            <Search
              className="pointer-events-none absolute top-1/2 left-2.5 h-3.5 w-3.5 -translate-y-1/2 text-zinc-400"
              aria-hidden="true"
            />
            <input
              type="text"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="Filter runs…"
              aria-label="Filter recent sync runs"
              className="h-8 w-full rounded-md border border-zinc-200 bg-zinc-50 pr-7 pl-8 text-xs text-zinc-900 placeholder:text-zinc-400 focus:border-emerald-500 focus:bg-white focus:ring-2 focus:ring-emerald-600/20 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
            />
            {searchQuery && (
              <button
                type="button"
                onClick={() => setSearchQuery('')}
                aria-label="Clear filter"
                className="absolute top-1/2 right-1.5 -translate-y-1/2 cursor-pointer rounded p-0.5 text-zinc-400 hover:bg-zinc-200/70 hover:text-zinc-700"
              >
                <X className="h-3 w-3" aria-hidden="true" />
              </button>
            )}
          </div>

          <Link
            to="/runs"
            className="text-xs font-medium text-emerald-700 hover:underline dark:text-emerald-400"
          >
            All runs →
          </Link>
        </div>
      </CardHeader>

      <div className="flex flex-wrap items-center gap-1.5 border-b border-zinc-100 px-5 py-2.5 dark:border-zinc-800">
        {STATUS_FILTERS.map((filter) => {
          const active = filter === statusFilter
          return (
            <button
              key={filter}
              type="button"
              onClick={() => setStatusFilter(filter)}
              aria-pressed={active}
              className={`cursor-pointer rounded-md px-2.5 py-1 text-xs font-medium transition-colors focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none ${
                active
                  ? 'bg-zinc-900 text-white dark:bg-zinc-100 dark:text-zinc-900'
                  : 'text-zinc-600 hover:bg-zinc-100 hover:text-zinc-900 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-100'
              }`}
            >
              {filter}
            </button>
          )
        })}
      </div>

      {isLoading && runs.length === 0 ? (
        <div className="px-5 py-10 text-center text-xs text-zinc-500">
          Loading recent execution runs…
        </div>
      ) : filteredAndSorted.length === 0 ? (
        <div className="px-5 py-10 text-center text-xs text-zinc-500 dark:text-zinc-400">
          {runs.length === 0 ? (
            <>
              No sync runs executed yet.{' '}
              <Link
                to="/pipelines"
                className="font-medium text-emerald-700 hover:underline dark:text-emerald-400"
              >
                Open Pipelines
              </Link>{' '}
              to run a manual or scheduled sync.
            </>
          ) : (
            'No runs match the current filter.'
          )}
        </div>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-zinc-100 bg-zinc-50/60 text-[11px] font-medium tracking-wider text-zinc-500 uppercase dark:border-zinc-800 dark:bg-zinc-950/60 dark:text-zinc-400">
                <th className="px-5 py-2.5">
                  <button
                    type="button"
                    onClick={() => handleSort('pipeline')}
                    className="inline-flex cursor-pointer items-center gap-1 hover:text-zinc-900 dark:hover:text-zinc-100"
                  >
                    Pipeline
                    <ArrowUpDown className="h-3 w-3 opacity-60" />
                  </button>
                </th>
                <th className="px-3 py-2.5">Flow</th>
                <th className="px-3 py-2.5">Status</th>
                <th className="px-3 py-2.5 text-right">
                  <button
                    type="button"
                    onClick={() => handleSort('committed')}
                    className="inline-flex cursor-pointer items-center gap-1 hover:text-zinc-900 dark:hover:text-zinc-100"
                  >
                    Committed
                    <ArrowUpDown className="h-3 w-3 opacity-60" />
                  </button>
                </th>
                <th className="px-3 py-2.5 text-right">
                  <button
                    type="button"
                    onClick={() => handleSort('duration')}
                    className="inline-flex cursor-pointer items-center gap-1 hover:text-zinc-900 dark:hover:text-zinc-100"
                  >
                    Duration
                    <ArrowUpDown className="h-3 w-3 opacity-60" />
                  </button>
                </th>
                <th className="px-5 py-2.5 text-right">
                  <button
                    type="button"
                    onClick={() => handleSort('created')}
                    className="inline-flex cursor-pointer items-center gap-1 hover:text-zinc-900 dark:hover:text-zinc-100"
                  >
                    Started
                    <ArrowUpDown className="h-3 w-3 opacity-60" />
                  </button>
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-zinc-100 dark:divide-zinc-800">
              {filteredAndSorted.slice(0, 10).map((run) => {
                const st = getRunStatusDisplay(run.status)
                const committed =
                  run.counters.rowsInserted + run.counters.rowsUpdated
                const srcType = (run.sourceConnectorType ?? 'PostgreSQL') as ConnectorType
                const dstType = (run.destinationConnectorType ?? 'PostgreSQL') as ConnectorType
                return (
                  <tr
                    key={run.id}
                    onClick={() => navigate(`/runs/${run.id}`)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault()
                        navigate(`/runs/${run.id}`)
                      }
                    }}
                    tabIndex={0}
                    className="cursor-pointer transition-colors hover:bg-zinc-50/80 focus-visible:bg-emerald-50/40 focus-visible:outline-none dark:hover:bg-zinc-950/60"
                  >
                    <td className="px-5 py-3">
                      <div className="font-semibold text-zinc-900 dark:text-zinc-100">
                        {run.pipelineName || run.pipelineId.slice(0, 8)}
                      </div>
                      <div className="mt-0.5 text-[11px] text-zinc-500">
                        {run.triggerType === 'scheduled' ? 'Scheduled' : 'Manual'} ·{' '}
                        {run.syncMode === 'incremental' ? 'Incremental' : 'Full'}
                      </div>
                    </td>
                    <td className="px-3 py-3">
                      <div className="inline-flex items-center gap-1.5 text-[11px] text-zinc-600 dark:text-zinc-300">
                        <ConnectorIcon type={srcType} />
                        <ArrowRight className="h-3 w-3 text-zinc-400" />
                        <ConnectorIcon type={dstType} />
                      </div>
                    </td>
                    <td className="px-3 py-3">
                      <Badge
                        tone={st.tone}
                        dot={st.dot}
                        pulseDot={['running', 'recovering'].includes(run.status)}
                      >
                        {st.label}
                      </Badge>
                    </td>
                    <td className="px-3 py-3 text-right font-mono text-zinc-800 tabular-nums dark:text-zinc-200">
                      {committed.toLocaleString()}
                    </td>
                    <td className="px-3 py-3 text-right font-mono text-zinc-600 tabular-nums dark:text-zinc-400">
                      {formatRunDuration(run.durationMs)}
                    </td>
                    <td className="px-5 py-3 text-right text-zinc-500 tabular-nums dark:text-zinc-400">
                      {formatPipelineTimestamp(run.createdAt)}
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  )
}
