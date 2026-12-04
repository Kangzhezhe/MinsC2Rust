"""Shared JSON Schema contracts for model-generated blackbox artifacts."""

from __future__ import annotations

import copy
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator


BLACKBOX_SCHEMA_PATH = Path(__file__).with_name("blackbox.schema.json")
_LOCAL_DEFINITION_RE = re.compile(r"^#/\$defs/([A-Za-z0-9_.-]+)$")


@lru_cache(maxsize=1)
def load_blackbox_schema() -> dict[str, Any]:
    """Load and validate the shared blackbox schema document."""
    schema = json.loads(BLACKBOX_SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return schema


def blackbox_schema_contract(definition: str) -> dict[str, Any]:
    """Return a self-contained schema containing one definition and its dependencies."""
    root = load_blackbox_schema()
    definitions = root.get("$defs") or {}
    if definition not in definitions:
        raise KeyError(f"unknown blackbox schema definition: {definition}")

    required = {definition}
    pending = [definition]
    while pending:
        current = pending.pop()
        for referenced in _local_definition_references(definitions[current]):
            if referenced not in definitions:
                raise KeyError(
                    f"blackbox schema definition {current} references missing definition {referenced}"
                )
            if referenced not in required:
                required.add(referenced)
                pending.append(referenced)

    root_id = str(root.get("$id", "blackbox.schema.json") or "blackbox.schema.json")
    contract = {
        "$schema": root.get("$schema", "https://json-schema.org/draft/2020-12/schema"),
        "$id": f"{root_id.rsplit('/', 1)[0]}/{definition}.schema.json",
        "$ref": f"#/$defs/{definition}",
        "$defs": {
            name: copy.deepcopy(definitions[name])
            for name in definitions
            if name in required
        },
    }
    Draft202012Validator.check_schema(contract)
    return contract


def render_blackbox_schema_contract(definition: str) -> str:
    """Render the authoritative schema fragment for inclusion in an agent prompt."""
    return json.dumps(
        blackbox_schema_contract(definition),
        ensure_ascii=False,
        separators=(",", ": "),
    )


def blackbox_model_schema_contract(
    definition: str,
    *,
    derive_discovery_coverage: bool = False,
) -> dict[str, Any]:
    """Return the writable model view without compatibility/read-only fields."""
    contract = blackbox_schema_contract(definition)
    definitions = contract.get("$defs") or {}
    for schema in definitions.values():
        _prune_model_only_properties(schema)

    if derive_discovery_coverage and definition == "acceptance_plan_candidate":
        candidate_schema = definitions.get("acceptance_plan_candidate") or {}
        candidate_schema["required"] = [
            name
            for name in candidate_schema.get("required") or []
            if name != "plan_analysis"
        ]
        analysis_schema = definitions.get("plan_analysis") or {}
        analysis_schema["required"] = []
        analysis_properties = analysis_schema.get("properties") or {}
        for name in (
            "coverage_assessment",
            "test_point_coverage",
            "discovery_fingerprint",
            "normalization_warnings",
        ):
            analysis_properties.pop(name, None)

    required = {definition}
    pending = [definition]
    while pending:
        current = pending.pop()
        for referenced in _local_definition_references(definitions[current]):
            if referenced in definitions and referenced not in required:
                required.add(referenced)
                pending.append(referenced)
    contract["$defs"] = {
        name: schema
        for name, schema in definitions.items()
        if name in required
    }
    Draft202012Validator.check_schema(contract)
    return contract


def render_blackbox_model_schema_contract(
    definition: str,
    *,
    derive_discovery_coverage: bool = False,
) -> str:
    return json.dumps(
        blackbox_model_schema_contract(
            definition,
            derive_discovery_coverage=derive_discovery_coverage,
        ),
        ensure_ascii=False,
        separators=(",", ": "),
    )


def validate_blackbox_schema(
    instance: Any,
    definition: str,
    *,
    max_errors: int | None = None,
) -> list[str]:
    """Return stable, path-qualified validation errors for one schema definition."""
    validator = Draft202012Validator(blackbox_schema_contract(definition))
    errors = sorted(
        validator.iter_errors(instance),
        key=lambda error: (
            tuple(str(part) for part in error.absolute_path),
            tuple(str(part) for part in error.absolute_schema_path),
            error.message,
        ),
    )
    formatted = [
        f"{_json_path(error.absolute_path)}: {error.message}"
        for error in (
            errors
            if max_errors is None
            else errors[: max(1, int(max_errors))]
        )
    ]
    return formatted


def blackbox_schema_enum(definition: str, *path: str) -> tuple[str, ...]:
    """Read an enum at a path under one shared schema definition."""
    node: Any = (load_blackbox_schema().get("$defs") or {}).get(definition) or {}
    for part in path:
        if not isinstance(node, dict):
            return ()
        node = node.get(part)
    values = node.get("enum", []) if isinstance(node, dict) else []
    return tuple(str(value) for value in values)


def blackbox_schema_property_enum(definition: str, property_name: str) -> tuple[str, ...]:
    """Read a direct property enum from a shared schema definition."""
    return blackbox_schema_enum(definition, "properties", property_name)


def blackbox_schema_property_const(definition: str, property_name: str) -> Any:
    """Read a direct property const from a shared schema definition."""
    definition_schema = (load_blackbox_schema().get("$defs") or {}).get(definition) or {}
    return ((definition_schema.get("properties") or {}).get(property_name) or {}).get("const")


def blackbox_pass_rule_types() -> tuple[str, ...]:
    """Read pass rule discriminators from the pass_rule union."""
    definitions = load_blackbox_schema().get("$defs") or {}
    union = definitions.get("pass_rule") or {}
    values = []
    for branch in union.get("oneOf") or []:
        match = _LOCAL_DEFINITION_RE.match(str(branch.get("$ref", "") or ""))
        if match is None:
            continue
        rule = definitions.get(match.group(1)) or {}
        value = ((rule.get("properties") or {}).get("type") or {}).get("const")
        if isinstance(value, str):
            values.append(value)
    return tuple(values)


def _local_definition_references(value: Any) -> set[str]:
    references: set[str] = set()
    if isinstance(value, dict):
        reference = value.get("$ref")
        if isinstance(reference, str):
            match = _LOCAL_DEFINITION_RE.match(reference)
            if match is not None:
                references.add(match.group(1))
        for nested in value.values():
            references.update(_local_definition_references(nested))
    elif isinstance(value, list):
        for nested in value:
            references.update(_local_definition_references(nested))
    return references


def _prune_model_only_properties(schema: Any) -> None:
    if isinstance(schema, dict):
        properties = schema.get("properties")
        if isinstance(properties, dict):
            removed = {
                name
                for name, value in properties.items()
                if isinstance(value, dict)
                and (value.get("readOnly") is True or value.get("deprecated") is True)
            }
            for name in removed:
                properties.pop(name, None)
            if isinstance(schema.get("required"), list):
                schema["required"] = [
                    name for name in schema["required"] if name not in removed
                ]
            dependent = schema.get("dependentRequired")
            if isinstance(dependent, dict):
                for name in removed:
                    dependent.pop(name, None)
                for name, values in list(dependent.items()):
                    if isinstance(values, list):
                        dependent[name] = [
                            value for value in values if value not in removed
                        ]
        for value in schema.values():
            _prune_model_only_properties(value)
    elif isinstance(schema, list):
        for value in schema:
            _prune_model_only_properties(value)


def _json_path(parts: Any) -> str:
    path = "$"
    for part in parts:
        if isinstance(part, int):
            path += f"[{part}]"
        elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(part)):
            path += f".{part}"
        else:
            path += f"[{json.dumps(str(part), ensure_ascii=False)}]"
    return path
