"""Minimal LLM protocol for explicit module-level Rust item repairs."""

import copy
import hashlib
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from utils import (
    RustTopLevelItem,
    build_rust_ast_inventory,
    split_rust_top_level_items_structural,
)


def _item_fingerprint(item: RustTopLevelItem) -> str:
    payload = f"{item.item_type}:{item.canonical}"
    return hashlib.sha256(payload.encode("utf-8", errors="ignore")).hexdigest()


def _use_binding_identity(code: str) -> frozenset:
    inventory = build_rust_ast_inventory(code or "") or []
    return frozenset(
        item.canonical
        for item in inventory
        if item.item_type == "UseBinding" and item.canonical
    )


def _module_item_uniqueness_error(items: List[RustTopLevelItem]) -> str:
    """Reject identities that Rust cannot define twice in one module."""
    type_namespace_types = {
        "Enum",
        "ExternCrate",
        "Mod",
        "Struct",
        "Trait",
        "TraitAlias",
        "Type",
        "Union",
    }
    value_namespace_types = {"Const", "Static"}
    seen_type_names = set()
    seen_value_names = set()
    seen_trait_impls = set()
    for item in items:
        if item.item_type == "Impl" and " for " in item.name:
            identity = (item.cfg_key, item.name)
            if identity in seen_trait_impls:
                return f"duplicate trait impl identity: {item.name}"
            seen_trait_impls.add(identity)
            continue
        if not item.name:
            continue
        identity = (item.cfg_key, item.name)
        if item.item_type in type_namespace_types:
            if identity in seen_type_names:
                return f"duplicate type namespace identity: {item.name}"
            seen_type_names.add(identity)
        elif item.item_type in value_namespace_types:
            if identity in seen_value_names:
                return f"duplicate value namespace identity: {item.name}"
            seen_value_names.add(identity)
    return ""


@dataclass(frozen=True)
class ModuleRepairItem:
    handle: str
    source_name: str
    item_type: str
    name: str
    cfg_key: str
    canonical_hash: str
    code: str
    occurrence: int


