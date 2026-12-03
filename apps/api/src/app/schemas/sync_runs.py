"""Pydantic v2 contracts for pipeline sync execution runs and allowlisted transforms."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.connection_test import ConnectorType, _require_non_empty_text, _StrictRequestModel
from app.schemas.pipelines import (
    IncrementalCursorStrategy,
    PipelineSyncMode,
    PipelineWriteStrategy,
)
from app.schemas.schemas import (
    normalize_utc_timestamp,
    validate_safe_metadata_dict,
    validate_sha256_fingerprint,
)

SyncRunStatus = Literal[
    "pending",
    "running",
    "retrying",
    "recovering",
    "completed",
    "failed",
    "cancelled",
    "intervention_required",
]
SyncRunTriggerType = Literal["manual", "scheduled"]
SyncRunErrorPhase = Literal["plan", "extract", "transform", "write", "lifecycle"]
CheckpointState = Literal[
    "pending",
    "processing",
    "committed",
    "failed",
    "retry_pending",
    "ambiguous",
]
WriteOutcome = Literal[
    "not_started",
    "in_flight",
    "committed",
    "rolled_back",
    "failed",
    "ambiguous",
]
RecoveryAction = Literal["resume", "abort"]


class TriggerRunRequest(_StrictRequestModel):
    """Strict input model for initiating a manual pipeline execution run."""

    expectedVersion: int | None = Field(default=None, ge=1)
    waitForCompletion: bool = False


class CancelRunRequest(_StrictRequestModel):
    """Optional strict body for cooperative run cancellation requests."""

    reason: str | None = Field(default=None, max_length=200)

    @field_validator("reason")
    @classmethod
    def _check_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped if stripped else None


class SyncRunCounters(BaseModel):
    """Row and batch counters persisted on every sync execution run."""

    model_config = ConfigDict(extra="forbid")

    rowsExtracted: int = Field(default=0, ge=0)
    rowsTransformed: int = Field(default=0, ge=0)
    rowsInserted: int = Field(default=0, ge=0)
    rowsUpdated: int = Field(default=0, ge=0)
    rowsSkipped: int = Field(default=0, ge=0)
    rowsFailed: int = Field(default=0, ge=0)
    batchesCompleted: int = Field(default=0, ge=0)


class SyncRunErrorInfo(BaseModel):
    """Sanitized, secret-free error summary persisted when a sync run fails."""

    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    phase: SyncRunErrorPhase | None = None

    @field_validator("code")
    @classmethod
    def _check_code(cls, value: str) -> str:
        return _require_non_empty_text(value, "Run error code", max_length=64)

    @field_validator("message")
    @classmethod
    def _check_message(cls, value: str) -> str:
        return _require_non_empty_text(value, "Run error message", max_length=500)


class SyncRunResponse(BaseModel):
    """Durable sync run record returned by backend API endpoints."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    pipelineId: UUID
    pipelineName: str | None = None
    pipelineVersion: int = Field(ge=1)
    mappingId: UUID
    mappingVersion: int = Field(ge=1)
    triggerType: SyncRunTriggerType
    status: SyncRunStatus
    syncMode: PipelineSyncMode
    writeStrategy: PipelineWriteStrategy
    cursorStrategy: IncrementalCursorStrategy | None = None
    cursorFieldPath: str | None = None
    cursorBefore: str | None = None
    cursorAfter: str | None = None
    cursorAdvanced: bool = False
    sourceConnectionId: UUID
    sourceConnectorType: ConnectorType | None = None
    sourceObjectKey: str
    destinationConnectionId: UUID
    destinationConnectorType: ConnectorType | None = None
    destinationObjectKey: str
    executionSnapshot: dict[str, Any]
    counters: SyncRunCounters
    durationMs: int | None = Field(default=None, ge=0)
    error: SyncRunErrorInfo | None = None
    executionMetadata: dict[str, Any] = Field(default_factory=dict)
    retryAttempt: int = Field(default=0, ge=0)
    maxRetries: int = Field(default=0, ge=0)
    nextRetryAt: datetime | None = None
    lastRetryErrorCode: str | None = None
    recoveryCount: int = Field(default=0, ge=0)
    resumedFromCheckpointSeq: int | None = Field(default=None, ge=1)
    lastResumedAt: datetime | None = None
    idempotencyMode: str | None = None
    interventionReason: str | None = None
    extractDurationMs: int | None = Field(default=None, ge=0)
    transformDurationMs: int | None = Field(default=None, ge=0)
    writeDurationMs: int | None = Field(default=None, ge=0)
    retryBackoffDurationMs: int | None = Field(default=None, ge=0)
    recoveryDurationMs: int | None = Field(default=None, ge=0)
    attemptedBatches: int = Field(default=0, ge=0)
    retriedBatches: int = Field(default=0, ge=0)
    replayedBatches: int = Field(default=0, ge=0)
    scheduleId: UUID | None = None
    scheduledJobId: UUID | None = None
    scheduledFor: datetime | None = None
    dispatchDelayMs: int | None = Field(default=None, ge=0)
    initiatedByUserId: UUID | None = None
    initiatedByType: Literal["user", "scheduler", "system"] | None = None
    initiatedByEmail: str | None = None
    cancelledByUserId: UUID | None = None
    recoveredByUserId: UUID | None = None
    recoveredByType: Literal["user", "system"] | None = None
    cancelRequestedAt: datetime | None = None
    startedAt: datetime | None = None
    finishedAt: datetime | None = None
    createdAt: datetime
    updatedAt: datetime

    @field_validator("executionSnapshot")
    @classmethod
    def _check_snapshot(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_safe_metadata_dict(
            value,
            field_label="executionSnapshot",
            max_depth=6,
            max_keys=100,
        )

    @field_validator("executionMetadata")
    @classmethod
    def _check_exec_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_safe_metadata_dict(value, field_label="executionMetadata")

    @field_validator("createdAt", "updatedAt")
    @classmethod
    def _normalize_required_dt(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value)

    @field_validator(
        "cancelRequestedAt",
        "startedAt",
        "finishedAt",
        "nextRetryAt",
        "lastResumedAt",
        "scheduledFor",
    )
    @classmethod
    def _normalize_optional_dt(cls, value: datetime | None) -> datetime | None:
        return normalize_utc_timestamp(value) if value is not None else None


class SyncCheckpointResponse(BaseModel):
    """Durable secret-free batch checkpoint record persisted for reliability and recovery."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    runId: UUID
    pipelineId: UUID
    sequenceNo: int = Field(ge=1)
    idempotencyKey: str
    checkpointState: CheckpointState
    sourceBoundary: dict[str, Any] = Field(default_factory=dict)
    snapshotFingerprint: str
    rowsExtracted: int = Field(default=0, ge=0)
    rowsTransformed: int = Field(default=0, ge=0)
    rowsInserted: int = Field(default=0, ge=0)
    rowsUpdated: int = Field(default=0, ge=0)
    rowsSkipped: int = Field(default=0, ge=0)
    rowsFailed: int = Field(default=0, ge=0)
    writeOutcome: WriteOutcome
    idempotencyStrategy: str
    retryCount: int = Field(default=0, ge=0)
    errorCode: str | None = None
    errorMessage: str | None = None
    recoveryMetadata: dict[str, Any] = Field(default_factory=dict)
    committedAt: datetime | None = None
    createdAt: datetime
    updatedAt: datetime

    @field_validator("snapshotFingerprint")
    @classmethod
    def _check_fp(cls, value: str) -> str:
        return validate_sha256_fingerprint(value)

    @field_validator("sourceBoundary")
    @classmethod
    def _check_boundary(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_safe_metadata_dict(value, field_label="sourceBoundary")

    @field_validator("recoveryMetadata")
    @classmethod
    def _check_recovery_meta(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_safe_metadata_dict(value, field_label="recoveryMetadata")

    @field_validator("createdAt", "updatedAt")
    @classmethod
    def _normalize_req(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value)

    @field_validator("committedAt")
    @classmethod
    def _normalize_opt(cls, value: datetime | None) -> datetime | None:
        return normalize_utc_timestamp(value) if value is not None else None


class SyncCheckpointListResponse(BaseModel):
    """Paginated checkpoint list returned by GET /api/v1/runs/{run_id}/checkpoints."""

    model_config = ConfigDict(extra="forbid")

    items: list[SyncCheckpointResponse]
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)


class SyncCheckpointStateCounts(BaseModel):
    """Breakdown of checkpoints by durability state for a sync run."""

    model_config = ConfigDict(extra="forbid")

    pending: int = Field(default=0, ge=0)
    processing: int = Field(default=0, ge=0)
    committed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    retryPending: int = Field(default=0, ge=0)
    ambiguous: int = Field(default=0, ge=0)


class SyncRunReliabilityResponse(BaseModel):
    """Authoritative backend assessment of run reliability, safety, and recovery eligibility."""

    model_config = ConfigDict(extra="forbid")

    runId: UUID
    pipelineId: UUID
    runStatus: SyncRunStatus
    idempotencyMode: str | None = None
    replaySafe: bool = False
    canResume: bool = False
    canAbort: bool = False
    blockingReason: str | None = None
    retryAttempt: int = Field(default=0, ge=0)
    maxRetries: int = Field(default=0, ge=0)
    nextRetryAt: datetime | None = None
    lastRetryErrorCode: str | None = None
    recoveryCount: int = Field(default=0, ge=0)
    activeRecoveryLease: bool = False
    resumedFromCheckpointSeq: int | None = Field(default=None, ge=1)
    lastResumedAt: datetime | None = None
    interventionReason: str | None = None
    checkpointCounts: SyncCheckpointStateCounts = Field(default_factory=SyncCheckpointStateCounts)

    @field_validator("nextRetryAt", "lastResumedAt")
    @classmethod
    def _norm_dt(cls, value: datetime | None) -> datetime | None:
        return normalize_utc_timestamp(value) if value is not None else None


class RecoverRunRequest(_StrictRequestModel):
    """Strict input model for explicit backend-validated run recovery or abort actions."""

    action: RecoveryAction = "resume"
    reason: str | None = Field(default=None, max_length=200)
    actor: str | None = Field(default=None, max_length=120)
    waitForCompletion: bool = False

    @field_validator("reason", "actor")
    @classmethod
    def _clean_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped if stripped else None


class SyncRunListResponse(BaseModel):
    """Paginated run history list returned by GET /api/v1/pipelines/{pipeline_id}/runs."""

    model_config = ConfigDict(extra="forbid")

    items: list[SyncRunResponse]
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)


class TransformPresetDescriptor(BaseModel):
    """Descriptor for an allowlisted, deterministic execution transform preset."""

    model_config = ConfigDict(extra="forbid")

    presetName: str
    description: str
    acceptedParams: list[str] = Field(default_factory=list)


class TransformCatalogResponse(BaseModel):
    """Response container listing all allowlisted executable transform presets."""

    model_config = ConfigDict(extra="forbid")

    items: list[TransformPresetDescriptor]
