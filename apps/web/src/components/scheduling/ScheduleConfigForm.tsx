import { useState, type FormEvent } from 'react'
import { AlertCircle, CalendarClock, CheckCircle2, Loader2, Sparkles } from 'lucide-react'
import { previewSchedule } from '../../services/scheduleService.ts'
import type {
  IntervalUnit,
  MisfirePolicy,
  PipelineScheduleRecord,
  PipelineScheduleUpsertPayload,
  SchedulePreviewResponse,
  ScheduleType,
} from '../../types/schedule.ts'
import { formatPipelineTimestamp } from '../pipelines/pipelineHelpers.ts'
import { Badge } from '../ui/Badge.tsx'
import { Button } from '../ui/Button.tsx'

const COMMON_TIMEZONES = [
  'UTC',
  'America/New_York',
  'America/Chicago',
  'America/Denver',
  'America/Los_Angeles',
  'Europe/London',
  'Europe/Berlin',
  'Asia/Kolkata',
  'Asia/Singapore',
  'Asia/Tokyo',
  'Australia/Sydney',
]

const CRON_PRESETS: Array<{ label: string; expr: string }> = [
  { label: 'Every 15 min', expr: '*/15 * * * *' },
  { label: 'Hourly', expr: '0 * * * *' },
  { label: 'Daily 02:00', expr: '0 2 * * *' },
  { label: 'Weekdays 09:00', expr: '0 9 * * 1-5' },
]

export interface ScheduleConfigFormProps {
  existingSchedule: PipelineScheduleRecord | null
  isSaving: boolean
  submitError: string | null
  onSubmit: (payload: PipelineScheduleUpsertPayload) => Promise<void>
  onCancel: () => void
}

