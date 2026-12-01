"""Pydantic v2 domain and persistence models for DataBridge pipeline definitions."""

import math
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.connection_test import ConnectorType, _require_non_empty_text, _StrictRequestModel
from app.schemas.connections import ConnectionStatus
from app.schemas.mappings import _FORBIDDEN_TRANSFORM_KEYS, MappingStatus, ScalarJsonValue
from app.schemas.schemas import (
    _EMBEDDED_USERINFO_RE,
    _FORBIDDEN_METADATA_KEYS,
    SchemaObjectType,
    normalize_utc_timestamp,
    validate_sha256_fingerprint,
)

PipelineSyncMode = Literal["full", "incremental"]
PipelineWriteStrategy = Literal["insert_only", "upsert"]
PipelineStatus = Literal["draft", "ready", "invalid", "disabled", "archived"]
IncrementalCursorStrategy = Literal["timestamp", "monotonic_id"]
InsertConflictBehavior = Literal["fail", "skip"]
PipelineIssueSeverity = Literal["error", "warning"]

_FORBIDDEN_CONFIG_KEYS = _FORBIDDEN_METADATA_KEYS | _FORBIDDEN_TRANSFORM_KEYS


def _validate_safe_cursor_value(value: ScalarJsonValue) -> ScalarJsonValue:
    if value is None or isinstance(value, bool):
        if isinstance(value, bool):
            raise ValueError("Initial cursor value cannot be a boolean.")
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Initial cursor numeric value must be finite.")
        return value
    if isinstance(value, str):
        if _EMBEDDED_USERINFO_RE.search(value):
            raise ValueError("Initial cursor string must not contain URI credentials.")
        stripped = value.strip()
        if not stripped:
            return None
        if len(stripped) > 256:
            raise ValueError("Initial cursor string exceeds maximum length of 256 characters.")
        return stripped
    raise ValueError("Initial cursor value must be a JSON scalar or null.")


def _validate_safe_config_keys(
    raw_keys: list[str],
    *,
    label: str,
) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in raw_keys:
        item = _require_non_empty_text(raw, label, max_length=512)
        lowered = item.lower()
        if lowered in _FORBIDDEN_CONFIG_KEYS:
            raise ValueError(f"{label} contains forbidden key '{item}'.")
        if item in seen:
            raise ValueError(f"Duplicate entry '{item}' in {label}.")
        seen.add(item)
        cleaned.append(item)
    return cleaned


class PipelineSyncConfig(_StrictRequestModel):
    """Typed sync configuration shared by full and incremental pipeline modes."""

    batchSize: int = Field(default=500, ge=1, le=5000)
    batchTimeoutSeconds: float = Field(default=30.0, gt=0.0, le=300.0)
    maxRetries: int = Field(default=0, ge=0, le=5)
    cursorFieldPath: str | None = None
    cursorStrategy: IncrementalCursorStrategy | None = None
    lookbackWindowSeconds: int = Field(default=0, ge=0, le=86_400)
    initialCursorValue: ScalarJsonValue = None

    @field_validator("cursorFieldPath")
    @classmethod
    def _check_cursor_field_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = _require_non_empty_text(value, "Cursor field path", max_length=512)
        if cleaned.lower() in _FORBIDDEN_CONFIG_KEYS:
            raise ValueError(f"Cursor field path '{cleaned}' is not permitted.")
        return cleaned

    @field_validator("initialCursorValue")
    @classmethod
    def _check_initial_cursor(cls, value: ScalarJsonValue) -> ScalarJsonValue:
        return _validate_safe_cursor_value(value)

    @model_validator(mode="after")
    def _check_cursor_pair_consistency(self) -> "PipelineSyncConfig":
        if (self.cursorFieldPath is None) != (self.cursorStrategy is None):
            raise ValueError(
                "cursorFieldPath and cursorStrategy must either both be set or both omitted."
            )
        if self.lookbackWindowSeconds > 0 and self.cursorStrategy != "timestamp":
            raise ValueError(
                "lookbackWindowSeconds > 0 is only supported with cursorStrategy 'timestamp'."
            )
        return self


