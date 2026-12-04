"""Read the public ABI contract declared by a TRACTOR Cando runner."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Language, Node, Parser
import tree_sitter_rust

from .corpus import TractorCase


class TractorRunnerContractError(RuntimeError):
    pass


@dataclass(frozen=True)
class TractorRunnerContract:
    library: str
    symbol: str
    source_path: Path | None
    explicit_library: bool
    explicit_symbol: bool

    def to_manifest(self) -> dict:
        return {
            "library": self.library,
            "symbol": self.symbol,
            "source_path": str(self.source_path) if self.source_path else "",
            "explicit_library": self.explicit_library,
            "explicit_symbol": self.explicit_symbol,
        }


def _node_text(source: bytes, node: Node) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8")


def _string_value(source: bytes, node: Node, *, field: str, path: Path) -> str:
    if node.type != "string_literal":
        raise TractorRunnerContractError(
            f"TRACTOR harness `{field}` must be a string literal in {path}"
        )
    contents = [child for child in node.named_children if child.type == "string_content"]
    if len(contents) != 1:
        raise TractorRunnerContractError(
            f"TRACTOR harness `{field}` must be one plain string literal in {path}"
        )
    return _node_text(source, contents[0])


def _top_level_string_fields(source: bytes, token_tree: Node, path: Path) -> dict[str, str]:
    children = token_tree.children
    fields: dict[str, str] = {}
    index = 0
    while index + 2 < len(children):
        key, colon, value = children[index : index + 3]
        if key.type == "identifier" and colon.type == ":":
            name = _node_text(source, key)
            if name in {"library", "symbol"}:
                if name in fields:
                    raise TractorRunnerContractError(
                        f"TRACTOR harness declares `{name}` more than once in {path}"
                    )
                fields[name] = _string_value(source, value, field=name, path=path)
        index += 1
    return fields


def read_runner_contract(case: TractorCase) -> TractorRunnerContract:
    default_symbol = case.name.removesuffix("_lib")
    runner = case.runner_dir
    source_path = runner / "src/main.rs" if runner is not None else None
    if source_path is None or not source_path.is_file():
        return TractorRunnerContract(case.name, default_symbol, None, False, False)

    source = source_path.read_bytes()
    parser = Parser(Language(tree_sitter_rust.language()))
    tree = parser.parse(source)
    if tree.root_node.has_error:
        raise TractorRunnerContractError(f"cannot parse TRACTOR runner Rust source: {source_path}")

    harness_trees: list[Node] = []
    for child in tree.root_node.named_children:
        if child.type != "macro_invocation":
            continue
        named = child.named_children
        if len(named) >= 2 and named[0].type == "identifier" and _node_text(source, named[0]) == "harness":
            token_tree = next((node for node in named[1:] if node.type == "token_tree"), None)
            if token_tree is not None:
                harness_trees.append(token_tree)
    if len(harness_trees) != 1:
        raise TractorRunnerContractError(
            f"expected exactly one top-level `harness!` invocation in {source_path}, found {len(harness_trees)}"
        )

    fields = _top_level_string_fields(source, harness_trees[0], source_path)
    return TractorRunnerContract(
        library=fields.get("library", case.name),
        symbol=fields.get("symbol", default_symbol),
        source_path=source_path,
        explicit_library="library" in fields,
        explicit_symbol="symbol" in fields,
    )
