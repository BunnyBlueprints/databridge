"""Pydantic v2 contracts for Task 10 execution monitoring, structured logs, and metrics."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.connection_test import ConnectorType, _require_non_empty_text, _StrictRequestModel
from app.schemas.pipelines import PipelineSyncMode
from app.schemas.schemas import normalize_utc_timestamp, validate_safe_metadata_dict
from app.schemas.sync_runs import (
    SyncCheckpointStateCounts,
    SyncRunReliabilityResponse,
    SyncRunResponse,
    SyncRunStatus,
)

ExecutionLogSeverity = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
ExecutionLogPhase = Literal[
    "plan",
    "extract",
    "transform",
    "write",
    "checkpoint",
    "retry",
    "recovery",
    "cursor",
    "schedule",
    "lifecycle",
]
RunSortField = Literal["created_at", "started_at", "duration_ms"]
SortOrder = Literal["asc", "desc"]


class SyncExecutionLogResponse(BaseModel):
    """Durable, secret-free structured execution log entry."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    runId: UUID
    pipelineId: UUID
    sequenceNo: int = Field(ge=1)
    severity: ExecutionLogSeverity
    eventCode: str
    phase: ExecutionLogPhase | None = None
    message: str
    context: dict[str, Any] = Field(default_factory=dict)
    eventAt: datetime
    createdAt: datetime

    @field_validator("eventCode")
    @classmethod
    def _check_code(cls, value: str) -> str:
        return _require_non_empty_text(value, "Event code", max_length=64)

    @field_validator("message")
    @classmethod
    def _check_msg(cls, value: str) -> str:
        return _require_non_empty_text(value, "Log message", max_length=1000)

    @field_validator("context")
    @classmethod
    def _check_ctx(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_safe_metadata_dict(
            value, field_label="logContext", max_depth=4, max_keys=40
        )

    @field_validator("eventAt", "createdAt")
    @classmethod
    def _norm_dt(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value)


class SyncExecutionLogListResponse(BaseModel):
    """Paginated structured execution log response ordered chronologically."""

    model_config = ConfigDict(extra="forbid")

    items: list[SyncExecutionLogResponse]
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)


class RunTimingMetrics(BaseModel):
    """Measured per-phase timing metrics (None when not measured/applicable)."""

    model_config = ConfigDict(extra="forbid")

    queueWaitMs: int | None = Field(default=None, ge=0)
    totalDurationMs: int | None = Field(default=None, ge=0)
    extractDurationMs: int | None = Field(default=None, ge=0)
    transformDurationMs: int | None = Field(default=None, ge=0)
    writeDurationMs: int | None = Field(default=None, ge=0)
    retryBackoffDurationMs: int | None = Field(default=None, ge=0)
    recoveryDurationMs: int | None = Field(default=None, ge=0)


class RunProcessingMetrics(BaseModel):
    """Committed and attempted data volume counters for one sync execution run."""

    model_config = ConfigDict(extra="forbid")

    rowsExtracted: int = Field(default=0, ge=0)
    rowsTransformed: int = Field(default=0, ge=0)
    rowsInserted: int = Field(default=0, ge=0)
    rowsUpdated: int = Field(default=0, ge=0)
    rowsSkipped: int = Field(default=0, ge=0)
    rowsFailed: int = Field(default=0, ge=0)
    rowsCommitted: int = Field(default=0, ge=0)
    batchesCompleted: int = Field(default=0, ge=0)
    attemptedBatches: int = Field(default=0, ge=0)
    retriedBatches: int = Field(default=0, ge=0)
    replayedBatches: int = Field(default=0, ge=0)


class RunPerformanceMetrics(BaseModel):
    """Throughput rates derived strictly when duration and committed volume exist."""

    model_config = ConfigDict(extra="forbid")

    rowsPerSecond: float | None = Field(default=None, ge=0.0)
    batchesPerSecond: float | None = Field(default=None, ge=0.0)
    avgBatchDurationMs: float | None = Field(default=None, ge=0.0)