class PipelineWriteConfig(_StrictRequestModel):
    """Typed destination write configuration for insert_only and upsert strategies."""

    conflictKeyFields: list[str] = Field(default_factory=list, max_length=16)
    conflictBehavior: InsertConflictBehavior = "fail"
    commitPerBatch: bool = True

    @field_validator("conflictKeyFields")
    @classmethod
    def _check_conflict_keys(cls, value: list[str]) -> list[str]:
        return _validate_safe_config_keys(value, label="conflictKeyFields")


def validate_pipeline_configuration_combination(
    *,
    source_connection_id: UUID,
    source_object_key: str,
    destination_connection_id: UUID,
    destination_object_key: str,
    sync_mode: PipelineSyncMode,
    sync_config: PipelineSyncConfig,
    write_strategy: PipelineWriteStrategy,
    write_config: PipelineWriteConfig,
) -> None:
    """Enforce pure structural invariants across pipeline endpoints, mode, and write strategy."""
    if (
        source_connection_id == destination_connection_id
        and source_object_key == destination_object_key
    ):
        raise ValueError(
            "Source and destination cannot target the identical connection and object key."
        )

    if sync_mode == "full":
        if sync_config.cursorFieldPath is not None or sync_config.cursorStrategy is not None:
            raise ValueError(
                "Full sync mode must not specify incremental cursorFieldPath or cursorStrategy."
            )
        if sync_config.initialCursorValue is not None:
            raise ValueError("Full sync mode must not specify initialCursorValue.")
        if sync_config.lookbackWindowSeconds != 0:
            raise ValueError("Full sync mode must not set lookbackWindowSeconds.")
    elif sync_mode == "incremental":
        if sync_config.cursorFieldPath is None or sync_config.cursorStrategy is None:
            raise ValueError(
                "Incremental sync mode requires both cursorFieldPath and cursorStrategy."
            )

    if write_strategy == "upsert" and not write_config.conflictKeyFields:
        raise ValueError("Upsert write strategy requires at least one conflictKeyFields entry.")
    if write_strategy == "insert_only" and write_config.conflictKeyFields:
        raise ValueError("Insert-only write strategy must not specify conflictKeyFields.")


class PipelineValidationIssue(_StrictRequestModel):
    """Structured issue emitted during backend pipeline configuration validation."""

    severity: PipelineIssueSeverity
    code: str
    message: str
    fieldPath: str | None = None

    @field_validator("code")
    @classmethod
    def _check_code(cls, value: str) -> str:
        return _require_non_empty_text(value, "Pipeline validation code", max_length=64)

    @field_validator("message")
    @classmethod
    def _check_message(cls, value: str) -> str:
        return _require_non_empty_text(value, "Pipeline validation message", max_length=500)


class PipelineValidationSummary(_StrictRequestModel):
    """Persisted validation summary for a pipeline configuration."""

    isValid: bool
    errorCount: int = Field(ge=0)
    warningCount: int = Field(ge=0)
    issues: list[PipelineValidationIssue] = Field(default_factory=list)
    validatedAt: datetime

    @field_validator("validatedAt")
    @classmethod
    def _check_validated_at(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value)


