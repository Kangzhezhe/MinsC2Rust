"""Helpers for classifying C source buckets before translation."""

from __future__ import annotations

from typing import Any


def split_no_test_dir_sources(
    src_data: dict[str, Any],
    *,
    project_kind: str = "library",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split source buckets when no explicit test_dir is configured.

    Historical library mode treats a source file containing `main` as the test
    entry. Executable mode must keep `main` as ordinary source so the final
    Cargo project can expose a binary entry point.
    """
    normalized_kind = str(project_kind or "library").strip().lower()
    if normalized_kind == "executable":
        return dict(src_data or {}), {}

    contains_main = {
        key: value
        for key, value in (src_data or {}).items()
        if _function_collection_contains_main(value)
    }
    not_contains_main = {
        key: value
        for key, value in (src_data or {}).items()
        if not _function_collection_contains_main(value)
    }
    return not_contains_main, contains_main


def _function_collection_contains_main(value: Any) -> bool:
    if isinstance(value, dict):
        return "main" in value
    if isinstance(value, (list, tuple, set)):
        return "main" in value
    return False
