import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  AlertCircle,
  CalendarClock,
  ExternalLink,
  History,
  Loader2,
  Pencil,
  Power,
  RefreshCw,
  Trash2,
} from 'lucide-react'
import { RunApiClientError } from '../../services/runService.ts'
import {
  createPipelineSchedule,
  deletePipelineSchedule,
  disablePipelineSchedule,
  enablePipelineSchedule,
  getPipelineSchedule,
  listPipelineScheduleHistory,
  updatePipelineSchedule,
} from '../../services/scheduleService.ts'
import { PERMISSIONS } from '../../types/auth.ts'
import type { PipelineRecord } from '../../types/pipeline.ts'
import type {
  PipelineScheduleRecord,
  PipelineScheduleUpsertPayload,
  ScheduledExecutionJobRecord,
} from '../../types/schedule.ts'
import { useAuth } from '../auth/AuthContext.tsx'
import { formatPipelineTimestamp } from './pipelineHelpers.ts'
import { getRunStatusDisplay, getScheduledJobStatusDisplay } from './runHelpers.ts'
import { ScheduleConfigForm } from '../scheduling/ScheduleConfigForm.tsx'
import { Badge } from '../ui/Badge.tsx'
import { Button } from '../ui/Button.tsx'
import { Card, CardContent, CardHeader, CardTitle } from '../ui/Card.tsx'

export interface PipelineSchedulePanelProps {
  pipeline: PipelineRecord
  refreshSignal?: number
  onScheduleChanged?: () => void
}

