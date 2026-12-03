"""Strict zero-dependency JSON Schema and logical consistency validator for Builder output."""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any

from .contract import normalize_target_path

SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "codex_result.schema.json"


@functools.lru_cache(maxsize=1)
def load_builder_result_schema() -> dict[str, Any]:
    """Load the canonical CodexBuilderResult JSON Schema."""
    raw = SCHEMA_PATH.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Builder result schema at {SCHEMA_PATH} must be a JSON object.")
    return data


def _json_type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _matches_type(value: Any, expected_type: str) -> bool:
    if expected_type == "null":
        return value is None
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "object":
        return isinstance(value, dict)
    return False


def _validate_against_schema(
    value: Any,
    schema: dict[str, Any],
    path: str,
    errors: list[str],
) -> None:
    """Validate `value` strictly against a JSON Schema node without coercion or default filling."""
    expected_types = schema.get("type")
    if expected_types is not None:
        type_list = [expected_types] if isinstance(expected_types, str) else list(expected_types)
        if not any(_matches_type(value, t) for t in type_list):
            expected_desc = " | ".join(type_list)
            errors.append(f"{path}: expected type {expected_desc}, got {_json_type_name(value)}")
            return

    if "enum" in schema:
        allowed = schema["enum"]
        # Strict check so True != 1 and False != 0 in Python
        if not any(type(value) is type(opt) and value == opt for opt in allowed):
            errors.append(f"{path}: value {value!r} is not in allowed enum {allowed!r}")
            return

    if isinstance(value, dict):
        required = schema.get("required") or []
        for req_key in required:
            if req_key not in value:
                errors.append(f"{path}: missing required field {req_key!r}")

        properties = schema.get("properties") or {}
        additional = schema.get("additionalProperties", True)
        for key, item_val in value.items():
            child_path = f"{path}.{key}"
            if key in properties:
                prop_schema = properties[key]
                if isinstance(prop_schema, dict):
                    _validate_against_schema(item_val, prop_schema, child_path, errors)
            elif additional is False:
                errors.append(f"{path}: unexpected additional property {key!r}")
            elif isinstance(additional, dict):
                _validate_against_schema(item_val, additional, child_path, errors)

    elif isinstance(value, list):
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, elem in enumerate(value):
                _validate_against_schema(elem, item_schema, f"{path}[{idx}]", errors)


def validate_builder_result_consistency(data: dict[str, Any]) -> list[str]:
    """Check cross-field logical consistency on a schema-valid Builder result object."""
    errors: list[str] = []

    status = str(data.get("status") or "")
    summary = str(data.get("summary") or "")
    error_type = str(data.get("error_type") or "")
    error_detail = str(data.get("error_detail") or "")
    plan_challenge = data.get("plan_challenge")
    files_changed = data.get("files_changed") or []
    commands_run = data.get("commands_run") or []
    criteria = data.get("acceptance_criteria_status") or []

    # 1. plan_challenge <-> status & error_type coupling
    if status == "plan_challenge":
        if plan_challenge is None:
            errors.append("$.plan_challenge: must be an object (not null) when status='plan_challenge'")
        if error_type != "plan_defect":
            errors.append(
                f"$.error_type: must be 'plan_defect' when status='plan_challenge' (got {error_type!r})"
            )
    else:
        if plan_challenge is not None:
            errors.append(
                f"$.plan_challenge: must be null when status={status!r} (only allowed for status='plan_challenge')"
            )
        if error_type == "plan_defect":
            errors.append(
                f"$.error_type: 'plan_defect' is only valid when status='plan_challenge' (got status={status!r})"
            )

    # 2. Success / checkpoint statuses cannot report an error_type or empty summary
    if status in {"completed", "ready_for_verify", "build_checkpoint"}:
        if error_type != "none":
            errors.append(
                f"$.error_type: must be 'none' when status={status!r} (got {error_type!r})"
            )
        if not summary.strip():
            errors.append(f"$.summary: must be non-empty when status={status!r}")

    # 3. Completed status cannot simultaneously report unmet acceptance criteria
    if status == "completed":
        unmet = [
            idx
            for idx, item in enumerate(criteria)
            if isinstance(item, dict) and item.get("met") is False
        ]
        if unmet:
            errors.append(
                f"$.acceptance_criteria_status: status='completed' contradicts unmet acceptance criteria at index(es) {unmet}"
            )

    # 4. Failure / blocked statuses must specify a non-'none' error_type and diagnostic detail
    if status in {"blocked", "failed"}:
        if error_type == "none":
            errors.append(
                f"$.error_type: must not be 'none' when status={status!r}"
            )
        if not error_detail.strip() and not summary.strip():
            errors.append(
                f"$.error_detail: at least one of error_detail or summary must be non-empty when status={status!r}"
            )

    if status == "partial":
        if not summary.strip() and not error_detail.strip():
            errors.append("$.summary: must be non-empty when status='partial'")

    # 5. Non-empty strings for path/command/criterion identifiers
    for idx, fpath in enumerate(files_changed):
        if isinstance(fpath, str) and not fpath.strip():
            errors.append(f"$.files_changed[{idx}]: path must not be blank")

    for idx, cmd_item in enumerate(commands_run):
        if isinstance(cmd_item, dict) and not str(cmd_item.get("command") or "").strip():
            errors.append(f"$.commands_run[{idx}].command: command must not be blank")

    for idx, crit_item in enumerate(criteria):
        if isinstance(crit_item, dict) and not str(crit_item.get("criterion") or "").strip():
            errors.append(f"$.acceptance_criteria_status[{idx}].criterion: criterion must not be blank")

    return errors


