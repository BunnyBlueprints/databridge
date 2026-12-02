import { useNavigate } from 'react-router-dom'
import { Calendar, Plus, RefreshCw } from 'lucide-react'
import { DATE_RANGE_OPTIONS, type DateRangeKey } from '../../types/dashboard'
import { Button } from '../ui/Button'

interface DashboardHeaderProps {
  dateRange: DateRangeKey
  onDateRangeChange: (range: DateRangeKey) => void
  onRefresh: () => void
  isRefreshing: boolean
  lastRefreshedLabel: string | null
  schedulerHealthy: boolean | null
}

export function DashboardHeader({
  dateRange,
  onDateRangeChange,
  onRefresh,
  isRefreshing,
  lastRefreshedLabel,
  schedulerHealthy,
}: DashboardHeaderProps) {
  const navigate = useNavigate()

  return (
    <div className="flex flex-col gap-4 border-b border-zinc-200/80 pb-5 dark:border-zinc-800 sm:flex-row sm:items-center sm:justify-between">
      <div className="min-w-0">
        <div className="flex flex-wrap items-center gap-2.5">
          <h1 className="text-xl font-semibold tracking-tight text-zinc-950 dark:text-zinc-100 sm:text-2xl">
            Overview
          </h1>
          {schedulerHealthy !== null && (
            <span
              className={`inline-flex items-center gap-1.5 rounded border px-2 py-0.5 text-[11px] font-medium ${
                schedulerHealthy
                  ? 'border-emerald-200 bg-emerald-50 text-emerald-800 dark:border-emerald-900/60 dark:bg-emerald-950/40 dark:text-emerald-300'
                  : 'border-amber-200 bg-amber-50 text-amber-800 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-300'
              }`}
            >
              <span
                className={`h-1.5 w-1.5 rounded-full ${
                  schedulerHealthy ? 'bg-emerald-500' : 'bg-amber-500'
                }`}
                aria-hidden="true"
              />
              {schedulerHealthy ? 'Scheduler Online' : 'Scheduler Degraded / Stopped'}
            </span>
          )}
        </div>
        <p className="mt-1 text-sm text-zinc-500 dark:text-zinc-400">
          Live operational status, active pipelines, and sync execution metrics.
        </p>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <div
          className="inline-flex items-center rounded-md border border-zinc-200 bg-white p-0.5 shadow-[0_1px_2px_rgba(15,23,42,0.03)] dark:border-zinc-800 dark:bg-zinc-900"
          role="group"
          aria-label="Dashboard date range"
        >
          <span className="hidden items-center pr-1 pl-2 text-zinc-400 sm:inline-flex">
            <Calendar className="h-3.5 w-3.5" aria-hidden="true" />
          </span>
          {DATE_RANGE_OPTIONS.map((option) => {
            const active = option.key === dateRange
            return (
              <button
                key={option.key}
                type="button"
                onClick={() => onDateRangeChange(option.key)}
                aria-pressed={active}
                title={option.label}
                className={`cursor-pointer rounded px-2.5 py-1 text-xs font-medium transition-colors focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none ${
                  active
                    ? 'bg-zinc-900 text-white dark:bg-zinc-100 dark:text-zinc-900'
                    : 'text-zinc-600 hover:bg-zinc-100 hover:text-zinc-900 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-100'
                }`}
              >
                {option.shortLabel}
              </button>
            )
          })}
        </div>

        <Button
          variant="secondary"
          size="sm"
          onClick={onRefresh}
          disabled={isRefreshing}
          aria-label="Refresh dashboard data"
          title={lastRefreshedLabel ? `Last refreshed at ${lastRefreshedLabel}` : 'Refresh'}
          className="h-[34px] dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
        >
          <RefreshCw
            className={`h-3.5 w-3.5 text-zinc-500 ${
              isRefreshing ? 'animate-spin text-emerald-600' : ''
            }`}
            aria-hidden="true"
          />
          <span className="hidden sm:inline">
            {isRefreshing ? 'Refreshing…' : 'Refresh'}
          </span>
          {lastRefreshedLabel && (
            <span className="hidden text-[11px] font-normal text-zinc-400 tabular-nums md:inline">
              · {lastRefreshedLabel}
            </span>
          )}
        </Button>

        <Button
          variant="primary"
          size="sm"
          onClick={() => navigate('/pipelines/new')}
          className="h-[34px]"
        >
          <Plus className="h-3.5 w-3.5" aria-hidden="true" />
          <span>New Pipeline</span>
        </Button>
      </div>
    </div>
  )
}