@dataclass(frozen=True)
class ModuleRepairContext:
    items: List[ModuleRepairItem]
    default_source_name: str = ""

    def render_prompt(self) -> str:
        if not self.items:
            if not self.default_source_name:
                return ""
            return "\n\n".join(
                [
                    "模块级 Rust AST 操作：",
                    f"当前新增目标模块：{self.default_source_name}",
                    "本轮没有提供可替换或删除的现有模块项句柄，因此不要输出 ast_replace 或 ast_delete。",
                    "提示词参考区中展示的 Rust 声明已经存在并已提交；函数签名或函数体引用它们时直接使用，"
                    "不要再次输出，也不要为它们生成 ast_add。",
                    "若需要新增任意非函数模块项（包括 use/struct/enum/type/const/static/impl/"
                    "trait/mod/macro/extern 等），"
                    "写一行 `// ast_add`，后面可紧跟一个或多个连续的新非函数 Rust AST item；"
                    "遇到第一个函数时新增区结束。系统仍会逐项解析、校验和审计。",
                    "函数仍按原方式返回完整定义，不加 AST 操作指令；"
                    "禁止返回没有 ast_add 指令的完整 module prelude。",
                    "推荐回答结构（标签可省略，原有 `// ast_add` 仍兼容）：\n"
                    "<module_ops>\n"
                    "<add>\nuse std::io::Read;\n</add>\n"
                    "</module_ops>\n"
                    "<functions>\npub fn current_target() {}\n</functions>",
                    "简单例子：缺少 Read import 时返回：\n"
                    "```rust\n"
                    "// ast_add\n"
                    "use std::io::Read;\n\n"
                    "pub fn current_target() {\n"
                    "    // 当前目标函数的完整实现\n"
                    "}\n"
                    "```",
                    "不要输出 revision、hash、item_id 或 JSON。",
                ]
            )

        def item_label(item: ModuleRepairItem) -> str:
            return f"{item.source_name}::{item.name} ({item.item_type})"

        valid_handles = ", ".join(
            f"{item.handle} = {item_label(item)}" for item in self.items
        )
        first_item = self.items[0]
        directive_handles = ", ".join(item.handle for item in self.items[:2])
        example_item = next(
            (item for item in self.items if item.item_type == "Impl"),
            self.items[0],
        )
        if example_item.item_type == "Impl":
            example = (
                "简单删除例子（只解释操作，不代表自动建议）：`struct Item` 已经 "
                "`#[derive(Clone)]`，同时存在手写 `impl Clone for Item`，编译器报告 "
                f"E0119。若手写 impl 对应 [{example_item.handle}] "
                f"{item_label(example_item)}，并决定保留 derive、"
                "删除手写 impl，则返回：\n"
                "```rust\n"
                f"// ast_delete: {example_item.handle}\n"
                "pub fn current_target() {\n"
                "    // 当前目标函数的完整实现\n"
                "}\n"
                "```"
            )
        else:
            example = (
                "简单替换例子（只解释操作，不代表自动建议）：若决定用新声明替换 "
                f"[{example_item.handle}] {item_label(example_item)}，则返回：\n"
                f"先写 `// ast_replace: {example_item.handle}`，下一项紧跟完整的新 "
                f"{example_item.item_type} {example_item.name} 声明，最后返回当前目标函数的完整 Rust 定义。"
            )
        blocks = [
            "模块级 AST 项与删除句柄：",
            (
                f"当前默认新增目标模块：{self.default_source_name}"
                if self.default_source_name
                else "当前没有默认新增目标模块；ast_add 必须带模块项句柄"
            ),
            f"本轮有效句柄：{valid_handles}",
            f"句柄定义：`[{first_item.handle}] {item_label(first_item)}` 中的 "
            f"`{first_item.handle}` 是临时引用，精确对应下面展示的一个现有模块级 AST 项。"
            "它不是错误编号，也不表示系统建议删除；句柄仅在本轮有效。",
            f"`// ast_delete: {first_item.handle}` 的含义：系统从当前权威模块中找到 "
            f"{first_item.handle} 对应的完整旧项，先删除该旧项，再合并本轮返回的 Rust 代码。"
            "该指令不会自动生成替代声明，也不会删除其他同名项。",
            "使用方式：\n"
            f"1. 纯删除：写 `// ast_delete: {directive_handles}`；该指令后不跟模块项。\n"
            f"2. 替换旧项：写 `// ast_replace: {first_item.handle}`，其下一项必须是一个完整的新非函数 Rust AST item。\n"
            "3. 提示词参考区中展示的 Rust 声明已经存在并已提交，只引用，不要重发。"
            "如果误重发的非函数项与 archive 中某个现有 AST 项完全一致，系统只会把它剥离为 no-op；"
            "任何新增或不同内容仍必须使用 ast_add/ast_replace。"
            "向当前修复模块新增时写 `// ast_add`，后面可紧跟一个或多个连续的新非函数 Rust AST item，"
            "遇到第一个函数时结束。"
            f"若确实要向 [{first_item.handle}] 所属模块新增，也可写 `// ast_add: {first_item.handle}`；"
            f"这里的 {first_item.handle} 只用作模块锚点，不会删除该项。\n"
            "4. 每个返回的非函数模块项（use/struct/enum/type/const/static/impl/trait/mod/macro/extern 等）"
            "都必须紧邻一个 ast_add 或 ast_replace 指令；"
            "禁止返回没有操作指令的完整 module prelude。\n"
            "5. 函数仍按原方式返回完整定义，不加 AST 操作指令。\n"
            "6. 同一句柄本轮最多 delete/replace 一次；只能使用“本轮有效句柄”中列出的值。\n"
            "7. 不按错误类别禁止删除；无论涉及依赖、import、声明修改或现有引用，都必须保证操作后的完整模块语义成立，并由后续编译验证。\n"
            "8. 编译器报告两个模块中的同名类型不兼容，只说明它们是不同 Rust 类型，不能证明任一声明冗余；"
            "优先考虑调用边界转换、统一 import 或完整 ast_replace。只有删除后原模块中的函数签名和所有引用仍能合法解析时，才使用 ast_delete。\n"
            "9. 注释不属于 AST 身份；替换或新增模块项时无需保留旧注释。\n"
            "10. 不要输出 revision、hash、item_id 或 JSON。",
            "推荐回答结构（不强制；原有 `// ast_add/ast_replace/ast_delete` 和纯函数回答仍兼容）：\n"
            "<module_ops>\n"
            f"<replace handle=\"{first_item.handle}\">\n完整替代项\n</replace>\n"
            "</module_ops>\n"
            "<functions>\n当前目标函数的完整定义\n</functions>",
        ]
        for item in self.items:
            blocks.append(
                f"[{item.handle}] {item_label(item)}\n```rust\n{item.code.strip()}\n```"
            )
        blocks.append(example + "\n若本轮不修改任何非函数项，只返回当前目标函数，不输出 ast_* 指令。")
        return "\n\n".join(blocks)


