"""Rust translation archive assembly and rendering helpers.

In this project an "archive" is the persistent in-memory translation result:
`{source_name: {"extra": module_level_rust, function_name: rust_function}}`.
This module owns the code that merges new LLM output into that archive, keeps
module-level declarations/imports stable, and renders archive buckets as Rust
module text for verification/export.
"""

import copy
import hashlib
import json
import os
import re
import sys
from collections import Counter, defaultdict
from typing import Dict, List, Optional, Set, Tuple

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir)))

from utils import (
    build_rust_ast_inventory,
    dedupe_non_function_content,
    is_rust_snippet_brace_balanced,
    normalize_rust_module_name,
    split_rust_code_structural,
    split_rust_top_level_items_structural,
)
from pipeline.stats import record_ast_split_result
from pipeline.cargo_manifest_policy import CargoManifestPolicy
from pipeline.rust_module_renderer import RustModuleSourceRenderer
from pipeline.rust_module_names import RustModuleNameRegistry
from pipeline.module_repair import ModuleItemRepairProtocol, ModuleRepairContext
from pipeline.structured_translation import (
    StructuredTranslationContext,
    StructuredTranslationProtocol,
)
from pipeline.function_retirement import (
    build_retired_placeholder,
    extract_function_signature,
    is_function_retirable,
)
from pipeline.function_identity import (
    canonical_rust_identifier,
    rust_identifier_spelling,
    rust_identifiers_equal,
)


