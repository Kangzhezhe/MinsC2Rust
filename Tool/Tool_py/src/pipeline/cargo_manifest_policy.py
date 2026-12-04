"""Validation and rendering for agent-editable Cargo manifest sections."""

import copy
import json
from dataclasses import dataclass
from typing import Any, Dict

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.10 compatibility
    import tomli as tomllib


ALLOWED_MANIFEST_SECTIONS = {
    "dependencies",
    "dev-dependencies",
    "build-dependencies",
    "features",
    "profile",
}


@dataclass(frozen=True)
class CargoManifestEditResult:
    ok: bool
    message: str
    sections: Dict[str, Any]


class CargoManifestPolicy:
    @staticmethod
    def merge_dependency_patch(
        current_sections: Dict[str, Any],
        patch_text: str,
    ) -> CargoManifestEditResult:
        try:
            patch = tomllib.loads(str(patch_text or ""))
        except (ValueError, TypeError) as exc:
            return CargoManifestEditResult(
                False,
                f"invalid Cargo dependency patch: {exc}",
                {},
            )
        if set(patch) != {"dependencies"} or not isinstance(
            patch.get("dependencies"),
            dict,
        ):
            return CargoManifestEditResult(
                False,
                "Cargo dependency patch may contain only [dependencies]",
                {},
            )
        if not patch["dependencies"]:
            return CargoManifestEditResult(
                False,
                "Cargo dependency patch must add or update at least one dependency",
                {},
            )

        sections = copy.deepcopy(current_sections or {})
        dependencies = sections.get("dependencies", {})
        if not isinstance(dependencies, dict):
            return CargoManifestEditResult(
                False,
                "current Cargo [dependencies] section is invalid",
                {},
            )
        merged_dependencies = copy.deepcopy(dependencies)
        merged_dependencies.update(copy.deepcopy(patch["dependencies"]))
        sections["dependencies"] = merged_dependencies
        try:
            CargoManifestPolicy.render_sections(sections)
        except TypeError as exc:
            return CargoManifestEditResult(
                False,
                f"unsupported Cargo dependency value: {exc}",
                {},
            )
        return CargoManifestEditResult(
            True,
            "Cargo dependencies merged",
            sections,
        )

    @staticmethod
    def render_dependency_section(sections: Dict[str, Any]) -> str:
        dependencies = (sections or {}).get("dependencies", {})
        lines = ["[dependencies]"]
        if isinstance(dependencies, dict):
            for key in sorted(dependencies):
                lines.append(
                    f"{key} = {CargoManifestPolicy._render_value(dependencies[key])}"
                )
        return "\n".join(lines) + "\n"

    @staticmethod
    def validate_edit(before_text: str, after_text: str) -> CargoManifestEditResult:
        try:
            before = tomllib.loads(before_text or "")
            after = tomllib.loads(after_text or "")
        except (ValueError, TypeError) as exc:
            return CargoManifestEditResult(False, f"invalid Cargo.toml: {exc}", {})

        before_protected = {
            key: value for key, value in before.items() if key not in ALLOWED_MANIFEST_SECTIONS
        }
        after_protected = {
            key: value for key, value in after.items() if key not in ALLOWED_MANIFEST_SECTIONS
        }
        if before_protected != after_protected:
            changed = sorted(
                key
                for key in set(before_protected) | set(after_protected)
                if before_protected.get(key) != after_protected.get(key)
            )
            return CargoManifestEditResult(
                False,
                "Cargo.toml modifies protected sections: " + ", ".join(changed),
                {},
            )

        sections = {
            key: after[key]
            for key in ALLOWED_MANIFEST_SECTIONS
            if key in after
        }
        return CargoManifestEditResult(True, "Cargo.toml edit allowed", sections)

    @staticmethod
    def render_sections(sections: Dict[str, Any]) -> str:
        chunks = []
        for section in (
            "dependencies",
            "dev-dependencies",
            "build-dependencies",
            "features",
            "profile",
        ):
            values = sections.get(section)
            if not isinstance(values, dict) or not values:
                continue
            lines = [f"[{section}]"]
            for key in sorted(values):
                lines.append(f"{key} = {CargoManifestPolicy._render_value(values[key])}")
            chunks.append("\n".join(lines))
        return "\n\n".join(chunks) + ("\n" if chunks else "")

    @staticmethod
    def _render_value(value: Any) -> str:
        if isinstance(value, str):
            return json.dumps(value, ensure_ascii=False)
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, list):
            return "[" + ", ".join(CargoManifestPolicy._render_value(item) for item in value) + "]"
        if isinstance(value, dict):
            entries = [
                f"{key} = {CargoManifestPolicy._render_value(value[key])}"
                for key in sorted(value)
            ]
            return "{ " + ", ".join(entries) + " }"
        raise TypeError(f"unsupported Cargo.toml value: {type(value).__name__}")