class RunReliabilityMetricsSummary(BaseModel):
    """Run-level reliability metrics paired with execution diagnostics."""

    model_config = ConfigDict(extra="forbid")

    retryAttempt: int = Field(default=0, ge=0)
    maxRetries: int = Field(default=0, ge=0)
    recoveryCount: int = Field(default=0, ge=0)
    idempotencyMode: str | None = None
    replaySafe: bool = False
    requiresIntervention: bool = False
    checkpointCounts: SyncCheckpointStateCounts = Field(default_factory=SyncCheckpointStateCounts)


class SyncRunMetricsResponse(BaseModel):
    """Comprehensive execution metrics response for a single sync run."""

    model_config = ConfigDict(extra="forbid")

    runId: UUID
    pipelineId: UUID
    status: SyncRunStatus
    syncMode: PipelineSyncMode
    startedAt: datetime | None = None
    finishedAt: datetime | None = None
    timing: RunTimingMetrics
    processing: RunProcessingMetrics
    performance: RunPerformanceMetrics
    reliability: RunReliabilityMetricsSummary

    @field_validator("startedAt", "finishedAt")
    @classmethod
    def _norm_opt_dt(cls, value: datetime | None) -> datetime | None:
        return normalize_utc_timestamp(value) if value is not None else None


class TimelineEventEntry(BaseModel):
    """Chronological timeline entry derived strictly from persisted run timestamps & events."""

    model_config = ConfigDict(extra="forbid")

    id: str
    sequenceNo: int = Field(ge=0)
    timestamp: datetime
    source: Literal["run_lifecycle", "execution_log", "checkpoint"]
    severity: ExecutionLogSeverity
    eventCode: str
    phase: ExecutionLogPhase | None = None
    title: str
    detail: str
    context: dict[str, Any] = Field(default_factory=dict)

    @field_validator("timestamp")
    @classmethod
    def _norm_dt(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value)


class SyncRunDetailResponse(BaseModel):
    """Integrated diagnostic view for a single sync run."""

    model_config = ConfigDict(extra="forbid")

    run: SyncRunResponse
    metrics: SyncRunMetricsResponse
    reliability: SyncRunReliabilityResponse
    checkpointCounts: SyncCheckpointStateCounts
    timeline: list[TimelineEventEntry]


class StatusCountBreakdown(BaseModel):
    """Counts per run status across an aggregated window or pipeline."""

    model_config = ConfigDict(extra="forbid")

    total: int = Field(default=0, ge=0)
    pending: int = Field(default=0, ge=0)
    running: int = Field(default=0, ge=0)
    retrying: int = Field(default=0, ge=0)
    recovering: int = Field(default=0, ge=0)
    completed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    cancelled: int = Field(default=0, ge=0)
    interventionRequired: int = Field(default=0, ge=0)


class MonitoringTrendBucket(BaseModel):
    """Hourly or daily aggregated execution trend point computed from PostgreSQL rows."""

    model_config = ConfigDict(extra="forbid")

    bucketStart: datetime
    totalRuns: int = Field(default=0, ge=0)
    completedRuns: int = Field(default=0, ge=0)
    failedRuns: int = Field(default=0, ge=0)
    cancelledRuns: int = Field(default=0, ge=0)
    rowsProcessed: int = Field(default=0, ge=0)
    avgDurationMs: float | None = Field(default=None, ge=0.0)

    @field_validator("bucketStart")
    @classmethod
    def _norm_dt(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value)


class ConnectorMetricsBreakdown(BaseModel):
    """Aggregated run counts and row volume grouped by destination/source connector pair."""

    model_config = ConfigDict(extra="forbid")

    sourceConnectorType: ConnectorType | None = None
    destinationConnectorType: ConnectorType | None = None
    totalRuns: int = Field(default=0, ge=0)
    completedRuns: int = Field(default=0, ge=0)
    failedRuns: int = Field(default=0, ge=0)
    rowsProcessed: int = Field(default=0, ge=0)


