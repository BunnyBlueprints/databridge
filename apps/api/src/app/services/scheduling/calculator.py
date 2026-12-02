"""Pure, DST-safe interval and cron calculation engine shared by API preview and scheduler."""

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from croniter import CroniterError, croniter
from fastapi import status

from app.schemas.connections import ConnectionApiError
from app.schemas.schedules import (
    IntervalUnit,
    MisfirePolicy,
    SchedulePreviewOccurrence,
    ScheduleType,
)

_UNIT_SECONDS: dict[IntervalUnit, int] = {
    "minutes": 60,
    "hours": 3600,
    "days": 86400,
}

_VALID_TIMEZONES: frozenset[str] = frozenset(available_timezones() | {"UTC"})
_MAX_CRON_MISFIRE_SCAN = 1000


@dataclass(frozen=True, slots=True)
class MisfireEvaluation:
    """Deterministic result of evaluating one due schedule at `now_utc`."""

    occurrences_to_emit: list[datetime]
    next_run_at: datetime
    last_scheduled_at: datetime
    missed_count: int


def validate_timezone(tz_name: str) -> ZoneInfo:
    """Validate an IANA timezone identifier strictly via ZoneInfo / tzdata."""
    cleaned = tz_name.strip()
    if cleaned not in _VALID_TIMEZONES:
        raise ConnectionApiError(
            error_code="INVALID_TIMEZONE",
            message=f"Unsupported or unknown IANA timezone '{cleaned}'.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    try:
        return ZoneInfo(cleaned)
    except ZoneInfoNotFoundError as exc:
        raise ConnectionApiError(
            error_code="INVALID_TIMEZONE",
            message=f"Unsupported or unknown IANA timezone '{cleaned}'.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        ) from exc


def validate_interval_config(
    interval_value: int | None,
    interval_unit: IntervalUnit | None,
    *,
    min_interval_seconds: int = 60,
    max_interval_seconds: int = 31_536_000,
) -> int:
    """Validate interval bounds and return nominal interval duration in seconds."""
    if interval_value is None or interval_unit is None or interval_value < 1:
        raise ConnectionApiError(
            error_code="INVALID_SCHEDULE_INTERVAL",
            message="Interval schedule requires a positive intervalValue and intervalUnit.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    unit_secs = _UNIT_SECONDS.get(interval_unit)
    if unit_secs is None:
        raise ConnectionApiError(
            error_code="INVALID_SCHEDULE_INTERVAL",
            message="intervalUnit must be one of minutes, hours, or days.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    total_seconds = interval_value * unit_secs
    if total_seconds < min_interval_seconds:
        raise ConnectionApiError(
            error_code="SCHEDULE_TOO_FREQUENT",
            message=(
                f"Schedule interval ({total_seconds}s) is below the configured minimum of "
                f"{min_interval_seconds} seconds."
            ),
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    if total_seconds > max_interval_seconds:
        raise ConnectionApiError(
            error_code="INTERVAL_OUT_OF_RANGE",
            message=(
                f"Schedule interval ({total_seconds}s) exceeds the configured maximum of "
                f"{max_interval_seconds} seconds."
            ),
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    return total_seconds


def validate_cron_expression(
    cron_expression: str | None,
    *,
    timezone_name: str = "UTC",
    min_interval_seconds: int = 60,
) -> str:
    """Validate a standard 5-field cron expression, realizable schedule, and min spacing."""
    cleaned = " ".join((cron_expression or "").strip().split())
    fields = cleaned.split(" ") if cleaned else []
    if len(fields) != 5:
        raise ConnectionApiError(
            error_code="INVALID_CRON_EXPRESSION",
            message=(
                "Cron expression must be a standard 5-field expression "
                "(minute hour day-of-month month day-of-week)."
            ),
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    if not croniter.is_valid(cleaned):
        raise ConnectionApiError(
            error_code="INVALID_CRON_EXPRESSION",
            message="Cron expression syntax is invalid.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )

    zi = validate_timezone(timezone_name)
    probe_start = datetime(2026, 1, 1, 0, 0, tzinfo=zi)
    try:
        it = croniter(cleaned, probe_start)
        samples = [it.get_next(datetime).astimezone(UTC) for _ in range(6)]
    except (CroniterError, ValueError, KeyError) as exc:
        raise ConnectionApiError(
            error_code="INVALID_CRON_EXPRESSION",
            message="Cron expression cannot produce valid calendar occurrences.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        ) from exc

    if len(samples) >= 2:
        min_gap = min(
            int((samples[idx] - samples[idx - 1]).total_seconds()) for idx in range(1, len(samples))
        )
        if min_gap < min_interval_seconds:
            raise ConnectionApiError(
                error_code="SCHEDULE_TOO_FREQUENT",
                message=(
                    f"Cron expression triggers as often as every {min_gap}s, below minimum "
                    f"{min_interval_seconds}s."
                ),
                http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
            )
    return cleaned


def _resolve_local_wall_clock(target_naive: datetime, zi: ZoneInfo) -> datetime:
    """Convert a naive wall-clock datetime in `zi` to UTC, pushing spring-forward gaps forward."""
    candidate = target_naive.replace(tzinfo=zi, fold=0)
    roundtrip = candidate.astimezone(UTC).astimezone(zi)
    if (
        roundtrip.year,
        roundtrip.month,
        roundtrip.day,
        roundtrip.hour,
        roundtrip.minute,
    ) != (
        target_naive.year,
        target_naive.month,
        target_naive.day,
        target_naive.hour,
        target_naive.minute,
    ):
        # Target wall-clock falls inside a non-existent spring-forward DST gap; push forward.
        return roundtrip.astimezone(UTC)
    return candidate.astimezone(UTC)


def _step_interval_from_anchor(
    *,
    anchor_utc: datetime,
    step_index: int,
    interval_value: int,
    interval_unit: IntervalUnit,
    zi: ZoneInfo,
) -> datetime:
    """Compute step `step_index` (0-based) for an interval anchored at `anchor_utc`."""
    if interval_unit == "days":
        anchor_local = anchor_utc.astimezone(zi).replace(tzinfo=None)
        target_naive = anchor_local + timedelta(days=step_index * interval_value)
        return _resolve_local_wall_clock(target_naive, zi)
    delta = (
        timedelta(minutes=step_index * interval_value)
        if interval_unit == "minutes"
        else timedelta(hours=step_index * interval_value)
    )
    return (anchor_utc + delta).astimezone(UTC)


def _interval_step_for_or_after(
    *,
    anchor_utc: datetime,
    after_utc: datetime,
    interval_value: int,
    interval_unit: IntervalUnit,
    zi: ZoneInfo,
    inclusive: bool,
) -> tuple[int, datetime]:
    """Find O(1) first interval step `>=` (or `>`) `after_utc`."""
    if interval_unit == "days":
        anchor_local = anchor_utc.astimezone(zi).replace(tzinfo=None)
        after_local = after_utc.astimezone(zi).replace(tzinfo=None)
        approx_days = (after_local - anchor_local).total_seconds() / 86400.0
        step = max(0, math.floor(approx_days / interval_value) - 1)
        while True:
            occ = _step_interval_from_anchor(
                anchor_utc=anchor_utc,
                step_index=step,
                interval_value=interval_value,
                interval_unit=interval_unit,
                zi=zi,
            )
            if occ > after_utc or (inclusive and occ >= after_utc):
                return step, occ
            step += 1

    unit_secs = _UNIT_SECONDS[interval_unit]
    period_secs = interval_value * unit_secs
    elapsed_secs = (after_utc - anchor_utc).total_seconds()
    if elapsed_secs < 0:
        return 0, anchor_utc.astimezone(UTC)
    if inclusive:
        step = math.ceil(elapsed_secs / period_secs)
    else:
        step = math.floor(elapsed_secs / period_secs) + 1
    occ = _step_interval_from_anchor(
        anchor_utc=anchor_utc,
        step_index=step,
        interval_value=interval_value,
        interval_unit=interval_unit,
        zi=zi,
    )
    return step, occ


def compute_initial_next_run(
    *,
    schedule_type: ScheduleType,
    interval_value: int | None,
    interval_unit: IntervalUnit | None,
    cron_expression: str | None,
    timezone_name: str,
    start_at: datetime | None,
    now_utc: datetime,
    min_interval_seconds: int = 60,
    max_interval_seconds: int = 31_536_000,
) -> datetime:
    """Validate schedule settings and compute the first upcoming UTC execution instant."""
    zi = validate_timezone(timezone_name)
    now_norm = now_utc.astimezone(UTC).replace(microsecond=0)
    anchor = (start_at or now_norm).astimezone(UTC).replace(microsecond=0)

    if schedule_type == "interval":
        validate_interval_config(
            interval_value,
            interval_unit,
            min_interval_seconds=min_interval_seconds,
            max_interval_seconds=max_interval_seconds,
        )
        assert interval_value is not None and interval_unit is not None
        if anchor >= now_norm:
            return anchor
        _, occ = _interval_step_for_or_after(
            anchor_utc=anchor,
            after_utc=now_norm,
            interval_value=interval_value,
            interval_unit=interval_unit,
            zi=zi,
            inclusive=True,
        )
        return occ

    cleaned_cron = validate_cron_expression(
        cron_expression,
        timezone_name=timezone_name,
        min_interval_seconds=min_interval_seconds,
    )
    base_utc = max(now_norm, anchor)
    # Subtract 1 microsecond when `start_at` is an exact cron match so `start_at` itself fires.
    base_local = (base_utc - timedelta(microseconds=1)).astimezone(zi)
    try:
        it = croniter(cleaned_cron, base_local)
        nxt = it.get_next(datetime).astimezone(UTC)
    except (CroniterError, ValueError, KeyError) as exc:
        raise ConnectionApiError(
            error_code="INVALID_CRON_EXPRESSION",
            message="Failed to evaluate next cron occurrence.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        ) from exc
    return nxt.replace(microsecond=0)


def compute_next_occurrences(
    *,
    schedule_type: ScheduleType,
    interval_value: int | None,
    interval_unit: IntervalUnit | None,
    cron_expression: str | None,
    timezone_name: str,
    start_at: datetime | None,
    now_utc: datetime,
    count: int = 5,
    min_interval_seconds: int = 60,
    max_interval_seconds: int = 31_536_000,
) -> list[SchedulePreviewOccurrence]:
    """Compute N upcoming occurrences using the identical calculation engine as runtime."""
    zi = validate_timezone(timezone_name)
    first_utc = compute_initial_next_run(
        schedule_type=schedule_type,
        interval_value=interval_value,
        interval_unit=interval_unit,
        cron_expression=cron_expression,
        timezone_name=timezone_name,
        start_at=start_at,
        now_utc=now_utc,
        min_interval_seconds=min_interval_seconds,
        max_interval_seconds=max_interval_seconds,
    )

    occurrences: list[datetime] = [first_utc]
    if schedule_type == "interval":
        assert interval_value is not None and interval_unit is not None
        anchor = (start_at or now_utc.astimezone(UTC).replace(microsecond=0)).astimezone(UTC)
        first_step, _ = _interval_step_for_or_after(
            anchor_utc=anchor,
            after_utc=first_utc,
            interval_value=interval_value,
            interval_unit=interval_unit,
            zi=zi,
            inclusive=True,
        )
        for offset in range(1, count):
            occurrences.append(
                _step_interval_from_anchor(
                    anchor_utc=anchor,
                    step_index=first_step + offset,
                    interval_value=interval_value,
                    interval_unit=interval_unit,
                    zi=zi,
                )
            )
    else:
        assert cron_expression is not None
        cleaned_cron = validate_cron_expression(
            cron_expression,
            timezone_name=timezone_name,
            min_interval_seconds=min_interval_seconds,
        )
        it = croniter(cleaned_cron, first_utc.astimezone(zi))
        for _ in range(1, count):
            occurrences.append(it.get_next(datetime).astimezone(UTC).replace(microsecond=0))

    return [
        SchedulePreviewOccurrence(
            scheduledForUtc=occ,
            scheduledForLocal=occ.astimezone(zi).isoformat(),
            timezone=timezone_name,
        )
        for occ in occurrences
    ]


def evaluate_due_schedule(
    *,
    schedule_type: ScheduleType,
    interval_value: int | None,
    interval_unit: IntervalUnit | None,
    cron_expression: str | None,
    timezone_name: str,
    start_at: datetime | None,
    due_next_run_at: datetime,
    misfire_policy: MisfirePolicy,
    now_utc: datetime,
    misfire_grace_seconds: int = 120,
    max_catchup_occurrences: int = 1,
) -> MisfireEvaluation:
    """Evaluate a due schedule (`due_next_run_at <= now_utc`) cleanly and boundedly."""
    zi = validate_timezone(timezone_name)
    now_norm = now_utc.astimezone(UTC)
    due_utc = due_next_run_at.astimezone(UTC)

    past_occurrences: list[datetime] = []
    if schedule_type == "interval":
        assert interval_value is not None and interval_unit is not None
        anchor = (start_at or due_utc).astimezone(UTC)
        first_step, _ = _interval_step_for_or_after(
            anchor_utc=anchor,
            after_utc=due_utc,
            interval_value=interval_value,
            interval_unit=interval_unit,
            zi=zi,
            inclusive=True,
        )
        future_step, next_future = _interval_step_for_or_after(
            anchor_utc=anchor,
            after_utc=now_norm,
            interval_value=interval_value,
            interval_unit=interval_unit,
            zi=zi,
            inclusive=False,
        )
        total_due = max(1, future_step - first_step)
        latest_step = future_step - 1
        latest_due = _step_interval_from_anchor(
            anchor_utc=anchor,
            step_index=latest_step,
            interval_value=interval_value,
            interval_unit=interval_unit,
            zi=zi,
        )
        if total_due == 1:
            after_first = next_future
        else:
            after_first = _step_interval_from_anchor(
                anchor_utc=anchor,
                step_index=first_step + 1,
                interval_value=interval_value,
                interval_unit=interval_unit,
                zi=zi,
            )
    else:
        assert cron_expression is not None
        past_occurrences.append(due_utc)
        it = croniter(cron_expression, due_utc.astimezone(zi))
        scanned = 0
        next_candidate = it.get_next(datetime).astimezone(UTC).replace(microsecond=0)
        after_first = next_candidate
        while next_candidate <= now_norm and scanned < _MAX_CRON_MISFIRE_SCAN:
            past_occurrences.append(next_candidate)
            next_candidate = it.get_next(datetime).astimezone(UTC).replace(microsecond=0)
            scanned += 1
        if next_candidate <= now_norm:
            # Multi-week/year downtime safety cap: jump cleanly near `now_norm` instead of looping.
            jump_it = croniter(cron_expression, now_norm.astimezone(zi))
            next_future = jump_it.get_next(datetime).astimezone(UTC).replace(microsecond=0)
            prev_it = croniter(
                cron_expression, (now_norm + timedelta(microseconds=1)).astimezone(zi)
            )
            latest_due = prev_it.get_prev(datetime).astimezone(UTC).replace(microsecond=0)
            total_due = scanned + 1
        else:
            next_future = next_candidate
            latest_due = past_occurrences[-1]
            total_due = len(past_occurrences)

    lateness_seconds = max(0.0, (now_norm - due_utc).total_seconds())
    # An occurrence is considered a missed misfire when either >= 2 scheduled slots elapsed OR
    # the single due slot expired beyond the configured grace threshold.
    is_misfire = total_due > 1 or lateness_seconds > misfire_grace_seconds

    if not is_misfire:
        return MisfireEvaluation(
            occurrences_to_emit=[due_utc],
            next_run_at=after_first,
            last_scheduled_at=due_utc,
            missed_count=0,
        )

    if misfire_policy == "skip_missed":
        return MisfireEvaluation(
            occurrences_to_emit=[],
            next_run_at=next_future,
            last_scheduled_at=latest_due,
            missed_count=total_due,
        )

    # run_once_if_missed: coalesce missed occurrences safely into bounded catch-up (default 1)
    if schedule_type == "interval":
        assert interval_value is not None and interval_unit is not None
        anchor = (start_at or due_utc).astimezone(UTC)
        to_emit_count = min(max_catchup_occurrences, total_due)
        first_catchup_step = latest_step - to_emit_count + 1
        emitted = [
            _step_interval_from_anchor(
                anchor_utc=anchor,
                step_index=first_catchup_step + i,
                interval_value=interval_value,
                interval_unit=interval_unit,
                zi=zi,
            )
            for i in range(to_emit_count)
        ]
    else:
        if len(past_occurrences) >= total_due and max_catchup_occurrences > 1:
            emitted = past_occurrences[-min(max_catchup_occurrences, len(past_occurrences)) :]
        else:
            emitted = [latest_due]

    return MisfireEvaluation(
        occurrences_to_emit=emitted,
        next_run_at=next_future,
        last_scheduled_at=latest_due,
        missed_count=max(0, total_due - len(emitted)),
    )