export function ScheduleConfigForm({
  existingSchedule,
  isSaving,
  submitError,
  onSubmit,
  onCancel,
}: ScheduleConfigFormProps) {
  const initialTz = existingSchedule?.timezone ?? 'UTC'
  const isCustomInitialTz = !COMMON_TIMEZONES.includes(initialTz)

  const [scheduleType, setScheduleType] = useState<ScheduleType>(
    existingSchedule?.scheduleType ?? 'interval',
  )
  const [intervalValue, setIntervalValue] = useState<number>(
    existingSchedule?.intervalValue ?? 15,
  )
  const [intervalUnit, setIntervalUnit] = useState<IntervalUnit>(
    existingSchedule?.intervalUnit ?? 'minutes',
  )
  const [cronExpression, setCronExpression] = useState<string>(
    existingSchedule?.cronExpression ?? '*/15 * * * *',
  )
  const [tzMode, setTzMode] = useState<string>(
    isCustomInitialTz ? '__custom__' : initialTz,
  )
  const [customTz, setCustomTz] = useState<string>(
    isCustomInitialTz ? initialTz : '',
  )
  const [misfirePolicy, setMisfirePolicy] = useState<MisfirePolicy>(
    existingSchedule?.misfirePolicy ?? 'skip_missed',
  )
  const [isEnabled, setIsEnabled] = useState<boolean>(
    existingSchedule?.isEnabled ?? true,
  )

  const [previewBusy, setPreviewBusy] = useState<boolean>(false)
  const [previewError, setPreviewError] = useState<string | null>(null)
  const [previewResult, setPreviewResult] =
    useState<SchedulePreviewResponse | null>(null)

  const resolvedTimezone = (
    tzMode === '__custom__' ? customTz : tzMode
  ).trim()

  const handlePreview = async () => {
    setPreviewBusy(true)
    setPreviewError(null)
    try {
      const res = await previewSchedule({
        scheduleType,
        intervalValue: scheduleType === 'interval' ? intervalValue : undefined,
        intervalUnit: scheduleType === 'interval' ? intervalUnit : undefined,
        cronExpression:
          scheduleType === 'cron' ? cronExpression.trim() : undefined,
        timezone: resolvedTimezone || 'UTC',
        count: 5,
      })
      setPreviewResult(res)
    } catch (err) {
      setPreviewResult(null)
      setPreviewError(
        err instanceof Error
          ? err.message
          : 'Failed to validate and preview schedule.',
      )
    } finally {
      setPreviewBusy(false)
    }
  }

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault()
    const payload: PipelineScheduleUpsertPayload = {
      scheduleType,
      intervalValue: scheduleType === 'interval' ? intervalValue : null,
      intervalUnit: scheduleType === 'interval' ? intervalUnit : null,
      cronExpression: scheduleType === 'cron' ? cronExpression.trim() : null,
      timezone: resolvedTimezone || 'UTC',
      isEnabled,
      overlapPolicy: 'skip_if_running',
      misfirePolicy,
      expectedVersion: existingSchedule?.scheduleVersion,
    }
    await onSubmit(payload)
  }

  return (
    <form onSubmit={(e) => void handleSubmit(e)} className="space-y-4 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium text-zinc-700 dark:text-zinc-300">
          Schedule Type:
        </span>
        <div className="inline-flex rounded-md border border-zinc-200 p-0.5 dark:border-zinc-700">
          <button
            type="button"
            onClick={() => {
              setScheduleType('interval')
              setPreviewResult(null)
              setPreviewError(null)
            }}
            className={`rounded px-2.5 py-1 text-xs font-medium ${
              scheduleType === 'interval'
                ? 'bg-emerald-600 text-white'
                : 'text-zinc-600 hover:text-zinc-900 dark:text-zinc-300'
            }`}
          >
            Interval
          </button>
          <button
            type="button"
            onClick={() => {
              setScheduleType('cron')
              setPreviewResult(null)
              setPreviewError(null)
            }}
            className={`rounded px-2.5 py-1 text-xs font-medium ${
              scheduleType === 'cron'
                ? 'bg-emerald-600 text-white'
                : 'text-zinc-600 hover:text-zinc-900 dark:text-zinc-300'
            }`}
          >
            Cron Expression
          </button>
        </div>
      </div>

      {scheduleType === 'interval' ? (
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div>
            <label
              htmlFor="schedule-interval-value"
              className="mb-1 block text-[11px] font-medium text-zinc-600 dark:text-zinc-400"
            >
              Every
            </label>
            <input
              id="schedule-interval-value"
              type="number"
              min={1}
              max={525600}
              required
              value={intervalValue}
              onChange={(e) => {
                setIntervalValue(Math.max(1, Number(e.target.value) || 1))
                setPreviewResult(null)
              }}
              className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
            />
          </div>
          <div>
            <label
              htmlFor="schedule-interval-unit"
              className="mb-1 block text-[11px] font-medium text-zinc-600 dark:text-zinc-400"
            >
              Unit
            </label>
            <select
              id="schedule-interval-unit"
              value={intervalUnit}
              onChange={(e) => {
                setIntervalUnit(e.target.value as IntervalUnit)
                setPreviewResult(null)
              }}
              className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2 text-xs text-zinc-700 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
            >
              <option value="minutes">Minutes</option>
              <option value="hours">Hours</option>
              <option value="days">Days</option>
            </select>
          </div>
        </div>
      ) : (
        <div className="space-y-2">
          <div>
            <label
              htmlFor="schedule-cron-input"
              className="mb-1 block text-[11px] font-medium text-zinc-600 dark:text-zinc-400"
            >
              5-Field Cron Expression (minute hour dom month dow)
            </label>
            <input
              id="schedule-cron-input"
              type="text"
              required
              value={cronExpression}
              onChange={(e) => {
                setCronExpression(e.target.value)
                setPreviewResult(null)
              }}
              placeholder="*/15 * * * *"
              className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 font-mono text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
            />
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-[11px] text-zinc-500">Presets:</span>
            {CRON_PRESETS.map((preset) => (
              <button
                key={preset.expr}
                type="button"
                onClick={() => {
                  setCronExpression(preset.expr)
                  setPreviewResult(null)
                }}
                className="rounded border border-zinc-200 bg-zinc-50 px-2 py-0.5 text-[11px] text-zinc-700 hover:bg-zinc-100 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-300 dark:hover:bg-zinc-800"
              >
                {preset.label}
              </button>
            ))}
          </div>
        </div>
      )}

      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div>
          <label
            htmlFor="schedule-timezone-select"
            className="mb-1 block text-[11px] font-medium text-zinc-600 dark:text-zinc-400"
          >
            IANA Timezone
          </label>
          <select
            id="schedule-timezone-select"
            value={tzMode}
            onChange={(e) => {
              setTzMode(e.target.value)
              setPreviewResult(null)
            }}
            className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2 text-xs text-zinc-700 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
          >
            {COMMON_TIMEZONES.map((tz) => (
              <option key={tz} value={tz}>
                {tz}
              </option>
            ))}
            <option value="__custom__">Custom IANA timezone…</option>
          </select>
          {tzMode === '__custom__' && (
            <input
              type="text"
              aria-label="Custom IANA timezone"
              placeholder="e.g. America/Sao_Paulo"
              value={customTz}
              onChange={(e) => {
                setCustomTz(e.target.value)
                setPreviewResult(null)
              }}
              className="mt-1.5 h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 font-mono text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
            />
          )}
        </div>

        <div>
          <label
            htmlFor="schedule-misfire-policy"
            className="mb-1 block text-[11px] font-medium text-zinc-600 dark:text-zinc-400"
          >
            Misfire Policy (Downtime Recovery)
          </label>
          <select
            id="schedule-misfire-policy"
            value={misfirePolicy}
            onChange={(e) => setMisfirePolicy(e.target.value as MisfirePolicy)}
            className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2 text-xs text-zinc-700 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
          >
            <option value="skip_missed">
              Skip Missed Occurrences (Default)
            </option>
            <option value="run_once_if_missed">
              Run Once Catch-Up After Downtime
            </option>
          </select>
        </div>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-zinc-200/80 bg-zinc-50/70 px-3 py-2 dark:border-zinc-800 dark:bg-zinc-950/50">
        <label className="inline-flex cursor-pointer items-center gap-2">
          <input
            type="checkbox"
            checked={isEnabled}
            onChange={(e) => setIsEnabled(e.target.checked)}
            className="h-3.5 w-3.5 rounded border-zinc-300 text-emerald-600 focus:ring-emerald-600"
          />
          <span className="font-medium text-zinc-800 dark:text-zinc-200">
            Schedule Enabled
          </span>
        </label>
        <div className="flex items-center gap-1.5 text-[11px] text-zinc-500">
          <span>Overlap Policy:</span>
          <Badge tone="zinc">skip_if_running</Badge>
        </div>
      </div>

      <div className="space-y-2 rounded-md border border-zinc-200 p-3 dark:border-zinc-800">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="flex items-center gap-1.5 font-medium text-zinc-700 dark:text-zinc-300">
            <CalendarClock className="h-3.5 w-3.5 text-emerald-600" />
            <span>Authoritative Backend Preview</span>
          </span>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            disabled={previewBusy}
            onClick={() => void handlePreview()}
            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
          >
            {previewBusy ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Sparkles className="h-3.5 w-3.5" />
            )}
            <span>Preview Next 5 Executions</span>
          </Button>
        </div>

        {previewError && (
          <div
            role="alert"
            className="flex items-start gap-1.5 rounded border border-rose-200 bg-rose-50 px-2.5 py-2 text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
          >
            <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <span>{previewError}</span>
          </div>
        )}

        {previewResult && (
          <div
            data-testid="schedule-preview-list"
            className="space-y-1.5 rounded border border-emerald-200/80 bg-emerald-50/50 px-3 py-2 dark:border-emerald-900/60 dark:bg-emerald-950/20"
          >
            <div className="flex items-center gap-1.5 font-medium text-emerald-900 dark:text-emerald-200">
              <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-600" />
              <span>{previewResult.summary}</span>
            </div>
            <ol className="space-y-1 pl-4 font-mono text-[11px] text-zinc-700 dark:text-zinc-300">
              {previewResult.occurrences.map((occ, idx) => (
                <li key={occ.scheduledForUtc}>
                  #{idx + 1}: {formatPipelineTimestamp(occ.scheduledForUtc)} •{' '}
                  <span className="text-zinc-500">{occ.scheduledForLocal}</span>
                </li>
              ))}
            </ol>
          </div>
        )}
      </div>

      {submitError && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded border border-rose-200 bg-rose-50 px-3 py-2 text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
        >
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
          <span>{submitError}</span>
        </div>
      )}

      <div className="flex items-center justify-end gap-2 pt-1">
        <Button
          type="button"
          variant="secondary"
          size="sm"
          disabled={isSaving}
          onClick={onCancel}
          className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
        >
          Cancel
        </Button>
        <Button type="submit" variant="primary" size="sm" disabled={isSaving}>
          {isSaving && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
          <span>{existingSchedule ? 'Save Schedule Changes' : 'Create Schedule'}</span>
        </Button>
      </div>
    </form>
  )
}
