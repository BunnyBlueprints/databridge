"""Allowlisted, deterministic row transformation compiler and executor (zero eval/code)."""

import copy
import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from app.schemas.mappings import MappingRuleResponse, ScalarJsonValue, TransformReference
from app.schemas.schemas import CanonicalFieldType, SchemaFieldResponse, SchemaObjectResponse
from app.schemas.sync_runs import TransformCatalogResponse, TransformPresetDescriptor
from app.services.execution.errors import SyncExecutionError
from app.services.mapping_validation import _is_effectively_required_destination_field

TransformFn = Callable[[Any, dict[str, ScalarJsonValue]], Any]


def _tf_trim(val: Any, _params: dict[str, ScalarJsonValue]) -> Any:
    if val is None:
        return None
    if not isinstance(val, str):
        val = str(val)
    return val.strip()


def _tf_lowercase(val: Any, _params: dict[str, ScalarJsonValue]) -> Any:
    if val is None:
        return None
    return (val if isinstance(val, str) else str(val)).lower()


def _tf_lowercase_trim(val: Any, _params: dict[str, ScalarJsonValue]) -> Any:
    if val is None:
        return None
    return (val if isinstance(val, str) else str(val)).strip().lower()


def _tf_uppercase(val: Any, _params: dict[str, ScalarJsonValue]) -> Any:
    if val is None:
        return None
    return (val if isinstance(val, str) else str(val)).upper()


def _tf_uppercase_trim(val: Any, _params: dict[str, ScalarJsonValue]) -> Any:
    if val is None:
        return None
    return (val if isinstance(val, str) else str(val)).strip().upper()


def _tf_prefix_suffix(val: Any, params: dict[str, ScalarJsonValue]) -> Any:
    if val is None:
        return None
    prefix = str(params["prefix"]) if params.get("prefix") is not None else ""
    suffix = str(params["suffix"]) if params.get("suffix") is not None else ""
    base = val.isoformat() if isinstance(val, (datetime, date)) else str(val)
    return f"{prefix}{base}{suffix}"


def _tf_to_string(val: Any, params: dict[str, ScalarJsonValue]) -> Any:
    if val is None:
        return None
    return _tf_prefix_suffix(val, params)


def _tf_to_integer(val: Any, _params: dict[str, ScalarJsonValue]) -> Any:
    if val is None:
        return None
    if isinstance(val, bool):
        return 1 if val else 0
    if isinstance(val, int):
        return val
    if isinstance(val, Decimal):
        if val != val.to_integral_value():
            raise ValueError("Cannot convert non-integral decimal to integer.")
        return int(val)
    if isinstance(val, float):
        if not math.isfinite(val) or not val.is_integer():
            raise ValueError("Cannot convert non-integral float to integer.")
        return int(val)
    if isinstance(val, str):
        return int(val.strip())
    raise ValueError(f"Unsupported integer conversion from {type(val).__name__}.")


def _tf_to_number(val: Any, _params: dict[str, ScalarJsonValue]) -> Any:
    if val is None:
        return None
    if isinstance(val, bool):
        return 1.0 if val else 0.0
    if isinstance(val, (int, float, Decimal)):
        num = float(val)
        if not math.isfinite(num):
            raise ValueError("Numeric value must be finite.")
        return num
    if isinstance(val, str):
        num = float(val.strip())
        if not math.isfinite(num):
            raise ValueError("Numeric value must be finite.")
        return num
    raise ValueError(f"Unsupported numeric conversion from {type(val).__name__}.")


def _tf_to_boolean(val: Any, _params: dict[str, ScalarJsonValue]) -> Any:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        if val in (0, 1):
            return bool(val)
        raise ValueError("Integer value for boolean must be 0 or 1.")
    if isinstance(val, str):
        norm = val.strip().lower()
        if norm in ("true", "1", "yes", "t", "y"):
            return True
        if norm in ("false", "0", "no", "f", "n"):
            return False
        raise ValueError("Invalid boolean string literal.")
    raise ValueError(f"Unsupported boolean conversion from {type(val).__name__}.")


def _tf_default_if_null(val: Any, params: dict[str, ScalarJsonValue]) -> Any:
    if val is None:
        return params.get("default")
    return val


def _tf_coalesce_empty(val: Any, params: dict[str, ScalarJsonValue]) -> Any:
    if val is None:
        return params.get("default")
    if isinstance(val, str) and not val.strip():
        return params.get("default")
    return val


