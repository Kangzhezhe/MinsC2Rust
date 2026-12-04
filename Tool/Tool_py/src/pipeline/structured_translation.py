"""Flat XML transport for structured translation generation and repair."""

import html
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Dict, Tuple


def _xml_attr(value: object) -> str:
    return html.escape(str(value or ""), quote=True)


def _cdata(value: object) -> str:
    text = str(value or "")
    return "<![CDATA[" + text.replace("]]>", "]]]]><![CDATA[>") + "]]>"


@dataclass(frozen=True)
class StructuredUnit:
    unit_id: str
    owner: str
    kind: str
    name: str
    allow: Tuple[str, ...]
    code: str
    language: str = "rust"
    storage_key: str = field(default="", compare=False, repr=False)
    repeatable: bool = False


@dataclass(frozen=True)
class StructuredDiagnostic:
    code: str
    owner: str
    line: int
    message: str


@dataclass(frozen=True)
class StructuredModuleName:
    source: str
    rust_module: str

    @property
    def import_path(self) -> str:
        return f"crate::{self.rust_module}"


@dataclass(frozen=True)
class StructuredChange:
    action: str
    owner: str
    ref: str
    code: str
    kind: str = ""
    name: str = ""
    signature: str = ""
    reason: str = ""
    caller_action: str = ""


@dataclass(frozen=True)
class StructuredResponse:
    is_structured: bool
    changes: Tuple[StructuredChange, ...] = ()
    handoff: str = ""
    error: str = ""
    legacy_response: str = ""


@dataclass(frozen=True)
class StructuredTranslationContext:
    mode: str
    revision: str
    writable_sources: Tuple[str, ...]
    known_sources: Tuple[str, ...]
    units: Tuple[StructuredUnit, ...]
    module_names: Tuple[StructuredModuleName, ...] = ()
    diagnostics: Tuple[StructuredDiagnostic, ...] = ()
    instruction: str = ""
    target_unit_id: str = ""
    schema_version: str = "1"
    allow_legacy_response: bool = True
    require_referenced_changes: bool = False
    module_repair_context: Any = field(default=None, compare=False, repr=False)

    def unit_map(self) -> Dict[str, StructuredUnit]:
        return {unit.unit_id: unit for unit in self.units if unit.unit_id}

    def render_request(self) -> str:
        attrs = [
            f'v="{_xml_attr(self.schema_version)}"',
            f'mode="{_xml_attr(self.mode)}"',
            f'rev="{_xml_attr(self.revision)}"',
            f'writable="{_xml_attr(",".join(self.writable_sources))}"',
        ]
        if self.target_unit_id:
            attrs.append(f'target="{_xml_attr(self.target_unit_id)}"')
        lines = ["<request " + " ".join(attrs) + ">"]
        if self.instruction.strip():
            lines.append("  <instruction>" + _cdata(self.instruction.strip()) + "</instruction>")
        for module_name in self.module_names:
            lines.append(
                "  <module "
                + f'source="{_xml_attr(module_name.source)}" '
                + f'rust="{_xml_attr(module_name.rust_module)}" '
                + f'import="{_xml_attr(module_name.import_path)}" />'
            )
        for unit in self.units:
            unit_attrs = [
                f'id="{_xml_attr(unit.unit_id)}"',
                f'owner="{_xml_attr(unit.owner)}"',
                f'kind="{_xml_attr(unit.kind)}"',
                f'name="{_xml_attr(unit.name)}"',
                f'label="{_xml_attr(unit.owner + "::" + unit.name)}"',
                f'allow="{_xml_attr(",".join(unit.allow))}"',
            ]
            if unit.language != "rust":
                unit_attrs.append(f'lang="{_xml_attr(unit.language)}"')
            if unit.repeatable:
                unit_attrs.append('repeatable="true"')
            lines.append(
                "  <unit "
                + " ".join(unit_attrs)
                + ">"
                + _cdata(unit.code)
                + "</unit>"
            )
        for diagnostic in self.diagnostics:
            lines.append(
                "  <error "
                + f'code="{_xml_attr(diagnostic.code)}" '
                + f'owner="{_xml_attr(diagnostic.owner)}" '
                + f'line="{int(diagnostic.line or 0)}">'
                + _cdata(diagnostic.message)
                + "</error>"
            )
        lines.append("</request>")
        return "\n".join(lines)