class PipelineCreate(_StrictRequestModel):
    """Strict input model for creating a persistent pipeline (server sets id/status/version)."""

    name: str
    description: str | None = None
    sourceConnectionId: UUID
    sourceObjectKey: str
    destinationConnectionId: UUID
    destinationObjectKey: str
    mappingId: UUID
    syncMode: PipelineSyncMode
    syncConfig: PipelineSyncConfig = Field(default_factory=PipelineSyncConfig)
    writeStrategy: PipelineWriteStrategy
    writeConfig: PipelineWriteConfig = Field(default_factory=PipelineWriteConfig)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return _require_non_empty_text(value, "Pipeline name", max_length=120)

    @field_validator("description")
    @classmethod
    def _check_description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        if len(stripped) > 500:
            raise ValueError("Pipeline description exceeds maximum length of 500 characters.")
        return stripped

    @field_validator("sourceObjectKey", "destinationObjectKey")
    @classmethod
    def _check_object_keys(cls, value: str) -> str:
        return _require_non_empty_text(value, "Object key", max_length=512)

    @model_validator(mode="after")
    def _validate_structure(self) -> "PipelineCreate":
        validate_pipeline_configuration_combination(
            source_connection_id=self.sourceConnectionId,
            source_object_key=self.sourceObjectKey,
            destination_connection_id=self.destinationConnectionId,
            destination_object_key=self.destinationObjectKey,
            sync_mode=self.syncMode,
            sync_config=self.syncConfig,
            write_strategy=self.writeStrategy,
            write_config=self.writeConfig,
        )
        return self


