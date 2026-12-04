"""Deterministic function retirement placeholders and persisted metadata."""

import base64
import json
import re
from typing import Any, Dict, Mapping, MutableMapping, Optional, Tuple

from pipeline.function_identity import (
    canonical_rust_identifier,
    make_function_ref,
    rust_identifiers_equal,
)


RETIREMENT_MARKER = "translation-retired"
RETIREMENT_PENDING = "retired_pending"
RETIREMENT_FINAL = "retired"
NON_RETIRABLE_FUNCTION_NAMES = frozenset({"main"})
_MARKER_RE = re.compile(
    r"^\s*///\s*\[translation-retired:v1:([A-Za-z0-9_-]+)\]\s*$",
    re.MULTILINE,
)
_HUMAN_MARKER_RE = re.compile(
    r"^\s*///\s*\[translation-retired\]\s*$",
    re.MULTILINE,
)
_EXPLICIT_MARKER_RE = re.compile(
    r"^\s*///\s*\[translation-retired(?:\]|:[^\]\r\n]*\])\s*$",
    re.MULTILINE,
)


def has_retirement_marker(code: str) -> bool:
    """Return whether code declares retirement, including malformed markers."""
    text = str(code or "")
    return bool(_EXPLICIT_MARKER_RE.search(text))


def is_function_retirable(name: str) -> bool:
    """Return whether a function may be replaced by a retirement placeholder."""
    return canonical_rust_identifier(name) not in NON_RETIRABLE_FUNCTION_NAMES