@dataclass(frozen=True)
class _PresetSpec:
    fn: TransformFn
    description: str
    accepted_params: tuple[str, ...]
    required_params: tuple[str, ...] = ()


_ALLOWLISTED_PRESETS: dict[str, _PresetSpec] = {
    "trim": _PresetSpec(
        fn=_tf_trim,
        description="Strip leading and trailing whitespace from text values.",
        accepted_params=(),
    ),
    "lowercase": _PresetSpec(
        fn=_tf_lowercase,
        description="Convert text to lowercase.",
        accepted_params=(),
    ),
    "lowercase_trim": _PresetSpec(
        fn=_tf_lowercase_trim,
        description="Trim whitespace and convert text to lowercase.",
        accepted_params=(),
    ),
    "uppercase": _PresetSpec(
        fn=_tf_uppercase,
        description="Convert text to uppercase.",
        accepted_params=(),
    ),
    "uppercase_trim": _PresetSpec(
        fn=_tf_uppercase_trim,
        description="Trim whitespace and convert text to uppercase.",
        accepted_params=(),
    ),
    "to_string": _PresetSpec(
        fn=_tf_to_string,
        description="Convert scalar/date values to string with optional prefix/suffix.",
        accepted_params=("prefix", "suffix"),
    ),
    "prefix_suffix": _PresetSpec(
        fn=_tf_prefix_suffix,
        description="Prepend and/or append scalar string affixes.",
        accepted_params=("prefix", "suffix"),
    ),
    "to_integer": _PresetSpec(
        fn=_tf_to_integer,
        description="Parse exact integer values cleanly.",
        accepted_params=(),
    ),
    "to_number": _PresetSpec(
        fn=_tf_to_number,
        description="Parse finite floating-point or decimal numeric values.",
        accepted_params=(),
    ),
    "to_boolean": _PresetSpec(
        fn=_tf_to_boolean,
        description="Convert boolean scalars or standard true/false/0/1 literals.",
        accepted_params=(),
    ),
    "default_if_null": _PresetSpec(
        fn=_tf_default_if_null,
        description="Replace NULL values with a scalar fallback parameter 'default'.",
        accepted_params=("default",),
        required_params=("default",),
    ),
    "coalesce_empty": _PresetSpec(
        fn=_tf_coalesce_empty,
        description="Replace NULL or blank strings with scalar parameter 'default'.",
        accepted_params=("default",),
        required_params=("default",),
    ),
}


def list_supported_transform_presets() -> TransformCatalogResponse:
    """Return descriptors for all allowlisted executable transformation presets."""
    return TransformCatalogResponse(
        items=[
            TransformPresetDescriptor(
                presetName=name,
                description=spec.description,
                acceptedParams=list(spec.accepted_params),
            )
            for name, spec in sorted(_ALLOWLISTED_PRESETS.items())
        ]
    )


def _resolve_preset_fn(transform_ref: TransformReference | None, dest_path: str) -> _PresetSpec:
    if transform_ref is None or not transform_ref.presetName:
        raise SyncExecutionError(
            error_code="UNSUPPORTED_TRANSFORM",
            message=(
                f"Transform rule targeting '{dest_path}' does not specify a supported "
                "presetName; custom transform IDs cannot execute without an allowlisted preset."
            ),
            phase="plan",
        )
    preset_name = transform_ref.presetName.strip()
    spec = _ALLOWLISTED_PRESETS.get(preset_name)
    if spec is None:
        supported = ", ".join(sorted(_ALLOWLISTED_PRESETS))
        raise SyncExecutionError(
            error_code="UNSUPPORTED_TRANSFORM",
            message=(
                f"Transform preset '{preset_name}' on field '{dest_path}' is not supported for "
                f"execution. Supported presets: {supported}."
            ),
            phase="plan",
        )

    for param_key in transform_ref.params:
        if param_key not in spec.accepted_params:
            raise SyncExecutionError(
                error_code="UNSUPPORTED_TRANSFORM",
                message=(
                    f"Unsupported parameter '{param_key}' for preset '{preset_name}' on "
                    f"field '{dest_path}'."
                ),
                phase="plan",
            )
    for req_key in spec.required_params:
        if req_key not in transform_ref.params:
            raise SyncExecutionError(
                error_code="UNSUPPORTED_TRANSFORM",
                message=(
                    f"Transform preset '{preset_name}' on field '{dest_path}' requires "
                    f"parameter '{req_key}'."
                ),
                phase="plan",
            )
    return spec


