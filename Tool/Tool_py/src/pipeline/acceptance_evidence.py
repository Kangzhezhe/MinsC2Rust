"""Host-owned semantic acceptance evidence shared by benchmark adapters."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping


ACCEPTANCE_EVIDENCE_SCHEMA_VERSION = 1
ACCEPTANCE_EVIDENCE_PROJECT_KINDS = {"library", "executable"}
ACCEPTANCE_EVIDENCE_DISPOSITIONS = {"required", "skip"}


class AcceptanceEvidenceError(ValueError):
    """Raised when host-provided acceptance evidence is malformed."""


def acceptance_evidence_fingerprint(evidence: Mapping[str, Any]) -> str:
    canonical = copy.deepcopy(dict(evidence))
    canonical.pop("fingerprint", None)
    encoded = json.dumps(
        canonical,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def normalize_acceptance_evidence(evidence: Mapping[str, Any]) -> dict[str, Any]:
    normalized = copy.deepcopy(dict(evidence))
    normalized["fingerprint"] = acceptance_evidence_fingerprint(normalized)
    return normalized


def validate_acceptance_evidence(evidence: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(evidence, Mapping):
        return ["acceptance evidence must be a JSON object"]
    if evidence.get("schema_version") != ACCEPTANCE_EVIDENCE_SCHEMA_VERSION:
        errors.append(
            f"schema_version must be {ACCEPTANCE_EVIDENCE_SCHEMA_VERSION}"
        )
    if not str(evidence.get("source", "") or "").strip():
        errors.append("source must be a non-empty string")
    project_kind = str(evidence.get("project_kind", "") or "")
    if project_kind not in ACCEPTANCE_EVIDENCE_PROJECT_KINDS:
        errors.append(
            "project_kind must be one of "
            + ", ".join(sorted(ACCEPTANCE_EVIDENCE_PROJECT_KINDS))
        )
    cases = evidence.get("cases")
    if not isinstance(cases, list):
        return errors + ["cases must be a list"]

    validation = evidence.get("validation")
    if validation is not None:
        if not isinstance(validation, Mapping):
            errors.append("validation must be an object")
        else:
            argv = validation.get("argv")
            if not isinstance(argv, list) or not argv or not all(
                isinstance(value, str) and value for value in argv
            ):
                errors.append("validation.argv must be a non-empty string array")
            cwd = validation.get("cwd", "")
            if not isinstance(cwd, str):
                errors.append("validation.cwd must be a string")
            timeout = validation.get("timeout_seconds", 300)
            if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0:
                errors.append("validation.timeout_seconds must be a positive integer")

    seen_ids: set[str] = set()
    for index, case in enumerate(cases):
        prefix = f"cases[{index}]"
        if not isinstance(case, Mapping):
            errors.append(f"{prefix} must be an object")
            continue
        case_id = str(case.get("id", "") or "").strip()
        if not case_id:
            errors.append(f"{prefix}.id must be a non-empty string")
        elif case_id in seen_ids:
            errors.append(f"{prefix}.id is duplicate: {case_id}")
        seen_ids.add(case_id)
        disposition = str(case.get("disposition", "") or "")
        if disposition not in ACCEPTANCE_EVIDENCE_DISPOSITIONS:
            errors.append(
                f"{prefix}.disposition must be one of "
                + ", ".join(sorted(ACCEPTANCE_EVIDENCE_DISPOSITIONS))
            )
        if disposition == "skip" and not str(
            case.get("skip_reason", "") or ""
        ).strip():
            errors.append(f"{prefix}.skip_reason is required for skipped evidence")
        evidence_paths = case.get("evidence")
        if not isinstance(evidence_paths, list) or not evidence_paths or not all(
            isinstance(value, str) and value.strip() for value in evidence_paths
        ):
            errors.append(f"{prefix}.evidence must be a non-empty string array")
        if not isinstance(case.get("input"), Mapping):
            errors.append(f"{prefix}.input must be an object")
        if not isinstance(case.get("expected"), Mapping):
            errors.append(f"{prefix}.expected must be an object")

    try:
        json.dumps(evidence, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        errors.append(f"evidence must contain JSON values only: {exc}")
    return errors


def load_acceptance_evidence(
    path: str | Path,
    *,
    expected_project_kind: str = "",
) -> dict[str, Any]:
    evidence_path = Path(path).expanduser().resolve(strict=False)
    try:
        payload = json.loads(evidence_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AcceptanceEvidenceError(
            f"cannot read acceptance evidence {evidence_path}: {exc}"
        ) from exc
    errors = validate_acceptance_evidence(payload)
    expected = str(expected_project_kind or "").strip().lower()
    if expected and isinstance(payload, Mapping) and payload.get("project_kind") != expected:
        errors.append(
            "project_kind does not match configured delivery kind: "
            f"expected {expected}, got {payload.get('project_kind') or '<missing>'}"
        )
    if errors:
        raise AcceptanceEvidenceError("; ".join(errors))
    return normalize_acceptance_evidence(payload)