def _encoded_metadata(reason: str, caller_action: str) -> str:
    payload = json.dumps(
        {
            "reason": str(reason or "").strip(),
            "caller_action": str(caller_action or "").strip(),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decoded_metadata(encoded: str) -> Optional[Dict[str, str]]:
    try:
        padding = "=" * (-len(encoded) % 4)
        raw = base64.urlsafe_b64decode((encoded + padding).encode("ascii"))
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, TypeError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict):
        return None
    reason = str(value.get("reason", "") or "").strip()
    caller_action = str(value.get("caller_action", "") or "").strip()
    if not reason or not caller_action:
        return None
    return {"reason": reason, "caller_action": caller_action}


def is_retired_placeholder(code: str) -> bool:
    text = str(code or "")
    return bool(
        (_MARKER_RE.search(text) or _HUMAN_MARKER_RE.search(text))
        and 'unimplemented!("translation-retired")' in text
    )


def validate_retired_placeholder(code: str, *, is_test: bool = False) -> str:
    text = str(code or "")
    if not has_retirement_marker(text):
        return ""
    if not is_retired_placeholder(text):
        return "retirement marker requires reason, caller action, and the standard unimplemented body"
    signature = extract_function_signature(text)
    name_match = re.search(
        r"\bfn\s+((?:r#)?[A-Za-z_][A-Za-z0-9_]*)\b",
        signature,
    )
    function_name = name_match.group(1) if name_match else ""
    if function_name and not is_function_retirable(function_name):
        return f"entrypoint function {function_name} cannot be retired"
    if retirement_metadata_from_code("owner", "function", text) is None:
        return "retirement marker has invalid reason or caller action metadata"
    body_start = _find_function_body_start(text)
    if body_start < 0 or not re.fullmatch(
        r'\{\s*unimplemented!\(\s*"translation-retired"\s*\)\s*;?\s*\}\s*',
        text[body_start:],
        flags=re.DOTALL,
    ):
        return "retired function body must contain only unimplemented!(\"translation-retired\")"
    if is_test:
        if not re.search(r"(?m)^\s*#\s*\[\s*test\s*\]", text):
            return "retired test must preserve #[test]"
        if not re.search(r"(?m)^\s*#\s*\[\s*ignore(?:\s*=|\s*\])", text):
            return "retired test must add #[ignore]"
    return ""


def code_references_identifier(code: str, name: str) -> bool:
    """Conservatively detect a Rust symbol reference outside comments/strings."""
    text = str(code or "")
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    text = re.sub(r"//[^\n]*", " ", text)
    text = re.sub(r'r#+".*?"#+|r".*?"|"(?:\\.|[^"\\])*"', " ", text, flags=re.DOTALL)
    return bool(re.search(rf"\b{re.escape(str(name or ''))}\b", text))


def _find_function_body_start(code: str) -> int:
    """Find the opening brace of a top-level Rust function body."""
    text = str(code or "")
    fn_match = re.search(
        r"\bfn\s+(?:r#)?[A-Za-z_][A-Za-z0-9_]*\b",
        text,
    )
    if not fn_match:
        return -1

    paren = bracket = angle = 0
    i = fn_match.end()
    state = "code"
    raw_hashes = 0
    while i < len(text):
        ch = text[i]
        nxt = text[i + 1] if i + 1 < len(text) else ""
        if state == "line_comment":
            if ch == "\n":
                state = "code"
            i += 1
            continue
        if state == "block_comment":
            if ch == "*" and nxt == "/":
                state = "code"
                i += 2
            else:
                i += 1
            continue
        if state in {"string", "char"}:
            if ch == "\\":
                i += 2
                continue
            if (state == "string" and ch == '"') or (state == "char" and ch == "'"):
                state = "code"
            i += 1
            continue
        if state == "raw":
            suffix = '"' + ('#' * raw_hashes)
            if text.startswith(suffix, i):
                state = "code"
                i += len(suffix)
            else:
                i += 1
            continue

        if ch == "/" and nxt == "/":
            state = "line_comment"
            i += 2
            continue
        if ch == "/" and nxt == "*":
            state = "block_comment"
            i += 2
            continue
        if ch == '"':
            state = "string"
            i += 1
            continue
        if ch == "'" and re.match(r"'(?:\\.|[^\\'])'", text[i:]):
            state = "char"
            i += 1
            continue
        raw_match = re.match(r"r(#+)?\"", text[i:])
        if raw_match:
            raw_hashes = len(raw_match.group(1) or "")
            state = "raw"
            i += len(raw_match.group(0))
            continue

        if ch == "(":
            paren += 1
        elif ch == ")":
            paren = max(0, paren - 1)
        elif ch == "[":
            bracket += 1
        elif ch == "]":
            bracket = max(0, bracket - 1)
        elif ch == "<" and paren == 0 and bracket == 0:
            angle += 1
        elif ch == ">" and angle:
            angle -= 1
        elif ch == "{" and paren == 0 and bracket == 0 and angle == 0:
            return i
        i += 1
    return -1


def extract_function_signature(code: str) -> str:
    body_start = _find_function_body_start(code)
    if body_start < 0:
        return ""
    prefix = str(code or "")[:body_start].strip()
    lines = [
        line
        for line in prefix.splitlines()
        if not has_retirement_marker(line)
        and not re.match(r"\s*///\s*(Reason|Caller action):", line)
    ]
    return "\n".join(lines).strip()


def _doc_lines(label: str, value: str) -> list[str]:
    lines = str(value or "").strip().splitlines() or [""]
    return [f"/// {label}: {line.strip()}" for line in lines]


def build_retired_placeholder(
    *,
    name: str,
    reason: str,
    caller_action: str,
    existing_code: str = "",
    signature: str = "",
    is_test: bool = False,
) -> Tuple[str, str]:
    if not is_function_retirable(name):
        return "", f"entrypoint function {name} cannot be retired"
    reason = str(reason or "").strip()
    caller_action = str(caller_action or "").strip()
    if not reason:
        return "", "retire requires a non-empty reason"
    if not caller_action:
        return "", "retire requires a non-empty caller_action"

    selected_signature = str(signature or "").strip()
    if not selected_signature:
        selected_signature = extract_function_signature(existing_code)
    selected_signature = selected_signature.rstrip().rstrip(";").rstrip()
    if not selected_signature:
        return "", "retire requires a complete Rust function signature"
    match = re.search(
        r"\bfn\s+((?:r#)?[A-Za-z_][A-Za-z0-9_]*)\b",
        selected_signature,
    )
    if not match or not rust_identifiers_equal(match.group(1), name):
        actual = match.group(1) if match else "(missing)"
        return "", f"retire signature name mismatch: expected {name}, got {actual}"

    if is_test or re.search(r"(?m)^\s*#\s*\[\s*test\s*\]", selected_signature):
        if not re.search(r"(?m)^\s*#\s*\[\s*test\s*\]", selected_signature):
            selected_signature = "#[test]\n" + selected_signature
        if not re.search(r"(?m)^\s*#\s*\[\s*ignore(?:\s*=|\s*\])", selected_signature):
            selected_signature = '#[ignore = "translation-retired"]\n' + selected_signature

    marker = _encoded_metadata(reason, caller_action)
    comments = [f"/// [{RETIREMENT_MARKER}:v1:{marker}]"]
    comments.extend(_doc_lines("Reason", reason))
    comments.extend(_doc_lines("Caller action", caller_action))
    placeholder = (
        "\n".join(comments)
        + "\n"
        + selected_signature
        + ' {\n    unimplemented!("translation-retired")\n}\n'
    )
    return placeholder, ""


def retirement_metadata_from_code(
    owner: str,
    storage_name: str,
    code: str,
    *,
    previous_status: str = "",
) -> Optional[Dict[str, Any]]:
    if not is_function_retirable(storage_name):
        return None
    text = str(code or "")
    marker = _MARKER_RE.search(text)
    human_marker = _HUMAN_MARKER_RE.search(text)
    if not marker and not human_marker:
        return None
    if 'unimplemented!("translation-retired")' not in text:
        return None
    if marker:
        payload = _decoded_metadata(marker.group(1))
    else:
        reason_match = re.search(r"^\s*///\s*Reason:\s*(.+?)\s*$", text, re.MULTILINE)
        action_match = re.search(r"^\s*///\s*Caller action:\s*(.+?)\s*$", text, re.MULTILINE)
        payload = (
            {
                "reason": reason_match.group(1).strip(),
                "caller_action": action_match.group(1).strip(),
            }
            if reason_match and action_match
            else None
        )
    if payload is None:
        return None
    signature = extract_function_signature(code)
    return {
        "owner": str(owner or ""),
        "name": str(storage_name or ""),
        "status": previous_status if previous_status in {RETIREMENT_PENDING, RETIREMENT_FINAL} else RETIREMENT_PENDING,
        "signature": signature,
        "reason": payload["reason"],
        "caller_action": payload["caller_action"],
    }


def sync_retirement_registry_from_archive(
    archive: Mapping[str, Mapping[str, str]],
    registry: MutableMapping[str, Dict[str, Any]],
) -> None:
    discovered: Dict[str, Dict[str, Any]] = {}
    for owner, bucket in (archive or {}).items():
        if not isinstance(bucket, Mapping):
            continue
        for storage_name, code in bucket.items():
            if storage_name == "extra":
                continue
            key = make_function_ref(owner, storage_name)
            previous = registry.get(key, {}) if isinstance(registry.get(key), dict) else {}
            metadata = retirement_metadata_from_code(
                owner,
                storage_name,
                code,
                previous_status=str(previous.get("status", "") or ""),
            )
            if metadata is not None:
                discovered[key] = metadata
    registry.clear()
    registry.update(discovered)


def retirement_fingerprint_payload(registry: Mapping[str, Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {
        str(key): {
            "status": str(value.get("status", "") or ""),
            "signature": str(value.get("signature", "") or ""),
            "reason": str(value.get("reason", "") or ""),
            "caller_action": str(value.get("caller_action", "") or ""),
        }
        for key, value in sorted((registry or {}).items())
        if isinstance(value, Mapping)
    }
