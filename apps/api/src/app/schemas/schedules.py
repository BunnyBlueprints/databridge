"""Pydantic v2 contracts for pipeline schedules, scheduled jobs, preview, and health."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.connection_test import _StrictRequestModel
from app.schemas.schemas import normalize_utc_timestamp, validate_safe_metadata_dict
from app.schemas.sync_runs import SyncRunStatus

ScheduleType = Literal["interval", "cron"]
IntervalUnit = Literal["minutes", "hours", "days"]
OverlapPolicy = Literal["skip_if_running"]
MisfirePolicy = Literal["skip_missed", "run_once_if_missed"]
ScheduledJobStatus = Literal[
    "pending",
    "claimed",
    "dispatched",
    "skipped",
    "failed",
    "cancelled",
]


class PipelineScheduleUpsertRequest(_StrictRequestModel):
    """Create or replace a pipeline's recurring schedule definition."""

    scheduleType: ScheduleType
    intervalValue: int | None = Field(default=None, ge=1, le=525600)
    intervalUnit: IntervalUnit | None = None
    cronExpression: str | None = Field(default=None, max_length=128)
    timezone: str = Field(default="UTC", min_length=1, max_length=100)
    isEnabled: bool = True
    startAt: datetime | None = None
    overlapPolicy: OverlapPolicy = "skip_if_running"
    misfirePolicy: MisfirePolicy = "skip_missed"
    expectedVersion: int | None = Field(default=None, ge=1)

    @field_validator("cronExpression")
    @classmethod
    def _clean_cron(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = " ".join(value.strip().split())
        return stripped if stripped else None

    @field_validator("timezone")
    @classmethod
    def _clean_tz(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Timezone must not be blank.")
        return stripped

    @field_validator("startAt")
    @classmethod
    def _norm_start(cls, value: datetime | None) -> datetime | None:
        return normalize_utc_timestamp(value) if value is not None else None

    @model_validator(mode="after")
    def _validate_mode_fields(self) -> "PipelineScheduleUpsertRequest":
        if self.scheduleType == "interval":
            if self.intervalValue is None or self.intervalUnit is None:
                raise ValueError(
                    "intervalValue and intervalUnit are required when scheduleType is 'interval'."
                )
            if self.cronExpression is not None:
                raise ValueError(
                    "cronExpression must not be provided when scheduleType is 'interval'."
                )
        else:
            if not self.cronExpression:
                raise ValueError("cronExpression is required when scheduleType is 'cron'.")
            if self.intervalValue is not None or self.intervalUnit is not None:
                raise ValueError(
                    "intervalValue and intervalUnit must not be set when scheduleType is 'cron'."
                )
        return self


class ScheduleActionRequest(_StrictRequestModel):
    """Optional optimistic-concurrency check when enabling or disabling a schedule."""

    expectedVersion: int | None = Field(default=None, ge=1)


class SchedulePreviewRequest(_StrictRequestModel):
    """Request model for authoritative backend validation and occurrence preview."""

    scheduleType: ScheduleType
    intervalValue: int | None = Field(default=None, ge=1, le=525600)
    intervalUnit: IntervalUnit | None = None
    cronExpression: str | None = Field(default=None, max_length=128)
    timezone: str = Field(default="UTC", min_length=1, max_length=100)
    startAt: datetime | None = None
    count: int = Field(default=5, ge=1, le=20)

    @field_validator("cronExpression")
    @classmethod
    def _clean_cron(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = " ".join(value.strip().split())
        return stripped if stripped else None

    @field_validator("timezone")
    @classmethod
    def _clean_tz(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Timezone must not be blank.")
        return stripped

    @field_validator("startAt")
    @classmethod
    def _norm_start(cls, value: datetime | None) -> datetime | None:
        return normalize_utc_timestamp(value) if value is not None else None

    @model_validator(mode="after")
    def _validate_mode_fields(self) -> "SchedulePreviewRequest":
        if self.scheduleType == "interval":
            if self.intervalValue is None or self.intervalUnit is None:
                raise ValueError(
                    "intervalValue and intervalUnit are required for interval preview."
                )
            if self.cronExpression is not None:
                raise ValueError("cronExpression must be omitted for interval preview.")
        else:
            if not self.cronExpression:
                raise ValueError("cronExpression is required for cron preview.")
            if self.intervalValue is not None or self.intervalUnit is not None:
                raise ValueError("intervalValue/intervalUnit must be omitted for cron preview.")
        return self


class SchedulePreviewOccurrence(BaseModel):
    """One calculated future occurrence in both UTC and the configured IANA timezone."""

    model_config = ConfigDict(extra="forbid")

    scheduledForUtc: datetime
    scheduledForLocal: str
    timezone: str

    @field_validator("scheduledForUtc")
    @classmethod
    def _norm_dt(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value)


class SchedulePreviewResponse(BaseModel):
    """Authoritative validation summary and upcoming schedule occurrences."""

    model_config = ConfigDict(extra="forbid")

    valid: bool = True
    scheduleType: ScheduleType
    timezone: str
    summary: str
    occurrences: list[SchedulePreviewOccurrence] = Field(default_factory=list)


class PipelineScheduleResponse(BaseModel):
    """Durable recurring pipeline schedule configuration and runtime pointers."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    pipelineId: UUID
    pipelineName: str | None = None
    pipelineStatus: str | None = None
    pipelineIsEnabled: bool | None = None
    scheduleType: ScheduleType
    intervalValue: int | None = Field(default=None, ge=1)
    intervalUnit: IntervalUnit | None = None
    cronExpression: str | None = None
    timezone: str
    isEnabled: bool
    startAt: datetime | None = None
    nextRunAt: datetime | None = None
    lastScheduledAt: datetime | None = None
    lastDispatchedAt: datetime | None = None
    lastJobId: UUID | None = None
    lastRunId: UUID | None = None
    lastJobStatus: ScheduledJobStatus | None = None
    lastRunStatus: SyncRunStatus | None = None
    overlapPolicy: OverlapPolicy
    misfirePolicy: MisfirePolicy
    missedOccurrenceCount: int = Field(default=0, ge=0)
    skippedOccurrenceCount: int = Field(default=0, ge=0)
    scheduleVersion: int = Field(ge=1)
    description: str
    createdByUserId: UUID | None = None
    updatedByUserId: UUID | None = None
    updatedByEmail: str | None = None
    createdAt: datetime
    updatedAt: datetime

    @field_validator("createdAt", "updatedAt")
    @classmethod
    def _norm_req(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value)

    @field_validator("startAt", "nextRunAt", "lastScheduledAt", "lastDispatchedAt")
    @classmethod
    def _norm_opt(cls, value: datetime | None) -> datetime | None:
        return normalize_utc_timestamp(value) if value is not None else None


class PipelineScheduleListResponse(BaseModel):
    """Paginated global list of recurring pipeline schedules."""

    model_config = ConfigDict(extra="forbid")

    items: list[PipelineScheduleResponse]
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)


class ScheduleDeleteResponse(BaseModel):
    """Confirmation payload after removing a pipeline's active schedule configuration."""

    model_config = ConfigDict(extra="forbid")

    deleted: bool = True
    pipelineId: UUID
    scheduleId: UUID


class ScheduledExecutionJobResponse(BaseModel):
    """Durable record of a single scheduled occurrence lifecycle."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    scheduleId: UUID | None = None
    pipelineId: UUID
    pipelineName: str | None = None
    scheduleVersion: int = Field(ge=1)
    scheduledFor: datetime
    occurrenceKey: str
    jobStatus: ScheduledJobStatus
    syncRunId: UUID | None = None
    syncRunStatus: SyncRunStatus | None = None
    attemptCount: int = Field(default=0, ge=0)
    reasonCode: str | None = None
    reasonMessage: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    dispatchedAt: datetime | None = None
    completedAt: datetime | None = None
    createdAt: datetime
    updatedAt: datetime

    @field_validator("metadata")
    @classmethod
    def _check_meta(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_safe_metadata_dict(value, field_label="metadata")

    @field_validator("scheduledFor", "createdAt", "updatedAt")
    @classmethod
    def _norm_req(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value)

    @field_validator("dispatchedAt", "completedAt")
    @classmethod
    def _norm_opt(cls, value: datetime | None) -> datetime | None:
        return normalize_utc_timestamp(value) if value is not None else None


class ScheduledExecutionJobListResponse(BaseModel):
    """Paginated list of durable scheduled occurrence jobs."""

    model_config = ConfigDict(extra="forbid")

    items: list[ScheduledExecutionJobResponse]
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)


class SchedulerHealthResponse(BaseModel):
    """Bounded operational diagnostics for the background scheduler and PostgreSQL backing."""

    model_config = ConfigDict(extra="forbid")

    schedulerEnabled: bool
    workerRunning: bool
    databaseHealthy: bool
    pollIntervalSeconds: float = Field(gt=0.0)
    lastPollAt: datetime | None = None
    lastSuccessfulPollAt: datetime | None = None
    lastHeartbeatAt: datetime | None = None
    lastErrorCode: str | None = None
    lastErrorMessage: str | None = None
    enabledScheduleCount: int = Field(default=0, ge=0)
    pendingJobCount: int = Field(default=0, ge=0)
    claimedJobCount: int = Field(default=0, ge=0)
    activeScheduledExecutionCount: int = Field(default=0, ge=0)
    missedOccurrenceCount: int = Field(default=0, ge=0)
    skippedOccurrenceCount: int = Field(default=0, ge=0)
    maxConcurrentExecutions: int = Field(ge=1)
    nextScheduledExecutionAt: datetime | None = None

    @field_validator(
        "lastPollAt",
        "lastSuccessfulPollAt",
        "lastHeartbeatAt",
        "nextScheduledExecutionAt",
    )
    @classmethod
    def _norm_opt(cls, value: datetime | None) -> datetime | None:
        return normalize_utc_timestamp(value) if value is not None else None


def describe_schedule(
    *,
    schedule_type: ScheduleType,
    interval_value: int | None,
    interval_unit: IntervalUnit | None,
    cron_expression: str | None,
    timezone_name: str,
) -> str:
    """Return a concise, accurate human-readable schedule summary."""
    if schedule_type == "interval" and interval_value is not None and interval_unit is not None:
        singular = interval_unit[:-1] if interval_value == 1 else interval_unit
        return f"Every {interval_value} {singular} ({timezone_name})"
    return f"Cron '{cron_expression or ''}' ({timezone_name})"


def format_occurrence_key(schedule_id: str, schedule_version: int, scheduled_for: datetime) -> str:
    """Produce deterministic occurrence identity shared by DB uniqueness and recovery."""
    from datetime import UTC

    epoch_sec = int(scheduled_for.astimezone(UTC).timestamp())
    return f"{schedule_id}:v{schedule_version}:{epoch_sec}"
