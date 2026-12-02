import type { ConnectorType } from '../../types/dashboard.ts'
import type { ExecutionLogSeverity } from '../../types/monitoring.ts'
import type { ConnectorCapability, PipelineRecord } from '../../types/pipeline.ts'
import type { CheckpointState, SyncRunStatus } from '../../types/run.ts'
import type { ScheduledJobStatus } from '../../types/schedule.ts'
import type { BadgeTone } from '../ui/Badge.tsx'

export const ACTIVE_RUN_POLL_INTERVAL_MS = 1500

export function isRunStatusActive(status: SyncRunStatus): boolean {
  return (
    status === 'pending' ||
    status === 'running' ||
    status === 'retrying' ||
    status === 'recovering'
  )
}

export function getRunStatusDisplay(status: SyncRunStatus): {
  label: string
  tone: BadgeTone
  dot?: boolean
} {
  if (status === 'pending') {
    return { label: 'Pending', tone: 'zinc', dot: true }
  }
  if (status === 'running') {
    return { label: 'Running', tone: 'emerald', dot: true }
  }
  if (status === 'retrying') {
    return { label: 'Retrying', tone: 'amber', dot: true }
  }
  if (status === 'recovering') {
    return { label: 'Recovering', tone: 'amber', dot: true }
  }
  if (status === 'completed') {
    return { label: 'Completed', tone: 'emerald', dot: false }
  }
  if (status === 'intervention_required') {
    return { label: 'Intervention Required', tone: 'rose', dot: false }
  }
  if (status === 'failed') {
    return { label: 'Failed', tone: 'rose', dot: false }
  }
  return { label: 'Cancelled', tone: 'amber', dot: false }
}

export function getCheckpointStateDisplay(state: CheckpointState): {
  label: string
  tone: BadgeTone
} {
  if (state === 'committed') return { label: 'Committed', tone: 'emerald' }
  if (state === 'ambiguous') return { label: 'Ambiguous', tone: 'rose' }
  if (state === 'failed') return { label: 'Failed', tone: 'rose' }
  if (state === 'retry_pending') return { label: 'Retry Pending', tone: 'amber' }
  if (state === 'processing') return { label: 'In Flight', tone: 'amber' }
  return { label: 'Pending', tone: 'zinc' }
}

export function formatRetryCountdown(
  nextRetryAt: string | null | undefined,
  nowMs: number = Date.now(),
): string {
  if (!nextRetryAt) return '—'
  const ts = Date.parse(nextRetryAt)
  if (Number.isNaN(ts)) return '—'
  const diffSec = Math.max(0, Math.ceil((ts - nowMs) / 1000))
  return diffSec === 0 ? 'Retry due now' : `Next attempt in ~${diffSec}s`
}

export function formatRunDuration(
  durationMs: number | null | undefined,
): string {
  if (durationMs === null || durationMs === undefined) return '—'
  if (durationMs < 1000) return `${durationMs} ms`
  const secs = durationMs / 1000
  if (secs < 60) return `${secs.toFixed(2)} s`
  const mins = Math.floor(secs / 60)
  const rem = Math.round(secs % 60)
  return `${mins}m ${rem}s`
}

export function getLogSeverityDisplay(severity: ExecutionLogSeverity): {
  label: string
  tone: BadgeTone
} {
  if (severity === 'ERROR') return { label: 'ERROR', tone: 'rose' }
  if (severity === 'WARNING') return { label: 'WARN', tone: 'amber' }
  if (severity === 'DEBUG') return { label: 'DEBUG', tone: 'zinc' }
  return { label: 'INFO', tone: 'emerald' }
}

export function formatThroughput(
  value: number | null | undefined,
  unit: string,
): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '—'
  return `${value.toLocaleString()} ${unit}`
}

export function formatRatePercent(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '—'
  return `${value.toFixed(1)}%`
}

export interface PipelineRunEligibility {
  canRun: boolean
  reason: string | null
}

export function evaluatePipelineRunEligibility(
  pipeline: PipelineRecord,
  capabilitiesByType?: ReadonlyMap<ConnectorType, ConnectorCapability>,
): PipelineRunEligibility {
  if (pipeline.status === 'archived') {
    return {
      canRun: false,
      reason: 'Archived pipelines are immutable and cannot be executed.',
    }
  }
  if (!pipeline.isEnabled || pipeline.status === 'disabled') {
    return {
      canRun: false,
      reason: 'Pipeline is disabled. Enable the pipeline before running.',
    }
  }
  if (pipeline.status !== 'ready') {
    return {
      canRun: false,
      reason: `Pipeline must pass validation (status: Ready) before running (current: ${pipeline.status}).`,
    }
  }
  if (capabilitiesByType && pipeline.sourceConnection) {
    const srcCap = capabilitiesByType.get(
      pipeline.sourceConnection.connectorType,
    )
    if (srcCap && !srcCap.executionImplemented) {
      return {
        canRun: false,
        reason: `Source connector ${pipeline.sourceConnection.connectorType} is not live-verified for execution in this release.`,
      }
    }
    if (
      pipeline.syncMode === 'incremental' &&
      srcCap &&
      srcCap.incrementalExecutionImplemented === false
    ) {
      return {
        canRun: false,
        reason: `Source connector ${pipeline.sourceConnection.connectorType} is not live-verified for incremental execution in this release.`,
      }
    }
  }
  if (capabilitiesByType && pipeline.destinationConnection) {
    const dstCap = capabilitiesByType.get(
      pipeline.destinationConnection.connectorType,
    )
    if (dstCap && !dstCap.executionImplemented) {
      return {
        canRun: false,
        reason: `Destination connector ${pipeline.destinationConnection.connectorType} is not live-verified for execution in this release.`,
      }
    }
    if (
      pipeline.syncMode === 'incremental' &&
      dstCap &&
      dstCap.incrementalExecutionImplemented === false
    ) {
      return {
        canRun: false,
        reason: `Destination connector ${pipeline.destinationConnection.connectorType} is not live-verified for incremental execution in this release.`,
      }
    }
  }
  if (
    pipeline.syncMode === 'incremental' &&
    pipeline.cursorState?.hasCursorState &&
    !pipeline.cursorState.cursorConfigMatchesPipeline
  ) {
    return {
      canRun: false,
      reason:
        'Pipeline stream, cursor, or write settings changed since the last committed cursor. Reset the cursor explicitly before running incrementally.',
    }
  }
  return { canRun: true, reason: null }
}

export function getScheduledJobStatusDisplay(status: ScheduledJobStatus): {
  label: string
  tone: BadgeTone
} {
  switch (status) {
    case 'dispatched':
      return { label: 'Dispatched', tone: 'emerald' }
    case 'claimed':
      return { label: 'Claimed', tone: 'sky' }
    case 'pending':
      return { label: 'Pending', tone: 'slate' }
    case 'skipped':
      return { label: 'Skipped', tone: 'amber' }
    case 'cancelled':
      return { label: 'Cancelled', tone: 'zinc' }
    case 'failed':
      return { label: 'Dispatch Failed', tone: 'rose' }
    default:
      return { label: status, tone: 'zinc' }
  }
}
