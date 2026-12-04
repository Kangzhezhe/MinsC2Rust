import json
from pathlib import Path

import pytest

from src.pipeline.acceptance_evidence import (
    AcceptanceEvidenceError,
    load_acceptance_evidence,
    validate_acceptance_evidence,
)


def _manifest() -> dict:
    return {
        "schema_version": 1,
        "source": "upstream_test_vectors",
        "project_kind": "executable",
        "cases": [
            {
                "id": "hello",
                "disposition": "required",
                "evidence": ["test_vectors/hello.json"],
                "input": {"argv": ["world"], "stdin": "hello\n"},
                "expected": {
                    "rc": 0,
                    "stdout": {"pattern": "hello\n", "is_regex": False},
                    "stderr": {"pattern": "", "is_regex": False},
                },
            },
            {
                "id": "undefined",
                "disposition": "skip",
                "skip_reason": "division by zero",
                "evidence": ["test_vectors/undefined.json"],
                "input": {"argv": [], "stdin": ""},
                "expected": {
                    "rc": 0,
                    "stdout": {"pattern": "", "is_regex": False},
                    "stderr": {"pattern": "", "is_regex": False},
                },
            },
        ],
    }


def test_acceptance_evidence_validates_and_loads_atomically(tmp_path: Path) -> None:
    path = tmp_path / "acceptance_evidence.json"
    path.write_text(json.dumps(_manifest()), encoding="utf-8")

    loaded = load_acceptance_evidence(path, expected_project_kind="executable")

    assert loaded["source"] == "upstream_test_vectors"
    assert [case["disposition"] for case in loaded["cases"]] == ["required", "skip"]
    assert loaded["fingerprint"].startswith("sha256:")


def test_acceptance_evidence_rejects_duplicate_ids_and_unexplained_skip() -> None:
    manifest = _manifest()
    manifest["cases"][1].pop("skip_reason")
    manifest["cases"][1]["id"] = "hello"

    errors = validate_acceptance_evidence(manifest)

    assert any("duplicate" in error for error in errors)
    assert any("skip_reason" in error for error in errors)


def test_acceptance_evidence_rejects_wrong_delivery_kind(tmp_path: Path) -> None:
    path = tmp_path / "acceptance_evidence.json"
    path.write_text(json.dumps(_manifest()), encoding="utf-8")

    with pytest.raises(AcceptanceEvidenceError, match="project_kind"):
        load_acceptance_evidence(path, expected_project_kind="library")


def test_validation_command_must_be_an_explicit_argv() -> None:
    payload = {
        "schema_version": 1,
        "source": "upstream",
        "project_kind": "library",
        "validation": {"argv": "cargo test"},
        "cases": [],
    }

    errors = validate_acceptance_evidence(payload)

    assert "validation.argv must be a non-empty string array" in errors
