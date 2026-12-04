"""Deterministic project-level mapping from source IDs to Rust module names."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from typing import Iterable


RUST_RESERVED_IDENTIFIERS = frozenset(
    {
        "Self",
        "abstract",
        "as",
        "async",
        "await",
        "become",
        "box",
        "break",
        "const",
        "continue",
        "crate",
        "do",
        "dyn",
        "else",
        "enum",
        "extern",
        "false",
        "final",
        "fn",
        "for",
        "gen",
        "if",
        "impl",
        "in",
        "let",
        "loop",
        "macro",
        "match",
        "mod",
        "move",
        "mut",
        "override",
        "priv",
        "pub",
        "ref",
        "return",
        "self",
        "static",
        "struct",
        "super",
        "trait",
        "true",
        "try",
        "type",
        "typeof",
        "union",
        "unsafe",
        "unsized",
        "use",
        "virtual",
        "where",
        "while",
        "yield",
    }
)


def normalize_rust_module_name(source_name: object) -> str:
    """Return a valid deterministic Rust identifier for one source ID."""
    normalized = "".join(
        character if character.isalnum() or character == "_" else "_"
        for character in str(source_name or "")
    )
    if not normalized:
        normalized = "module"
    if normalized[0].isdigit() or normalized in RUST_RESERVED_IDENTIFIERS:
        normalized = f"m_{normalized}"
    return normalized


def rust_module_source_filename(
    module_name: object,
    *,
    path_aliased_module: object = "main",
) -> str:
    """Return the physical Cargo source filename for a logical module.

    Generated projects reserve ``main.rs`` for a binary entry point and
    ``lib.rs`` for the Cargo crate root.  Conflicting translated modules are
    emitted under ``c_``-prefixed filenames and connected with ``#[path = ...]``.
    Sandbox producers and consumers must use this same mapping.
    """
    module = str(module_name or "").strip()
    aliased_module = str(path_aliased_module or "").strip()
    if aliased_module and module == aliased_module:
        return "c_main.rs"
    if module == "lib":
        return "c_lib.rs"
    return f"{module}.rs"


class RustModuleNameRegistry:
    """Resolve module names consistently and disambiguate project collisions."""

    def __init__(self, source_names: Iterable[object] = ()) -> None:
        sources = sorted(
            {
                str(source).strip()
                for source in source_names
                if str(source or "").strip() and str(source).strip() != "Cargo.toml"
            }
        )
        grouped = defaultdict(list)
        for source in sources:
            grouped[normalize_rust_module_name(source)].append(source)

        self._source_to_module = {}
        for base_name, group in sorted(grouped.items()):
            if len(group) == 1:
                self._source_to_module[group[0]] = base_name
                continue
            for source in group:
                suffix = hashlib.sha256(source.encode("utf-8", errors="ignore")).hexdigest()[:8]
                self._source_to_module[source] = f"{base_name}__{suffix}"
        self._module_to_source = {
            module_name: source
            for source, module_name in self._source_to_module.items()
        }

    def module_for_source(self, source_name: object) -> str:
        source = str(source_name or "").strip()
        if source in self._source_to_module:
            return self._source_to_module[source]
        base_name = normalize_rust_module_name(source)
        existing_source = self._module_to_source.get(base_name)
        if existing_source is None or existing_source == source:
            return base_name
        suffix = hashlib.sha256(source.encode("utf-8", errors="ignore")).hexdigest()[:8]
        return f"{base_name}__{suffix}"

    def source_for_module(self, module_name: object) -> str:
        return self._module_to_source.get(str(module_name or "").strip(), "")

    def import_path_for_source(self, source_name: object) -> str:
        return f"crate::{self.module_for_source(source_name)}"

    def as_dict(self) -> dict[str, str]:
        return dict(self._source_to_module)
