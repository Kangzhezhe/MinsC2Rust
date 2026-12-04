"""Materialize Tool_py output in the layout expected by TRACTOR's Rust runner."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import shutil
from typing import Any

import toml

from .corpus import TractorCase
from .runner_contract import read_runner_contract


class TractorArtifactError(RuntimeError):
    pass


@dataclass(frozen=True)
class MaterializedArtifact:
    case: TractorCase
    overlay_root: Path
    case_root: Path
    translated_rust: Path
    fingerprint: str


def _reset_overlay_case(case_root: Path, overlay_root: Path) -> None:
    try:
        case_root.resolve(strict=False).relative_to(overlay_root.resolve(strict=False))
    except ValueError as exc:
        raise TractorArtifactError(f"overlay case escapes overlay root: {case_root}") from exc
    if case_root.exists():
        shutil.rmtree(case_root)
    case_root.mkdir(parents=True)


def _copy_or_link(source: Path, destination: Path) -> None:
    if destination.exists() or destination.is_symlink():
        if destination.is_dir() and not destination.is_symlink():
            shutil.rmtree(destination)
        else:
            destination.unlink()
    try:
        destination.symlink_to(source.resolve(), target_is_directory=source.is_dir())
    except OSError:
        if source.is_dir():
            shutil.copytree(source, destination)
        else:
            shutil.copy2(source, destination)


def _materialize_driver(project: Path, cargo: dict[str, Any]) -> None:
    bins = list(cargo.get("bin", []))
    if any(isinstance(item, dict) and item.get("name") == "driver" for item in bins):
        return
    source_path: Path | None = None
    for item in bins:
        if not isinstance(item, dict):
            continue
        raw_path = str(item.get("path", "") or "")
        candidate = project / raw_path if raw_path else None
        if candidate is not None and candidate.is_file():
            source_path = candidate
            break
    if source_path is None and (project / "src/main.rs").is_file():
        source_path = project / "src/main.rs"
    if source_path is None:
        raise TractorArtifactError("executable verify_project has no Cargo binary source")
    driver_path = project / "src/bin/driver.rs"
    driver_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_path, driver_path)
    bins.append({"name": "driver", "path": "src/bin/driver.rs"})
    cargo["bin"] = bins


def _materialize_cdylib(library_name: str, cargo: dict[str, Any]) -> None:
    library = dict(cargo.get("lib", {}))
    library.setdefault("path", "src/lib.rs")
    library["name"] = library_name.replace("-", "_")
    library["crate-type"] = ["cdylib"]
    cargo["lib"] = library


def _materialize_evaluation_workspace(corpus_root: Path, overlay_root: Path) -> None:
    source = corpus_root / "Cargo.toml"
    if not source.is_file():
        return
    destination = overlay_root / "Cargo.toml"
    if destination.is_symlink():
        destination.unlink()
    shutil.copy2(source, destination)


def _fingerprint_tree(root: Path) -> str:
    digest = hashlib.sha256()
    ignored = {"target", ".git"}
    for path in sorted(root.rglob("*"), key=lambda value: value.as_posix()):
        if not path.is_file() or any(part in ignored for part in path.relative_to(root).parts):
            continue
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return "sha256:" + digest.hexdigest()


def materialize_artifact(
    case: TractorCase,
    verify_project: str | Path,
    overlay_root: str | Path,
) -> MaterializedArtifact:
    source_project = Path(verify_project).expanduser().resolve(strict=False)
    if not (source_project / "Cargo.toml").is_file():
        raise TractorArtifactError(f"verify project is missing Cargo.toml: {source_project}")
    overlay = Path(overlay_root).expanduser().resolve(strict=False)
    overlay.mkdir(parents=True, exist_ok=True)
    overlay_case = overlay / case.relative_name
    _reset_overlay_case(overlay_case, overlay)
    translated = overlay_case / "translated_rust"
    shutil.copytree(source_project, translated, ignore=shutil.ignore_patterns("target", ".git"))

    cargo_path = translated / "Cargo.toml"
    cargo = toml.loads(cargo_path.read_text(encoding="utf-8"))
    runner_contract = read_runner_contract(case)
    if case.kind == "executable":
        _materialize_driver(translated, cargo)
    else:
        _materialize_cdylib(runner_contract.library, cargo)
    cargo.setdefault("workspace", {})
    cargo_path.write_text(toml.dumps(cargo), encoding="utf-8")

    _copy_or_link(case.test_vectors_dir, overlay_case / "test_vectors")
    if case.runner_dir is not None:
        _copy_or_link(case.runner_dir, overlay_case / "runner")
    corpus_tools = case.corpus_root / "tools"
    if corpus_tools.is_dir() and not (overlay / "tools").exists():
        _copy_or_link(corpus_tools, overlay / "tools")
    _materialize_evaluation_workspace(case.corpus_root, overlay)

    fingerprint = _fingerprint_tree(translated)
    manifest = {
        "schema_version": 1,
        "case": case.to_manifest(),
        "source_verify_project": str(source_project),
        "translated_rust": str(translated),
        "fingerprint": fingerprint,
        "kind": case.kind,
        "runner_contract": runner_contract.to_manifest(),
        "note": (
            "library artifacts require the translated crate to export the original C ABI symbol; "
            "the adapter changes crate type but does not synthesize semantic wrappers"
            if case.kind == "library"
            else "executable Cargo target materialized as driver"
        ),
    }
    (overlay_case / "artifact_manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return MaterializedArtifact(case, overlay, overlay_case, translated, fingerprint)
