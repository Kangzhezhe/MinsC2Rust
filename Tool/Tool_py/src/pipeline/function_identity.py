"""Stable function identities shared by callgraph and translation stages."""

from dataclasses import dataclass
from urllib.parse import quote, unquote


_PREFIX = "fnref:"
_SEPARATOR = "#"

# Keywords that can be used as Rust identifiers through the `r#name` syntax.
# Keep source-level C identities unchanged; this set only controls emitted Rust
# spelling. `crate`, `self`, `super`, and `Self` cannot be raw identifiers.
_RUST_RAW_IDENTIFIER_KEYWORDS = frozenset(
    {
        "abstract",
        "as",
        "async",
        "await",
        "become",
        "box",
        "break",
        "const",
        "continue",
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
        "static",
        "struct",
        "trait",
        "true",
        "try",
        "type",
        "typeof",
        "unsafe",
        "unsized",
        "use",
        "virtual",
        "where",
        "while",
        "yield",
    }
)


@dataclass(frozen=True, order=True)
class FunctionRef:
    owner: str
    name: str

    def encode(self) -> str:
        return make_function_ref(self.owner, self.name)


def make_function_ref(owner: str, name: str) -> str:
    owner_text = str(owner or "").strip()
    name_text = str(name or "").strip()
    if not owner_text or not name_text:
        return name_text
    return _PREFIX + quote(owner_text, safe="") + _SEPARATOR + quote(name_text, safe="")


def parse_function_ref(value: object) -> FunctionRef | None:
    text = str(value or "")
    if not text.startswith(_PREFIX):
        return None
    payload = text[len(_PREFIX) :]
    owner, separator, name = payload.partition(_SEPARATOR)
    if not separator:
        return None
    decoded_owner = unquote(owner).strip()
    decoded_name = unquote(name).strip()
    if not decoded_owner or not decoded_name:
        return None
    return FunctionRef(decoded_owner, decoded_name)


def function_ref_name(value: object) -> str:
    parsed = parse_function_ref(value)
    return parsed.name if parsed else str(value or "")


def function_ref_owner(value: object) -> str:
    parsed = parse_function_ref(value)
    return parsed.owner if parsed else ""


def canonical_rust_identifier(value: object) -> str:
    """Return the stable identity behind an emitted Rust raw identifier."""
    text = str(value or "").strip()
    return text[2:] if text.startswith("r#") else text


def rust_identifier_spelling(value: object) -> str:
    """Return a legal emitted spelling for an escapable Rust keyword."""
    text = str(value or "").strip()
    if text.startswith("r#"):
        return text
    if text in _RUST_RAW_IDENTIFIER_KEYWORDS:
        return f"r#{text}"
    return text


def rust_identifiers_equal(left: object, right: object) -> bool:
    """Compare Rust identifiers without treating `r#` as function identity."""
    return canonical_rust_identifier(left) == canonical_rust_identifier(right)
