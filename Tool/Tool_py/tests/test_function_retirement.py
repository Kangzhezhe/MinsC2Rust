import sys
import unittest
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.function_identity import make_function_ref
from pipeline.function_retirement import (
    RETIREMENT_PENDING,
    build_retired_placeholder,
    extract_function_signature,
    has_retirement_marker,
    is_function_retirable,
    is_retired_placeholder,
    sync_retirement_registry_from_archive,
    validate_retired_placeholder,
)


class FunctionRetirementTest(unittest.TestCase):
    def test_program_entrypoint_cannot_be_retired(self):
        self.assertFalse(is_function_retirable("main"))
        code, error = build_retired_placeholder(
            name="main",
            signature="pub fn main() -> i32",
            reason="The old entrypoint is unsafe.",
            caller_action="Use a replacement driver.",
        )

        self.assertEqual(code, "")
        self.assertIn("entrypoint function main cannot be retired", error)

        release_code, release_error = build_retired_placeholder(
            name="release",
            signature="pub fn release()",
            reason="No longer needed.",
            caller_action="Remove the call.",
        )
        self.assertEqual(release_error, "")
        main_code = release_code.replace("pub fn release", "pub fn main", 1)
        self.assertIn("cannot be retired", validate_retired_placeholder(main_code))

    def test_builds_deterministic_placeholder_and_roundtrips_metadata(self):
        code, error = build_retired_placeholder(
            name="release",
            existing_code="pub fn release<'a>(state: &'a mut State) -> Result<(), Error> { Ok(()) }",
            reason="State now owns its resources.",
            caller_action="Remove the call and let State drop normally.",
        )

        self.assertEqual(error, "")
        self.assertTrue(is_retired_placeholder(code))
        self.assertIn('unimplemented!("translation-retired")', code)
        self.assertIn("pub fn release<'a>", extract_function_signature(code))

        registry = {}
        sync_retirement_registry_from_archive({"memory": {"release": code}}, registry)
        key = make_function_ref("memory", "release")
        self.assertEqual(registry[key]["status"], RETIREMENT_PENDING)
        self.assertEqual(registry[key]["reason"], "State now owns its resources.")

    def test_retired_test_is_ignored_but_keeps_test_identity(self):
        code, error = build_retired_placeholder(
            name="test_oom",
            signature="pub fn test_oom()",
            reason="The safe allocator cannot inject C malloc failures.",
            caller_action="Cover allocation failure at the safe constructor boundary.",
            is_test=True,
        )

        self.assertEqual(error, "")
        self.assertIn("#[test]", code)
        self.assertIn("#[ignore", code)
        self.assertIn("fn test_oom", code)

    def test_rejects_signature_for_another_function(self):
        code, error = build_retired_placeholder(
            name="expected",
            signature="pub fn other()",
            reason="Superseded.",
            caller_action="Use replacement.",
        )

        self.assertEqual(code, "")
        self.assertIn("name mismatch", error)

    def test_retirement_accepts_raw_identifier_for_source_name(self):
        code, error = build_retired_placeholder(
            name="match",
            signature="pub fn r#match() -> bool",
            reason="The legacy lookup helper is no longer called.",
            caller_action="Use the safe map lookup API.",
        )

        self.assertEqual(error, "")
        self.assertIn("pub fn r#match", code)
        self.assertEqual(validate_retired_placeholder(code), "")

    def test_ignore_reason_is_not_a_retirement_marker(self):
        code = '''#[test]
#[ignore = "translation-retired"]
pub fn test_legacy_behavior() {}
'''

        self.assertFalse(has_retirement_marker(code))
        self.assertFalse(is_retired_placeholder(code))
        self.assertEqual(validate_retired_placeholder(code, is_test=True), "")

    def test_plain_comment_and_string_are_not_retirement_markers(self):
        code = '''// translation-retired is discussed here.
pub fn status() -> &'static str {
    "translation-retired"
}
'''

        self.assertFalse(has_retirement_marker(code))
        self.assertEqual(validate_retired_placeholder(code), "")

    def test_explicit_but_incomplete_marker_is_invalid(self):
        code = '''/// [translation-retired]
pub fn release() {}
'''

        self.assertTrue(has_retirement_marker(code))
        self.assertFalse(is_retired_placeholder(code))
        self.assertIn("standard unimplemented body", validate_retired_placeholder(code))

    def test_malformed_encoded_marker_is_detected_and_rejected(self):
        code = '''/// [translation-retired:v1:not+base64]
pub fn release() {
    unimplemented!("translation-retired")
}
'''

        self.assertTrue(has_retirement_marker(code))
        self.assertFalse(is_retired_placeholder(code))
        self.assertIn("standard unimplemented body", validate_retired_placeholder(code))

    def test_signature_extraction_preserves_ignore_attribute(self):
        code = '''/// [translation-retired]
/// Reason: Legacy behavior is no longer applicable.
/// Caller action: Use the safe replacement.
#[test]
#[ignore = "translation-retired"]
pub fn test_legacy_behavior() {
    unimplemented!("translation-retired")
}
'''

        signature = extract_function_signature(code)

        self.assertIn("#[ignore", signature)
        self.assertNotIn("/// [translation-retired]", signature)


if __name__ == "__main__":
    unittest.main()