class StructuredTranslationProtocol:
    """Parse flat XML responses while retaining a legacy plain-Rust fallback."""

    @staticmethod
    def _opening_tag_end(text: str, start: int) -> int:
        """Find a tag terminator without treating `>` inside quotes as syntax."""
        quote = ""
        for index in range(start, len(text)):
            char = text[index]
            if quote:
                if char == quote:
                    quote = ""
                continue
            if char in {'"', "'"}:
                quote = char
                continue
            if char == ">":
                return index
        return -1

    @staticmethod
    def _decode_rejected_unit_body(body: str) -> str:
        """Decode a unit body for diagnostics without making it authoritative."""
        text = str(body or "").strip()
        if text.startswith("<![CDATA["):
            text = text[len("<![CDATA[") :]
            if text.endswith("]]>"):
                text = text[:-3]
            text = text.replace("]]]]><![CDATA[>", "]]>")
            return text.strip()
        return (
            text.replace("&lt;", "<")
            .replace("&gt;", ">")
            .replace("&quot;", '"')
            .replace("&apos;", "'")
            .replace("&amp;", "&")
            .strip()
        )

    def recover_rejected_unit_drafts(
        self,
        response: str,
        context: StructuredTranslationContext,
    ) -> Tuple[StructuredChange, ...]:
        """Recover referenced unit bodies from malformed XML for diagnostics.

        This intentionally does not run normal protocol validation and its
        output must never be merged into the archive. It only preserves model
        work for a later repair agent when the enclosing XML or CDATA is broken.
        """
        text = str(response or "")
        lowered = text.lower()
        units = context.unit_map()
        drafts = []
        cursor = 0
        while cursor < len(text):
            start = lowered.find("<unit", cursor)
            if start < 0:
                break
            boundary = start + len("<unit")
            if boundary < len(text) and text[boundary] not in " \t\r\n/>":
                cursor = boundary
                continue
            opening_end = self._opening_tag_end(text, boundary)
            if opening_end < 0:
                break
            opening = text[start : opening_end + 1]
            cursor = opening_end + 1
            if opening.rstrip().endswith("/>"):
                continue
            try:
                opening_node = ET.fromstring(opening[:-1].rstrip() + " />")
            except ET.ParseError:
                continue
            ref = str(opening_node.attrib.get("ref", "") or "").strip()
            referenced = units.get(ref)
            if referenced is None:
                continue

            closing_start = lowered.find("</unit", opening_end + 1)
            if closing_start < 0:
                boundaries = [
                    position
                    for position in (
                        lowered.find("<unit", opening_end + 1),
                        lowered.find("</response", opening_end + 1),
                    )
                    if position >= 0
                ]
                body_end = min(boundaries) if boundaries else len(text)
                cursor = body_end
            else:
                body_end = closing_start
                closing_end = self._opening_tag_end(text, closing_start + 2)
                cursor = closing_end + 1 if closing_end >= 0 else body_end
            code = self._decode_rejected_unit_body(
                text[opening_end + 1 : body_end]
            )
            if not code:
                continue
            drafts.append(
                StructuredChange(
                    action=str(opening_node.attrib.get("action", "") or "").strip().lower(),
                    owner=referenced.owner,
                    ref=ref,
                    code=code,
                    kind=referenced.kind,
                    name=referenced.name,
                )
            )
        return tuple(drafts)

    @staticmethod
    def _escape_unwrapped_unit_bodies(xml_text: str) -> str:
        entity = re.compile(
            r"&(?!#\d+;|#x[0-9A-Fa-f]+;|amp;|lt;|gt;|apos;|quot;)"
        )

        def replace_body(match: re.Match) -> str:
            opening, body, closing = match.groups()
            stripped = body.strip()
            if stripped.startswith("<![CDATA[") and stripped.endswith("]]>"):
                return match.group(0)
            escaped = entity.sub("&amp;", body)
            escaped = escaped.replace("<", "&lt;").replace(">", "&gt;")
            return opening + escaped + closing

        return re.sub(
            r"(<unit\b[^>]*>)(.*?)(</unit>)",
            replace_body,
            str(xml_text or ""),
            flags=re.DOTALL,
        )

    @staticmethod
    def _escape_unwrapped_text_bodies(xml_text: str) -> str:
        """Recover model-authored diagnostic text that was not XML-escaped."""
        entity = re.compile(
            r"&(?!#\d+;|#x[0-9A-Fa-f]+;|amp;|lt;|gt;|apos;|quot;)"
        )

        def replace_body(match: re.Match) -> str:
            opening, _tag, body, closing = match.groups()
            stripped = body.strip()
            if stripped.startswith("<![CDATA[") and stripped.endswith("]]>"):
                return match.group(0)
            escaped = entity.sub("&amp;", body)
            escaped = escaped.replace("<", "&lt;").replace(">", "&gt;")
            return opening + escaped + closing

        return re.sub(
            r"(<(handoff|error)\b[^>]*>)(.*?)(</\2\s*>)",
            replace_body,
            str(xml_text or ""),
            flags=re.DOTALL | re.IGNORECASE,
        )

    @staticmethod
    def _response_xml(response: str) -> str:
        text = str(response or "").strip()
        fenced = re.fullmatch(r"```(?:xml)?\s*(.*?)\s*```", text, re.DOTALL | re.IGNORECASE)
        if fenced:
            text = fenced.group(1).strip()
        text = re.sub(r"\]\]>\s*</CDATA\s*>", "]]>", text, flags=re.IGNORECASE)
        start = text.find("<response")
        if start < 0:
            closing = text.rfind("</response>")
            incomplete = (
                text[: closing + len("</response>")].strip()
                if closing >= 0
                else text
            )
            first_child_positions = [
                position
                for position in (
                    incomplete.find("<unit"),
                    incomplete.find("<handoff"),
                )
                if position >= 0
            ]
            if not first_child_positions:
                return ""
            first_child = min(first_child_positions)
            prefix = incomplete[:first_child].strip()
            body = incomplete[first_child:]
            if re.match(r"^response\b", prefix, re.IGNORECASE):
                prefix = re.sub(r"^response\b", "", prefix, count=1, flags=re.IGNORECASE).strip()
            prefix = prefix[:-1].rstrip() if prefix.endswith(">") else prefix
            if prefix:
                attr_pattern = re.compile(
                    r"[A-Za-z_:][A-Za-z0-9_.:-]*\s*=\s*(?:\"[^\"]*\"|'[^']*')"
                )
                remainder = attr_pattern.sub("", prefix)
                if remainder.strip():
                    return ""
                recovered = f"<response {prefix}>{body}"
            else:
                recovered = "<response>" + body
            if closing < 0:
                recovered += "</response>"
            return recovered
        end = text.rfind("</response>")
        if end >= start:
            candidate = text[start : end + len("</response>")]
            first_child_positions = [
                position
                for position in (candidate.find("<unit"), candidate.find("<handoff"))
                if position >= 0
            ]
            opening_end = candidate.find(">")
            if first_child_positions and (
                opening_end < 0 or opening_end > min(first_child_positions)
            ):
                first_child = min(first_child_positions)
                prefix = candidate[len("<response") : first_child].strip()
                return f"<response {prefix}>{candidate[first_child:]}"
            return candidate
        self_closing = re.search(r"<response\b[^>]*/\s*>", text[start:], re.DOTALL)
        if self_closing:
            return self_closing.group(0)
        return text[start:]

    def parse_response(
        self,
        response: str,
        context: StructuredTranslationContext,
    ) -> StructuredResponse:
        xml_text = self._response_xml(response)
        if not xml_text:
            if not context.allow_legacy_response:
                return StructuredResponse(
                    is_structured=True,
                    error=(
                        "translation response must be XML: start with a complete "
                        '<response v="1" rev="..."> tag and return structured unit changes'
                    ),
                )
            return StructuredResponse(
                is_structured=False,
                legacy_response=str(response or ""),
            )
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError as exc:
            recovered_xml = self._escape_unwrapped_text_bodies(
                self._escape_unwrapped_unit_bodies(xml_text)
            )
            if recovered_xml == xml_text:
                return StructuredResponse(
                    is_structured=True,
                    error=f"invalid translation response XML: {exc}",
                )
            try:
                root = ET.fromstring(recovered_xml)
            except ET.ParseError:
                return StructuredResponse(
                    is_structured=True,
                    error=f"invalid translation response XML: {exc}",
                )
        if root.tag != "response":
            return StructuredResponse(
                is_structured=True,
                error=f"unexpected response root: {root.tag}",
            )
        version = str(root.attrib.get("v", "1") or "1")
        if version != context.schema_version:
            return StructuredResponse(
                is_structured=True,
                error=f"unsupported response schema version: {version}",
            )
        revision = str(root.attrib.get("rev", "") or "")
        common_revision_prefix = 0
        for expected_char, actual_char in zip(context.revision, revision):
            if expected_char != actual_char:
                break
            common_revision_prefix += 1
        revision_prefix_recovered = bool(revision and common_revision_prefix >= 12)
        if revision and revision != context.revision and not revision_prefix_recovered:
            return StructuredResponse(
                is_structured=True,
                error=(
                    f"stale response revision: expected {context.revision}, got {revision}"
                ),
            )

        units = context.unit_map()
        known_sources = set(context.known_sources)
        writable_sources = set(context.writable_sources)
        changes = []
        seen_refs = set()
        handoff = ""
        for child in root:
            if child.tag == "handoff":
                handoff = str(child.text or "").strip()
                continue
            if child.tag != "unit":
                return StructuredResponse(
                    is_structured=True,
                    error=f"unsupported response element: {child.tag}",
                )
            action = str(child.attrib.get("action", "") or "").strip().lower()
            if action not in {"add", "replace", "delete", "retire", "expand"}:
                return StructuredResponse(
                    is_structured=True,
                    error=f"unsupported unit action: {action or '(missing)'}",
                )
            ref = str(child.attrib.get("ref", "") or "").strip()
            referenced = units.get(ref) if ref else None
            if not ref and context.require_referenced_changes:
                return StructuredResponse(
                    is_structured=True,
                    error="structured change requires a unit ref in this request",
                )
            if ref and referenced is None:
                return StructuredResponse(
                    is_structured=True,
                    error=f"unknown unit ref: {ref}",
                )
            if ref:
                repeatable_function_add = bool(
                    referenced is not None
                    and referenced.repeatable
                    and referenced.kind == "function_add"
                    and action == "add"
                )
                if ref in seen_refs and not repeatable_function_add:
                    return StructuredResponse(
                        is_structured=True,
                        error=f"unit ref changed more than once: {ref}",
                    )
                seen_refs.add(ref)
                if action not in set(referenced.allow):
                    if set(referenced.allow) == {"read"}:
                        continue
                    return StructuredResponse(
                        is_structured=True,
                        error=f"unit ref {ref} does not allow action {action}",
                    )
                owner = referenced.owner
                supplied_owner = str(child.attrib.get("owner", "") or "").strip()
                if supplied_owner and supplied_owner != owner:
                    return StructuredResponse(
                        is_structured=True,
                        error=f"unit ref {ref} owner mismatch",
                    )
                kind = referenced.kind
                name = referenced.name
            else:
                if action != "add":
                    return StructuredResponse(
                        is_structured=True,
                        error=f"action {action} requires ref",
                    )
                owner = str(child.attrib.get("owner", "") or "").strip()
                kind = str(child.attrib.get("kind", "") or "").strip()
                name = str(child.attrib.get("name", "") or "").strip()
            if owner not in known_sources:
                return StructuredResponse(
                    is_structured=True,
                    error=f"unknown owner; creating new Rust modules is disabled: {owner}",
                )
            if action != "expand" and owner not in writable_sources:
                return StructuredResponse(
                    is_structured=True,
                    error=f"owner is read-only in this request: {owner}",
                )
            if action == "expand":
                if (
                    referenced is None
                    or str(kind or "").lower() != "function_summary"
                ):
                    return StructuredResponse(
                        is_structured=True,
                        error="expand requires a referenced function_summary unit",
                    )
                if list(child) or str(child.text or "").strip():
                    return StructuredResponse(
                        is_structured=True,
                        error="expand is a control action and must not contain Rust code",
                    )
                signature = reason = caller_action = code = ""
            elif action == "retire":
                if referenced is None or str(kind or "").lower() != "function":
                    return StructuredResponse(
                        is_structured=True,
                        error="retire requires a referenced function unit",
                    )
                signature_node = child.find("signature")
                reason_node = child.find("reason")
                caller_action_node = child.find("caller_action")
                signature = str(signature_node.text or "").strip() if signature_node is not None else ""
                reason = str(reason_node.text or "").strip() if reason_node is not None else ""
                caller_action = (
                    str(caller_action_node.text or "").strip()
                    if caller_action_node is not None
                    else ""
                )
                if not reason or not caller_action:
                    return StructuredResponse(
                        is_structured=True,
                        error="retire requires non-empty reason and caller_action elements",
                    )
                if not referenced.code.strip() and not signature:
                    return StructuredResponse(
                        is_structured=True,
                        error="retire of a new function requires a complete signature element",
                    )
                code = ""
            else:
                signature = reason = caller_action = ""
                code = str(child.text or "").strip()
            if action not in {"delete", "retire", "expand"} and not code:
                if (
                    action == "add"
                    and referenced is not None
                    and referenced.kind == "module_items"
                ):
                    continue
                return StructuredResponse(
                    is_structured=True,
                    error=f"action {action} requires complete Rust code",
                )
            language = referenced.language if referenced is not None else "rust"
            if action not in {"delete", "retire", "expand"} and language == "rust":
                module_error = self._validate_crate_module_imports(code, context)
                if module_error:
                    return StructuredResponse(
                        is_structured=True,
                        error=module_error,
                    )
            changes.append(
                StructuredChange(
                    action=action,
                    owner=owner,
                    ref=ref,
                    code=code,
                    kind=kind,
                    name=name,
                    signature=signature,
                    reason=reason,
                    caller_action=caller_action,
                )
            )
        expansion_changes = [
            change for change in changes if change.action == "expand"
        ]
        if expansion_changes and (
            len(expansion_changes) != len(changes) or handoff
        ):
            return StructuredResponse(
                is_structured=True,
                error=(
                    "scope expansion must be returned alone; do not mix expand "
                    "with code changes or handoff"
                ),
            )
        declaration_closure_error = self._validate_declaration_closure(
            changes,
            context,
        )
        if declaration_closure_error:
            return StructuredResponse(
                is_structured=True,
                error=declaration_closure_error,
            )
        return StructuredResponse(
            is_structured=True,
            changes=tuple(changes),
            handoff=handoff,
        )

    @staticmethod
    def _validate_declaration_closure(
        changes: list[StructuredChange],
        context: StructuredTranslationContext,
    ) -> str:
        """Reject a repair that keeps using a compiler-reported missing symbol.

        A function response is allowed to change several related units, but a
        function-only response cannot repair a missing module declaration. The
        old behavior sent that response to cargo-check repeatedly, which made
        declaration omissions look like verifier instability. This check is
        deliberately symbol- and diagnostic-driven; it does not assume a
        particular type or module.
        """
        missing: list[tuple[str, str]] = []
        for diagnostic in context.diagnostics:
            message = str(diagnostic.message or "")
            for kind in ("type", "value", "function"):
                marker = f"cannot find {kind} `"
                cursor = 0
                while True:
                    start = message.find(marker, cursor)
                    if start < 0:
                        break
                    name_start = start + len(marker)
                    name_end = message.find("`", name_start)
                    if name_end < 0:
                        break
                    name = message[name_start:name_end].strip()
                    if name and name.isidentifier() and (kind, name) not in missing:
                        missing.append((kind, name))
                    cursor = name_end + 1
        if not missing:
            return ""

        unit_by_ref = context.unit_map()
        function_text = "\n".join(
            change.code if change.action not in {"retire", "delete"} else change.signature
            for change in changes
            if unit_by_ref.get(
                change.ref,
                StructuredUnit("", "", "", "", (), ""),
            ).kind.lower()
            in {"function", "function_add"}
        )
        if not function_text:
            return ""

        non_function_text = "\n".join(
            change.code
            for change in changes
            if change.action not in {"delete", "retire"}
            and unit_by_ref.get(change.ref, StructuredUnit("", "", "", "", (), "")).kind.lower()
            not in {"function", "function_add"}
        )
        for kind, name in missing:
            if not re.search(rf"\b{re.escape(name)}\b", function_text):
                continue
            returned_declaration_text = function_text + "\n" + non_function_text
            if kind == "function" and re.search(
                rf"\bfn\s+(?:r#)?{re.escape(name)}\b",
                returned_declaration_text,
            ):
                # A function_add F* or module_items A* unit can provide the
                # missing helper declaration in the same transaction.
                continue
            declaration_pattern = (
                rf"\b(?:struct|enum|trait|type|const|static)\s+(?:r#)?{re.escape(name)}\b"
            )
            import_pattern = rf"\buse\s+[^;]*\b{re.escape(name)}\b"
            if re.search(declaration_pattern, non_function_text) or re.search(
                import_pattern, non_function_text
            ):
                continue
            refs = ", ".join(
                change.ref or "(unreferenced)"
                for change in changes
                if change.action not in {"delete", "retire"}
                and unit_by_ref.get(change.ref, StructuredUnit("", "", "", "", (), "")).kind.lower()
                not in {"function", "function_add"}
            ) or "none"
            return (
                f"missing declaration closure for {kind} {name}: the returned function "
                f"still references it, but no A*/M* unit adds or replaces its declaration/import "
                f"(module refs returned: {refs}). Return the function together with the "
                "complete safe Rust declaration in the writable owner."
            )
        return ""

    @staticmethod
    def _validate_crate_module_imports(
        code: str,
        context: StructuredTranslationContext,
    ) -> str:
        if not context.module_names:
            return ""
        by_module = {
            entry.rust_module: entry
            for entry in context.module_names
            if entry.rust_module
        }
        by_source = {
            entry.source: entry
            for entry in context.module_names
            if entry.source
        }
        roots = re.findall(
            r"\buse\s+crate\s*::\s*(?:r#)?([A-Za-z_][A-Za-z0-9_]*|[0-9][A-Za-z0-9_]*)\s*::",
            str(code or ""),
        )
        for root in roots:
            if root in by_module:
                continue
            source_entry = by_source.get(root)
            if source_entry is not None:
                suggestion = source_entry.import_path
            else:
                available = ", ".join(
                    entry.import_path
                    for entry in context.module_names
                    if entry.import_path
                )
                suggestion = available or "(none)"
            return (
                f"unknown crate module in import: crate::{root}; "
                f"use the canonical module map, available import path(s): {suggestion}"
            )
        return ""