def validate_builder_result(
    data: Any,
    *,
    schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run full JSON Schema validation and logical consistency checks on a Builder result."""
    eff_schema = schema if schema is not None else load_builder_result_schema()
    schema_errors: list[str] = []
    _validate_against_schema(data, eff_schema, "$", schema_errors)

    consistency_errors: list[str] = []
    if not schema_errors and isinstance(data, dict):
        consistency_errors = validate_builder_result_consistency(data)

    all_errors = [*schema_errors, *consistency_errors]
    valid = len(all_errors) == 0
    reason: str | None = None
    if not valid:
        preview = "; ".join(all_errors[:5])
        suffix = f" (+{len(all_errors) - 5} more)" if len(all_errors) > 5 else ""
        reason = f"Builder structured result validation failed: {preview}{suffix}"

    return {
        "valid": valid,
        "schema_valid": len(schema_errors) == 0,
        "consistency_valid": len(consistency_errors) == 0 if not schema_errors else False,
        "schema_errors": schema_errors,
        "consistency_errors": consistency_errors,
        "errors": all_errors,
        "reason": reason,
    }


def load_and_validate_builder_result(
    path: Path,
    *,
    schema: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, Any, dict[str, Any]]:
    """Read, parse, and strictly validate a Builder `--output-last-message` JSON file.

    Returns (validated_result_or_None, raw_parsed_or_None, validation_report).
    Never fills default fields or masks missing/corrupt outputs.
    """
    if not path.is_file():
        err = "Builder structured result file is missing (--output-last-message was not written)."
        return (
            None,
            None,
            {
                "valid": False,
                "schema_valid": False,
                "consistency_valid": False,
                "schema_errors": [err],
                "consistency_errors": [],
                "errors": [err],
                "reason": err,
                "source_error": "missing_file",
            },
        )

    try:
        raw_text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        err = f"Unable to read Builder structured result file: {exc}"
        return (
            None,
            None,
            {
                "valid": False,
                "schema_valid": False,
                "consistency_valid": False,
                "schema_errors": [err],
                "consistency_errors": [],
                "errors": [err],
                "reason": err,
                "source_error": "read_error",
            },
        )

    if not raw_text:
        err = "Builder structured result file is empty."
        return (
            None,
            None,
            {
                "valid": False,
                "schema_valid": False,
                "consistency_valid": False,
                "schema_errors": [err],
                "consistency_errors": [],
                "errors": [err],
                "reason": err,
                "source_error": "empty_file",
            },
        )

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        err = f"Builder structured result is not valid JSON: {exc}"
        return (
            None,
            None,
            {
                "valid": False,
                "schema_valid": False,
                "consistency_valid": False,
                "schema_errors": [err],
                "consistency_errors": [],
                "errors": [err],
                "reason": err,
                "source_error": "invalid_json",
            },
        )

    report = validate_builder_result(parsed, schema=schema)
    report["source_error"] = None if report["valid"] else (
        "schema_violation" if not report["schema_valid"] else "consistency_violation"
    )
    if report["valid"] and isinstance(parsed, dict):
        return (parsed, parsed, report)
    return (None, parsed, report)


def cross_check_builder_result_with_diff(
    structured_result: dict[str, Any] | None,
    actual_changed_files: list[str],
) -> dict[str, Any]:
    """Cross-check Builder's self-reported `files_changed` against actual Git diff truth.

    Schema validity never proves factual truthfulness; this report highlights discrepancies
    for auditability while Git diff remains the sole source of truth.
    """
    reported_raw = (structured_result or {}).get("files_changed") or []
    reported = sorted(
        {
            normalize_target_path(str(p))
            for p in reported_raw
            if isinstance(p, str) and normalize_target_path(str(p))
        }
    )
    actual = sorted(
        {
            normalize_target_path(str(p))
            for p in (actual_changed_files or [])
            if isinstance(p, str) and normalize_target_path(str(p))
        }
    )
    reported_set = set(reported)
    actual_set = set(actual)
    reported_not_in_diff = sorted(reported_set - actual_set)
    actual_not_reported = sorted(actual_set - reported_set)
    return {
        "reported_files": reported,
        "actual_files": actual,
        "reported_not_in_diff": reported_not_in_diff,
        "actual_not_reported": actual_not_reported,
        "has_discrepancy": bool(reported_not_in_diff or actual_not_reported),
    }