def _extract_source_value(row: dict[str, Any], field_path: str) -> Any:
    if field_path in row:
        return row[field_path]
    if "." not in field_path:
        return None
    cursor: Any = row
    for seg in field_path.split("."):
        if not isinstance(cursor, dict) or seg not in cursor:
            return None
        cursor = cursor[seg]
    return cursor


def _coerce_canonical_value(value: Any, target_type: CanonicalFieldType) -> Any:
    if value is None:
        return None

    if target_type == "string":
        if isinstance(value, str):
            return value
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (dict, list)):
            return json.dumps(value, separators=(",", ":"), sort_keys=True)
        return str(value)

    if target_type == "integer":
        return _tf_to_integer(value, {})

    if target_type == "number":
        if isinstance(value, Decimal):
            if not value.is_finite():
                raise ValueError("Numeric value must be finite.")
            return value
        return _tf_to_number(value, {})

    if target_type == "boolean":
        return _tf_to_boolean(value, {})

    if target_type == "date":
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if isinstance(value, str):
            text = value.strip()
            if "T" in text or " " in text:
                norm = f"{text[:-1]}+00:00" if text.endswith("Z") else text
                return datetime.fromisoformat(norm).date()
            return date.fromisoformat(text)
        raise ValueError(f"Cannot convert {type(value).__name__} to date.")

    if target_type == "datetime":
        if isinstance(value, datetime):
            return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        if isinstance(value, date):
            return datetime(value.year, value.month, value.day, tzinfo=UTC)
        if isinstance(value, int) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, tz=UTC)
        if isinstance(value, str):
            text = value.strip()
            norm = f"{text[:-1]}+00:00" if text.endswith("Z") else text
            parsed = datetime.fromisoformat(norm)
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        raise ValueError(f"Cannot convert {type(value).__name__} to datetime.")

    if target_type in ("object", "array", "json"):
        if isinstance(value, str):
            return json.loads(value)
        if isinstance(value, Decimal):
            return float(value)
        return copy.deepcopy(value)

    if target_type == "binary":
        if isinstance(value, (bytes, bytearray, memoryview)):
            return bytes(value)
        raise ValueError(f"Cannot convert {type(value).__name__} to binary.")

    if target_type == "mixed":
        return float(value) if isinstance(value, Decimal) else copy.deepcopy(value)

    if target_type == "null":
        raise ValueError("Target field only permits null.")

    raise ValueError(f"Unsupported canonical target type '{target_type}'.")


@dataclass(frozen=True)
class CompiledMappingRule:
    """Single compiled mapping step ready for fast per-batch evaluation."""

    mapping_type: str
    source_field_path: str | None
    destination_field_path: str
    destination_field: SchemaFieldResponse
    constant_value: Any
    transform_fn: TransformFn | None
    transform_params: dict[str, ScalarJsonValue]