class PipelineMetricsResponse(BaseModel):
    """Aggregated monitoring and health metrics for a single pipeline."""

    model_config = ConfigDict(extra="forbid")

    pipelineId: UUID
    pipelineName: str
    windowHours: int = Field(ge=1)
    statusCounts: StatusCountBreakdown
    successRatePercent: float | None = Field(default=None, ge=0.0, le=100.0)
    failureRatePercent: float | None = Field(default=None, ge=0.0, le=100.0)
    lastRunAt: datetime | None = None
    lastSuccessfulRunAt: datetime | None = None
    avgDurationMs: float | None = Field(default=None, ge=0.0)
    p50DurationMs: float | None = Field(default=None, ge=0.0)
    p95DurationMs: float | None = Field(default=None, ge=0.0)
    totalRowsExtracted: int = Field(default=0, ge=0)
    totalRowsCommitted: int = Field(default=0, ge=0)
    totalRowsFailed: int = Field(default=0, ge=0)
    rowsPerSecond: float | None = Field(default=None, ge=0.0)
    totalRetryAttempts: int = Field(default=0, ge=0)
    totalRecoveries: int = Field(default=0, ge=0)
    recentTrend: list[MonitoringTrendBucket] = Field(default_factory=list)

    @field_validator("lastRunAt", "lastSuccessfulRunAt")
    @classmethod
    def _norm_opt(cls, value: datetime | None) -> datetime | None:
        return normalize_utc_timestamp(value) if value is not None else None


class GlobalMonitoringMetricsResponse(BaseModel):
    """Aggregated run monitoring metrics across a requested bounded time window."""

    model_config = ConfigDict(extra="forbid")

    windowHours: int = Field(ge=1)
    statusCounts: StatusCountBreakdown
    successRatePercent: float | None = Field(default=None, ge=0.0, le=100.0)
    failureRatePercent: float | None = Field(default=None, ge=0.0, le=100.0)
    avgDurationMs: float | None = Field(default=None, ge=0.0)
    p50DurationMs: float | None = Field(default=None, ge=0.0)
    p95DurationMs: float | None = Field(default=None, ge=0.0)
    totalRowsExtracted: int = Field(default=0, ge=0)
    totalRowsCommitted: int = Field(default=0, ge=0)
    totalRowsFailed: int = Field(default=0, ge=0)
    rowsPerSecond: float | None = Field(default=None, ge=0.0)
    totalRetryAttempts: int = Field(default=0, ge=0)
    totalRecoveries: int = Field(default=0, ge=0)
    scheduledRuns: int = Field(default=0, ge=0)
    manualRuns: int = Field(default=0, ge=0)
    avgDispatchDelayMs: float | None = Field(default=None, ge=0.0)
    recentTrend: list[MonitoringTrendBucket] = Field(default_factory=list)
    connectorBreakdown: list[ConnectorMetricsBreakdown] = Field(default_factory=list)


class LogRetentionCleanupRequest(_StrictRequestModel):
    """Input for bounded, active-run-safe execution log retention cleanup."""

    retentionDays: int | None = Field(default=None, ge=1, le=3650)
    dryRun: bool = False
    batchLimit: int | None = Field(default=None, ge=100, le=50000)


class LogRetentionCleanupResponse(BaseModel):
    """Result summary emitted by log retention preview or bounded cleanup."""

    model_config = ConfigDict(extra="forbid")

    retentionDays: int = Field(ge=1)
    cutoffTimestamp: datetime
    dryRun: bool
    eligibleCount: int = Field(ge=0)
    deletedCount: int = Field(ge=0)
    activeRunsProtected: int = Field(ge=0)
    batchLimit: int = Field(ge=1)

    @field_validator("cutoffTimestamp")
    @classmethod
    def _norm_dt(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value)