@dataclass(frozen=True)
class ModuleRepairApplication:
    archive: Dict[str, Dict[str, str]]
    cleaned_response: str
    changed: bool
    deleted_handles: List[str]
    error: str = ""
    operations: List[str] = field(default_factory=list)


class ModuleItemRepairProtocol:
    """Map compiler spans to editable AST items without exposing internal hashes."""

    @staticmethod
    def _normalize_structured_response(
        response: str,
        context: ModuleRepairContext,
    ) -> Tuple[str, str]:
        text = str(response or "")
        if not re.search(r"</?(?:module_ops|functions)\b", text, re.IGNORECASE):
            return text, ""

        def extract_block(tag: str) -> Tuple[str, Optional[Tuple[int, int]], str]:
            opening = re.search(rf"<{tag}\b[^>]*>", text, re.IGNORECASE)
            if opening is None:
                return "", None, ""
            match = re.search(
                rf"<{tag}\b[^>]*>(.*?)</{tag}\s*>",
                text,
                re.IGNORECASE | re.DOTALL,
            )
            if match is None:
                return "", None, f"structured response missing </{tag}>"
            return match.group(1).strip(), match.span(), ""

        module_body, module_span, error = extract_block("module_ops")
        if error:
            return "", error
        functions_body, functions_span, error = extract_block("functions")
        if error:
            return "", error

        def parse_attrs(raw: str) -> Dict[str, str]:
            attrs = {}
            for match in re.finditer(
                r"([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(['\"])(.*?)\2",
                raw or "",
                re.DOTALL,
            ):
                attrs[match.group(1).lower()] = match.group(3).strip()
            return attrs

        normalized_ops: List[Tuple[int, str]] = []
        consumed_ranges: List[Tuple[int, int]] = []
        if module_span is not None:
            paired_pattern = re.compile(
                r"<(add|replace|delete)\b([^>]*)>(.*?)</\1\s*>",
                re.IGNORECASE | re.DOTALL,
            )
            self_closing_delete = re.compile(
                r"<delete\b([^>]*)/\s*>",
                re.IGNORECASE | re.DOTALL,
            )

            for match in paired_pattern.finditer(module_body):
                operation = match.group(1).lower()
                attrs = parse_attrs(match.group(2))
                body = match.group(3).strip()
                consumed_ranges.append(match.span())
                if operation == "add":
                    anchor = attrs.get("anchor") or attrs.get("handle") or ""
                    target_module = attrs.get("module") or attrs.get("target") or ""
                    if target_module and target_module != context.default_source_name:
                        owner_item = next(
                            (
                                item
                                for item in context.items
                                if item.source_name == target_module
                            ),
                            None,
                        )
                        if owner_item is None:
                            return (
                                "",
                                "structured add target requires a current owner handle: "
                                + target_module,
                            )
                        anchor = owner_item.handle
                    directive = "// ast_add" + (f": {anchor}" if anchor else "")
                    normalized_ops.append((match.start(), directive + "\n" + body))
                elif operation == "replace":
                    handle = attrs.get("handle") or ""
                    if not handle:
                        return "", "structured replace requires handle"
                    normalized_ops.append(
                        (match.start(), f"// ast_replace: {handle}\n{body}")
                    )
                else:
                    handles = attrs.get("handles") or attrs.get("handle") or ""
                    if not handles:
                        return "", "structured delete requires handle"
                    normalized_ops.append(
                        (match.start(), f"// ast_delete: {handles}")
                    )

            for match in self_closing_delete.finditer(module_body):
                attrs = parse_attrs(match.group(1))
                handles = attrs.get("handles") or attrs.get("handle") or ""
                if not handles:
                    return "", "structured delete requires handle"
                consumed_ranges.append(match.span())
                normalized_ops.append(
                    (match.start(), f"// ast_delete: {handles}")
                )

            leftovers = list(module_body)
            for start, end in consumed_ranges:
                leftovers[start:end] = " " * (end - start)
            leftover_text = "".join(leftovers).strip()
            if leftover_text:
                if re.search(r"//\s*ast_(?:add|replace|delete)\b", leftover_text):
                    normalized_ops.append((len(module_body), leftover_text))
                else:
                    return "", "unsupported content inside <module_ops>"

        removed_spans = [span for span in (module_span, functions_span) if span is not None]
        outside_parts = []
        cursor = 0
        for start, end in sorted(removed_spans):
            outside_parts.append(text[cursor:start])
            cursor = end
        outside_parts.append(text[cursor:])
        outside = "\n".join(part.strip() for part in outside_parts if part.strip())

        parts = [value for _, value in sorted(normalized_ops)]
        if functions_body:
            parts.append(functions_body)
        if outside:
            parts.append(outside)
        return "\n\n".join(part for part in parts if part.strip()), ""

    def build_context(
        self,
        *,
        archive: Dict[str, Dict[str, str]],
        module_sources: Dict[str, str],
        module_to_source: Dict[str, str],
        diagnostics: List[object],
        max_items: int = 6,
        default_source_name: str = "",
    ) -> ModuleRepairContext:
        archive_items_by_source: Dict[str, List[RustTopLevelItem]] = {}
        selected = []
        seen = set()

        def archive_items(source_name: str) -> List[RustTopLevelItem]:
            if source_name not in archive_items_by_source:
                extra = str((archive.get(source_name, {}) or {}).get("extra", "") or "")
                archive_items_by_source[source_name] = (
                    split_rust_top_level_items_structural(extra, tmp_dir=None) or []
                )
            return archive_items_by_source[source_name]

        def select_item(
            source_name: str,
            item: RustTopLevelItem,
            sort_line: int,
        ) -> None:
            fingerprint = _item_fingerprint(item)
            occurrence = 0
            identity = (
                source_name,
                item.item_type,
                item.name,
                item.cfg_key,
                fingerprint,
                occurrence,
            )
            if identity in seen:
                return
            seen.add(identity)
            selected.append((source_name, sort_line, item, occurrence))

        for diagnostic in diagnostics or []:
            if str(getattr(diagnostic, "level", "") or "") != "error":
                continue
            spans = [diagnostic]
            spans.extend(list(getattr(diagnostic, "related_spans", None) or []))
            for span in spans:
                module_name = str(getattr(span, "module", "") or "")
                line = int(getattr(span, "line", 0) or 0)
                source_name = module_to_source.get(module_name, "")
                module_text = module_sources.get(module_name, "")
                if not source_name or not module_text or line <= 0:
                    continue
                rendered_items = split_rust_top_level_items_structural(module_text, tmp_dir=None) or []
                rendered_item = next(
                    (
                        item
                        for item in rendered_items
                        if item.item_type != "Function"
                        and item.start_line <= line <= item.end_line
                    ),
                    None,
                )
                if rendered_item is None:
                    continue

                fingerprint = _item_fingerprint(rendered_item)
                matches = [
                    item
                    for item in archive_items(source_name)
                    if item.item_type == rendered_item.item_type
                    and item.name == rendered_item.name
                    and item.cfg_key == rendered_item.cfg_key
                    and _item_fingerprint(item) == fingerprint
                ]
                if not matches and rendered_item.item_type == "Use":
                    rendered_bindings = _use_binding_identity(rendered_item.code)
                    if rendered_bindings:
                        matches = [
                            item
                            for item in archive_items(source_name)
                            if item.item_type == "Use"
                            and item.cfg_key == rendered_item.cfg_key
                            and _use_binding_identity(item.code) == rendered_bindings
                        ]
                if not matches:
                    continue
                select_item(source_name, matches[0], rendered_item.start_line)

            diagnostic_text = "\n".join(
                [
                    str(getattr(diagnostic, "message", "") or ""),
                    str(getattr(diagnostic, "rendered", "") or ""),
                ]
            )
            reference_item_types = {
                "Enum",
                "Struct",
                "Trait",
                "TraitAlias",
                "Type",
                "Union",
            }
            qualified_matches = []
            for module_name, source_name in module_to_source.items():
                for item in archive_items(source_name):
                    if item.item_type not in reference_item_types or not item.name:
                        continue
                    qualified_pattern = (
                        rf"(?<![A-Za-z0-9_]){re.escape(module_name)}\s*::\s*"
                        rf"{re.escape(item.name)}(?![A-Za-z0-9_])"
                    )
                    if re.search(qualified_pattern, diagnostic_text):
                        qualified_matches.append((source_name, item))
            if qualified_matches:
                for source_name, item in qualified_matches:
                    select_item(source_name, item, 0)
                continue

            referenced_names = set(
                re.findall(r"`[^`]*\b([A-Z][A-Za-z0-9_]*)`", diagnostic_text)
            )
            for referenced_name in sorted(referenced_names):
                candidates = []
                for source_name in sorted(set(module_to_source.values())):
                    for item in archive_items(source_name):
                        if (
                            item.item_type in reference_item_types
                            and item.name == referenced_name
                        ):
                            candidates.append((source_name, item))
                if len(candidates) == 1:
                    select_item(candidates[0][0], candidates[0][1], 0)

        selected.sort(key=lambda value: (value[0], value[1], value[2].item_type, value[2].name))
        items = [
            ModuleRepairItem(
                handle=f"M{index}",
                source_name=source_name,
                item_type=item.item_type,
                name=item.name,
                cfg_key=item.cfg_key,
                canonical_hash=_item_fingerprint(item),
                code=item.code,
                occurrence=occurrence,
            )
            for index, (source_name, _line, item, occurrence) in enumerate(
                selected[: max(1, int(max_items or 1))],
                start=1,
            )
        ]
        return ModuleRepairContext(
            items=items,
            default_source_name=str(default_source_name or ""),
        )

    def apply_directives(
        self,
        *,
        response: str,
        archive: Dict[str, Dict[str, str]],
        context: ModuleRepairContext,
    ) -> ModuleRepairApplication:
        original_response, structured_error = self._normalize_structured_response(
            str(response or ""),
            context,
        )
        if structured_error:
            return ModuleRepairApplication(
                archive=copy.deepcopy(archive),
                cleaned_response=str(response or ""),
                changed=False,
                deleted_handles=[],
                error=structured_error,
            )
        original_lines = original_response.splitlines(keepends=True)
        parse_lines = list(original_lines)
        directive_specs: List[Tuple[str, str, int]] = []
        directive_line_indexes: Set[int] = set()
        directive_pattern = re.compile(
            r"^\s*//\s*(ast_delete|ast_replace|ast_add|delete_item)\s*(?::\s*(.*?))?\s*$",
            re.IGNORECASE,
        )
        for line_index, line in enumerate(original_lines):
            match = directive_pattern.match(line.rstrip("\r\n"))
            if not match:
                continue
            operation = match.group(1).lower()
            if operation == "delete_item":
                operation = "ast_delete"
            payload = str(match.group(2) or "").strip()
            directive_specs.append((operation, payload, line_index))
            directive_line_indexes.add(line_index)
            parse_lines[line_index] = "\n" if line.endswith(("\n", "\r")) else ""

        parse_text = "".join(parse_lines)
        response_items = split_rust_top_level_items_structural(parse_text, tmp_dir=None)
        if response_items is None and parse_text.strip():
            return ModuleRepairApplication(
                archive=copy.deepcopy(archive),
                cleaned_response=original_response,
                changed=False,
                deleted_handles=[],
                error="cannot parse module repair response as Rust AST",
            )
        response_items = sorted(
            response_items or [],
            key=lambda item: (item.start_line, item.end_line),
        )
        by_handle = {item.handle.upper(): item for item in context.items}
        operation_by_handle: Dict[str, Tuple[str, Optional[RustTopLevelItem]]] = {}
        additions: List[Tuple[str, RustTopLevelItem]] = []
        bound_item_indexes: Set[int] = set()
        requested_handles: List[str] = []
        audit_operations: List[str] = []

        def fail(message: str) -> ModuleRepairApplication:
            return ModuleRepairApplication(
                archive=copy.deepcopy(archive),
                cleaned_response=original_response,
                changed=False,
                deleted_handles=[],
                error=message,
            )

        def parse_handles(payload: str) -> List[str]:
            values = []
            seen = set()
            for raw_handle in payload.replace(";", ",").split(","):
                handle = raw_handle.strip().upper()
                if handle and handle not in seen:
                    seen.add(handle)
                    values.append(handle)
            return values

        def next_response_item(line_index: int) -> Tuple[int, Optional[RustTopLevelItem]]:
            for item_index, item in enumerate(response_items):
                if item.start_line > line_index + 1 and item_index not in bound_item_indexes:
                    return item_index, item
            return -1, None

        for operation, payload, line_index in directive_specs:
            if operation == "ast_delete":
                handles = parse_handles(payload)
                if not handles:
                    return fail("ast_delete requires at least one current module handle")
                for handle in handles:
                    if handle in operation_by_handle:
                        return fail(f"module handle operated more than once: {handle}")
                    operation_by_handle[handle] = (operation, None)
                    requested_handles.append(handle)
                    audit_operations.append(f"delete:{handle}")
                continue

            item_index, response_item = next_response_item(line_index)
            if operation == "ast_add" and (
                response_item is None or response_item.item_type == "Function"
            ):
                anchor_handles = parse_handles(payload)
                if len(anchor_handles) > 1:
                    return fail("ast_add accepts at most one handle as the target-module anchor")
                if anchor_handles:
                    anchor = by_handle.get(anchor_handles[0])
                    if anchor is None:
                        return fail("unknown module repair handle(s): " + anchor_handles[0])
                    target_source = anchor.source_name
                else:
                    target_source = context.default_source_name
                if not target_source:
                    return fail(
                        "ast_add requires a handle when repair context spans multiple modules"
                    )
                audit_operations.append(f"add-empty:{target_source}")
                continue
            if response_item is None or response_item.item_type == "Function":
                return fail(f"{operation} must be followed by one complete non-function Rust item")
            bound_item_indexes.add(item_index)

            if operation == "ast_replace":
                handles = parse_handles(payload)
                if len(handles) != 1:
                    return fail("ast_replace requires exactly one current module handle")
                handle = handles[0]
                if handle in operation_by_handle:
                    return fail(f"module handle operated more than once: {handle}")
                operation_by_handle[handle] = (operation, response_item)
                requested_handles.append(handle)
                audit_operations.append(f"replace:{handle}")
                continue

            anchor_handles = parse_handles(payload)
            if len(anchor_handles) > 1:
                return fail("ast_add accepts at most one handle as the target-module anchor")
            if anchor_handles:
                anchor = by_handle.get(anchor_handles[0])
                if anchor is None:
                    return fail("unknown module repair handle(s): " + anchor_handles[0])
                target_source = anchor.source_name
            else:
                if context.default_source_name:
                    target_source = context.default_source_name
                else:
                    context_sources = sorted({item.source_name for item in context.items})
                    if len(context_sources) != 1:
                        return fail(
                            "ast_add requires a handle when repair context spans multiple modules"
                        )
                    target_source = context_sources[0]
                if not target_source:
                    return fail("ast_add requires a handle when repair context spans multiple modules")
            next_directive_line = min(
                (
                    candidate_line
                    for _, _, candidate_line in directive_specs
                    if candidate_line > line_index
                ),
                default=len(original_lines) + 1,
            )
            add_item_indexes = [item_index]
            for candidate_index in range(item_index + 1, len(response_items)):
                candidate_item = response_items[candidate_index]
                if candidate_item.start_line - 1 >= next_directive_line:
                    break
                if candidate_item.item_type == "Function":
                    break
                if candidate_index in bound_item_indexes:
                    continue
                add_item_indexes.append(candidate_index)
                bound_item_indexes.add(candidate_index)
            for add_item_index in add_item_indexes:
                add_item = response_items[add_item_index]
                additions.append((target_source, add_item))
                audit_operations.append(
                    f"add:{target_source}:{add_item.item_type}:{add_item.name}"
                )

        unknown = [handle for handle in requested_handles if handle not in by_handle]
        if unknown:
            return fail("unknown module repair handle(s): " + ", ".join(unknown))

        non_function_indexes = {
            index
            for index, item in enumerate(response_items)
            if item.item_type != "Function"
        }
        unbound_non_functions = sorted(non_function_indexes - bound_item_indexes)
        no_op_sources = set()
        if context.default_source_name:
            no_op_sources.add(context.default_source_name)
        elif context.items:
            no_op_sources.update(item.source_name for item in context.items)
        for item_index in list(unbound_non_functions):
            response_item = response_items[item_index]
            matching_sources = []
            for source_name in sorted(no_op_sources):
                bucket = archive.get(source_name)
                if not isinstance(bucket, dict):
                    continue
                existing_items = split_rust_top_level_items_structural(
                    str(bucket.get("extra", "") or ""),
                    tmp_dir=None,
                )
                if existing_items is None:
                    continue
                for existing_item in existing_items:
                    same_identity = (
                        existing_item.item_type == response_item.item_type
                        and existing_item.name == response_item.name
                        and existing_item.cfg_key == response_item.cfg_key
                        and _item_fingerprint(existing_item)
                        == _item_fingerprint(response_item)
                    )
                    if (
                        not same_identity
                        and response_item.item_type == "Use"
                        and existing_item.item_type == "Use"
                        and existing_item.cfg_key == response_item.cfg_key
                    ):
                        response_bindings = _use_binding_identity(response_item.code)
                        same_identity = bool(response_bindings) and (
                            _use_binding_identity(existing_item.code)
                            == response_bindings
                        )
                    if same_identity:
                        matching_sources.append(source_name)
                        break
            if matching_sources:
                bound_item_indexes.add(item_index)
                audit_operations.append(
                    "existing-noop:"
                    + matching_sources[0]
                    + f":{response_item.item_type}:{response_item.name}"
                )

        unbound_non_functions = sorted(non_function_indexes - bound_item_indexes)
        if unbound_non_functions:
            item = response_items[unbound_non_functions[0]]
            return fail(
                "non-function Rust item requires ast_add or ast_replace directive: "
                f"{item.item_type} {item.name}"
            )

        removed_line_indexes = set(directive_line_indexes)
        for item_index in bound_item_indexes:
            item = response_items[item_index]
            removed_line_indexes.update(range(item.start_line - 1, item.end_line))
        cleaned_response = "".join(
            line
            for line_index, line in enumerate(original_lines)
            if line_index not in removed_line_indexes
        ).strip()
        if cleaned_response:
            cleaned_response += "\n"

        candidate = copy.deepcopy(archive)
        if not operation_by_handle and not additions:
            return ModuleRepairApplication(
                archive=candidate,
                cleaned_response=cleaned_response,
                changed=False,
                deleted_handles=[],
                operations=audit_operations,
            )

        handles_by_source: Dict[
            str,
            List[Tuple[ModuleRepairItem, str, Optional[RustTopLevelItem]]],
        ] = {}
        for handle, (operation, replacement) in operation_by_handle.items():
            item = by_handle[handle]
            handles_by_source.setdefault(item.source_name, []).append(
                (item, operation, replacement)
            )

        additions_by_source: Dict[str, List[RustTopLevelItem]] = {}
        for source_name, item in additions:
            additions_by_source.setdefault(source_name, []).append(item)

        for source_name in sorted(set(handles_by_source) | set(additions_by_source)):
            requested_items = handles_by_source.get(source_name, [])
            bucket = candidate.get(source_name)
            if not isinstance(bucket, dict):
                if requested_items:
                    return fail(f"module repair source missing: {source_name}")
                bucket = {}
                candidate[source_name] = bucket
            extra = str(bucket.get("extra", "") or "")
            parsed_items = split_rust_top_level_items_structural(extra, tmp_dir=None)
            if parsed_items is None:
                return fail(f"cannot parse module repair source: {source_name}")

            selected_ranges: List[Tuple[int, int, Optional[str]]] = []
            for requested, operation, replacement in requested_items:
                matches = [
                    item
                    for item in parsed_items
                    if item.item_type == requested.item_type
                    and item.name == requested.name
                    and item.cfg_key == requested.cfg_key
                    and _item_fingerprint(item) == requested.canonical_hash
                ]
                if requested.occurrence >= len(matches):
                    return fail(f"stale module repair handle: {requested.handle}")
                selected = matches[requested.occurrence]
                replacement_code = None
                if operation == "ast_replace":
                    if replacement is None:
                        return fail(f"ast_replace missing replacement item: {requested.handle}")
                    if replacement.item_type != requested.item_type:
                        return fail(
                            f"ast_replace item type mismatch for {requested.handle}: "
                            f"expected {requested.item_type}, got {replacement.item_type}"
                        )
                    if requested.item_type != "Use" and replacement.name != requested.name:
                        return fail(
                            f"ast_replace item identity mismatch for {requested.handle}: "
                            f"expected {requested.name}, got {replacement.name}"
                        )
                    replacement_code = replacement.code.strip()
                selected_ranges.append(
                    (selected.start_line, selected.end_line, replacement_code)
                )

            lines = extra.splitlines(keepends=True)
            remove_lines = set()
            replacements_by_line: Dict[int, str] = {}
            for start_line, end_line, replacement_code in selected_ranges:
                remove_lines.update(range(start_line - 1, end_line))
                if replacement_code:
                    replacements_by_line[start_line - 1] = replacement_code
            rewritten_parts: List[str] = []
            for line_index, line in enumerate(lines):
                replacement_code = replacements_by_line.get(line_index)
                if replacement_code:
                    rewritten_parts.append(replacement_code + "\n")
                if line_index not in remove_lines:
                    rewritten_parts.append(line)
            rewritten = "".join(rewritten_parts).strip()
            known_item_fingerprints = {
                (
                    item.item_type,
                    item.name,
                    item.cfg_key,
                    _item_fingerprint(item),
                )
                for item in parsed_items
            }
            for added_item in additions_by_source.get(source_name, []):
                added_identity = (
                    added_item.item_type,
                    added_item.name,
                    added_item.cfg_key,
                    _item_fingerprint(added_item),
                )
                if added_identity in known_item_fingerprints:
                    add_record = (
                        f"add:{source_name}:{added_item.item_type}:{added_item.name}"
                    )
                    if add_record in audit_operations:
                        audit_operations.remove(add_record)
                    audit_operations.append(
                        f"add-idempotent:{source_name}:{added_item.item_type}:{added_item.name}"
                    )
                    continue
                if rewritten:
                    rewritten += "\n\n"
                rewritten += added_item.code.strip()
                known_item_fingerprints.add(added_identity)
            final_items = (
                split_rust_top_level_items_structural(rewritten, tmp_dir=None)
                if rewritten
                else []
            )
            if final_items is None:
                return fail(f"module repair produced invalid Rust AST: {source_name}")
            uniqueness_error = _module_item_uniqueness_error(final_items)
            if uniqueness_error:
                return fail(f"{uniqueness_error} in {source_name}")
            bucket["extra"] = rewritten + ("\n" if rewritten else "")

        return ModuleRepairApplication(
            archive=candidate,
            cleaned_response=cleaned_response,
            changed=True,
            deleted_handles=requested_handles,
            operations=audit_operations,
        )

    @staticmethod
    def deletion_authorizations(
        context: ModuleRepairContext,
        deleted_handles: List[str],
    ) -> Dict[str, List[dict]]:
        requested = {str(handle or "").upper() for handle in deleted_handles}
        authorizations: Dict[str, List[dict]] = {}
        for item in context.items:
            if item.handle.upper() not in requested:
                continue
            authorizations.setdefault(item.source_name, []).append(
                {
                    "item_type": item.item_type,
                    "scope": "",
                    "name": item.name,
                    "canonical_hash": item.canonical_hash,
                }
            )
            if item.item_type != "Use":
                continue
            inventory = build_rust_ast_inventory(item.code) or []
            for binding in inventory:
                if binding.item_type != "UseBinding":
                    continue
                payload = f"{binding.item_type}:{binding.canonical}"
                canonical_hash = hashlib.sha256(
                    payload.encode("utf-8", errors="ignore")
                ).hexdigest()
                authorizations[item.source_name].append(
                    {
                        "item_type": binding.item_type,
                        "scope": binding.scope,
                        "name": binding.name,
                        "canonical_hash": canonical_hash,
                    }
                )
        return authorizations

    @staticmethod
    def is_noop_repair(
        *,
        context: ModuleRepairContext,
        before: Dict[str, Dict[str, str]],
        after: Dict[str, Dict[str, str]],
    ) -> bool:
        return bool(getattr(context, "items", None)) and before == after
