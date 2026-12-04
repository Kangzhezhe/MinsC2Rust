"""Selection helpers for exporting executable Cargo projects."""

from __future__ import annotations

from typing import Callable, Dict, List, Optional


def find_main_entry_source(archive: Dict[str, Dict[str, str]]) -> Optional[str]:
    """Return the unique archive source that contains the translated main."""
    candidates = []
    for source_name, bucket in (archive or {}).items():
        if isinstance(bucket, dict) and "main" in bucket:
            candidates.append(source_name)
    if len(candidates) != 1:
        return None
    return candidates[0]


def select_export_sources(
    *,
    archive: Dict[str, Dict[str, str]],
    preferred_sources: List[str],
    entry_source: Optional[str] = None,
    is_test_source: Callable[[str], bool],
) -> List[str]:
    """Select source buckets needed by an executable export.

    Executable projects may legitimately keep `main` in a source named `test`
    (for example a benchmark's `src/test.c`). That entry bucket must be exported
    even if the generic test-source classifier would otherwise exclude it.
    """
    selected = []
    seen = set()

    for name in preferred_sources or []:
        if name in archive and not is_test_source(name) and name not in seen:
            selected.append(name)
            seen.add(name)

    if entry_source and entry_source in archive and entry_source not in seen:
        selected.append(entry_source)
        seen.add(entry_source)

    for name in sorted((archive or {}).keys()):
        if name in seen or is_test_source(name):
            continue
        selected.append(name)
        seen.add(name)
    return selected