export function PipelineSchedulePanel({
  pipeline,
  refreshSignal = 0,
  onScheduleChanged,
}: PipelineSchedulePanelProps) {
  const { hasPermission } = useAuth()
  const canWriteSchedules = hasPermission(PERMISSIONS.SCHEDULES_WRITE)
  const [schedule, setSchedule] = useState<PipelineScheduleRecord | null>(null)
  const [notConfigured, setNotConfigured] = useState<boolean>(false)
  const [isLoading, setIsLoading] = useState<boolean>(true)
  const [loadError, setLoadError] = useState<string | null>(null)

  const [isEditing, setIsEditing] = useState<boolean>(false)
  const [isSaving, setIsSaving] = useState<boolean>(false)
  const [confirmRemoveOpen, setConfirmRemoveOpen] = useState<boolean>(false)
  const [actionBusy, setActionBusy] = useState<boolean>(false)
  const [submitError, setSubmitError] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)

  const [showHistory, setShowHistory] = useState<boolean>(false)
  const [historyJobs, setHistoryJobs] = useState<ScheduledExecutionJobRecord[]>([])
  const [historyTotal, setHistoryTotal] = useState<number>(0)
  const [historyLoading, setHistoryLoading] = useState<boolean>(false)

  const abortRef = useRef<AbortController | null>(null)

  const loadSchedule = useCallback(async () => {
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    setIsLoading(true)
    setLoadError(null)
    try {
      const rec = await getPipelineSchedule(pipeline.id, {
        signal: controller.signal,
      })
      if (controller.signal.aborted) return
      setSchedule(rec)
      setNotConfigured(false)
    } catch (err) {
      if (err instanceof RunApiClientError && err.isAborted) return
      if (err instanceof RunApiClientError && err.status === 404) {
        setSchedule(null)
        setNotConfigured(true)
        setLoadError(null)
      } else {
        setLoadError(
          err instanceof Error ? err.message : 'Unable to load schedule state.',
        )
      }
    } finally {
      if (!controller.signal.aborted) {
        setIsLoading(false)
      }
    }
  }, [pipeline.id])

  const loadHistory = useCallback(async () => {
    setHistoryLoading(true)
    try {
      const res = await listPipelineScheduleHistory(pipeline.id, {
        limit: 20,
        offset: 0,
      })
      setHistoryJobs(res.items)
      setHistoryTotal(res.total)
    } catch {
      // Surface existing error or keep panel non-blocking
    } finally {
      setHistoryLoading(false)
    }
  }, [pipeline.id])

  useEffect(() => {
    void loadSchedule()
    return () => abortRef.current?.abort()
  }, [loadSchedule, refreshSignal])

  useEffect(() => {
    if (showHistory) {
      void loadHistory()
    }
  }, [showHistory, loadHistory, refreshSignal])

  const handleSave = async (payload: PipelineScheduleUpsertPayload) => {
    setIsSaving(true)
    setSubmitError(null)
    try {
      const saved = schedule
        ? await updatePipelineSchedule(pipeline.id, payload)
        : await createPipelineSchedule(pipeline.id, payload)
      setSchedule(saved)
      setNotConfigured(false)
      setIsEditing(false)
      onScheduleChanged?.()
      if (showHistory) {
        await loadHistory()
      }
    } catch (err) {
      setSubmitError(
        err instanceof Error ? err.message : 'Failed to save schedule.',
      )
    } finally {
      setIsSaving(false)
    }
  }

  const handleToggleEnabled = async () => {
    if (!schedule) return
    setActionBusy(true)
    setActionError(null)
    try {
      const updated = schedule.isEnabled
        ? await disablePipelineSchedule(pipeline.id, schedule.scheduleVersion)
        : await enablePipelineSchedule(pipeline.id, schedule.scheduleVersion)
      setSchedule(updated)
      onScheduleChanged?.()
      if (showHistory) {
        await loadHistory()
      }
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : 'Unable to toggle schedule state.',
      )
    } finally {
      setActionBusy(false)
    }
  }

  const handleDelete = async () => {
    if (!schedule) return
    setActionBusy(true)
    setActionError(null)
    try {
      await deletePipelineSchedule(pipeline.id)
      setConfirmRemoveOpen(false)
      setSchedule(null)
      setNotConfigured(true)
      setIsEditing(false)
      onScheduleChanged?.()
      if (showHistory) {
        await loadHistory()
      }
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : 'Unable to delete schedule.',
      )
    } finally {
      setActionBusy(false)
    }
  }

  const isArchived = pipeline.status === 'archived'
  const lastRunDisp = schedule?.lastRunStatus
    ? getRunStatusDisplay(schedule.lastRunStatus)
    : null
  const lastJobDisp = schedule?.lastJobStatus
    ? getScheduledJobStatusDisplay(schedule.lastJobStatus)
    : null

  return (
    <Card className="dark:border-zinc-800 dark:bg-zinc-900">
      <CardHeader className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 dark:border-zinc-800">
        <div className="flex items-center gap-2">
          <CalendarClock
            className="h-4 w-4 text-emerald-600"
            aria-hidden="true"
          />
          <CardTitle className="dark:text-zinc-100">
            Automated Schedule
          </CardTitle>
          {schedule ? (
            <Badge tone={schedule.isEnabled ? 'emerald' : 'amber'} dot>
              {schedule.isEnabled ? 'Enabled' : 'Disabled'}
            </Badge>
          ) : (
            <Badge tone="zinc">Manual Only</Badge>
          )}
          {schedule && (
            <Badge tone="zinc">v{schedule.scheduleVersion}</Badge>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            onClick={() => setShowHistory((prev) => !prev)}
            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
          >
            <History className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{showHistory ? 'Hide History' : 'Schedule History'}</span>
          </Button>

          {canWriteSchedules && !isArchived && !isEditing && (
            <Button
              variant="secondary"
              size="sm"
              disabled={isLoading || actionBusy}
              onClick={() => {
                setSubmitError(null)
                setIsEditing(true)
              }}
              className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
            >
              <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{schedule ? 'Edit Schedule' : 'Configure Schedule'}</span>
            </Button>
          )}

          {canWriteSchedules && schedule && !isArchived && !isEditing && (
            <>
              <Button
                variant="secondary"
                size="sm"
                disabled={actionBusy}
                onClick={() => void handleToggleEnabled()}
                className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
              >
                <Power className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{schedule.isEnabled ? 'Disable' : 'Enable'}</span>
              </Button>
              {confirmRemoveOpen ? (
                <div className="inline-flex items-center gap-1.5 rounded border border-rose-200 bg-rose-50 px-2 py-0.5 dark:border-rose-900/60 dark:bg-rose-950/30">
                  <span className="text-[11px] font-medium text-rose-800 dark:text-rose-200">
                    Remove schedule?
                  </span>
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={actionBusy}
                    onClick={() => void handleDelete()}
                    className="border-rose-400 bg-rose-600 text-white hover:bg-rose-700"
                  >
                    <span>Confirm Remove</span>
                  </Button>
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={actionBusy}
                    onClick={() => setConfirmRemoveOpen(false)}
                  >
                    <span>Cancel</span>
                  </Button>
                </div>
              ) : (
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={actionBusy}
                  onClick={() => setConfirmRemoveOpen(true)}
                  className="border-rose-300 text-rose-700 hover:bg-rose-50 dark:border-rose-800 dark:bg-zinc-900 dark:text-rose-400"
                >
                  <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Remove</span>
                </Button>
              )}
            </>
          )}
        </div>
      </CardHeader>

      <CardContent className="space-y-4 p-4 text-xs">
        {loadError && (
          <div
            role="alert"
            className="flex items-center gap-2 rounded border border-rose-200 bg-rose-50 px-3 py-2 text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
          >
            <AlertCircle className="h-4 w-4 shrink-0" />
            <span>{loadError}</span>
          </div>
        )}

        {actionError && (
          <div
            role="alert"
            className="flex items-center gap-2 rounded border border-rose-200 bg-rose-50 px-3 py-2 text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
          >
            <AlertCircle className="h-4 w-4 shrink-0" />
            <span>{actionError}</span>
          </div>
        )}

        {isLoading && !schedule && !notConfigured ? (
          <div className="flex items-center justify-center gap-2 py-4 text-zinc-500">
            <Loader2 className="h-4 w-4 animate-spin text-emerald-600" />
            <span>Loading pipeline schedule…</span>
          </div>
        ) : isEditing ? (
          <ScheduleConfigForm
            existingSchedule={schedule}
            isSaving={isSaving}
            submitError={submitError}
            onSubmit={handleSave}
            onCancel={() => {
              setIsEditing(false)
              setSubmitError(null)
            }}
          />
        ) : schedule ? (
          <dl className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <div>
              <dt className="text-[11px] text-zinc-500">Cadence</dt>
              <dd
                data-testid="pipeline-schedule-description"
                className="mt-0.5 font-medium text-zinc-900 dark:text-zinc-100"
              >
                {schedule.description}
              </dd>
              <div className="mt-0.5 font-mono text-[11px] text-zinc-500">
                Type: {schedule.scheduleType} • TZ: {schedule.timezone}
              </div>
            </div>

            <div>
              <dt className="text-[11px] text-zinc-500">Next Execution</dt>
              <dd className="mt-0.5 font-medium text-zinc-900 dark:text-zinc-100">
                {schedule.isEnabled && schedule.nextRunAt
                  ? formatPipelineTimestamp(schedule.nextRunAt)
                  : 'Paused'}
              </dd>
              <div className="mt-0.5 text-[11px] text-zinc-500">
                Last scheduled:{' '}
                {schedule.lastScheduledAt
                  ? formatPipelineTimestamp(schedule.lastScheduledAt)
                  : 'Never'}
              </div>
            </div>

            <div>
              <dt className="text-[11px] text-zinc-500">
                Last Scheduled Outcome
              </dt>
              <dd className="mt-0.5 flex flex-wrap items-center gap-1.5">
                {lastJobDisp ? (
                  <Badge tone={lastJobDisp.tone}>{lastJobDisp.label}</Badge>
                ) : (
                  <span className="text-zinc-500">No occurrences yet</span>
                )}
                {lastRunDisp && schedule.lastRunId && (
                  <Link
                    to={`/runs/${schedule.lastRunId}`}
                    className="inline-flex items-center gap-1 text-[11px] font-medium text-emerald-700 hover:underline dark:text-emerald-400"
                  >
                    <span>Run: {lastRunDisp.label}</span>
                    <ExternalLink className="h-3 w-3" />
                  </Link>
                )}
              </dd>
              <div className="mt-0.5 text-[11px] text-zinc-500">
                Missed: {schedule.missedOccurrenceCount} • Skipped:{' '}
                {schedule.skippedOccurrenceCount}
              </div>
            </div>

            <div>
              <dt className="text-[11px] text-zinc-500">Policies</dt>
              <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                Overlap: {schedule.overlapPolicy}
              </dd>
              <div className="mt-0.5 font-mono text-[11px] text-zinc-500">
                Misfire: {schedule.misfirePolicy}
              </div>
            </div>
          </dl>
        ) : (
          <p className="text-zinc-500 dark:text-zinc-400">
            No recurring schedule is attached to this pipeline. Historical occurrences (if any) remain inspectable in Schedule History.
          </p>
        )}

        {showHistory && (
          <div className="space-y-2 border-t border-zinc-200 pt-3 dark:border-zinc-800">
            <div className="flex items-center justify-between">
              <span className="font-semibold text-zinc-800 dark:text-zinc-200">
                Scheduling Occurrence History ({historyTotal})
              </span>
              <Button
                variant="ghost"
                size="sm"
                disabled={historyLoading}
                onClick={() => void loadHistory()}
                className="h-7 px-2 text-xs text-zinc-600 dark:text-zinc-300"
              >
                <RefreshCw
                  className={`h-3 w-3 ${historyLoading ? 'animate-spin' : ''}`}
                />
                <span>Refresh</span>
              </Button>
            </div>

            {historyJobs.length === 0 ? (
              <p className="py-3 text-center text-zinc-500">
                No scheduled occurrences have been recorded for this pipeline yet.
              </p>
            ) : (
              <div className="overflow-x-auto rounded border border-zinc-200 dark:border-zinc-800">
                <table className="w-full border-collapse text-left text-xs">
                  <thead>
                    <tr className="border-b border-zinc-200 bg-zinc-50/70 text-[11px] text-zinc-500 dark:border-zinc-800 dark:bg-zinc-950/60 dark:text-zinc-400">
                      <th className="px-3 py-2 font-medium">Scheduled For</th>
                      <th className="px-3 py-2 font-medium">Dispatched At</th>
                      <th className="px-3 py-2 font-medium">Job Status</th>
                      <th className="px-3 py-2 font-medium">Sync Run</th>
                      <th className="px-3 py-2 font-medium">Reason</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-zinc-200/80 dark:divide-zinc-800">
                    {historyJobs.map((job) => {
                      const jb = getScheduledJobStatusDisplay(job.jobStatus)
                      const rb = job.syncRunStatus
                        ? getRunStatusDisplay(job.syncRunStatus)
                        : null
                      return (
                        <tr key={job.id}>
                          <td className="px-3 py-2 font-mono text-zinc-800 dark:text-zinc-200">
                            {formatPipelineTimestamp(job.scheduledFor)}
                          </td>
                          <td className="px-3 py-2 text-zinc-600 dark:text-zinc-400">
                            {job.dispatchedAt
                              ? formatPipelineTimestamp(job.dispatchedAt)
                              : '—'}
                          </td>
                          <td className="px-3 py-2">
                            <Badge tone={jb.tone}>{jb.label}</Badge>
                          </td>
                          <td className="px-3 py-2">
                            {job.syncRunId ? (
                              <Link
                                to={`/runs/${job.syncRunId}`}
                                className="inline-flex items-center gap-1 font-mono text-emerald-700 hover:underline dark:text-emerald-400"
                              >
                                <span>{job.syncRunId.slice(0, 8)}</span>
                                {rb && <Badge tone={rb.tone}>{rb.label}</Badge>}
                              </Link>
                            ) : (
                              <span className="text-zinc-400">—</span>
                            )}
                          </td>
                          <td className="px-3 py-2 text-zinc-600 dark:text-zinc-400">
                            {job.reasonMessage ?? job.reasonCode ?? '—'}
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  )
}
