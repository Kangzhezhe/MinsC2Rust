"""Deterministic discovery of TRACTOR corpus cases."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import subprocess
from typing import Iterable, Sequence


VISIBILITY_ROOTS = ("Public-Tests", "Hidden-Tests", "Backup-Tests")


def _is_bundle_name(name: str) -> bool:
    if len(name) < 4 or name[0] not in {"B", "P"}:
        return False
    prefix, separator, _ = name.partition("_")
    return bool(separator and len(prefix) > 1 and prefix[1:].isdigit())


def _source_identity(path: Path) -> str:
    resolved = path.resolve(strict=False)
    return "sha256:" + hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TractorCase:
    corpus_root: Path
    case_root: Path
    visibility: str
    suite: str
    name: str
    kind: str
    source_identity: str

    @property
    def relative_name(self) -> str:
        return self.case_root.relative_to(self.corpus_root).as_posix()

    @property
    def test_case_dir(self) -> Path:
        return self.case_root / "test_case"

    @property
    def test_vectors_dir(self) -> Path:
        return self.case_root / "test_vectors"

    @property
    def runner_dir(self) -> Path | None:
        candidate = self.case_root / "runner"
        return candidate if candidate.is_dir() else None

    @property
    def vector_files(self) -> tuple[Path, ...]:
        return tuple(sorted(self.test_vectors_dir.glob("*.json")))

    @property
    def vector_count(self) -> int:
        return len(self.vector_files)

    def to_manifest(self) -> dict:
        return {
            "relative_name": self.relative_name,
            "visibility": self.visibility,
            "suite": self.suite,
            "name": self.name,
            "kind": self.kind,
            "source_identity": self.source_identity,
            "vector_count": self.vector_count,
            "case_root": str(self.case_root),
            "test_case_dir": str(self.test_case_dir.resolve(strict=False)),
        }


def discover_cases(
    corpus_root: str | Path,
    *,
    visibilities: Sequence[str] = VISIBILITY_ROOTS,
) -> list[TractorCase]:
    root = Path(corpus_root).expanduser().resolve(strict=False)
    if not root.is_dir():
        raise FileNotFoundError(f"TRACTOR corpus root not found: {root}")
    requested = {str(value) for value in visibilities}
    unknown = requested.difference(VISIBILITY_ROOTS)
    if unknown:
        raise ValueError(f"unknown TRACTOR visibility roots: {sorted(unknown)}")

    cases: list[TractorCase] = []
    for visibility in VISIBILITY_ROOTS:
        if visibility not in requested:
            continue
        visibility_root = root / visibility
        if not visibility_root.is_dir():
            continue
        for suite_root in sorted(visibility_root.iterdir(), key=lambda path: path.name):
            if not suite_root.is_dir() or not _is_bundle_name(suite_root.name):
                continue
            for case_root in sorted(suite_root.iterdir(), key=lambda path: path.name):
                if not case_root.is_dir():
                    continue
                test_case = case_root / "test_case"
                test_vectors = case_root / "test_vectors"
                if not test_case.is_dir() or not test_vectors.is_dir():
                    continue
                name = case_root.name
                cases.append(
                    TractorCase(
                        corpus_root=root,
                        case_root=case_root,
                        visibility=visibility,
                        suite=suite_root.name,
                        name=name,
                        kind="library" if name.endswith("_lib") else "executable",
                        source_identity=_source_identity(test_case),
                    )
                )
    return sorted(cases, key=lambda case: case.relative_name)


def select_cases(
    cases: Iterable[TractorCase],
    *,
    suites: Sequence[str] = (),
    case_names: Sequence[str] = (),
) -> list[TractorCase]:
    suite_filter = {str(value) for value in suites if str(value)}
    case_filter = {str(value) for value in case_names if str(value)}
    selected = []
    for case in cases:
        if suite_filter and case.suite not in suite_filter:
            continue
        if case_filter and case.name not in case_filter and case.relative_name not in case_filter:
            continue
        selected.append(case)
    return selected


def corpus_revision(corpus_root: str | Path) -> str:
    root = Path(corpus_root).expanduser().resolve(strict=False)
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            check=True,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
        )
        revision = result.stdout.strip()
        if revision:
            return revision
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"
