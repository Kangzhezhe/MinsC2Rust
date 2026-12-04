"""Authoritative Rust module source revisions for translation checkpoints."""

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from threading import RLock
from typing import Dict, Optional

from utils import build_rust_ast_inventory


def _revision_id(
    module_sources: Dict[str, str],
    manifest_sections: Optional[Dict[str, object]] = None,
) -> str:
    payload = json.dumps(
        {
            "modules": module_sources,
            "manifest_sections": manifest_sections or {},
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8", errors="ignore")).hexdigest()


@dataclass(frozen=True)
class ModuleRevision:
    number: int
    revision_id: str
    parent_revision_id: str
    verified: bool
    origin: str


@dataclass(frozen=True)
class ModuleCommitResult:
    ok: bool
    message: str
    revision: ModuleRevision


class ModuleSourceRepository:
    """Store complete Rust modules while exposing derived checkpoint metadata."""

    def __init__(
        self,
        module_sources: Optional[Dict[str, str]] = None,
        metadata: Optional[Dict[str, object]] = None,
        manifest_sections: Optional[Dict[str, object]] = None,
    ) -> None:
        self._module_sources = dict(module_sources or {})
        self._lock = RLock()
        self._manifest_sections = dict(manifest_sections or {})
        raw_metadata = dict(metadata or {})
        revision_id = str(raw_metadata.get("revision_id", "") or "")
        if self._module_sources and not revision_id:
            revision_id = _revision_id(self._module_sources, self._manifest_sections)
        self._revision = ModuleRevision(
            number=int(raw_metadata.get("revision", 0) or 0),
            revision_id=revision_id,
            parent_revision_id=str(raw_metadata.get("parent_revision_id", "") or ""),
            verified=bool(raw_metadata.get("verified", False)),
            origin=str(raw_metadata.get("origin", "") or ""),
        )

    def initialize_from_rendered(
        self,
        module_sources: Dict[str, str],
        *,
        origin: str = "legacy_checkpoint",
    ) -> ModuleRevision:
        if self._module_sources:
            return self._revision
        self._module_sources = dict(module_sources)
        self._revision = ModuleRevision(
            number=1,
            revision_id=_revision_id(self._module_sources, self._manifest_sections),
            parent_revision_id="",
            verified=False,
            origin=origin,
        )
        return self._revision

    def snapshot(self) -> Dict[str, str]:
        return dict(self._module_sources)

    def commit_candidate(
        self,
        module_sources: Dict[str, str],
        *,
        accepted_sources: Optional[Dict[str, str]] = None,
        expected_parent_revision_id: Optional[str] = None,
        allowed_function_replacements: Optional[Dict[str, int]] = None,
        allowed_item_deletions: Optional[Dict[str, list]] = None,
        allow_private_use_binding_deletions: bool = False,
        allow_function_identity_deletions: bool = False,
        manifest_sections: Optional[Dict[str, object]] = None,
        origin: str,
        verified: bool = True,
    ) -> ModuleCommitResult:
        with self._lock:
            return self._commit_candidate_locked(
                module_sources,
                accepted_sources=accepted_sources,
                expected_parent_revision_id=expected_parent_revision_id,
                allowed_function_replacements=allowed_function_replacements,
                allowed_item_deletions=allowed_item_deletions,
                allow_private_use_binding_deletions=allow_private_use_binding_deletions,
                allow_function_identity_deletions=allow_function_identity_deletions,
                manifest_sections=manifest_sections,
                origin=origin,
                verified=verified,
            )

    def _commit_candidate_locked(
        self,
        module_sources: Dict[str, str],
        *,
        accepted_sources: Optional[Dict[str, str]] = None,
        expected_parent_revision_id: Optional[str] = None,
        allowed_function_replacements: Optional[Dict[str, int]] = None,
        allowed_item_deletions: Optional[Dict[str, list]] = None,
        allow_private_use_binding_deletions: bool = False,
        allow_function_identity_deletions: bool = False,
        manifest_sections: Optional[Dict[str, object]] = None,
        origin: str,
        verified: bool = True,
    ) -> ModuleCommitResult:
        if (
            expected_parent_revision_id is not None
            and expected_parent_revision_id != self._revision.revision_id
        ):
            return ModuleCommitResult(
                ok=False,
                message=(
                    "stale module revision: expected parent "
                    f"{expected_parent_revision_id or '<empty>'}, current "
                    f"{self._revision.revision_id or '<empty>'}"
                ),
                revision=self._revision,
            )

        candidate = dict(self._module_sources)
        candidate.update(module_sources)
        # A full module accepted by the verifier/repair agent is the committed
        # value, not a witness used to validate a lossy function-bucket render.
        # This keeps the verified file and manifest in one atomic revision.
        for source_name, accepted_text in (accepted_sources or {}).items():
            if not isinstance(accepted_text, str):
                return ModuleCommitResult(
                    ok=False,
                    message=f"accepted module is not text: {source_name}",
                    revision=self._revision,
                )
            candidate[source_name] = accepted_text

        explicit_sources = set((accepted_sources or {}).keys())
        replacement_limits = allowed_function_replacements or {}
        for source_name, previous_text in self._module_sources.items():
            candidate_text = candidate.get(source_name, previous_text)
            if candidate_text == previous_text:
                continue
            if source_name in explicit_sources:
                previous_inventory = build_rust_ast_inventory(previous_text)
                candidate_inventory = build_rust_ast_inventory(candidate_text)
                if previous_inventory is None or candidate_inventory is None:
                    return ModuleCommitResult(
                        ok=False,
                        message=f"cannot verify accepted function persistence: {source_name}",
                        revision=self._revision,
                    )
                previous_functions = Counter(
                    (item.item_type, item.scope, item.name)
                    for item in previous_inventory
                    if item.item_type == "Function"
                )
                candidate_functions = Counter(
                    (item.item_type, item.scope, item.name)
                    for item in candidate_inventory
                    if item.item_type == "Function"
                )
                removed_functions = list(
                    (previous_functions - candidate_functions).elements()
                )
                if removed_functions and not allow_function_identity_deletions:
                    _, scope, name = removed_functions[0]
                    scoped_name = f"{scope}::{name}" if scope else name
                    return ModuleCommitResult(
                        ok=False,
                        message=(
                            f"implicit AST function deletion in accepted module "
                            f"{source_name}: Function {scoped_name}; preserve the identity "
                            "or commit a retirement placeholder"
                        ),
                        revision=self._revision,
                    )
                continue
            previous_inventory = build_rust_ast_inventory(previous_text)
            candidate_inventory = build_rust_ast_inventory(candidate_text)
            if previous_inventory is None or candidate_inventory is None:
                return ModuleCommitResult(
                    ok=False,
                    message=f"cannot verify AST item persistence: {source_name}",
                    revision=self._revision,
                )

            def identity(item):
                return (item.item_type, item.scope, item.name)

            def persistence_items(inventory):
                """Match the archive's exact-duplicate normalization for macros.

                Macro invocations are preserved as AST items, but the archive
                splitter intentionally collapses byte-identical duplicate
                invocations. Compare the same normalized identity here; otherwise
                two identical `thread_local! { ... }` items become a false implicit
                deletion during a function-only commit. Distinct macro bodies are
                retained and remain protected by this check.
                """
                seen_macros = set()
                normalized = []
                for item in inventory:
                    if item.item_type in {"Use", "UseBinding"}:
                        continue
                    if item.item_type == "Macro":
                        macro_identity = (
                            item.item_type,
                            item.scope,
                            item.name,
                            item.canonical,
                        )
                        if macro_identity in seen_macros:
                            continue
                        seen_macros.add(macro_identity)
                    normalized.append(item)
                return normalized

            previous_counts = Counter(
                identity(item) for item in persistence_items(previous_inventory)
            )
            candidate_counts = Counter(
                identity(item) for item in persistence_items(candidate_inventory)
            )
            removed = list((previous_counts - candidate_counts).elements())
            previous_use_bindings = {
                identity(item)
                for item in previous_inventory
                if item.item_type == "UseBinding"
            }
            candidate_use_bindings = {
                identity(item)
                for item in candidate_inventory
                if item.item_type == "UseBinding"
            }
            removed.extend(sorted(previous_use_bindings - candidate_use_bindings))
            if not removed:
                continue

            removed_functions = [item for item in removed if item[0] == "Function"]
            removed_other = [item for item in removed if item[0] != "Function"]
            if allow_function_identity_deletions:
                removed_functions = []
            if allow_private_use_binding_deletions:
                removed_other = [
                    item
                    for item in removed_other
                    if not _is_private_use_binding_identity(item)
                ]
            authorization_records = [
                record
                for record in (allowed_item_deletions or {}).get(source_name, [])
                if isinstance(record, dict)
            ]
            authorization_counts = Counter(
                (
                    str(record.get("item_type", "") or ""),
                    str(record.get("scope", "") or ""),
                    str(record.get("name", "") or ""),
                    str(record.get("canonical_hash", "") or ""),
                )
                for record in authorization_records
            )
            authorization_roots = []
            for record in authorization_records:
                record_scope = str(record.get("scope", "") or "")
                record_name = str(record.get("name", "") or "")
                root_scope = (
                    f"{record_scope}::{record_name}"
                    if record_scope
                    else record_name
                )
                if root_scope:
                    authorization_roots.append(root_scope)

            def canonical_identity(item):
                payload = f"{item.item_type}:{item.canonical}"
                canonical_hash = hashlib.sha256(
                    payload.encode("utf-8", errors="ignore")
                ).hexdigest()
                return (item.item_type, item.scope, item.name, canonical_hash)

            removed_canonical = Counter(
                canonical_identity(item)
                for item in previous_inventory
                if item.item_type != "Use"
            )
            removed_canonical.subtract(
                Counter(
                    canonical_identity(item)
                    for item in candidate_inventory
                    if item.item_type != "Use"
                )
            )
            removed_canonical = Counter(
                {key: count for key, count in removed_canonical.items() if count > 0}
            )
            unauthorized_other = []
            for removed_identity in removed_other:
                removed_scope = removed_identity[1]
                covered_by_deleted_subtree = any(
                    removed_scope == root_scope
                    or removed_scope.startswith(root_scope + "::")
                    for root_scope in authorization_roots
                )
                if covered_by_deleted_subtree:
                    continue
                authorized_key = next(
                    (
                        key
                        for key, count in removed_canonical.items()
                        if count > 0
                        and key[:3] == removed_identity
                        and authorization_counts.get(key, 0) > 0
                    ),
                    None,
                )
                if authorized_key is None:
                    unauthorized_other.append(removed_identity)
                    continue
                removed_canonical[authorized_key] -= 1
                authorization_counts[authorized_key] -= 1
            removed_other = unauthorized_other
            added_functions = sum(
                count
                for item, count in (candidate_counts - previous_counts).items()
                if item[0] == "Function"
            )
            replacement_limit = max(0, int(replacement_limits.get(source_name, 0) or 0))
            function_replacements_ok = (
                not removed_other
                and len(removed_functions) <= replacement_limit
                and added_functions >= len(removed_functions)
            )
            if function_replacements_ok:
                continue

            item_type, scope, name = (removed_other or removed_functions)[0]
            scoped_name = f"{scope}::{name}" if scope else name
            return ModuleCommitResult(
                ok=False,
                message=(
                    f"implicit AST item deletion in {source_name}: "
                    f"{item_type} {scoped_name}"
                ),
                revision=self._revision,
            )

        previous_id = self._revision.revision_id
        self._module_sources = candidate
        if manifest_sections is not None:
            self._manifest_sections = dict(manifest_sections)
        self._revision = ModuleRevision(
            number=max(0, self._revision.number) + 1,
            revision_id=_revision_id(candidate, self._manifest_sections),
            parent_revision_id=previous_id,
            verified=verified,
            origin=origin,
        )
        return ModuleCommitResult(ok=True, message="module revision committed", revision=self._revision)

    def manifest_snapshot(self) -> Dict[str, object]:
        return dict(self._manifest_sections)

    def metadata(self) -> Dict[str, object]:
        return {
            "revision": self._revision.number,
            "revision_id": self._revision.revision_id,
            "parent_revision_id": self._revision.parent_revision_id,
            "verified": self._revision.verified,
            "origin": self._revision.origin,
        }


def _is_private_use_binding_identity(identity: tuple[str, str, str]) -> bool:
    item_type, _, encoded_name = identity
    if item_type != "UseBinding":
        return False
    fields = {}
    for component in encoded_name.split(";"):
        key, separator, value = component.partition("=")
        if separator:
            fields[key] = value
    return fields.get("vis") == ""
