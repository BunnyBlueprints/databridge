import { useCallback, useEffect, useState } from 'react'
import {
  AlertCircle,
  CheckCircle2,
  Database,
  RefreshCw,
  ShieldAlert,
  Sun,
  Moon,
  Trash2,
} from 'lucide-react'
import { Link } from 'react-router-dom'
import { useAuth } from '../components/auth/AuthContext'
import { getRoleDisplayLabel } from '../components/auth/authRouting'
import { useWorkspace } from '../components/layout/WorkspaceContext'
import { Badge } from '../components/ui/Badge'
import { Button } from '../components/ui/Button'
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '../components/ui/Card'
import { cleanupExecutionLogs } from '../services/monitoringService'
import { getConnectorCapabilities } from '../services/pipelineService'
import { requestRunJson } from '../services/runService'
import { getSchedulerStatus } from '../services/scheduleService'
import { isAbortError } from '../services/apiClientUtils'
import { PERMISSIONS } from '../types/auth'
import type { LogRetentionCleanupResponse } from '../types/monitoring'
import type { ConnectorCapability } from '../types/pipeline'
import type { SchedulerHealthResponse } from '../types/schedule'

interface DatabaseHealthStatus {
  status: string
  persistenceEnabled: boolean
  detail: string
}

export function SettingsPage() {
  const { theme, setTheme } = useWorkspace()
  const { user, hasPermission } = useAuth()
  const canManageRetention = hasPermission(PERMISSIONS.MONITORING_RETENTION)
  const [dbHealth, setDbHealth] = useState<DatabaseHealthStatus | null>(null)
  const [schedulerHealth, setSchedulerHealth] =
    useState<SchedulerHealthResponse | null>(null)
  const [capabilities, setCapabilities] = useState<ConnectorCapability[]>([])
  const [isLoading, setIsLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const [retentionDays, setRetentionDays] = useState(30)
  const [retentionPreview, setRetentionPreview] =
    useState<LogRetentionCleanupResponse | null>(null)
  const [retentionBusy, setRetentionBusy] = useState(false)
  const [retentionError, setRetentionError] = useState<string | null>(null)
  const [confirmPrune, setConfirmPrune] = useState(false)

  const loadDiagnostics = useCallback(async (signal?: AbortSignal) => {
    setIsLoading(true)
    setError(null)
    try {
      const [dbRes, schedRes, capRes] = await Promise.allSettled([
        requestRunJson<DatabaseHealthStatus>(
          '/health/db',
          { method: 'GET' },
          { signal },
        ),
        getSchedulerStatus({ signal }),
        getConnectorCapabilities({ signal }),
      ])
      if (signal?.aborted) return
      if (dbRes.status === 'fulfilled') setDbHealth(dbRes.value)
      if (schedRes.status === 'fulfilled') setSchedulerHealth(schedRes.value)
      if (capRes.status === 'fulfilled') setCapabilities(capRes.value)
      if (
        dbRes.status === 'rejected' &&
        !isAbortError(dbRes.reason) &&
        schedRes.status === 'rejected'
      ) {
        setError('Unable to reach backend diagnostics endpoints.')
      }
    } finally {
      if (!signal?.aborted) setIsLoading(false)
    }
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    void loadDiagnostics(controller.signal)
    return () => controller.abort()
  }, [loadDiagnostics])

  const handleRetention = async (dryRun: boolean) => {
    setRetentionBusy(true)
    setRetentionError(null)
    try {
      const res = await cleanupExecutionLogs({
        retentionDays,
        dryRun,
        batchLimit: 5000,
      })
      setRetentionPreview(res)
      if (!dryRun) setConfirmPrune(false)
    } catch (err) {
      setRetentionError(
        err instanceof Error ? err.message : 'Unable to run log retention.',
      )
    } finally {
      setRetentionBusy(false)
    }
  }

  return (
    <div className="space-y-5">
      <div className="flex flex-col gap-3 border-b border-zinc-200/80 pb-5 dark:border-zinc-800 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-zinc-950 dark:text-zinc-100 sm:text-2xl">
            Settings & Runtime Diagnostics
          </h1>
          <p className="mt-1 text-sm text-zinc-500 dark:text-zinc-400">
            Inspect control-plane health, supported connector capabilities,
            appearance, and execution log retention.
          </p>
        </div>
        <Button
          variant="secondary"
          size="sm"
          disabled={isLoading}
          onClick={() => void loadDiagnostics()}
          className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
        >
          <RefreshCw
            className={`h-3.5 w-3.5 ${isLoading ? 'animate-spin' : ''}`}
            aria-hidden="true"
          />
          <span>Refresh Diagnostics</span>
        </Button>
      </div>

      {error && (
        <div
          role="alert"
          className="flex items-center gap-2 rounded-md border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
        >
          <AlertCircle className="h-4 w-4 shrink-0" />
          <span>{error}</span>
        </div>
      )}

      <div className="rounded-lg border border-emerald-200 bg-emerald-50/70 p-4 text-xs text-emerald-950 dark:border-emerald-900/60 dark:bg-emerald-950/20 dark:text-emerald-200">
        <div className="flex items-start justify-between gap-3">
          <div className="flex items-start gap-2.5">
            <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
            <div>
              <div className="font-semibold">
                Application-Level Authentication &amp; Shared Organizational RBAC
              </div>
              <p className="mt-1 leading-relaxed">
                Signed in as{' '}
                <strong>{user?.email ?? 'authenticated user'}</strong> (
                {user ? getRoleDisplayLabel(user.role) : 'user'}). DataBridge
                enforces Argon2id passwords, server-side HttpOnly sessions,
                double-submit CSRF checks, and backend RBAC. Shared
                organizational RBAC does not provide multi-tenant workspace
                isolation.
              </p>
            </div>
          </div>
          <Link
            to="/change-password"
            className="shrink-0 rounded-md border border-emerald-300 bg-white px-2.5 py-1.5 text-[11px] font-medium text-emerald-800 hover:bg-emerald-50 dark:border-emerald-800 dark:bg-zinc-900 dark:text-emerald-200"
          >
            Change Password
          </Link>
        </div>
      </div>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <Card className="dark:border-zinc-800 dark:bg-zinc-900">
          <CardHeader>
            <div>
              <CardTitle>Instance & Persistence Health</CardTitle>
              <CardDescription>Live backend readiness and scheduler worker</CardDescription>
            </div>
            <Database className="h-4 w-4 text-zinc-400" aria-hidden="true" />
          </CardHeader>
          <CardContent className="space-y-3 p-5 text-xs">
            <div className="flex items-center justify-between">
              <span className="text-zinc-500 dark:text-zinc-400">PostgreSQL Metadata DB</span>
              {dbHealth ? (
                <Badge
                  tone={dbHealth.status === 'ready' ? 'emerald' : 'rose'}
                  dot
                >
                  {dbHealth.status}
                </Badge>
              ) : (
                <span className="text-zinc-400">Unknown</span>
              )}
            </div>
            {dbHealth && (
              <p className="text-[11px] text-zinc-500 dark:text-zinc-400">
                {dbHealth.detail}
              </p>
            )}
            <div className="flex items-center justify-between border-t border-zinc-100 pt-3 dark:border-zinc-800">
              <span className="text-zinc-500 dark:text-zinc-400">Scheduler Loop</span>
              {schedulerHealth ? (
                <Badge
                  tone={
                    schedulerHealth.workerRunning
                      ? 'emerald'
                      : schedulerHealth.schedulerEnabled
                        ? 'rose'
                        : 'zinc'
                  }
                  dot
                >
                  {schedulerHealth.workerRunning
                    ? 'Healthy'
                    : schedulerHealth.schedulerEnabled
                      ? 'Stopped / Stale'
                      : 'Disabled'}
                </Badge>
              ) : (
                <span className="text-zinc-400">Unknown</span>
              )}
            </div>
            {schedulerHealth && (
              <div className="grid grid-cols-2 gap-2 pt-1 text-[11px] text-zinc-600 dark:text-zinc-400">
                <span>
                  Max Concurrent Runs: {schedulerHealth.maxConcurrentExecutions}
                </span>
                <span>
                  Poll Interval: {schedulerHealth.pollIntervalSeconds}s
                </span>
              </div>
            )}
          </CardContent>
        </Card>

        <Card className="dark:border-zinc-800 dark:bg-zinc-900">
          <CardHeader>
            <div>
              <CardTitle>Appearance & Theme</CardTitle>
              <CardDescription>Interface contrast preference</CardDescription>
            </div>
          </CardHeader>
          <CardContent className="flex items-center justify-between p-5 text-xs">
            <div>
              <div className="font-medium text-zinc-900 dark:text-zinc-100">
                Color Theme
              </div>
              <div className="mt-0.5 text-zinc-500 dark:text-zinc-400">
                Switch between high-clarity light and dark surfaces.
              </div>
            </div>
            <div className="inline-flex rounded-md border border-zinc-200 bg-zinc-50 p-0.5 dark:border-zinc-700 dark:bg-zinc-950">
              <button
                type="button"
                onClick={() => setTheme('light')}
                aria-pressed={theme === 'light'}
                className={`inline-flex cursor-pointer items-center gap-1.5 rounded px-3 py-1.5 text-xs font-medium ${
                  theme === 'light'
                    ? 'bg-white text-zinc-900 shadow-xs'
                    : 'text-zinc-500'
                }`}
              >
                <Sun className="h-3.5 w-3.5" aria-hidden="true" />
                Light
              </button>
              <button
                type="button"
                onClick={() => setTheme('dark')}
                aria-pressed={theme === 'dark'}
                className={`inline-flex cursor-pointer items-center gap-1.5 rounded px-3 py-1.5 text-xs font-medium ${
                  theme === 'dark'
                    ? 'bg-zinc-800 text-zinc-100 shadow-xs'
                    : 'text-zinc-500'
                }`}
              >
                <Moon className="h-3.5 w-3.5" aria-hidden="true" />
                Dark
              </button>
            </div>
          </CardContent>
        </Card>
      </div>

      {canManageRetention && (
      <Card className="dark:border-zinc-800 dark:bg-zinc-900">
        <CardHeader>
          <div>
            <CardTitle>Execution Log Retention</CardTitle>
            <CardDescription>
              Safely purge historical execution logs from terminal runs without
              affecting active executions
            </CardDescription>
          </div>
        </CardHeader>
        <CardContent className="space-y-3 p-5 text-xs">
          <div className="flex flex-wrap items-end gap-3">
            <div>
              <label
                htmlFor="settings-retention-days"
                className="mb-1 block font-medium text-zinc-700 dark:text-zinc-300"
              >
                Retain Logs Newer Than (Days)
              </label>
              <input
                id="settings-retention-days"
                type="number"
                min={1}
                max={3650}
                value={retentionDays}
                onChange={(e) =>
                  setRetentionDays(Math.max(1, Number(e.target.value) || 30))
                }
                className="h-8 w-28 rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
              />
            </div>

            <Button
              variant="secondary"
              size="sm"
              disabled={retentionBusy}
              onClick={() => void handleRetention(true)}
              className="dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
            >
              Preview Eligible Rows
            </Button>

            {confirmPrune ? (
              <div className="inline-flex items-center gap-2 rounded border border-rose-200 bg-rose-50 px-2.5 py-1 dark:border-rose-900/60 dark:bg-rose-950/30">
                <span className="font-medium text-rose-800 dark:text-rose-200">
                  Delete expired logs?
                </span>
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={retentionBusy}
                  onClick={() => void handleRetention(false)}
                  className="border-rose-400 bg-rose-600 text-white hover:bg-rose-700"
                >
                  Confirm Delete
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={retentionBusy}
                  onClick={() => setConfirmPrune(false)}
                >
                  Cancel
                </Button>
              </div>
            ) : (
              <Button
                variant="secondary"
                size="sm"
                disabled={retentionBusy}
                onClick={() => setConfirmPrune(true)}
                className="border-rose-300 text-rose-700 hover:bg-rose-50 dark:border-rose-800 dark:bg-zinc-950 dark:text-rose-400"
              >
                <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                <span>Prune Expired Logs</span>
              </Button>
            )}
          </div>

          {retentionError && (
            <div role="alert" className="text-rose-600 dark:text-rose-400">
              {retentionError}
            </div>
          )}

          {retentionPreview && (
            <div className="flex items-center gap-2 rounded border border-zinc-200 bg-zinc-50 px-3 py-2 text-zinc-700 dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-300">
              <CheckCircle2 className="h-4 w-4 text-emerald-600" />
              <span>
                {retentionPreview.dryRun ? 'Dry-run preview' : 'Cleanup applied'}:{' '}
                {retentionPreview.eligibleCount} eligible rows ·{' '}
                {retentionPreview.deletedCount} deleted ·{' '}
                {retentionPreview.activeRunsProtected} active / intervention run logs protected.
              </span>
            </div>
          )}
        </CardContent>
      </Card>
      )}

      <Card className="dark:border-zinc-800 dark:bg-zinc-900">
        <CardHeader>
          <div>
            <CardTitle>Connector Capability Matrix</CardTitle>
            <CardDescription>
              Authoritative runtime capabilities reported by the backend API
            </CardDescription>
          </div>
        </CardHeader>
        <CardContent className="overflow-x-auto p-0">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-zinc-100 bg-zinc-50/70 text-[11px] font-medium tracking-wider text-zinc-500 uppercase dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-400">
                <th className="px-5 py-2.5">Connector</th>
                <th className="px-3 py-2.5">Full Execution</th>
                <th className="px-3 py-2.5">Incremental</th>
                <th className="px-3 py-2.5">Write Strategies</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-zinc-100 dark:divide-zinc-800">
              {capabilities.map((cap) => (
                <tr key={cap.connectorType}>
                  <td className="px-5 py-2.5 font-semibold text-zinc-900 dark:text-zinc-100">
                    {cap.connectorType}
                  </td>
                  <td className="px-3 py-2.5">
                    <Badge
                      tone={cap.executionImplemented ? 'emerald' : 'zinc'}
                    >
                      {cap.executionImplemented ? 'Supported' : 'Blocked'}
                    </Badge>
                  </td>
                  <td className="px-3 py-2.5">
                    <Badge
                      tone={
                        cap.incrementalExecutionImplemented ? 'emerald' : 'zinc'
                      }
                    >
                      {cap.incrementalExecutionImplemented
                        ? 'Supported'
                        : 'Blocked'}
                    </Badge>
                  </td>
                  <td className="px-3 py-2.5 font-mono text-[11px] text-zinc-600 dark:text-zinc-400">
                    {cap.executionImplemented
                      ? [
                          cap.supportsInsertOnly ? 'insert_only' : null,
                          cap.supportsUpsert ? 'upsert' : null,
                        ]
                          .filter(Boolean)
                          .join(', ')
                      : 'Discovery / Testing Only'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </CardContent>
      </Card>
    </div>
  )
}