class CompiledMappingPlan:
    """Validated execution plan derived strictly from persisted Mapping rules and schemas."""

    def __init__(
        self,
        *,
        rules: list[CompiledMappingRule],
        required_source_fields: list[str],
        destination_fields: list[SchemaFieldResponse],
    ) -> None:
        self.rules = rules
        self.required_source_fields = required_source_fields
        self.destination_fields = destination_fields

    @property
    def destination_columns(self) -> list[str]:
        """Ordered destination field paths populated by this mapping plan."""
        return [rule.destination_field_path for rule in self.rules]

    def transform_row(self, source_row: dict[str, Any]) -> dict[str, Any]:
        """Deterministically evaluate all mapping rules for a single extracted row."""
        output: dict[str, Any] = {}
        for rule in self.rules:
            dest_path = rule.destination_field_path
            try:
                if rule.mapping_type == "constant":
                    raw_val = copy.deepcopy(rule.constant_value)
                elif rule.mapping_type == "direct":
                    assert rule.source_field_path is not None
                    raw_val = _extract_source_value(source_row, rule.source_field_path)
                else:
                    assert rule.source_field_path is not None and rule.transform_fn is not None
                    src_val = _extract_source_value(source_row, rule.source_field_path)
                    raw_val = rule.transform_fn(src_val, rule.transform_params)

                converted = _coerce_canonical_value(
                    raw_val,
                    rule.destination_field.canonicalType,
                )
            except SyncExecutionError:
                raise
            except Exception as exc:
                raise SyncExecutionError(
                    error_code="ROW_TRANSFORM_FAILED",
                    message=(
                        f"Transformation/conversion failed for destination field "
                        f"'{dest_path}': {exc}"
                    ),
                    phase="transform",
                ) from exc

            if converted is None and not rule.destination_field.nullable:
                raise SyncExecutionError(
                    error_code="NULL_CONSTRAINT_VIOLATION",
                    message=(
                        f"Non-nullable destination field '{dest_path}' resolved to NULL during "
                        "transformation."
                    ),
                    phase="transform",
                )
            output[dest_path] = converted
        return output

    def transform_batch(self, source_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Transform a bounded batch of rows strictly; any failure aborts the batch."""
        return [self.transform_row(row) for row in source_rows]


def compile_mapping_plan(
    *,
    rules: Sequence[MappingRuleResponse],
    source_object: SchemaObjectResponse,
    destination_object: SchemaObjectResponse,
) -> CompiledMappingPlan:
    """Validate rules, target compatibility, and allowlisted transforms into an immutable plan."""
    if not rules:
        raise SyncExecutionError(
            error_code="INVALID_MAPPING_RULE",
            message="Pipeline mapping must define at least one field mapping rule.",
            phase="plan",
        )

    src_by_path = {field.fieldPath: field for field in source_object.fields}
    dst_by_path = {field.fieldPath: field for field in destination_object.fields}

    ordered_rules = sorted(rules, key=lambda r: (r.ordinalPosition, r.destinationFieldPath))
    compiled_rules: list[CompiledMappingRule] = []
    mapped_dest_paths: set[str] = set()
    needed_src_paths: list[str] = []
    seen_src: set[str] = set()

    for rule in ordered_rules:
        dst_path = rule.destinationFieldPath
        dst_field = dst_by_path.get(dst_path)
        if dst_field is None:
            raise SyncExecutionError(
                error_code="DESTINATION_FIELD_NOT_FOUND",
                message=(
                    f"Destination field '{dst_path}' does not exist in object "
                    f"'{destination_object.objectKey}'."
                ),
                phase="plan",
            )
        if dst_path in mapped_dest_paths:
            raise SyncExecutionError(
                error_code="DUPLICATE_DESTINATION_FIELD",
                message=f"Duplicate mapping rule targeting '{dst_path}'.",
                phase="plan",
            )
        mapped_dest_paths.add(dst_path)

        transform_fn: TransformFn | None = None
        transform_params: dict[str, ScalarJsonValue] = {}

        if rule.mappingType in ("direct", "transform"):
            if not rule.sourceFieldPath or rule.sourceFieldPath not in src_by_path:
                raise SyncExecutionError(
                    error_code="SOURCE_FIELD_NOT_FOUND",
                    message=(
                        f"Source field '{rule.sourceFieldPath}' does not exist in object "
                        f"'{source_object.objectKey}'."
                    ),
                    phase="plan",
                )
            if rule.sourceFieldPath not in seen_src:
                seen_src.add(rule.sourceFieldPath)
                needed_src_paths.append(rule.sourceFieldPath)

        if rule.mappingType == "transform":
            spec = _resolve_preset_fn(rule.transformRef, dst_path)
            transform_fn = spec.fn
            transform_params = dict(rule.transformRef.params) if rule.transformRef else {}

        compiled_rules.append(
            CompiledMappingRule(
                mapping_type=rule.mappingType,
                source_field_path=rule.sourceFieldPath,
                destination_field_path=dst_path,
                destination_field=dst_field,
                constant_value=rule.constantValue if rule.mappingType == "constant" else None,
                transform_fn=transform_fn,
                transform_params=transform_params,
            )
        )

    for dst_field in destination_object.fields:
        if (
            dst_field.fieldPath not in mapped_dest_paths
            and _is_effectively_required_destination_field(dst_field)
        ):
            raise SyncExecutionError(
                error_code="MISSING_REQUIRED_FIELD",
                message=(
                    f"Required destination field '{dst_field.fieldPath}' without default or "
                    "generated value has no mapping rule."
                ),
                phase="plan",
            )

    return CompiledMappingPlan(
        rules=compiled_rules,
        required_source_fields=needed_src_paths,
        destination_fields=[r.destination_field for r in compiled_rules],
    )
