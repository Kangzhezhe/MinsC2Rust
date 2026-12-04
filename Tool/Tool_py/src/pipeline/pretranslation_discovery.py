"""Project discovery and semantic guidance prepared before function translation."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .function_identity import function_ref_name
from .project_discovery import (
    discover_project_assets,
    discover_project_with_cc_mini,
    load_cached_project_discovery,
    prepare_discovery_workspace,
)
from .translation_context import (
    apply_dependency_validation_result,
    build_translation_function_inventory,
    discover_translation_context_with_cc_mini,
    fingerprint_translation_function_inventory,
    load_cached_translation_context,
    source_functions_from_inventory,
    validate_translation_dependencies,
    write_translation_context,
)


class PretranslationDiscoveryError(RuntimeError):
    """Raised when the configured delivery boundary cannot be identified."""


@dataclass(frozen=True)
class PretranslationDiscoveryResult:
    status: str
    message: str
    project_discovery: dict[str, Any] | None
    translation_context: dict[str, Any] | None
    project_inventory: dict[str, Any]
    function_inventory: dict[str, Any]
    entry_source: str
    discovery_root: str
    workspace_root: str

    @property
    def can_translate(self) -> bool:
        return self.status != "blocked"


def fingerprint_target_manifest(manifest: Mapping[str, Any] | None) -> str:
    encoded = json.dumps(
        dict(manifest or {}),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def resolve_executable_entry_source(
    function_inventory: Mapping[str, Any],
    *,
    delivery_sources: Iterable[str],
) -> str:
    allowed = {str(source) for source in delivery_sources if str(source)}
    candidates: list[str] = []
    for module in function_inventory.get("modules") or []:
        if not isinstance(module, Mapping):
            continue
        source = str(module.get("source", "") or "")
        if not source or source not in allowed:
            continue
        if any(
            function_ref_name(function) == "main"
            for function in module.get("functions") or []
        ):
            candidates.append(source)
    candidates = sorted(set(candidates))
    if len(candidates) != 1:
        rendered = ", ".join(candidates) if candidates else "none"
        raise PretranslationDiscoveryError(
            "executable preflight requires exactly one C main in the selected "
            f"delivery target; found {len(candidates)}: {rendered}"
        )
    return candidates[0]


def discover_before_translation(
    *,
    agent_factory: Callable[[str], Any],
    data_manager,
    funcs_childs,
    project_kind: str,
    project_root: os.PathLike[str] | str,
    source_root: os.PathLike[str] | str,
    discovery_root: os.PathLike[str] | str,
    target_manifest: Mapping[str, Any] | None,
    delivery_sources: Iterable[str],
    allowed_capability_profiles: Iterable[str] = ("loopback",),
    max_repair_attempts: int = 5,
    allow_dependency_install: bool = True,
    dependency_verifier=None,
    logger=None,
    host_acceptance_evidence: Mapping[str, Any] | None = None,
) -> PretranslationDiscoveryResult:
    """Run or reuse C discovery and bind its guidance to the function index."""

    kind = str(project_kind or "library").strip().lower()
    if kind not in {"library", "executable"}:
        raise PretranslationDiscoveryError(
            f"unsupported configured project_kind: {kind or '<empty>'}"
        )
    project = Path(project_root).resolve(strict=False)
    source = Path(source_root).resolve(strict=False)
    root = Path(discovery_root).resolve(strict=False)
    root.mkdir(parents=True, exist_ok=True)
    workspace = root / "workspace"
    target = dict(target_manifest or {})
    target_fingerprint = fingerprint_target_manifest(target)

    function_inventory = build_translation_function_inventory(
        data_manager,
        funcs_childs,
    )
    function_fingerprint = fingerprint_translation_function_inventory(
        function_inventory
    )
    source_functions = source_functions_from_inventory(function_inventory)
    entry_source = (
        resolve_executable_entry_source(
            function_inventory,
            delivery_sources=delivery_sources,
        )
        if kind == "executable"
        else ""
    )
    project_inventory = discover_project_assets(
        project,
        source_root=source,
        target_manifest=target,
    )
    inventory_fingerprint = str(
        project_inventory.get("fingerprint", "") or ""
    )
    capability_profiles = {
        str(profile).strip()
        for profile in allowed_capability_profiles
        if str(profile).strip()
    }

    project_discovery, project_error = load_cached_project_discovery(
        root,
        inventory_fingerprint=inventory_fingerprint,
        allowed_capability_profiles=capability_profiles,
        acceptance_entry_source=entry_source,
        configured_project_kind=kind,
        host_acceptance_evidence=host_acceptance_evidence,
    )
    if project_discovery is not None and not workspace.is_dir():
        project_discovery = None
        project_error = "cached discovery workspace is missing"
    agent = None
    if project_discovery is None:
        try:
            workspace = prepare_discovery_workspace(project, root)
            agent = agent_factory(str(workspace))
            _log(
                logger,
                "info",
                "[PRETRANSLATION-PROJECT-DISCOVERY-REQ] "
                f"project_root={project} files={int(project_inventory.get('file_count', 0) or 0)}",
            )
            project_discovery, project_error = discover_project_with_cc_mini(
                agent,
                project_root=project,
                source_root=source,
                workspace_root=workspace,
                discovery_root=root,
                inventory=project_inventory,
                max_repair_attempts=max_repair_attempts,
                allow_dependency_install=allow_dependency_install,
                allowed_capability_profiles=capability_profiles,
                acceptance_entry_source=entry_source,
                configured_project_kind=kind,
                host_acceptance_evidence=host_acceptance_evidence,
            )
        except Exception as exc:
            project_discovery = None
            project_error = f"{type(exc).__name__}: {exc}"
    else:
        _log(
            logger,
            "info",
            "[PRETRANSLATION-PROJECT-DISCOVERY-CACHE-HIT] "
            f"fingerprint={inventory_fingerprint}",
        )

    if project_discovery is None:
        return _finish(
            root=root,
            workspace=workspace,
            status="blocked",
            message="project discovery failed: " + str(project_error or "unknown error"),
            project_discovery=None,
            translation_context=None,
            project_inventory=project_inventory,
            function_inventory=function_inventory,
            entry_source=entry_source,
        )

    context_path = root / "translation_context" / "translation_context.json"
    translation_context, context_error = load_cached_translation_context(
        context_path,
        project_kind=kind,
        source_functions=source_functions,
        discovery_fingerprint=str(
            project_discovery.get("inventory_fingerprint", "") or ""
        ),
        function_index_fingerprint=function_fingerprint,
        target_manifest_fingerprint=target_fingerprint,
    )
    stale_translation_context = None
    if translation_context is not None and dependency_verifier is not None:
        cached_validation = probe_pretranslation_dependencies(
            translation_context,
            verifier=dependency_verifier,
        )
        if cached_validation.get("ok") is not True:
            stale_translation_context = translation_context
            translation_context = None
            context_error = str(
                cached_validation.get("message", "")
                or "cached Cargo dependency/API validation failed"
            )
    if translation_context is None:
        try:
            if agent is None:
                agent = agent_factory(str(workspace))
            _log(
                logger,
                "info",
                "[PRETRANSLATION-CONTEXT-REQ] "
                f"project_kind={kind} function_fingerprint={function_fingerprint}",
            )
            translation_context, context_error = discover_translation_context_with_cc_mini(
                agent,
                workspace_root=workspace,
                context_root=root / "translation_context",
                project_discovery=project_discovery,
                function_inventory=function_inventory,
                project_kind=kind,
                target_manifest_fingerprint=target_fingerprint,
                max_repair_attempts=max_repair_attempts,
                candidate_validator=(
                    lambda context: probe_pretranslation_dependencies(
                        context,
                        verifier=dependency_verifier,
                    )
                    if dependency_verifier is not None
                    else None
                ),
                initial_candidate=stale_translation_context,
                initial_validation_error=context_error,
            )
        except Exception as exc:
            translation_context = None
            context_error = f"{type(exc).__name__}: {exc}"
    else:
        _log(
            logger,
            "info",
            "[PRETRANSLATION-CONTEXT-CACHE-HIT] "
            f"function_fingerprint={function_fingerprint}",
        )

    if translation_context is None:
        return _finish(
            root=root,
            workspace=workspace,
            status="blocked",
            message="translation context discovery failed: "
            + str(context_error or "unknown error"),
            project_discovery=project_discovery,
            translation_context=None,
            project_inventory=project_inventory,
            function_inventory=function_inventory,
            entry_source=entry_source,
        )

    gate = translation_context.get("gate") or {}
    gate_status = str(gate.get("status", "") or "")
    project_status = str(project_discovery.get("status", "") or "")
    if gate_status == "blocked":
        status = "blocked"
        message = "core dependency migration is blocked"
    elif gate_status == "partial" or project_status in {"partial", "blocked"}:
        status = "partial"
        message = (
            "pre-translation discovery is partial; available evidence remains "
            "usable for translation"
        )
    else:
        status = "pass"
        message = "pre-translation discovery passed"
    return _finish(
        root=root,
        workspace=workspace,
        status=status,
        message=message,
        project_discovery=project_discovery,
        translation_context=translation_context,
        project_inventory=project_inventory,
        function_inventory=function_inventory,
        entry_source=entry_source,
    )


def probe_pretranslation_dependencies(
    context: Mapping[str, Any],
    *,
    verifier,
) -> dict[str, Any]:
    """Validate a context candidate without committing verifier manifest state."""

    previous_manifest = copy.deepcopy(
        getattr(verifier, "manifest_sections", {}) or {}
    )
    try:
        return validate_translation_dependencies(context, verifier=verifier)
    finally:
        if hasattr(verifier, "manifest_sections"):
            verifier.manifest_sections = previous_manifest


def finalize_pretranslation_dependencies(
    result: PretranslationDiscoveryResult,
    *,
    verifier,
    commit_manifest: Callable[[dict[str, Any]], Any],
) -> PretranslationDiscoveryResult:
    """Probe and atomically commit dependencies selected by discovery."""

    context = result.translation_context
    if not isinstance(context, dict):
        return result
    previous_manifest = copy.deepcopy(
        getattr(verifier, "manifest_sections", {}) or {}
    )
    validation = validate_translation_dependencies(context, verifier=verifier)
    if validation.get("ok") is True and validation.get("added_dependencies"):
        commit = commit_manifest(dict(validation.get("manifest_sections") or {}))
        if not bool(getattr(commit, "ok", False)):
            if hasattr(verifier, "manifest_sections"):
                verifier.manifest_sections = previous_manifest
            validation = dict(validation)
            validation["ok"] = False
            validation["message"] = (
                "validated Cargo dependencies could not be committed: "
                + str(getattr(commit, "message", "unknown revision error") or "")
            )
    updated = apply_dependency_validation_result(
        context,
        validation,
    )
    context_path = (
        Path(result.discovery_root)
        / "translation_context"
        / "translation_context.json"
    )
    write_translation_context(context_path, updated)

    gate_status = str((updated.get("gate") or {}).get("status", "") or "")
    project_status = str(
        (result.project_discovery or {}).get("status", "") or ""
    )
    if gate_status == "blocked":
        status = "blocked"
        message = "core dependency migration is blocked"
    elif gate_status == "partial" or project_status in {"partial", "blocked"}:
        status = "partial"
        message = (
            "pre-translation discovery is partial; available evidence remains "
            "usable for translation"
        )
    else:
        status = "pass"
        message = "pre-translation discovery and dependency validation passed"
    return _finish(
        root=Path(result.discovery_root),
        workspace=Path(result.workspace_root),
        status=status,
        message=message,
        project_discovery=result.project_discovery,
        translation_context=updated,
        project_inventory=result.project_inventory,
        function_inventory=result.function_inventory,
        entry_source=result.entry_source,
    )


def _finish(
    *,
    root: Path,
    workspace: Path,
    status: str,
    message: str,
    project_discovery: dict[str, Any] | None,
    translation_context: dict[str, Any] | None,
    project_inventory: dict[str, Any],
    function_inventory: dict[str, Any],
    entry_source: str,
) -> PretranslationDiscoveryResult:
    result = PretranslationDiscoveryResult(
        status=status,
        message=message,
        project_discovery=project_discovery,
        translation_context=translation_context,
        project_inventory=project_inventory,
        function_inventory=function_inventory,
        entry_source=entry_source,
        discovery_root=str(root),
        workspace_root=str(workspace),
    )
    report = {
        "schema_version": 1,
        "status": status,
        "message": message,
        "project_discovery_status": str(
            (project_discovery or {}).get("status", "not_run") or "not_run"
        ),
        "translation_context_status": str(
            (translation_context or {}).get("status", "not_run") or "not_run"
        ),
        "gate": dict((translation_context or {}).get("gate") or {}),
        "entry_source": entry_source,
        "project_inventory_fingerprint": str(
            project_inventory.get("fingerprint", "") or ""
        ),
        "function_inventory_fingerprint": (
            fingerprint_translation_function_inventory(function_inventory)
        ),
        "discovery_root": str(root),
        "workspace_root": str(workspace),
    }
    _atomic_write_json(root / "pretranslation_report.json", report)
    return result


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=str(path.parent),
        prefix=path.name + ".",
        suffix=".tmp",
        delete=False,
    ) as handle:
        json.dump(dict(payload), handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        temporary = Path(handle.name)
    os.replace(temporary, path)


def _log(logger, level: str, message: str) -> None:
    method = getattr(logger, level, None)
    if callable(method):
        method(message)
