"""Typed, secret-free error types for pipeline execution extract, transform, and load phases."""

from fastapi import status

from app.schemas.sync_runs import SyncRunErrorPhase


class SyncExecutionError(Exception):
    """Domain exception emitted across execution planning, extraction, transform, and write."""

    def __init__(
        self,
        *,
        error_code: str,
        message: str,
        phase: SyncRunErrorPhase = "lifecycle",
        http_status: int = status.HTTP_422_UNPROCESSABLE_CONTENT,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.phase = phase
        self.http_status = http_status