class RustArchiveBuilder:
    """Build and maintain Rust archive buckets for `TranslationPipeline`.

    The methods live on a behavior base because they need pipeline collaborators such as
    `data_manager`, `logger`, and response-parsing helpers. Keeping them in this
    focused module makes the archive contract explicit without changing the
    legacy checkpoint/result JSON shape.
    """

    def __init__(self, module_source_renderer=None):
        self.module_source_renderer = module_source_renderer
        self._staged_module_repair_deletions = {}
        self._structured_scope_drop_notes = []
        self._authoritative_module_sources: Dict[str, str] = {}
        self._authoritative_bucket_fingerprints: Dict[str, str] = {}

    def consume_structured_scope_drop_notes(self) -> List[str]:
        notes = list(self._structured_scope_drop_notes)
        self._structured_scope_drop_notes = []
        return notes

    def _manifest_sections_for_archive(
        self,
        archive: Dict[str, Dict[str, str]],
    ) -> Dict[str, object]:
        resolver = getattr(self, "_candidate_manifest_sections", None)
        if callable(resolver):
            sections = resolver(archive)
            if sections is not None:
                return copy.deepcopy(sections)
        snapshot = getattr(self, "_cargo_manifest_sections_snapshot", None)
        if callable(snapshot):
            sections = snapshot()
            if isinstance(sections, dict):
                return copy.deepcopy(sections)
        return {}

    def _forbidden_tokens_error_or_warning(
        self,
        code: str,
        *,
        enforce: bool,
        source_name: str,
        func_name: str,
        unit_ref: str = "",
    ) -> str:
        hits = self._find_forbidden_c_pointer_tokens(code)
        if not hits:
            return ""
        if enforce:
            return (
                "LLM 输出违反 safe Rust 约束，包含禁止项: "
                + ", ".join(hits)
            )
        location = f"{source_name}:{func_name}"
        if unit_ref:
            location += f" ref={unit_ref}"
        message = f"[UNSAFE-WARN] {location} tokens={','.join(hits)}"
        log_warning = getattr(self.logger, "warning", None)
        if callable(log_warning):
            log_warning(message)
        else:
            self.logger.info(message)
        return ""

    @staticmethod
    def _implicit_nested_ast_deletion_error(
        original_code: str,
        replacement_code: str,
    ) -> str:
        """Reject a replace that silently drops members of the replaced item.

        Replacing a trait, impl, inline module, or foreign block is not an
        authorization to delete its associated items. Explicit deletions must
        use a dedicated writable handle so a failed repair cannot erase API
        surface while preserving the top-level item's identity.
        """
        original_inventory = build_rust_ast_inventory(original_code or "")
        replacement_inventory = build_rust_ast_inventory(replacement_code or "")
        if original_inventory is None or replacement_inventory is None:
            return ""

        def nested_identities(inventory):
            return Counter(
                (item.item_type, item.scope, item.name)
                for item in inventory
                if item.scope
            )

        removed = list(
            (
                nested_identities(original_inventory)
                - nested_identities(replacement_inventory)
            ).elements()
        )
        if not removed:
            return ""
        labels = [
            f"{item_type} {scope}::{name}"
            for item_type, scope, name in sorted(removed)
        ]
        return (
            "structured replace would implicitly delete nested Rust AST item(s): "
            + ", ".join(labels)
        )

    @staticmethod
    def _archive_fingerprint(archive: Dict[str, Dict[str, str]]) -> str:
        payload = json.dumps(archive or {}, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8", errors="ignore")).hexdigest()

    @staticmethod
    def _bucket_fingerprint(bucket: Dict[str, str]) -> str:
        payload = json.dumps(bucket or {}, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8", errors="ignore")).hexdigest()

    def record_authoritative_module_sources(
        self,
        module_sources: Dict[str, str],
        archive: Dict[str, Dict[str, str]],
    ) -> None:
        """Bind exact verified files to their current scheduling buckets.

        Buckets remain a compatibility index. As soon as a bucket changes its
        fingerprint the exact source is no longer reused, so normal LLM edits
        still render from the changed index until the next verified commit.
        """
        for source_name, module_text in (module_sources or {}).items():
            if not isinstance(module_text, str):
                continue
            self._authoritative_module_sources[source_name] = module_text
            self._authoritative_bucket_fingerprints[source_name] = self._bucket_fingerprint(
                archive.get(source_name, {})
            )

    def authoritative_module_source(
        self,
        source_name: str,
        bucket: Dict[str, str],
    ) -> Optional[str]:
        expected = self._authoritative_bucket_fingerprints.get(source_name)
        if expected is None or expected != self._bucket_fingerprint(bucket):
            return None
        return self._authoritative_module_sources.get(source_name)

    def candidate_module_repair_deletions(
        self,
        archive: Dict[str, Dict[str, str]],
    ) -> Dict[str, List[dict]]:
        records = self._staged_module_repair_deletions.get(
            self._archive_fingerprint(archive),
            {},
        )
        return copy.deepcopy(records)

    def _stage_module_repair_deletions(
        self,
        archive: Dict[str, Dict[str, str]],
        records: Dict[str, List[dict]],
    ) -> None:
        if not records:
            return
        if len(self._staged_module_repair_deletions) > 2048:
            self._staged_module_repair_deletions.clear()
        self._staged_module_repair_deletions[
            self._archive_fingerprint(archive)
        ] = copy.deepcopy(records)

    def discard_module_repair_deletions(
        self,
        archive: Dict[str, Dict[str, str]],
    ) -> None:
        self._staged_module_repair_deletions.pop(
            self._archive_fingerprint(archive),
            None,
        )

    def _renderer(self):
        renderer = getattr(self, "module_source_renderer", None)
        if renderer is None:
            renderer = RustModuleSourceRenderer(self)
            self.module_source_renderer = renderer
        return renderer

    @staticmethod
    def _is_ident_char(ch: str) -> bool:
        return ch.isalnum() or ch == "_"

    @staticmethod
    def _iter_identifiers(text: str) -> List[str]:
        out: List[str] = []
        buf: List[str] = []
        for ch in text:
            if RustArchiveBuilder._is_ident_char(ch):
                buf.append(ch)
            elif buf:
                out.append("".join(buf))
                buf = []
        if buf:
            out.append("".join(buf))
        return out

    @staticmethod
    def _extract_function_name_from_decl_line(line: str) -> str:
        match = re.search(
            r"\bfn\s+((?:r#)?[A-Za-z_][A-Za-z0-9_]*)\b",
            line or "",
        )
        return match.group(1) if match else ""

    @staticmethod
    def _extract_rust_function_name_from_code(code: str) -> str:
        for raw_line in (code or "").splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith("//"):
                continue
            if RustArchiveBuilder._line_starts_with_fn_decl(stripped):
                return RustArchiveBuilder._extract_function_name_from_decl_line(stripped)
        return ""

    @staticmethod
    def _find_archive_alias_keys_by_rust_function_name(
        bucket: Dict[str, str],
        rust_fn_name: str,
        exclude_keys: Optional[Set[str]] = None,
    ) -> List[str]:
        if not rust_fn_name:
            return []
        exclude_keys = exclude_keys or set()
        alias_keys: List[str] = []
        for archive_key, code in (bucket or {}).items():
            if archive_key == "extra" or archive_key in exclude_keys:
                continue
            if not (code or "").strip():
                continue
            emitted_name = RustArchiveBuilder._extract_rust_function_name_from_code(code)
            if rust_identifiers_equal(archive_key, rust_fn_name) or rust_identifiers_equal(
                emitted_name,
                rust_fn_name,
            ):
                alias_keys.append(archive_key)
        return alias_keys

    @staticmethod
    def _has_cfg_outer_attr(code: str) -> bool:
        for raw_line in (code or "").splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("//"):
                continue
            if stripped.startswith("#[") and not stripped.startswith("#!["):
                if stripped.startswith("#[cfg") or stripped.startswith("#![cfg"):
                    return True
                continue
            break
        return False

    @staticmethod
    def _should_replace_same_rust_fn_alias(existing_code: str, incoming_code: str) -> bool:
        existing_cfg = RustArchiveBuilder._top_level_cfg_key(existing_code)
        incoming_cfg = RustArchiveBuilder._top_level_cfg_key(incoming_code)
        if existing_cfg and incoming_cfg and existing_cfg != incoming_cfg:
            return False
        return True

    @staticmethod
    def _top_level_cfg_key(code: str) -> str:
        items = split_rust_top_level_items_structural(code or "", tmp_dir=None)
        if items:
            return items[0].cfg_key

        cfg_attrs = []
        for raw_line in (code or "").splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            if stripped.startswith("#[cfg") and not stripped.startswith("#[cfg_attr"):
                cfg_attrs.append(RustArchiveBuilder._collapse_whitespace(stripped))
                continue
            if stripped.startswith("#[") or stripped.startswith("//"):
                continue
            break
        return "|".join(sorted(cfg_attrs))

    @staticmethod
    def _contains_identifier(text: str, ident: str) -> bool:
        for token in RustArchiveBuilder._iter_identifiers(text):
            if token == ident:
                return True
        return False

    @staticmethod
    def _collapse_whitespace(text: str) -> str:
        return " ".join((text or "").split())

    @staticmethod
    def _strip_visibility_prefix(line: str) -> str:
        text = (line or "").lstrip()
        if text.startswith("pub "):
            return text[4:].lstrip()
        if text.startswith("pub("):
            close_idx = text.find(")")
            if close_idx != -1:
                return text[close_idx + 1 :].lstrip()
        return text

    @staticmethod
    def _starts_decl_keyword(line: str, keywords: Set[str]) -> bool:
        text = RustArchiveBuilder._strip_visibility_prefix(line)
        if not text:
            return False
        first = text.split(None, 1)[0]
        return first in keywords

    @staticmethod
    def _line_starts_with_fn_decl(line: str) -> bool:
        text = RustArchiveBuilder._strip_visibility_prefix(line)
        if not text:
            return False

        # Accept common Rust qualifiers before fn.
        prefix_tokens = []
        for token in text.replace("\t", " ").split(" "):
            if token:
                prefix_tokens.append(token)
        if not prefix_tokens:
            return False

        valid_prefix = {"unsafe", "async", "const", "extern"}
        i = 0
        while i < len(prefix_tokens):
            token = prefix_tokens[i]
            if token == "fn":
                return i + 1 < len(prefix_tokens)
            if token in valid_prefix:
                i += 1
                # extern may be followed by ABI string token, tolerate it.
                if token == "extern" and i < len(prefix_tokens) and prefix_tokens[i].startswith('"'):
                    i += 1
                continue
            return False
        return False

    @staticmethod
    def _normalize_block_key(line: str) -> str:
        stripped = RustArchiveBuilder._strip_visibility_prefix((line or "").strip())
        return RustArchiveBuilder._collapse_whitespace(stripped)

    @staticmethod
    def _tokenize_path_for_test_detection(path: str) -> List[str]:
        token = []
        out = []
        for ch in path.lower().replace("\\", "/"):
            if ch.isalnum():
                token.append(ch)
            else:
                if token:
                    out.append("".join(token))
                    token = []
        if token:
            out.append("".join(token))
        return out

    @staticmethod
    def _split_top_level_items(text: str, delimiter: str = ",") -> List[str]:
        items: List[str] = []
        buf: List[str] = []
        depth_paren = 0
        depth_brace = 0
        depth_bracket = 0
        depth_angle = 0

        for ch in text:
            if ch == "(":
                depth_paren += 1
            elif ch == ")" and depth_paren > 0:
                depth_paren -= 1
            elif ch == "{":
                depth_brace += 1
            elif ch == "}" and depth_brace > 0:
                depth_brace -= 1
            elif ch == "[":
                depth_bracket += 1
            elif ch == "]" and depth_bracket > 0:
                depth_bracket -= 1
            elif ch == "<":
                depth_angle += 1
            elif ch == ">" and depth_angle > 0:
                depth_angle -= 1

            if (
                ch == delimiter
                and depth_paren == 0
                and depth_brace == 0
                and depth_bracket == 0
                and depth_angle == 0
            ):
                token = "".join(buf).strip()
                if token:
                    items.append(token)
                buf = []
                continue

            buf.append(ch)

        tail = "".join(buf).strip()
        if tail:
            items.append(tail)
        return items

    @staticmethod
    def _extract_use_import_name(token: str, base_path: str = "") -> str:
        text = (token or "").strip()
        if not text:
            return ""

        parts = text.split()
        if len(parts) >= 3 and parts[-2] == "as":
            alias = parts[-1].strip()
            return alias if alias.isidentifier() else ""

        if text == "*":
            return ""
        if text == "self":
            last = base_path.split("::")[-1].strip()
            return last if last.isidentifier() else ""

        main = text.split("::")[-1].strip()
        if main == "self":
            last = base_path.split("::")[-1].strip()
            return last if last.isidentifier() else ""
        return main if main.isidentifier() else ""

    @staticmethod
    def _parse_use_line(line: str) -> Tuple[str, List[str]]:
        stripped = (line or "").strip()
        if not stripped or not stripped.endswith(";"):
            return "", []

        payload = stripped[:-1].strip()
        if payload.startswith("pub "):
            payload = payload[4:].lstrip()
        if not payload.startswith("use "):
            return "", []

        clause = payload[4:].strip()
        if not clause:
            return "", []

        group_marker = "::{"
        if clause.endswith("}") and group_marker in clause:
            base_path, grouped = clause.rsplit(group_marker, 1)
            grouped = grouped[:-1]
            imports = []
            for item in RustArchiveBuilder._split_top_level_items(grouped):
                name = RustArchiveBuilder._extract_use_import_name(item, base_path=base_path)
                if name:
                    imports.append(name)
            return base_path.strip(), imports

        if "::" in clause:
            base_path, token = clause.rsplit("::", 1)
            name = RustArchiveBuilder._extract_use_import_name(token, base_path=base_path)
            return base_path.strip(), [name] if name else []

        return clause.strip(), []

    @staticmethod
    def _parse_use_crate_line(line: str) -> Tuple[str, List[str]]:
        base_path, imports = RustArchiveBuilder._parse_use_line(line)
        if not base_path.startswith("crate::"):
            return "", []
        tail = base_path[len("crate::") :]
        if not tail:
            return "", []
        module_name = tail.split("::", 1)[0].strip()
        if not module_name.isidentifier():
            return "", []
        return module_name, imports

    @staticmethod
    def _collect_local_decl_symbols_from_extra(content: str) -> Set[str]:
        symbols: Set[str] = set()
        for block in RustArchiveBuilder._split_extra_blocks(content or ""):
            flattened = RustArchiveBuilder._collapse_whitespace(block)
            if RustArchiveBuilder._parse_use_line(flattened)[0]:
                continue
            for raw_line in block.splitlines():
                stripped = raw_line.strip()
                if not stripped or stripped.startswith("#") or stripped.startswith("//"):
                    continue
                if stripped.startswith("use ") or stripped.startswith("pub use "):
                    break
                if RustArchiveBuilder._line_starts_with_fn_decl(stripped):
                    name = RustArchiveBuilder._extract_function_name_from_decl_line(stripped)
                    if name:
                        symbols.add(name)
                kind, symbol = RustArchiveBuilder._extract_decl_name(stripped)
                if kind in {"type", "struct", "enum", "trait", "const", "static", "union"} and symbol:
                    symbols.add(symbol)
        return symbols

    @staticmethod
    def _filter_use_block_shadowed_by_local_decls(
        block: str,
        local_symbols: Set[str],
    ) -> Tuple[str, List[str]]:
        if not local_symbols:
            return block, []

        flattened = RustArchiveBuilder._collapse_whitespace(block)
        stripped = flattened.strip()
        if not stripped.endswith(";"):
            return block, []

        payload = stripped[:-1].strip()
        is_pub = False
        if payload.startswith("pub "):
            is_pub = True
            payload = payload[4:].lstrip()
        if not payload.startswith("use "):
            return block, []

        clause = payload[4:].strip()
        if not clause:
            return block, []

        prefix = "pub use" if is_pub else "use"
        group_marker = "::{"
        if clause.endswith("}") and group_marker in clause:
            base_path, grouped = clause.rsplit(group_marker, 1)
            grouped = grouped[:-1]
            kept_tokens: List[str] = []
            removed: List[str] = []
            for token in RustArchiveBuilder._split_top_level_items(grouped):
                import_name = RustArchiveBuilder._extract_use_import_name(token, base_path=base_path)
                if import_name and import_name in local_symbols:
                    removed.append(import_name)
                    continue
                kept_tokens.append(token.strip())
            if not removed:
                return block, []
            if not kept_tokens:
                return "", removed
            return f"{prefix} {base_path.strip()}::{{{', '.join(kept_tokens)}}};", removed

        if "::" in clause:
            base_path, token = clause.rsplit("::", 1)
            import_name = RustArchiveBuilder._extract_use_import_name(token, base_path=base_path)
            if import_name and import_name in local_symbols:
                return "", [import_name]

        return block, []

    @staticmethod
    def _filter_use_imports_shadowed_by_local_decls(content: str) -> Tuple[str, List[str]]:
        text = (content or "").strip()
        if not text:
            return "", []

        local_symbols = RustArchiveBuilder._collect_local_decl_symbols_from_extra(text)
        if not local_symbols:
            return text, []

        kept_blocks: List[str] = []
        removed: List[str] = []
        for block in RustArchiveBuilder._split_extra_blocks(text):
            filtered_block, block_removed = RustArchiveBuilder._filter_use_block_shadowed_by_local_decls(
                block,
                local_symbols,
            )
            removed.extend(block_removed)
            if filtered_block.strip():
                kept_blocks.append(filtered_block.strip())

        return "\n\n".join(kept_blocks).strip(), sorted(set(removed))

    @staticmethod
    def _collect_imported_symbols_from_non_function_content(content: str) -> Set[str]:
        imported: Set[str] = set()
        for raw_line in (content or "").splitlines():
            _, names = RustArchiveBuilder._parse_use_crate_line(raw_line.strip())
            for name in names:
                if name.isidentifier():
                    imported.add(name)
        return imported

    @staticmethod
    def _extract_decl_name(line: str) -> Tuple[str, str]:
        text = RustArchiveBuilder._strip_visibility_prefix(line)
        if not text:
            return "", ""
        tokens = [tok for tok in text.replace("\t", " ").split(" ") if tok]
        if len(tokens) < 2:
            return "", ""

        kind = tokens[0]
        if kind not in {"type", "struct", "enum", "trait", "const", "static", "union"}:
            return "", ""

        name_token_idx = 1
        if kind == "static" and len(tokens) >= 3 and tokens[1] == "mut":
            name_token_idx = 2
        if name_token_idx >= len(tokens):
            return "", ""

        ident_buf: List[str] = []
        for ch in tokens[name_token_idx]:
            if RustArchiveBuilder._is_ident_char(ch):
                ident_buf.append(ch)
            else:
                break
        name = "".join(ident_buf)
        return kind, name if name.isidentifier() else ""

    @staticmethod
    def _is_basic_delimiter_balanced(text: str) -> bool:
        if not text:
            return True

        stack: List[str] = []
        in_string = ""
        in_line_comment = False
        in_block_comment = False
        i = 0
        n = len(text)

        while i < n:
            ch = text[i]
            nxt = text[i + 1] if i + 1 < n else ""

            if in_line_comment:
                if ch == "\n":
                    in_line_comment = False
                i += 1
                continue

            if in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    i += 2
                    continue
                i += 1
                continue

            if in_string:
                if ch == "\\":
                    i += 2
                    continue
                if ch == in_string:
                    in_string = ""
                i += 1
                continue

            if ch == "/" and nxt == "/":
                in_line_comment = True
                i += 2
                continue
            if ch == "/" and nxt == "*":
                in_block_comment = True
                i += 2
                continue
            if ch == '"':
                in_string = ch
                i += 1
                continue

            # Rust lifetime markers like `'a` / `'static` are not char literals.
            # Treat them as normal code tokens so they do not break balance checks.
            if ch == "'":
                after = text[i + 1] if i + 1 < n else ""
                after2 = text[i + 2] if i + 2 < n else ""
                if (after.isalpha() or after == "_") and after2 != "'":
                    i += 1
                    continue

                # Best-effort skip for Rust char literals (e.g. 'x', '\\n', '\\'').
                j = i + 1
                escaped = False
                closed = False
                while j < n:
                    cj = text[j]
                    if escaped:
                        escaped = False
                        j += 1
                        continue
                    if cj == "\\":
                        escaped = True
                        j += 1
                        continue
                    if cj == "'":
                        closed = True
                        break
                    if cj == "\n":
                        break
                    j += 1

                if closed:
                    i = j + 1
                    continue
                i += 1
                continue

            if ch in {"(", "[", "{"}:
                stack.append(ch)
            elif ch in {")", "]", "}"}:
                if not stack:
                    return False
                left = stack.pop()
                if (left, ch) not in {("(", ")"), ("[", "]"), ("{", "}")}:
                    return False
            i += 1

        return not stack and not in_block_comment and not in_string

    def _apply_response_to_archive(
        self,
        response_code: str,
        func_name: str,
        source_name: str,
        include_files: List[str],
        base_archive: Dict[str, Dict[str, str]],
        allowed_function_names: Optional[Set[str]] = None,
        enforce_forbidden_tokens: bool = False,
        module_repair_context: Optional[ModuleRepairContext] = None,
        structured_context: Optional[StructuredTranslationContext] = None,
    ) -> Tuple[Optional[Dict[str, Dict[str, str]]], str]:
        """Merge one LLM response into a copied archive bucket.

        The method is intentionally defensive: model responses can contain
        helper functions, module-level declarations, or truncated code. Invalid
        fragments are rejected before they can corrupt the checkpoint-compatible
        `results.json` structure.
        """
        repair_deletions = self.candidate_module_repair_deletions(base_archive)
        changed_sources: Set[str] = set()
        if structured_context is not None:
            parsed_response = StructuredTranslationProtocol().parse_response(
                response_code,
                structured_context,
            )
            if parsed_response.error:
                return None, parsed_response.error
            if parsed_response.is_structured:
                if any(
                    change.action == "expand"
                    for change in parsed_response.changes
                ):
                    return None, (
                        "scope expansion response must be handled before "
                        "archive application"
                    )
                return self._apply_structured_response_to_archive(
                    parsed_response=parsed_response,
                    context=structured_context,
                    func_name=func_name,
                    source_name=source_name,
                    include_files=include_files,
                    base_archive=base_archive,
                    repair_deletions=repair_deletions,
                    enforce_forbidden_tokens=enforce_forbidden_tokens,
                )
        explicit_module_patch = False
        if module_repair_context is not None:
            pre_application_archive = base_archive
            application = ModuleItemRepairProtocol().apply_directives(
                response=response_code,
                archive=base_archive,
                context=module_repair_context,
            )
            if application.error:
                return None, application.error
            response_code = application.cleaned_response
            base_archive = application.archive
            explicit_module_patch = application.changed
            if application.changed:
                changed_sources.update(
                    owner
                    for owner in set(pre_application_archive) | set(base_archive)
                    if pre_application_archive.get(owner) != base_archive.get(owner)
                )
                self.logger.info(
                    f"[MODULE-AST-OPS] {source_name}:{func_name} "
                    + ",".join(application.operations)
                )
                added_authorizations = ModuleItemRepairProtocol.deletion_authorizations(
                    module_repair_context,
                    application.deleted_handles,
                )
                for repair_source, records in added_authorizations.items():
                    existing = repair_deletions.setdefault(repair_source, [])
                    for record in records:
                        if record not in existing:
                            existing.append(record)

        response_code, _, _ = self._extract_editable_function_directives(response_code)
        policy_error = self._forbidden_tokens_error_or_warning(
            response_code,
            enforce=enforce_forbidden_tokens,
            source_name=source_name,
            func_name=func_name,
        )
        if policy_error:
            return None, policy_error

        if response_code.strip():
            split = split_rust_code_structural(response_code, tmp_dir=None)
            record_ast_split_result(split.ast_ok, split.fallback_used)
            if split.fallback_used:
                self.logger.info(
                    f"[AST-SPLIT-FALLBACK] {source_name}:{func_name} {split.diagnostic}"
                )
            non_function_content = split.non_function_content
            function_content_dict = {
                canonical_rust_identifier(name): code
                for name, code in split.function_content_dict.items()
            }
            split_ast_ok = split.ast_ok
        else:
            non_function_content = ""
            function_content_dict = {}
            split_ast_ok = True

        dropped_fn_names = []
        sanitized_functions = {}
        for name, code in function_content_dict.items():
            trimmed = self._trim_to_function_definition(code)
            if (
                trimmed
                and is_rust_snippet_brace_balanced(trimmed)
                and self._is_basic_delimiter_balanced(trimmed)
            ):
                sanitized_functions[name] = trimmed
            else:
                dropped_fn_names.append(name)
        function_content_dict = sanitized_functions
        if dropped_fn_names:
            self.logger.info(
                f"[FN-DROP] {source_name}:{func_name} dropped malformed functions: {', '.join(dropped_fn_names[:8])}"
            )
            if func_name in dropped_fn_names:
                return None, f"LLM 输出中的目标函数 {func_name} 语法不完整（括号/分隔符不匹配或函数体截断）。"

        response_local_helpers_for_allowed: Set[str] = set()
        if allowed_function_names is not None:
            allowed_roots_in_response = {
                name for name in function_content_dict.keys() if name in allowed_function_names
            }
            response_local_helpers_for_allowed = self._collect_response_local_helpers_for_roots(
                allowed_roots_in_response,
                function_content_dict,
            )
            filtered_function_content_dict: Dict[str, str] = {}
            dropped_disallowed: List[str] = []
            for name, code in function_content_dict.items():
                if name in allowed_function_names or name in response_local_helpers_for_allowed:
                    filtered_function_content_dict[name] = code
                else:
                    dropped_disallowed.append(name)
            function_content_dict = filtered_function_content_dict
            if dropped_disallowed:
                self.logger.info(
                    f"[FN-WHITELIST-DROP] {source_name}:{func_name} dropped disallowed functions: {', '.join(dropped_disallowed[:8])}"
                )

        source_bucket = base_archive.get(source_name, {})
        has_existing_target = func_name in source_bucket and bool(source_bucket.get(func_name, "").strip())
        has_meaningful_patch = (
            self._is_meaningful_patch_content(non_function_content)
            or explicit_module_patch
        )

        if not function_content_dict:
            if has_existing_target and has_meaningful_patch:
                function_content_dict = {}
            else:
                return None, "LLM 输出无法解析到任何 Rust 函数定义。"

        if func_name not in function_content_dict:
            if has_existing_target:
                if not has_meaningful_patch:
                    return None, f"LLM 修复响应缺少目标函数 {func_name} 且未提供有效补丁内容。"
                # Patch mode: keep previous target function and merge returned fixes.
                self.logger.info(
                    f"[PATCH-MODE] {source_name}:{func_name} fix response missing target, reusing previous target implementation"
                )
            elif len(function_content_dict) == 1:
                only_name = next(iter(function_content_dict))
                function_content_dict = {func_name: function_content_dict[only_name]}
            else:
                return None, f"LLM 输出缺少目标函数 {func_name}。"

        candidate_results = copy.deepcopy(base_archive)
        candidate_results.setdefault(source_name, {})

        if non_function_content.strip():
            if self._is_test_source(source_name):
                if split_ast_ok:
                    sanitized_extra = non_function_content.strip()
                else:
                    sanitized_extra = self._sanitize_non_function_content(non_function_content)
            else:
                # For non-test modules keep full prelude/type declarations; over-sanitizing
                # can erase essential types and cause cascaded unresolved-symbol failures.
                sanitized_extra = dedupe_non_function_content(non_function_content).strip()
            if (
                sanitized_extra
                and is_rust_snippet_brace_balanced(sanitized_extra)
                and self._is_basic_delimiter_balanced(sanitized_extra)
            ):
                old_extra = candidate_results[source_name].get("extra", "")
                merged_extra = self._merge_extra(old_extra, sanitized_extra)
                candidate_results[source_name]["extra"] = merged_extra
                if merged_extra != old_extra:
                    changed_sources.add(source_name)
            else:
                self.logger.info(
                    f"[EXTRA-DROP] {source_name}:{func_name} dropped unsupported or malformed non-function content"
                )

        allow_cross_module_writeback = bool(self.params.get("allow_cross_module_writeback", 1))
        local_response_helpers = self._collect_response_local_helpers_for_roots(
            {func_name} | (set(allowed_function_names or set()) & set(function_content_dict.keys())),
            function_content_dict,
        )

        for name, code in function_content_dict.items():
            owner = self.data_manager.get_source_name_by_func_name(
                name,
                respect_scope=False,
            )
            if not owner:
                owner = self._resolve_archive_owner_by_rust_function_name(
                    name,
                    base_archive,
                    include_files=include_files,
                )
            explicitly_allowed_cross_module = bool(allowed_function_names is not None and name in allowed_function_names)
            if not owner:
                if name == func_name:
                    owner = source_name
                elif name in local_response_helpers:
                    owner = source_name
                    self.logger.info(
                        f"[OWNER-LOCAL-FALLBACK] {source_name}:{func_name} accepted {name} into {source_name} (owner unresolved, referenced by target)"
                    )
                else:
                    self.logger.info(
                        f"[OWNER-UNKNOWN-DROP] {source_name}:{func_name} dropped {name} (owner unresolved)"
                    )
                    continue

            if owner not in include_files:
                if name == func_name:
                    owner = source_name
                else:
                    self.logger.info(
                        f"[OWNER-OUTSIDE-SCOPE-DROP] {source_name}:{func_name} dropped {name} owner={owner}"
                    )
                    continue

            owner_bucket = candidate_results.get(owner, {})
            owner_bucket_empty = self._is_effectively_empty_bucket(owner_bucket)

            # Keep repairs module-local by default to avoid contaminating dependency modules
            # with speculative rewrites returned in the same LLM response.
            if (not allow_cross_module_writeback) and owner != source_name and not owner_bucket_empty and not explicitly_allowed_cross_module:
                self.logger.info(
                    f"[CROSS-MODULE-DROP] {source_name}:{func_name} dropped {name} owned by {owner}"
                )
                continue
            if (not allow_cross_module_writeback) and owner != source_name and owner_bucket_empty and not explicitly_allowed_cross_module:
                self.logger.info(
                    f"[CROSS-MODULE-BOOTSTRAP] {source_name}:{func_name} accepted {name} into empty {owner}"
                )
            if (not allow_cross_module_writeback) and owner != source_name and explicitly_allowed_cross_module:
                self.logger.info(
                    f"[CROSS-MODULE-EDITABLE] {source_name}:{func_name} accepted {name} owned by {owner} via editable whitelist"
                )

            candidate_results.setdefault(owner, {})
            normalized_code = code.strip() + "\n"
            if not self._is_test_source(owner):
                normalized_code = self._ensure_public_function(normalized_code)

            existing_owner_fn = str(base_archive.get(owner, {}).get(name, "") or "")
            new_rust_fn_name = self._extract_rust_function_name_from_code(normalized_code)
            alias_keys = self._find_archive_alias_keys_by_rust_function_name(
                candidate_results.get(owner, {}),
                new_rust_fn_name,
                exclude_keys={name},
            )
            alias_keys = [
                alias_key
                for alias_key in alias_keys
                if self._should_replace_same_rust_fn_alias(
                    candidate_results.get(owner, {}).get(alias_key, ""),
                    normalized_code,
                )
            ]
            existing_alias_fns = [
                str(base_archive.get(owner, {}).get(alias_key, "") or "")
                for alias_key in alias_keys
            ]
            if (
                any(
                    existing_fn.strip()
                    and not self._is_cycle_placeholder_function(existing_fn)
                    for existing_fn in [existing_owner_fn] + existing_alias_fns
                )
                and self._is_cycle_placeholder_function(normalized_code)
            ):
                self.logger.info(
                    f"[PLACEHOLDER-OVERWRITE-DROP] {source_name}:{func_name} keep existing {owner}:{name}"
                )
                continue

            if alias_keys:
                for alias_key in alias_keys:
                    candidate_results[owner].pop(alias_key, None)
                self.logger.info(
                    f"[RUST-FN-ALIAS-REPLACE] {source_name}:{func_name} owner={owner} rust_fn={new_rust_fn_name} old_keys={','.join(alias_keys[:8])} new_key={name}"
                )

            candidate_results[owner][name] = normalized_code
            changed_sources.add(owner)

        # Keep extra/import topology in sync so results-style archives are directly reusable.
        self.sync_archive_imports(
            candidate_results,
            include_files=include_files,
            sources_to_sync=sorted(changed_sources),
        )

        self._stage_module_repair_deletions(candidate_results, repair_deletions)

        return candidate_results, ""

    def _apply_structured_response_to_archive(
        self,
        *,
        parsed_response,
        context: StructuredTranslationContext,
        func_name: str,
        source_name: str,
        include_files: List[str],
        base_archive: Dict[str, Dict[str, str]],
        repair_deletions: Dict[str, List[dict]],
        enforce_forbidden_tokens: bool,
    ) -> Tuple[Optional[Dict[str, Dict[str, str]]], str]:
        self._structured_scope_drop_notes = []
        if parsed_response.handoff:
            return None, "handoff_to_swe: " + parsed_response.handoff

        candidate = copy.deepcopy(base_archive)
        known_sources = set(context.known_sources)
        for owner in context.writable_sources:
            if owner in known_sources and owner != "Cargo.toml":
                candidate.setdefault(owner, {})
        units = context.unit_map()
        changed_function_names = set()
        changed_sources: Set[str] = set()
        explicitly_deleted_refs = []
        candidate_manifest_sections = None

        def parse_items(code: str):
            parsed_items = split_rust_top_level_items_structural(code, tmp_dir=None)
            if parsed_items is None or not parsed_items:
                return None
            return parsed_items

        def rewrite_existing_item(owner: str, unit, replacement: Optional[str]) -> str:
            bucket = candidate.get(owner)
            if not isinstance(bucket, dict):
                return f"structured unit owner missing from archive: {owner}"
            extra = str(bucket.get("extra", "") or "")
            current_items = split_rust_top_level_items_structural(extra, tmp_dir=None)
            original_items = split_rust_top_level_items_structural(unit.code, tmp_dir=None)
            if current_items is None or original_items is None or len(original_items) != 1:
                return f"cannot resolve structured unit {unit.unit_id}"
            original = original_items[0]
            matches = [
                item
                for item in current_items
                if item.item_type == original.item_type
                and item.name == original.name
                and item.cfg_key == original.cfg_key
                and item.canonical == original.canonical
            ]
            if len(matches) != 1:
                return f"stale or ambiguous structured unit ref: {unit.unit_id}"
            selected = matches[0]
            lines = extra.splitlines(keepends=True)
            rewritten = []
            for line_index, line in enumerate(lines):
                if line_index == selected.start_line - 1 and replacement is not None:
                    rewritten.append(replacement.strip() + "\n")
                if selected.start_line - 1 <= line_index < selected.end_line:
                    continue
                rewritten.append(line)
            bucket["extra"] = "".join(rewritten).strip()
            return ""

        for change in parsed_response.changes:
            unit = units.get(change.ref) if change.ref else None
            expected_kind = str(unit.kind if unit is not None else change.kind or "")
            expected_name = str(unit.name if unit is not None else change.name or "")
            owner = change.owner
            is_function_unit = expected_kind.lower() in {"function", "function_add"}
            is_function_add_unit = expected_kind.lower() == "function_add"

            if expected_kind.lower() == "cargo_dependencies":
                if change.action != "add" or unit is None:
                    return None, (
                        "Cargo dependency changes require the provided P* ref "
                        "with action=add"
                    )
                current_sections = (
                    candidate_manifest_sections
                    if candidate_manifest_sections is not None
                    else self._manifest_sections_for_archive(base_archive)
                )
                manifest_edit = CargoManifestPolicy.merge_dependency_patch(
                    current_sections,
                    change.code,
                )
                if not manifest_edit.ok:
                    return None, manifest_edit.message
                candidate_manifest_sections = manifest_edit.sections
                self.logger.info(
                    f"[CARGO-MANIFEST-PATCH] {source_name}:{func_name} "
                    f"ref={change.ref} dependencies="
                    + ",".join(
                        sorted(
                            manifest_edit.sections.get("dependencies", {}).keys()
                        )
                    )
                )
                continue

            if change.action == "delete":
                if unit is None or is_function_unit:
                    return None, "structured delete requires a non-function unit ref"
                error = rewrite_existing_item(owner, unit, None)
                if error:
                    return None, error
                explicitly_deleted_refs.append(change.ref)
                changed_sources.add(owner)
                continue

            if change.action == "retire":
                if unit is None or expected_kind.lower() != "function":
                    return None, "structured retire requires a function unit ref"
                if not is_function_retirable(expected_name):
                    return None, f"entrypoint function {expected_name} cannot be retired"
                candidate.setdefault(owner, {})
                storage_key = str(getattr(unit, "storage_key", "") or expected_name)
                existing_code = str(candidate[owner].get(storage_key, "") or unit.code or "")
                placeholder, retirement_error = build_retired_placeholder(
                    name=expected_name,
                    reason=change.reason,
                    caller_action=change.caller_action,
                    existing_code=existing_code,
                    signature=change.signature,
                    is_test=(
                        bool(re.search(r"(?m)^\s*#\s*\[\s*test\s*\]", existing_code))
                        or (
                            not existing_code.strip()
                            and self._is_test_source(owner)
                            and expected_name.startswith("test_")
                        )
                    ),
                )
                if retirement_error:
                    return None, retirement_error
                parsed_placeholder = parse_items(placeholder)
                if parsed_placeholder is None or len(parsed_placeholder) != 1:
                    return None, "system-generated retirement placeholder is not valid Rust AST"
                placeholder_item = parsed_placeholder[0]
                if (
                    placeholder_item.item_type != "Function"
                    or placeholder_item.name != expected_name
                ):
                    return None, "system-generated retirement placeholder changed function identity"
                policy_error = self._forbidden_tokens_error_or_warning(
                    extract_function_signature(placeholder),
                    enforce=enforce_forbidden_tokens,
                    source_name=owner,
                    func_name=expected_name,
                    unit_ref=change.ref,
                )
                if policy_error:
                    return None, policy_error
                normalized = placeholder
                if not self._is_test_source(owner):
                    normalized = self._ensure_public_function(normalized)
                candidate[owner][storage_key] = normalized
                if storage_key != expected_name and expected_name in candidate[owner]:
                    candidate[owner].pop(expected_name, None)
                changed_function_names.add(storage_key)
                changed_sources.add(owner)
                self.logger.info(
                    f"[FUNCTION-RETIRE-PENDING] {owner}:{storage_key} ref={change.ref}"
                )
                continue

            parsed_items = parse_items(change.code)
            if parsed_items is None:
                ref_label = change.ref or f"owner={owner} action={change.action}"
                return None, (
                    f"structured unit {ref_label} is not valid Rust AST; return only complete "
                    "Rust items and use a separate owner=<existing module> action=add unit for module-level imports"
                )
            parsed_item = parsed_items[0]
            foreign_items = [
                item.item_type
                for item in parsed_items
                if item.item_type in {"ForeignMod", "ForeignFunction"}
            ]
            if foreign_items:
                return None, (
                    f"structured module unit {change.ref or '(missing ref)'} cannot contain "
                    "foreign function declarations: "
                    + ", ".join(foreign_items)
                    + "; translate each scheduled function through its F* unit"
                )

            if is_function_unit:
                if is_function_add_unit:
                    # A function_add slot deliberately has a placeholder
                    # name. The actual top-level helper name comes from the
                    # one complete function returned by the model.
                    matching_functions = [
                        item for item in parsed_items if item.item_type == "Function"
                    ]
                else:
                    matching_functions = [
                        item
                        for item in parsed_items
                        if item.item_type == "Function"
                        and rust_identifiers_equal(item.name, expected_name)
                    ]
                    if not matching_functions:
                        expected_identity = canonical_rust_identifier(
                            expected_name
                        ).replace("_", "").lower()
                        matching_functions = [
                            item
                            for item in parsed_items
                            if item.item_type == "Function"
                            and canonical_rust_identifier(item.name)
                            .replace("_", "")
                            .lower()
                            == expected_identity
                        ]
                if len(matching_functions) != 1:
                    emitted_names = [
                        item.name or "(anonymous)"
                        for item in parsed_items
                        if item.item_type == "Function"
                    ]
                    actual = ", ".join(emitted_names) or "(missing)"
                    expected_label = (
                        "new top-level helper function"
                        if is_function_add_unit
                        else expected_name
                    )
                    return None, (
                        f"structured function name mismatch for {change.ref}: "
                        f"expected exactly one {expected_label}, got {actual}"
                    )
                selected_function = matching_functions[0]
                selected_code = selected_function.code.strip()
                if is_function_add_unit:
                    conflicting_keys = self._find_archive_alias_keys_by_rust_function_name(
                        candidate.get(owner, {}),
                        selected_function.name,
                    )
                    if conflicting_keys:
                        return None, (
                            f"function_add {change.ref} cannot overwrite existing function "
                            f"{owner}::{selected_function.name}; use that function's normal "
                            "F* replace unit instead"
                        )
                target_rust_name = rust_identifier_spelling(expected_name)
                if (
                    not is_function_add_unit
                    and selected_function.name != target_rust_name
                ):
                    selected_code = re.sub(
                        rf"(\bfn\s+){re.escape(selected_function.name)}\b",
                        rf"\g<1>{target_rust_name}",
                        selected_code,
                        count=1,
                    )
                    self.logger.info(
                        f"[STRUCTURED-NAME-NORMALIZE] {source_name}:{func_name} "
                        f"ref={change.ref} from={selected_function.name} to={target_rust_name}"
                    )
                dropped_count = len(parsed_items) - 1
                if dropped_count:
                    dropped_labels = [
                        f"{item.item_type}:{item.name or '(anonymous)'}"
                        for item in parsed_items
                        if item is not selected_function
                    ]
                    return None, (
                        f"structured function unit {change.ref} must contain exactly one "
                        f"complete Function:{expected_name}, but also contains "
                        + ", ".join(dropped_labels)
                        + ". Move imports/types/statics to an A*/M* unit and move private "
                        "helper logic inside the function body; no part of this unit was applied."
                    )
                policy_error = self._forbidden_tokens_error_or_warning(
                    selected_code,
                    enforce=enforce_forbidden_tokens,
                    source_name=owner,
                    func_name=expected_name,
                    unit_ref=change.ref,
                )
                if policy_error:
                    return None, policy_error
                candidate.setdefault(owner, {})
                normalized = selected_code + "\n"
                if not self._is_test_source(owner):
                    normalized = self._ensure_public_function(normalized)
                storage_key = str(
                    getattr(unit, "storage_key", "")
                    or (selected_function.name if is_function_add_unit else expected_name)
                )
                candidate[owner][storage_key] = normalized
                if (
                    not is_function_add_unit
                    and storage_key != expected_name
                    and expected_name in candidate[owner]
                ):
                    candidate[owner].pop(expected_name, None)
                changed_function_names.add(storage_key)
                changed_sources.add(owner)
                continue

            if change.action == "add" and expected_kind.lower() == "module_items":
                function_items = [
                    item for item in parsed_items if item.item_type == "Function"
                ]
                non_function_items = [
                    item for item in parsed_items if item.item_type != "Function"
                ]
                selected_code = "\n\n".join(
                    item.code.strip() for item in parsed_items
                )
                policy_error = self._forbidden_tokens_error_or_warning(
                    selected_code,
                    enforce=enforce_forbidden_tokens,
                    source_name=owner,
                    func_name=func_name,
                    unit_ref=change.ref,
                )
                if policy_error:
                    return None, policy_error
                if owner not in candidate:
                    return None, (
                        "creating new Rust modules is disabled for structured add: "
                        + owner
                    )

                new_function_names = set()
                for function_item in function_items:
                    function_name = str(function_item.name or "").strip()
                    if not function_name:
                        return None, (
                            f"structured module unit {change.ref or '(missing ref)'} "
                            "contains an unnamed top-level function"
                        )
                    if function_name in new_function_names:
                        return None, (
                            f"structured module unit {change.ref or '(missing ref)'} "
                            f"defines helper function {function_name} more than once"
                        )
                    new_function_names.add(function_name)
                    conflicting_keys = self._find_archive_alias_keys_by_rust_function_name(
                        candidate.get(owner, {}),
                        function_name,
                    )
                    if conflicting_keys:
                        return None, (
                            f"module_items add {change.ref} cannot overwrite existing function "
                            f"{owner}::{function_name}; use that function's normal F* "
                            "replace unit instead"
                        )

                for function_item in function_items:
                    function_name = str(function_item.name or "").strip()
                    normalized = function_item.code.strip() + "\n"
                    if not self._is_test_source(owner):
                        normalized = self._ensure_public_function(normalized)
                    candidate[owner][function_name] = normalized
                    changed_function_names.add(function_name)

                if non_function_items:
                    selected_non_function_code = "\n\n".join(
                        item.code.strip() for item in non_function_items
                    )
                    old_extra = str(candidate[owner].get("extra", "") or "")
                    candidate[owner]["extra"] = self._merge_extra(
                        old_extra,
                        selected_non_function_code,
                    )
                if function_items or non_function_items:
                    changed_sources.add(owner)
                continue

            non_function_items = [
                item for item in parsed_items if item.item_type != "Function"
            ]
            dropped_functions = len(parsed_items) - len(non_function_items)
            if dropped_functions:
                dropped_names = [
                    item.name or "(anonymous)"
                    for item in parsed_items
                    if item.item_type == "Function"
                ]
                return None, (
                    f"structured non-function replace unit {change.ref or '(missing ref)'} contains "
                    "top-level function(s): "
                    + ", ".join(dropped_names)
                    + ". Existing non-function M* refs cannot replace functions; use the "
                    "function's existing F* ref instead. No part of this unit was applied."
                )
            if not non_function_items:
                if change.action == "add" and expected_kind == "module_items":
                    continue
                return None, f"structured unit kind mismatch for {change.ref}"
            selected_code = "\n\n".join(
                item.code.strip() for item in non_function_items
            )
            parsed_items = non_function_items
            parsed_item = parsed_items[0]
            policy_error = self._forbidden_tokens_error_or_warning(
                selected_code,
                enforce=enforce_forbidden_tokens,
                source_name=owner,
                func_name=func_name,
                unit_ref=change.ref,
            )
            if policy_error:
                return None, policy_error
            if change.action == "replace":
                if len(parsed_items) != 1:
                    return None, "structured replace must contain exactly one complete Rust AST item"
                if unit is None:
                    return None, "structured replace requires ref"
                if parsed_item.item_type.lower() != expected_kind.lower():
                    return None, f"structured item kind mismatch for {change.ref}"
                if parsed_item.item_type != "Use" and parsed_item.name != expected_name:
                    return None, f"structured item name mismatch for {change.ref}"
                nested_deletion_error = self._implicit_nested_ast_deletion_error(
                    unit.code,
                    selected_code,
                )
                if nested_deletion_error:
                    return None, nested_deletion_error
                error = rewrite_existing_item(owner, unit, selected_code)
                if error:
                    return None, error
                changed_sources.add(owner)
            else:
                if owner not in candidate:
                    return None, (
                        "creating new Rust modules is disabled for structured add: "
                        + owner
                    )
                old_extra = str(candidate[owner].get("extra", "") or "")
                candidate[owner]["extra"] = self._merge_extra(old_extra, selected_code)
                if candidate[owner]["extra"] != old_extra:
                    changed_sources.add(owner)

        target = units.get(context.target_unit_id) if context.target_unit_id else None
        if target is not None and target.kind.lower() == "function":
            target_key = str(getattr(target, "storage_key", "") or target.name)
            target_code = str(candidate.get(target.owner, {}).get(target_key, "") or "")
            if not target_code.strip():
                return None, f"structured response did not provide target function {target.name}"

        repair_context = context.module_repair_context
        if repair_context is not None and explicitly_deleted_refs:
            handle_set = {item.handle for item in repair_context.items}
            repair_handles = [
                ref for ref in explicitly_deleted_refs if ref in handle_set
            ]
            added_authorizations = ModuleItemRepairProtocol.deletion_authorizations(
                repair_context,
                repair_handles,
            )
            for repair_source, records in added_authorizations.items():
                existing = repair_deletions.setdefault(repair_source, [])
                for record in records:
                    if record not in existing:
                        existing.append(record)

        self.sync_archive_imports(
            candidate,
            include_files=include_files,
            sources_to_sync=sorted(changed_sources),
        )
        self._stage_module_repair_deletions(candidate, repair_deletions)
        if candidate_manifest_sections is not None:
            stager = getattr(self, "_stage_candidate_manifest_sections", None)
            if not callable(stager):
                return None, "Cargo manifest staging is unavailable"
            stager(candidate, candidate_manifest_sections)
        self.logger.info(
            f"[STRUCTURED-CHANGES] {source_name}:{func_name} "
            f"changes={len(parsed_response.changes)} functions={len(changed_function_names)}"
        )
        return candidate, ""

    def _resolve_archive_owner_by_rust_function_name(
        self,
        rust_fn_name: str,
        archive: Dict[str, Dict[str, str]],
        include_files: Optional[List[str]] = None,
    ) -> str:
        """Resolve an owner by the emitted Rust `fn` name already stored in archive.

        `DataManager` indexes original C function names. Once an LLM has renamed
        `colourAdd` to `colour_add`, later repair responses may mention only the
        Rust function name. Treating that as ownerless makes the merge logic
        incorrectly accept cross-module helpers into the current module.
        """
        if not rust_fn_name or not isinstance(archive, dict):
            return ""

        include_set = set(include_files or [])
        scoped_matches: List[Tuple[str, str]] = []
        all_matches: List[Tuple[str, str]] = []
        for owner, bucket in archive.items():
            if not isinstance(bucket, dict):
                continue
            for archive_key, code in bucket.items():
                if archive_key == "extra" or not (code or "").strip():
                    continue
                emitted_name = self._extract_rust_function_name_from_code(code)
                if not rust_identifiers_equal(
                    archive_key,
                    rust_fn_name,
                ) and not rust_identifiers_equal(emitted_name, rust_fn_name):
                    continue
                match = (owner, archive_key)
                all_matches.append(match)
                if not include_set or owner in include_set:
                    scoped_matches.append(match)

        matches = scoped_matches or all_matches
        unique_owners = []
        seen = set()
        for owner, _archive_key in matches:
            if owner not in seen:
                seen.add(owner)
                unique_owners.append(owner)

        if len(unique_owners) == 1:
            return unique_owners[0]
        return ""

    @staticmethod
    def _is_effectively_empty_bucket(bucket: Dict[str, str]) -> bool:
        if not bucket:
            return True
        if (bucket.get("extra") or "").strip():
            return False
        for key, value in bucket.items():
            if key == "extra":
                continue
            if (value or "").strip():
                return False
        return True

    @staticmethod
    def _is_meaningful_patch_content(non_function_content: str) -> bool:
        text = (non_function_content or "").strip()
        if len(text) < 80:
            return False
        markers = ["use ", "pub ", "impl ", "struct ", "enum ", "type ", "const ", "static ", "fn "]
        lowered = text.lower()
        return any(marker in lowered for marker in markers)

    @staticmethod
    def _merge_extra(existing: str, incoming: str) -> str:
        """Merge module-level Rust declarations by identity instead of appending.

        `extra` commonly contains `use`, `struct`, `type`, `const`, `static`, and
        `impl` blocks. Replacing blocks with the same declaration key prevents
        LLM repair rounds from accumulating stale duplicate definitions.
        """
        incoming = dedupe_non_function_content(incoming).strip()
        existing = dedupe_non_function_content(existing).strip()
        if not incoming:
            return existing
        if not existing:
            return incoming + "\n"

        def split_blocks(text: str) -> List[str]:
            return RustArchiveBuilder._split_extra_blocks(text)

        def block_key(block: str) -> str:
            ast_key = RustArchiveBuilder._extra_block_ast_key(block)
            if ast_key:
                return ast_key
            for line in block.splitlines():
                stripped = line.strip()
                if stripped:
                    if stripped.startswith("#") or stripped.startswith("//"):
                        continue
                    kind, symbol = RustArchiveBuilder._extract_decl_name(stripped)
                    if symbol:
                        # Key declarations by symbol identity so `Type` and `Type<T>`
                        # redefinitions are merged rather than accumulated.
                        return f"decl:{kind}:{symbol}"
                    return RustArchiveBuilder._normalize_block_key(stripped)
            fallback = block.strip()
            return RustArchiveBuilder._normalize_block_key(fallback)

        merged_blocks = []
        index_by_key = {}

        for block in split_blocks(existing):
            key = block_key(block)
            if key and key not in index_by_key:
                index_by_key[key] = len(merged_blocks)
                merged_blocks.append(block)

        for block in split_blocks(incoming):
            key = block_key(block)
            if not key:
                continue
            if key in index_by_key:
                merged_blocks[index_by_key[key]] = block
            else:
                index_by_key[key] = len(merged_blocks)
                merged_blocks.append(block)

        merged = "\n\n".join(merged_blocks).strip()
        if not merged:
            return ""
        merged = RustArchiveBuilder._dedupe_use_statements(merged).strip()
        merged, _removed_shadowed_imports = RustArchiveBuilder._filter_use_imports_shadowed_by_local_decls(merged)
        return merged.strip() + "\n" if merged.strip() else ""

    @staticmethod
    def _outer_attr_key(block: str) -> str:
        attrs: List[str] = []
        for raw in (block or "").splitlines():
            stripped = raw.strip()
            if not stripped:
                continue
            if stripped.startswith("#[") or stripped.startswith("#!["):
                attrs.append(RustArchiveBuilder._collapse_whitespace(stripped))
                continue
            if stripped.startswith("//") or stripped.startswith("///") or stripped.startswith("//!"):
                continue
            break
        return "|".join(attrs)

    @staticmethod
    def _stable_text_hash(text: str) -> str:
        normalized = RustArchiveBuilder._collapse_whitespace(text or "")
        return hashlib.sha256(normalized.encode("utf-8", errors="ignore")).hexdigest()[:16]

    @staticmethod
    def _extra_block_ast_key(block: str) -> str:
        items = split_rust_top_level_items_structural(block, tmp_dir=None)
        if not items or len(items) != 1:
            return ""

        item = items[0]
        item_type = item.item_type
        name = item.name
        cfg_key = item.cfg_key

        if item_type == "Use":
            return f"Use:{cfg_key}:{RustArchiveBuilder._collapse_whitespace(item.name or item.code)}"
        if item_type == "Impl":
            if " for " in name:
                # Rust coherence permits only one overlapping implementation for
                # the same trait/self-type/cfg identity. Body text is not identity.
                return f"TraitImpl:{cfg_key}:{name}"
            # Multiple inherent impl blocks for the same type are valid and common.
            # Keep distinct impl bodies unless they are exact text duplicates.
            return f"Impl:{cfg_key}:{name}:{RustArchiveBuilder._stable_text_hash(item.code)}"
        if item_type == "Macro":
            return f"Macro:{cfg_key}:{name}:{RustArchiveBuilder._stable_text_hash(item.code)}"
        if item_type in {
            "Struct",
            "Enum",
            "Trait",
            "Union",
            "Type",
            "Const",
            "Static",
            "Mod",
            "ExternCrate",
        } and name:
            return f"{item_type}:{cfg_key}:{name}"
        return ""

    @staticmethod
    def _split_extra_blocks(text: str) -> List[str]:
        ast_items = split_rust_top_level_items_structural(text, tmp_dir=None)
        if ast_items:
            lines = (text or "").splitlines(keepends=True)
            blocks: List[str] = []
            cursor_line = 0
            for item in ast_items:
                start = max(0, item.start_line - 1)
                end = max(start, item.end_line)
                leading = "".join(lines[cursor_line:start]).strip()
                item_text = "".join(lines[start:end]).strip()
                if leading and item_text:
                    blocks.append(f"{leading}\n{item_text}".strip())
                elif item_text:
                    blocks.append(item_text)
                elif leading:
                    blocks.append(leading)
                cursor_line = end
            trailing = "".join(lines[cursor_line:]).strip()
            if trailing:
                blocks.append(trailing)
            return [block for block in blocks if block]

        blocks = []
        current = []
        for line in (text or "").splitlines():
            stripped = line.strip()
            if not stripped:
                if current:
                    blocks.append("\n".join(current).strip())
                    current = []
                continue

            if stripped.startswith("use ") or stripped.startswith("pub use ") or stripped.startswith("extern crate "):
                if current:
                    blocks.append("\n".join(current).strip())
                    current = []
                blocks.append(line.rstrip().strip())
                continue

            current.append(line.rstrip())

        if current:
            blocks.append("\n".join(current).strip())
        return [block for block in blocks if block]

    @staticmethod
    def _extract_decl_symbol_from_block(block: str) -> Tuple[str, str]:
        for raw_line in (block or "").splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith("//"):
                continue
            return RustArchiveBuilder._extract_decl_name(stripped)
        return "", ""

    def _extract_decl_blocks(self, extra_content: str) -> Dict[str, str]:
        blocks: Dict[str, str] = {}
        for block in self._split_extra_blocks(extra_content):
            _, symbol = self._extract_decl_symbol_from_block(block)
            if symbol:
                blocks[symbol] = block
        return blocks

    def _preserve_owned_declaration_blocks(
        self,
        source_name: str,
        candidate_extra: str,
        previous_extra: str,
    ) -> Tuple[str, List[str]]:
        """Restore source-owned declarations that a later repair response dropped.

        Ownership comes from `DataManager`; this protects declarations whose
        canonical home is the current C source while still allowing declarations
        owned by other modules to be pruned or imported.
        """
        previous_blocks = self._extract_decl_blocks(previous_extra)
        if not previous_blocks:
            return (candidate_extra or "").strip(), []

        current_blocks = self._extract_decl_blocks(candidate_extra)
        merged_extra = (candidate_extra or "").strip()
        restored: List[str] = []

        for symbol, block in previous_blocks.items():
            if self.data_manager.get_decl_owner(symbol) != source_name:
                continue
            if symbol in current_blocks:
                continue
            merged_extra = self._merge_extra(merged_extra, block).strip() if merged_extra else block.strip()
            restored.append(symbol)

        return merged_extra, restored

    @staticmethod
    def _match_static_mut_counter_name(line: str) -> str:
        text = (line or "").strip()
        if not text:
            return ""

        # Support `pub`, `pub(crate)` visibility prefixes.
        if text.startswith("pub("):
            close_idx = text.find(")")
            if close_idx == -1:
                return ""
            text = text[close_idx + 1 :].lstrip()
        elif text.startswith("pub "):
            text = text[4:].lstrip()

        if not text.startswith("static"):
            return ""
        text = text[len("static") :].lstrip()
        if not text.startswith("mut"):
            return ""
        text = text[len("mut") :].lstrip()
        if not text:
            return ""

        ident_token = text.split(None, 1)[0]
        ident = ident_token.split(":", 1)[0].rstrip(";")
        return ident if ident.isidentifier() else ""

    @staticmethod
    def _sanitize_non_function_content(non_function_content: str) -> str:
        """Keep test prelude declarations while filtering obvious non-declaration noise."""
        text = non_function_content.strip()
        if not text:
            return ""

        # A successfully parsed Rust item stream is already the strongest
        # available declaration boundary. Keep its original text verbatim so
        # valid item forms that are not covered by the legacy lexical whitelist
        # (for example invocation macros such as `thread_local!` or `cfg_if!`)
        # cannot disappear during archive import synchronization.
        ast_items = split_rust_top_level_items_structural(text, tmp_dir=None)
        if ast_items is not None:
            return text

        lines = text.splitlines()
        kept_lines: List[str] = []
        pending_blank = False
        seen_static_mut_names: Set[str] = set()

        def append_line(raw: str) -> None:
            nonlocal pending_blank
            kept_lines.append(raw.rstrip())
            pending_blank = False

        def append_blank() -> None:
            nonlocal pending_blank
            if kept_lines and not pending_blank:
                kept_lines.append("")
                pending_blank = True

        def collect_until_semicolon(start_idx: int) -> Tuple[List[str], int]:
            block: List[str] = []
            idx = start_idx
            while idx < len(lines):
                block.append(lines[idx].rstrip())
                if ";" in lines[idx]:
                    return block, idx + 1
                idx += 1
            return block, idx

        def collect_brace_block(start_idx: int) -> Tuple[List[str], int]:
            block: List[str] = []
            idx = start_idx
            depth = 0
            seen_open = False
            while idx < len(lines):
                ln = lines[idx]
                block.append(ln.rstrip())
                opens = ln.count("{")
                closes = ln.count("}")
                if opens > 0:
                    seen_open = True
                depth += opens
                depth -= closes
                idx += 1
                if seen_open and depth <= 0:
                    break
            return block, idx

        i = 0
        while i < len(lines):
            line = lines[i]
            s = line.strip()
            if not s:
                append_blank()
                i += 1
                continue

            if s.startswith("#[") or s.startswith("#!["):
                append_line(line)
                i += 1
                continue
            if s.startswith("//") or s.startswith("/*") or s.startswith("*/") or s.startswith("*"):
                append_line(line)
                i += 1
                continue
            stripped_vis = RustArchiveBuilder._strip_visibility_prefix(s)
            if stripped_vis.startswith("use ") or s.startswith("extern crate"):
                block, i = collect_until_semicolon(i)
                for ln in block:
                    append_line(ln)
                continue
            counter_name = RustArchiveBuilder._match_static_mut_counter_name(s)
            if counter_name:
                if counter_name in seen_static_mut_names:
                    i += 1
                    continue
                seen_static_mut_names.add(counter_name)
                append_line(line)
                i += 1
                continue

            # Preserve common module-level declaration forms used by translated C tests.
            if RustArchiveBuilder._starts_decl_keyword(s, {"const", "static", "type"}):
                block, i = collect_until_semicolon(i)
                normalized_block = RustArchiveBuilder._normalize_test_decl_block(block)
                for ln in normalized_block:
                    append_line(ln)
                continue

            if RustArchiveBuilder._starts_decl_keyword(s, {"struct", "enum", "union", "trait"}) or stripped_vis.startswith("impl"):
                block, i = collect_brace_block(i)
                for ln in block:
                    append_line(ln)
                continue

            if stripped_vis.startswith("macro_rules!"):
                block, i = collect_brace_block(i)
                for ln in block:
                    append_line(ln)
                continue

            if s.endswith(";") and " fn " not in f" {s} ":
                append_line(line)
                i += 1
                continue

            # Drop residual non-declaration fragments to avoid polluting module prelude.
            i += 1

        return "\n".join(kept_lines).strip()

    @staticmethod
    def _is_test_source(source_name: str) -> bool:
        if not source_name:
            return False
        tokens = RustArchiveBuilder._tokenize_path_for_test_detection(source_name)
        return any(token in {"test", "tests"} for token in tokens)

    @staticmethod
    def _normalize_test_decl_block(block_lines: List[str]) -> List[str]:
        if not block_lines:
            return block_lines
        first = (block_lines[0] or "").strip()
        kind, symbol = RustArchiveBuilder._extract_decl_name(first)
        merged = " ".join((ln or "").strip() for ln in block_lines)
        if kind == "static" and symbol and ".map(" in merged and "String" in merged:
            return [f"pub static mut {symbol}: [[u8; 10]; 10000] = [[0; 10]; 10000];"]
        return [ln.rstrip() for ln in block_lines]

    @staticmethod
    def _ensure_public_function(fn_code: str) -> str:
        """Promote module-level helper functions to pub for cross-module visibility."""
        lines = fn_code.splitlines(True)
        for idx, raw in enumerate(lines):
            stripped = raw.lstrip()
            if not stripped:
                continue
            if stripped.startswith("#") or stripped.startswith("//"):
                continue
            if not RustArchiveBuilder._line_starts_with_fn_decl(stripped):
                continue
            if stripped.startswith("pub ") or stripped.startswith("pub("):
                return fn_code
            indent = raw[: len(raw) - len(stripped)]
            lines[idx] = f"{indent}pub {stripped}"
            return "".join(lines)
        return fn_code

    @staticmethod
    def _trim_to_function_definition(fn_code: str) -> str:
        """Keep complete top-level function items and discard unrelated prelude items."""
        items = split_rust_top_level_items_structural(fn_code or "", tmp_dir=None)
        if items:
            functions = [item for item in items if item.item_type == "Function" and item.name]
            if functions:
                primary_name = functions[0].name
                selected = [item.code.strip() for item in functions if item.name == primary_name]
                if selected:
                    return "\n\n".join(selected).strip() + "\n"

        # Parser failures should not silently erase contiguous outer attributes.
        pending_attributes: List[str] = []
        attribute_depth = 0
        in_doc_block = False
        offset = 0
        for raw in fn_code.splitlines(True):
            stripped = raw.strip()
            if in_doc_block:
                pending_attributes.append(raw.rstrip())
                in_doc_block = "*/" not in stripped
                offset += len(raw)
                continue
            if attribute_depth > 0:
                pending_attributes.append(raw.rstrip())
                attribute_depth += stripped.count("[") - stripped.count("]")
                offset += len(raw)
                continue
            if stripped.startswith("#[") or stripped.startswith("#!["):
                pending_attributes.append(raw.rstrip())
                attribute_depth = stripped.count("[") - stripped.count("]")
                offset += len(raw)
                continue
            if stripped.startswith("///"):
                pending_attributes.append(raw.rstrip())
                offset += len(raw)
                continue
            if stripped.startswith("/**"):
                pending_attributes.append(raw.rstrip())
                in_doc_block = "*/" not in stripped
                offset += len(raw)
                continue
            if stripped and RustArchiveBuilder._line_starts_with_fn_decl(stripped):
                function_text = fn_code[offset:].strip()
                if pending_attributes:
                    function_text = "\n".join(pending_attributes + [function_text])
                return function_text.strip() + "\n"
            if stripped:
                pending_attributes = []
            offset += len(raw)
        return ""

    @staticmethod
    def _cleanup_test_module_text(module_text: str, module_name: str = "") -> str:
        """Remove duplicated test prelude declarations that conflict with dependency imports."""
        if "use crate::" not in module_text:
            return module_text

        lines = module_text.splitlines()
        # Track brace depth before each line so cleanup rules only target module-level
        # declarations and never remove nested local helpers inside function bodies.
        depth_before_line: List[int] = [0] * len(lines)
        running_depth = 0
        for idx, raw_line in enumerate(lines):
            depth_before_line[idx] = running_depth
            running_depth += raw_line.count("{") - raw_line.count("}")
            if running_depth < 0:
                running_depth = 0

        local_fn_symbols: Set[str] = set()
        for idx, raw_line in enumerate(lines):
            if depth_before_line[idx] != 0:
                continue
            stripped = raw_line.strip()
            if not RustArchiveBuilder._line_starts_with_fn_decl(stripped):
                continue
            fn_name = RustArchiveBuilder._extract_function_name_from_decl_line(stripped)
            if fn_name:
                local_fn_symbols.add(fn_name)

        imported_symbols: Set[str] = set()
        for raw_line in lines:
            _, names = RustArchiveBuilder._parse_use_crate_line(raw_line.strip())
            for name in names:
                if name.isidentifier() and name not in local_fn_symbols:
                    imported_symbols.add(name)

        _ = module_name
        if not imported_symbols and not local_fn_symbols:
            return module_text

        kept: List[str] = []
        seen_decl_symbols: Set[str] = set()
        seen_fn_symbols: Set[str] = set()
        i = 0

        def skip_brace_block(start_idx: int) -> int:
            idx = start_idx
            depth = 0
            seen_open = False
            while idx < len(lines):
                opens = lines[idx].count("{")
                closes = lines[idx].count("}")
                if opens > 0:
                    seen_open = True
                depth += opens
                depth -= closes
                idx += 1
                if seen_open and depth <= 0:
                    break
            return idx

        def drop_trailing_type_attributes() -> None:
            while kept:
                tail = kept[-1].strip()
                if tail.startswith("#[") or tail.startswith("#!") or tail.startswith("///"):
                    kept.pop()
                    continue
                break

        while i < len(lines):
            line = lines[i]
            stripped = line.strip()
            is_top_level_line = depth_before_line[i] == 0

            dep_module, dep_imports = RustArchiveBuilder._parse_use_crate_line(stripped)
            if dep_module and dep_imports:
                filtered_imports: List[str] = []
                seen_imports: Set[str] = set()
                for name in dep_imports:
                    if name in local_fn_symbols:
                        continue
                    if not name.isidentifier() or name in seen_imports:
                        continue
                    seen_imports.add(name)
                    filtered_imports.append(name)

                if filtered_imports != dep_imports:
                    if filtered_imports:
                        if len(filtered_imports) == 1:
                            kept.append(f"use crate::{dep_module}::{filtered_imports[0]};")
                        else:
                            kept.append(
                                f"use crate::{dep_module}::{{{', '.join(filtered_imports)}}};"
                            )
                    i += 1
                    continue

            kind, symbol = RustArchiveBuilder._extract_decl_name(stripped)
            if symbol:
                if symbol in seen_decl_symbols:
                    if kind in {"struct", "enum", "trait", "union"}:
                        drop_trailing_type_attributes()
                        i = skip_brace_block(i)
                    else:
                        i += 1
                    continue
                if symbol in imported_symbols:
                    # Keep local const/static fixtures to avoid reintroducing unresolved
                    # values when imported names are incomplete or unstable.
                    if kind in {"const", "static"}:
                        seen_decl_symbols.add(symbol)
                        kept.append(line)
                        i += 1
                        continue
                    if kind in {"struct", "enum", "trait", "union"}:
                        drop_trailing_type_attributes()
                        i = skip_brace_block(i)
                    else:
                        i += 1
                    continue
                seen_decl_symbols.add(symbol)

            if RustArchiveBuilder._line_starts_with_fn_decl(stripped) and is_top_level_line:
                fn_name = ""
                ids = RustArchiveBuilder._iter_identifiers(stripped)
                for idx, token in enumerate(ids[:-1]):
                    if token == "fn":
                        fn_name = ids[idx + 1]
                        break
                if not fn_name:
                    kept.append(line)
                    i += 1
                    continue
                if fn_name in seen_fn_symbols:
                    i = skip_brace_block(i)
                    continue
                seen_fn_symbols.add(fn_name)

            if stripped.startswith("impl") and imported_symbols:
                if any(RustArchiveBuilder._contains_identifier(stripped, sym) for sym in imported_symbols):
                    i = skip_brace_block(i)
                    continue

            kept.append(line)
            i += 1

        body = "\n".join(kept).strip()
        # Keep cleanup generic: do not apply symbol-name-specific rewrites.

        return body.strip() + "\n"

    @staticmethod
    def _drop_self_module_use_imports(module_text: str, module_name: str) -> str:
        """Remove `use crate::<self_module>::...` imports that reimport local symbols.

        This prevents E0255 conflicts where a module imports symbols from itself,
        then defines those symbols again in the same module.
        """
        if not module_text or not module_name:
            return module_text

        lines = module_text.splitlines()
        rewritten: List[str] = []

        for line in lines:
            stripped = line.strip()
            dep_module, _dep_imports = RustArchiveBuilder._parse_use_crate_line(stripped)
            if dep_module == module_name:
                # Drop all self-module imports unconditionally.
                continue
            rewritten.append(line)

        body = "\n".join(rewritten).strip()
        if not body:
            return ""
        return body + "\n"

    @staticmethod
    def _normalize_multiline_use_statements(module_text: str) -> str:
        """Collapse multi-line `use ...::{ ... };` blocks before import dedupe."""
        lines = (module_text or "").splitlines()
        normalized: List[str] = []
        i = 0
        while i < len(lines):
            line = lines[i]
            stripped = line.strip()
            starts_use = stripped.startswith("use ") or stripped.startswith("pub use ")
            if not starts_use:
                normalized.append(line)
                i += 1
                continue

            block = [line]
            i += 1
            while ";" not in block[-1] and i < len(lines):
                block.append(lines[i])
                i += 1

            if len(block) == 1:
                normalized.append(block[0])
                continue

            collapsed = " ".join(part.strip() for part in block if part.strip())
            normalized.append(collapsed)

        return "\n".join(normalized)

    @staticmethod
    def _parse_use_line_for_dedupe(line: str) -> Tuple[str, List[str]]:
        """Parse `use` lines for canonical rendering without changing `self`.

        In a grouped import, `self` is syntax that imports the base module. Turning
        it into the base module's final path segment changes the path from
        `crate::ast::{self, UnitAst}` to `crate::ast::{ast, UnitAst}`, which asks
        Rust for a non-existent `crate::ast::ast` child module.
        """
        stripped = (line or "").strip()
        if not stripped or not stripped.endswith(";"):
            return "", []

        payload = stripped[:-1].strip()
        if payload.startswith("pub "):
            payload = payload[4:].lstrip()
        if not payload.startswith("use "):
            return "", []

        clause = payload[4:].strip()
        group_marker = "::{"
        if clause.endswith("}") and group_marker in clause:
            base_path, grouped = clause.rsplit(group_marker, 1)
            grouped = grouped[:-1]
            imports = [
                RustArchiveBuilder._collapse_whitespace(item.strip())
                for item in RustArchiveBuilder._split_top_level_items(grouped)
                if item.strip()
            ]
            return base_path.strip(), imports

        if "::" in clause:
            base_path, token = clause.rsplit("::", 1)
            token = RustArchiveBuilder._collapse_whitespace(token.strip())
            return base_path.strip(), [token] if token else []
        return clause, []

    @staticmethod
    def _dedupe_use_statements(module_text: str) -> str:
        """Drop duplicate `use ...;` lines introduced by iterative merges.

        Also canonicalize equivalent forms like `use a::x;` and `use a::{x};`
        to prevent E0252 from syntax-only duplication.
        """
        module_text = RustArchiveBuilder._normalize_multiline_use_statements(module_text)
        lines = module_text.splitlines()
        seen_use_keys: Set[str] = set()
        kept: List[str] = []
        grouped_symbols: Dict[str, Dict[str, str]] = defaultdict(dict)
        grouped_order: List[str] = []
        seen_import_identities: Set[Tuple[str, str]] = set()
        marker_prefix = "__USE_GROUP_MARKER__"
        marker_index = 0

        def can_group_use(stripped: str, base_path: str, symbols: List[str]) -> bool:
            if not base_path or not symbols:
                return False
            if stripped.startswith("pub use "):
                return False
            if any("*" in symbol or "{" in symbol or "}" in symbol for symbol in symbols):
                return False
            return True

        def has_immediate_outer_attr(idx: int) -> bool:
            j = idx - 1
            if j < 0:
                return False
            stripped_prev = lines[j].strip()
            return stripped_prev.startswith("#[") or stripped_prev.startswith("#![")

        def local_binding(base_path: str, token: str) -> str:
            normalized = RustArchiveBuilder._collapse_whitespace(token)
            if " as " in normalized:
                alias = normalized.rsplit(" as ", 1)[1].strip()
                return alias if alias.isidentifier() else normalized
            if normalized == "self":
                name = base_path.rsplit("::", 1)[-1].strip()
                return name if name.isidentifier() else normalized
            name = normalized.rsplit("::", 1)[-1].strip()
            return name if name.isidentifier() else normalized

        def import_identity(base_path: str, token: str) -> Tuple[str, str]:
            normalized = RustArchiveBuilder._collapse_whitespace(token)
            imported = normalized
            if " as " in normalized:
                imported = normalized.rsplit(" as ", 1)[0].strip()
            if imported == "self":
                full_path = base_path
            else:
                full_path = f"{base_path}::{imported}" if base_path else imported
            return (
                RustArchiveBuilder._collapse_whitespace(full_path),
                local_binding(base_path, normalized),
            )

        for idx, line in enumerate(lines):
            stripped = line.strip()
            starts_use = stripped.startswith("use ") or stripped.startswith("pub use ")
            if starts_use and has_immediate_outer_attr(idx):
                kept.append(line)
                continue

            base_path, symbols = RustArchiveBuilder._parse_use_line_for_dedupe(stripped)
            if can_group_use(stripped, base_path, symbols):
                if base_path not in grouped_symbols:
                    grouped_order.append(base_path)
                    marker = f"{marker_prefix}{marker_index}"
                    marker_index += 1
                    kept.append(marker)
                grouped = grouped_symbols[base_path]
                for symbol in symbols:
                    if not symbol:
                        continue
                    identity = import_identity(base_path, symbol)
                    if identity in seen_import_identities:
                        continue
                    seen_import_identities.add(identity)
                    binding = local_binding(base_path, symbol)
                    previous = grouped.get(binding)
                    if previous is None:
                        grouped[binding] = symbol
                    elif " as " in symbol and " as " not in previous:
                        grouped[binding] = symbol
                    elif " as " in symbol and " as " in previous:
                        grouped[binding] = symbol
                continue

            if base_path:
                key = RustArchiveBuilder._collapse_whitespace(stripped)
                if key in seen_use_keys:
                    continue
                seen_use_keys.add(key)
            kept.append(line)

        grouped_lines: Dict[str, str] = {}
        for base_path in grouped_order:
            symbols = sorted(grouped_symbols.get(base_path, {}).values())
            if not symbols:
                continue
            if len(symbols) == 1 and symbols[0] != "self":
                grouped_lines[base_path] = f"use {base_path}::{symbols[0]};"
            else:
                grouped_lines[base_path] = f"use {base_path}::{{{', '.join(symbols)}}};"

        resolved: List[str] = []
        group_cursor = 0
        for line in kept:
            if line.startswith(marker_prefix):
                if group_cursor < len(grouped_order):
                    base_path = grouped_order[group_cursor]
                    group_cursor += 1
                    grouped = grouped_lines.get(base_path)
                    if grouped:
                        resolved.append(grouped)
                continue
            resolved.append(line)

        return "\n".join(resolved).rstrip() + "\n"

    def _build_source_template(self, archive: Dict[str, Dict[str, str]], source_name: str) -> str:
        return self._renderer().build_source_template(archive, source_name)

    def build_archive_from_module_sources(
        self,
        module_sources: Dict[str, str],
        previous_archive: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> Dict[str, Dict[str, str]]:
        """Derive function scheduling buckets from authoritative Rust modules."""
        previous_archive = previous_archive or {}
        derived: Dict[str, Dict[str, str]] = {}
        for source_name, module_text in module_sources.items():
            split = split_rust_code_structural(module_text, tmp_dir=None)
            record_ast_split_result(split.ast_ok, split.fallback_used)
            bucket: Dict[str, str] = {}
            if split.non_function_content.strip():
                extra = split.non_function_content.strip()
                bucket["extra"] = extra if extra.endswith("\n") else extra + "\n"

            previous_keys_by_rust_name: Dict[str, List[str]] = defaultdict(list)
            for archive_key, code in (previous_archive.get(source_name, {}) or {}).items():
                if archive_key == "extra":
                    continue
                rust_name = self._extract_rust_function_name_from_code(code)
                if rust_name:
                    previous_keys_by_rust_name[
                        canonical_rust_identifier(rust_name)
                    ].append(archive_key)

            for rust_name, code in split.function_content_dict.items():
                rust_identity = canonical_rust_identifier(rust_name)
                previous_keys = previous_keys_by_rust_name.get(rust_identity, [])
                archive_key = (
                    previous_keys[0]
                    if len(previous_keys) == 1
                    else rust_identity
                )
                normalized = code.strip()
                if not self._is_test_source(source_name):
                    normalized = self._ensure_public_function(normalized + "\n").strip()
                bucket[archive_key] = normalized if normalized.endswith("\n") else normalized + "\n"
            derived[source_name] = bucket
        return derived

    def _build_module_sources(
        self,
        archive: Dict[str, Dict[str, str]],
        include_files: List[str],
    ) -> Tuple[Dict[str, str], Dict[str, str]]:
        return self._renderer().build_module_sources(archive, include_files)

    @staticmethod
    def _build_std_imports(current_body: str) -> List[str]:
        # No hardcoded std symbol -> import path mapping here.
        # Keep std imports model/compiler-driven for better generalization.
        _ = current_body
        return []

    @staticmethod
    def _extract_type_declaration_fingerprints(extra_content: str) -> Dict[str, str]:
        """Return canonical syn-AST fingerprints for unambiguous type declarations."""
        items = split_rust_top_level_items_structural(extra_content or "", tmp_dir=None)
        if not items:
            return {}

        fingerprints_by_name: Dict[str, Set[str]] = defaultdict(set)
        supported_kinds = {"Struct", "Enum", "Union", "Type"}
        for item in items:
            if item.item_type not in supported_kinds or not item.name or not item.canonical:
                continue
            payload = f"{item.item_type}:{item.canonical}"
            fingerprint = hashlib.sha256(payload.encode("utf-8", errors="ignore")).hexdigest()
            fingerprints_by_name[item.name].add(fingerprint)

        return {
            name: next(iter(fingerprints))
            for name, fingerprints in fingerprints_by_name.items()
            if len(fingerprints) == 1
        }

    def _extract_export_names(self, source_name: str, source_bucket: Dict[str, str]) -> Set[str]:
        names: Set[str] = set()
        for name in source_bucket:
            if name != "extra" and name.isidentifier():
                names.add(name)

        extra = source_bucket.get("extra", "")
        if extra:
            # Track public type-level symbols declared in module prelude code.
            for raw in extra.splitlines():
                stripped = raw.strip()
                if not stripped.startswith("pub"):
                    continue
                kind, symbol = RustArchiveBuilder._extract_decl_name(stripped)
                if kind in {"struct", "enum", "trait", "type", "const", "static", "union"} and symbol:
                    owner = self.data_manager.get_decl_owner(symbol)
                    if owner and owner != source_name:
                        continue
                    names.add(symbol)
        return names

    def _build_dependency_imports(
        self,
        current_body: str,
        archive: Dict[str, Dict[str, str]],
        dep_sources: List[str],
        module_name_resolver=None,
    ) -> List[str]:
        if not dep_sources or not self.enable_dependency_import_guessing:
            return []

        dep_exports = {
            dep: self._extract_export_names(dep, archive.get(dep, {}))
            for dep in dep_sources
        }

        name_owner_count: Dict[str, int] = defaultdict(int)
        for names in dep_exports.values():
            for name in names:
                name_owner_count[name] += 1

        local_declared_names: Set[str] = set()
        for raw in current_body.splitlines():
            stripped = raw.strip()
            if not stripped:
                continue
            if RustArchiveBuilder._line_starts_with_fn_decl(stripped):
                ids = RustArchiveBuilder._iter_identifiers(stripped)
                for idx, token in enumerate(ids[:-1]):
                    if token == "fn":
                        local_declared_names.add(ids[idx + 1])
                        break
            _, symbol = RustArchiveBuilder._extract_decl_name(stripped)
            if symbol:
                local_declared_names.add(symbol)

        existing_dep_imports: Dict[str, Set[str]] = defaultdict(set)
        for raw in current_body.splitlines():
            mod_name, imports = RustArchiveBuilder._parse_use_crate_line(raw.strip())
            if not mod_name:
                continue
            for imported_name in imports:
                if imported_name.isidentifier():
                    existing_dep_imports[mod_name].add(imported_name)

        dep_imports: List[str] = []
        for dep in dep_sources:
            module_name = (
                module_name_resolver(dep)
                if callable(module_name_resolver)
                else normalize_rust_module_name(dep)
            )
            already_imported = existing_dep_imports.get(module_name, set())
            used_names = []
            for name in sorted(dep_exports.get(dep, set())):
                if name_owner_count.get(name, 0) != 1:
                    continue
                if name in local_declared_names:
                    continue
                if name in already_imported:
                    continue
                if RustArchiveBuilder._contains_identifier(current_body, name):
                    used_names.append(name)

            if used_names:
                dep_imports.append(f"use crate::{module_name}::{{{', '.join(used_names)}}};")

        return dep_imports

    @staticmethod
    def _prune_shadowed_extra(
        extra_content: str,
        dep_exports_by_module: Dict[str, Set[str]],
        hinted_dep_modules: Optional[Set[str]] = None,
        dep_declarations_by_module: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> Tuple[str, List[str]]:
        """Remove only AST-equivalent local types with one explicit provider."""
        text = (extra_content or "").strip()
        if not text or not dep_exports_by_module:
            return text, []

        explicit_providers: Dict[str, Set[str]] = defaultdict(set)
        normalized_imports = RustArchiveBuilder._normalize_multiline_use_statements(text)
        for raw in normalized_imports.splitlines():
            dep_module, imported_names = RustArchiveBuilder._parse_use_crate_line(raw.strip())
            if not dep_module or dep_module not in dep_exports_by_module:
                continue
            for name in imported_names:
                if name in dep_exports_by_module.get(dep_module, set()):
                    explicit_providers[name].add(dep_module)

        # Dependency hints are useful for proposing imports, but are not proof that
        # a local declaration is a duplicate of any dependency declaration.
        _ = hinted_dep_modules
        local_declarations = RustArchiveBuilder._extract_type_declaration_fingerprints(text)
        dependency_declarations = dep_declarations_by_module or {}
        shadow_symbols: Set[str] = set()
        for symbol, providers in explicit_providers.items():
            if len(providers) != 1:
                continue
            provider = next(iter(providers))
            local_fingerprint = local_declarations.get(symbol)
            provider_fingerprint = dependency_declarations.get(provider, {}).get(symbol)
            if local_fingerprint and local_fingerprint == provider_fingerprint:
                shadow_symbols.add(symbol)

        if not shadow_symbols:
            cleaned, _ = RustArchiveBuilder._filter_use_imports_shadowed_by_local_decls(text)
            return cleaned, []

        lines = text.splitlines()
        kept: List[str] = []
        removed: List[str] = []
        i = 0

        def drop_trailing_type_attributes() -> None:
            while kept:
                tail = kept[-1].strip()
                if tail.startswith("#[") or tail.startswith("#!") or tail.startswith("///"):
                    kept.pop()
                    continue
                break

        def skip_brace_block(start_idx: int) -> int:
            idx = start_idx
            depth = 0
            seen_open = False
            while idx < len(lines):
                opens = lines[idx].count("{")
                closes = lines[idx].count("}")
                if opens > 0:
                    seen_open = True
                depth += opens
                depth -= closes
                idx += 1
                if seen_open and depth <= 0:
                    break
            return idx

        def skip_until_semicolon(start_idx: int) -> int:
            idx = start_idx
            while idx < len(lines):
                if ";" in lines[idx]:
                    return idx + 1
                idx += 1
            return idx

        while i < len(lines):
            stripped = (lines[i] or "").strip()
            kind, symbol = RustArchiveBuilder._extract_decl_name(stripped)
            if symbol and symbol in shadow_symbols and kind in {"type", "struct", "enum", "trait", "union"}:
                removed.append(symbol)
                if kind in {"struct", "enum", "trait", "union"}:
                    drop_trailing_type_attributes()
                    i = skip_brace_block(i)
                    continue
                i = skip_until_semicolon(i)
                continue

            kept.append(lines[i].rstrip())
            i += 1

        cleaned = "\n".join(kept).strip()
        cleaned, _ = RustArchiveBuilder._filter_use_imports_shadowed_by_local_decls(cleaned)
        return cleaned, sorted(set(removed))

    def _build_source_body_for_import_sync(
        self,
        source_name: str,
        per_source: Dict[str, str],
    ) -> str:
        is_test_source = self._is_test_source(source_name)
        extra_content = (per_source.get("extra", "") or "").strip()
        if is_test_source:
            extra_content = self._sanitize_non_function_content(extra_content)

        fn_body_chunks: List[str] = []
        for fn_name, fn_code in per_source.items():
            if fn_name == "extra":
                continue
            normalized_fn = (fn_code or "").strip()
            trimmed_fn = self._trim_to_function_definition(normalized_fn)
            normalized_fn = trimmed_fn.strip() if trimmed_fn else ""
            if not normalized_fn:
                continue
            if not is_test_source:
                normalized_fn = self._ensure_public_function(normalized_fn + "\n").strip()
            fn_body_chunks.append(normalized_fn)

        body_chunks: List[str] = []
        if extra_content:
            body_chunks.append(extra_content)
        body_chunks.extend(fn_body_chunks)
        return "\n\n".join(body_chunks)

    def _persist_imports_for_source(
        self,
        archive: Dict[str, Dict[str, str]],
        source_name: str,
        include_file_set: Set[str],
    ) -> None:
        per_source = archive.get(source_name)
        if not isinstance(per_source, dict):
            return

        current_body = self._build_source_body_for_import_sync(source_name, per_source)
        dep_sources = self._collect_source_dependency_sources(source_name, include_file_set)
        module_names = RustModuleNameRegistry(archive.keys())

        dep_exports_by_module = {
            module_names.module_for_source(dep): self._extract_export_names(dep, archive.get(dep, {}))
            for dep in dep_sources
        }
        dep_declarations_by_module = {
            module_names.module_for_source(dep): self._extract_type_declaration_fingerprints(
                (archive.get(dep, {}) or {}).get("extra", "")
            )
            for dep in dep_sources
        }
        old_extra = (per_source.get("extra", "") or "").strip()
        cleaned_extra, removed_shadowed = self._prune_shadowed_extra(
            old_extra,
            dep_exports_by_module,
            hinted_dep_modules=(
                {module_names.module_for_source(dep) for dep in dep_sources}
                if self.enable_dependency_import_guessing
                else None
            ),
            dep_declarations_by_module=dep_declarations_by_module,
        )
        cleaned_extra, restored_owned = self._preserve_owned_declaration_blocks(
            source_name,
            cleaned_extra,
            old_extra,
        )
        if cleaned_extra != old_extra:
            per_source["extra"] = (cleaned_extra + "\n") if cleaned_extra else ""
            current_body = self._build_source_body_for_import_sync(source_name, per_source)
            if removed_shadowed or restored_owned:
                self.logger.info(
                    f"[SHADOW-PRUNE-SYNC] {source_name} removed={','.join(removed_shadowed[:8])} restored={','.join(restored_owned[:8])}"
                )

        std_imports = self._build_std_imports(current_body)
        dep_imports = self._build_dependency_imports(
            current_body,
            archive,
            dep_sources,
            module_name_resolver=module_names.module_for_source,
        )

        import_lines = [line.strip() for line in (std_imports + dep_imports) if line.strip()]
        if not import_lines:
            return

        old_extra = (per_source.get("extra", "") or "").strip()
        merged_extra = old_extra
        for line in import_lines:
            if merged_extra:
                merged_extra = self._merge_extra(merged_extra, line).strip()
            else:
                merged_extra = line

        if not merged_extra:
            return

        module_name = module_names.module_for_source(source_name)
        merged_extra = self._drop_self_module_use_imports(merged_extra, module_name)
        merged_extra = self._dedupe_use_statements(merged_extra).strip()
        merged_extra, restored_owned_after_import = self._preserve_owned_declaration_blocks(
            source_name,
            merged_extra,
            old_extra,
        )
        normalized_extra = merged_extra if merged_extra.endswith("\n") else merged_extra + "\n"
        if normalized_extra != per_source.get("extra", ""):
            per_source["extra"] = normalized_extra
            if restored_owned_after_import:
                self.logger.info(
                    f"[OWNER-DECL-RESTORE-SYNC] {source_name} restored={','.join(restored_owned_after_import[:8])}"
                )

    def sync_archive_imports(
        self,
        archive: Dict[str, Dict[str, str]],
        include_files: Optional[List[str]] = None,
        sources_to_sync: Optional[List[str]] = None,
    ) -> None:
        """Persist crate-local imports back into archive `extra` fields.

        Verification/export reads module text from the archive, so import sync is
        deliberately written back to the archive instead of being a transient
        rendering-only step.
        """
        if not isinstance(archive, dict):
            return

        if sources_to_sync is not None:
            allowed_sources = set(include_files or archive.keys())
            sources = [
                name
                for name in dict.fromkeys(sources_to_sync)
                if name in archive and name in allowed_sources
            ]
        elif include_files:
            sources = [name for name in include_files if name in archive]
        else:
            sources = [name for name in self.source_names if name in archive]
            if not sources:
                sources = [name for name in archive.keys() if isinstance(archive.get(name), dict)]

        include_file_set = set(include_files or sources)
        alias_scope = (
            [name for name in include_files if name in archive]
            if include_files
            else sources
        )
        self._prune_cross_module_rust_fn_aliases(archive, alias_scope)
        for source_name in sources:
            self._persist_imports_for_source(archive, source_name, include_file_set)

    def _prune_cross_module_rust_fn_aliases(
        self,
        archive: Dict[str, Dict[str, str]],
        sources: List[str],
    ) -> None:
        by_rust_fn: Dict[str, List[Tuple[str, str, str, bool]]] = defaultdict(list)
        data_manager = getattr(self, "data_manager", None)

        for source_name in sources:
            bucket = archive.get(source_name)
            if not isinstance(bucket, dict):
                continue
            for archive_key, code in bucket.items():
                if archive_key == "extra" or not (code or "").strip():
                    continue
                rust_fn_name = self._extract_rust_function_name_from_code(code)
                if not rust_fn_name:
                    continue
                mapped_source = ""
                if data_manager is not None:
                    try:
                        mapped_source = data_manager.get_source_name_by_func_name(
                            archive_key,
                            respect_scope=False,
                        )
                    except Exception:
                        mapped_source = ""
                    if not mapped_source:
                        try:
                            mapped_source = data_manager.get_source_name_by_func_name(
                                rust_fn_name,
                                respect_scope=False,
                            )
                        except Exception:
                            mapped_source = ""
                has_owner_hint = bool(mapped_source and mapped_source == source_name)
                by_rust_fn[canonical_rust_identifier(rust_fn_name)].append(
                    (source_name, archive_key, code, has_owner_hint)
                )

        for rust_fn_name, records in by_rust_fn.items():
            if len(records) < 2:
                continue
            owner_hints = []
            seen = set()
            for source_name, _archive_key, _code, has_owner_hint in records:
                if has_owner_hint and source_name not in seen:
                    seen.add(source_name)
                    owner_hints.append(source_name)
            if len(owner_hints) != 1:
                continue

            canonical_source = owner_hints[0]
            canonical_code = ""
            for source_name, _archive_key, code, has_owner_hint in records:
                if source_name == canonical_source and has_owner_hint:
                    canonical_code = code
                    break
            if not canonical_code:
                continue

            dropped: List[str] = []
            for source_name, archive_key, code, _has_owner_hint in records:
                if source_name == canonical_source:
                    continue
                # Rust function names are module-scoped.  A matching bare name
                # in another module is not an alias unless the stored function
                # is also the same implementation.  This protects legitimate
                # same-named C statics and generated module-local helpers.
                if self._collapse_whitespace(code) != self._collapse_whitespace(
                    canonical_code
                ):
                    continue
                if not self._should_replace_same_rust_fn_alias(code, canonical_code):
                    continue
                bucket = archive.get(source_name)
                if isinstance(bucket, dict) and archive_key in bucket:
                    bucket.pop(archive_key, None)
                    dropped.append(f"{source_name}:{archive_key}")

            if dropped:
                self.logger.info(
                    f"[RUST-FN-CROSS-OWNER-PRUNE] rust_fn={rust_fn_name} owner={canonical_source} dropped={','.join(dropped[:8])}"
                )

    @staticmethod
    def _collect_response_local_helpers(
        target_name: str,
        function_content_dict: Dict[str, str],
    ) -> Set[str]:
        if not target_name or target_name not in function_content_dict:
            return set()

        referenced: Set[str] = {target_name}
        pending: List[str] = [target_name]
        available_names = set(function_content_dict.keys())

        while pending:
            current = pending.pop()
            body = function_content_dict.get(current, "")
            if not body:
                continue
            for candidate in available_names - referenced:
                if RustArchiveBuilder._contains_identifier(body, candidate):
                    referenced.add(candidate)
                    pending.append(candidate)

        referenced.discard(target_name)
        return referenced

    @staticmethod
    def _collect_response_local_helpers_for_roots(
        target_names: Set[str],
        function_content_dict: Dict[str, str],
    ) -> Set[str]:
        helper_names: Set[str] = set()
        for target_name in target_names:
            helper_names.update(
                RustArchiveBuilder._collect_response_local_helpers(
                    target_name,
                    function_content_dict,
                )
            )
        return helper_names

    @staticmethod
    def _is_path_separator(ch: str) -> bool:
        return ch in {"/", "_", "-"}

    @staticmethod
    def _normalize_token_for_case(text: str) -> str:
        return "".join(ch.lower() for ch in text if ch.isalnum() or ch == "_")

    @staticmethod
    def _use_imports_symbol(line: str, base_path: str, symbol: str) -> bool:
        parsed_base, imports = RustArchiveBuilder._parse_use_line(line)
        if parsed_base != base_path:
            return False
        return symbol in imports

    @staticmethod
    def _line_declares_static_mut(line: str, name: str) -> bool:
        text = RustArchiveBuilder._strip_visibility_prefix((line or "").strip())
        if not text.startswith("static"):
            return False
        rest = text[len("static") :].lstrip()
        if not rest.startswith("mut"):
            return False
        rest = rest[len("mut") :].lstrip()
        if not rest:
            return False
        token = rest.split(None, 1)[0]
        ident = token.split(":", 1)[0].rstrip(";")
        return ident == name

    @staticmethod
    def _replace_prefixed_numeric_identifier(text: str, prefix: str, replacement_prefix: str) -> str:
        if not text:
            return text

        out: List[str] = []
        i = 0
        n = len(text)
        plen = len(prefix)

        while i < n:
            boundary_left = i == 0 or not RustArchiveBuilder._is_ident_char(text[i - 1])
            if boundary_left and text.startswith(prefix, i):
                j = i + plen
                k = j
                while k < n and text[k].isdigit():
                    k += 1
                boundary_right = k == n or not RustArchiveBuilder._is_ident_char(text[k])
                if k > j and boundary_right:
                    out.append(replacement_prefix)
                    out.append(text[j:k])
                    i = k
                    continue
            out.append(text[i])
            i += 1

        return "".join(out)

    @staticmethod
    def _rewrite_fetch_add_counter_lines(text: str) -> str:
        _ = text
        return text or ""

    @staticmethod
    def _rewrite_counter_increment_lines(text: str) -> str:
        _ = text
        return text or ""

    @staticmethod
    def _strip_use_crate_lines(text: str) -> str:
        kept: List[str] = []
        for line in (text or "").splitlines():
            stripped = line.strip()
            base_path, _ = RustArchiveBuilder._parse_use_line(stripped)
            if base_path.startswith("crate::"):
                continue
            kept.append(line)
        return "\n".join(kept)