class PipelineUpdate(_StrictRequestModel):
    """Strict partial-update input model (forbids forcing server-managed state fields)."""

    name: str | None = None
    description: str | None = None
    sourceConnectionId: UUID | None = None
    sourceObjectKey: str | None = None
    destinationConnectionId: UUID | None = None
    destinationObjectKey: str | None = None
    mappingId: UUID | None = None
    syncMode: PipelineSyncMode | None = None
    syncConfig: PipelineSyncConfig | None = None
    writeStrategy: PipelineWriteStrategy | None = None
    writeConfig: PipelineWriteConfig | None = None
    expectedVersion: int | None = Field(default=None, ge=1)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _require_non_empty_text(value, "Pipeline name", max_length=120)

    @field_validator("description")
    @classmethod
    def _check_description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        if len(stripped) > 500:
            raise ValueError("Pipeline description exceeds maximum length of 500 characters.")
        return stripped

    @field_validator("sourceObjectKey", "destinationObjectKey")
    @classmethod
    def _check_object_keys(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _require_non_empty_text(value, "Object key", max_length=512)


class PipelineActionRequest(_StrictRequestModel):
    """Optional optimistic-version body for pipeline lifecycle action endpoints."""

    expectedVersion: int | None = Field(default=None, ge=1)


class PipelineConnectionSummary(BaseModel):
    """Secret-free connection summary embedded into enriched pipeline responses."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    name: str
    connectorType: ConnectorType
    status: ConnectionStatus


class PipelineMappingSummary(BaseModel):
    """Compact mapping metadata summary embedded into enriched pipeline responses."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    name: str
    status: MappingStatus
    mappingVersion: int = Field(ge=1)
    sourceObjectKey: str
    destinationObjectKey: str
    sourceSchemaFingerprint: str | None = None
    destinationSchemaFingerprint: str | None = None
    ruleCount: int = Field(ge=0)


class PipelineDriftStatus(BaseModel):
    """Live schema/mapping freshness flags relative to the pipeline's latest validation."""

    model_config = ConfigDict(extra="forbid")

    hasSchemaDrift: bool = False
    sourceDriftDetected: bool = False
    destinationDriftDetected: bool = False
    mappingVersionChanged: bool = False
    requiresRevalidation: bool = False
    currentSourceFingerprint: str | None = None
    currentDestinationFingerprint: str | None = None


class ConnectorCapability(BaseModel):
    """Authoritative connector capability contract for pipeline validation and UI."""

    model_config = ConfigDict(extra="forbid")

    connectorType: ConnectorType
    canDiscoverSchemas: bool
    canExtractData: bool
    canWriteData: bool
    supportsInsertOnly: bool
    supportsUpsert: bool
    supportsReplaceDataset: bool = False
    supportsIncrementalTimestamp: bool
    supportsIncrementalMonotonicId: bool
    supportsConflictKeys: bool
    supportsTransactionalWrites: bool
    supportedObjectTypesForWrite: list[SchemaObjectType] = Field(default_factory=list)
    executionImplemented: bool = False
    incrementalExecutionImplemented: bool = False
    restrictions: list[str] = Field(default_factory=list)


class ConnectorCapabilityListResponse(BaseModel):
    """Response container returned by GET /api/v1/pipelines/capabilities."""

    model_config = ConfigDict(extra="forbid")

    items: list[ConnectorCapability]


class PipelineCursorSummary(BaseModel):
    """Secret-free incremental cursor state summary embedded into pipeline responses."""

    model_config = ConfigDict(extra="forbid")

    hasCursorState: bool
    cursorFieldPath: str
    cursorStrategy: IncrementalCursorStrategy
    cursorCanonicalType: str | None = None
    lastCommittedCursor: str | None = None
    cursorConfigMatchesPipeline: bool
    pipelineVersion: int = Field(ge=1)
    stateVersion: int = Field(default=1, ge=1)
    lastRunId: UUID | None = None
    resetCount: int = Field(default=0, ge=0)
    lastResetAt: datetime | None = None
    lastCommittedAt: datetime | None = None
    updatedAt: datetime | None = None


class PipelineCursorStateResponse(BaseModel):
    """Authoritative incremental cursor state returned by dedicated cursor API routes."""

    model_config = ConfigDict(extra="forbid")

    pipelineId: UUID
    syncMode: PipelineSyncMode
    cursorConfigFingerprint: str | None = None
    cursorState: PipelineCursorSummary | None = None


class ResetCursorRequest(_StrictRequestModel):
    """Strict input model for explicit operator incremental cursor resets."""

    expectedVersion: int | None = Field(default=None, ge=1)
    reason: str | None = Field(default=None, max_length=200)

    @field_validator("reason")
    @classmethod
    def _check_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped if stripped else None


class PipelineResponse(BaseModel):
    """Persisted pipeline definition returned by repositories and API responses."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    name: str
    description: str | None = None
    sourceConnectionId: UUID
    sourceObjectKey: str
    destinationConnectionId: UUID
    destinationObjectKey: str
    mappingId: UUID
    syncMode: PipelineSyncMode
    syncConfig: PipelineSyncConfig
    writeStrategy: PipelineWriteStrategy
    writeConfig: PipelineWriteConfig
    status: PipelineStatus
    isEnabled: bool
    pipelineVersion: int = Field(ge=1)
    lastValidatedMappingVersion: int | None = Field(default=None, ge=1)
    lastValidatedSourceFingerprint: str | None = None
    lastValidatedDestinationFingerprint: str | None = None
    validationSummary: PipelineValidationSummary | None = None
    archivedAt: datetime | None = None
    createdAt: datetime
    updatedAt: datetime
    sourceConnection: PipelineConnectionSummary | None = None
    destinationConnection: PipelineConnectionSummary | None = None
    mapping: PipelineMappingSummary | None = None
    driftStatus: PipelineDriftStatus | None = None
    cursorState: PipelineCursorSummary | None = None

    @field_validator("lastValidatedSourceFingerprint", "lastValidatedDestinationFingerprint")
    @classmethod
    def _check_fp(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_sha256_fingerprint(value)


class PipelineListResponse(BaseModel):
    """Paginated list response contract for future GET /api/v1/pipelines."""

    model_config = ConfigDict(extra="forbid")

    items: list[PipelineResponse]
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)


class PipelineValidationResponse(BaseModel):
    """Validation response contract for future POST /api/v1/pipelines/{id}/validate."""

    model_config = ConfigDict(extra="forbid")

    pipelineId: UUID
    pipelineVersion: int = Field(ge=1)
    status: PipelineStatus
    validationSummary: PipelineValidationSummary
