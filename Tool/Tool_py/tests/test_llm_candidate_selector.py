import sys
import unittest
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.llm_candidate_selector import LlmCandidateSelector
from pipeline.structured_translation import (
    StructuredTranslationContext,
    StructuredUnit,
)


class _Logger:
    def __init__(self):
        self.messages = []

    def info(self, message):
        self.messages.append(str(message))


class _VerifyResult:
    success = True
    diagnostics = []


class _Verifier:
    def __init__(self):
        self.calls = []

    def verify_modules(self, module_sources, crate_name):
        self.calls.append((dict(module_sources), crate_name))
        return _VerifyResult()


class LlmCandidateSelectorTest(unittest.TestCase):
    def test_valid_scope_expansion_is_scored_without_archive_application(self):
        responses = [
            (
                '<response v="1" rev="R1">'
                '<unit ref="X1" action="expand" />'
                "</response>",
                "chat-1",
                {},
            ),
            ("not valid XML", "chat-2", {}),
        ]
        apply_calls = []

        def call_llm_logged(**kwargs):
            return responses.pop(0)

        def apply_response_to_archive(response, *args, **kwargs):
            apply_calls.append(response)
            return None, "parse failed"

        selector = LlmCandidateSelector(
            call_llm_logged=call_llm_logged,
            apply_response_to_archive=apply_response_to_archive,
            build_module_sources=lambda archive, scope: ({}, []),
            verifier=_Verifier(),
            score_verify_result=lambda verify_result: (0, "success"),
            score_rust_style_penalty=lambda text: (0, "style=clean"),
            find_forbidden_c_pointer_tokens=lambda text: [],
            is_llm_transport_error=lambda text: False,
            logger=_Logger(),
            temperature_step=0.1,
            max_temperature=0.3,
            hard_reject_c_pointers=False,
        )
        context = StructuredTranslationContext(
            mode="gen",
            revision="R1",
            writable_sources=("api",),
            known_sources=("api", "shared"),
            units=(
                StructuredUnit(
                    unit_id="X1",
                    owner="shared",
                    kind="function_summary",
                    name="shared_fn",
                    allow=("expand",),
                    code="pub fn shared_fn();",
                ),
            ),
        )

        response, chat_id, verify_used = selector.select(
            prompt="translate",
            llm_model="fake-model",
            timeout_seconds=5,
            base_temperature=0.0,
            candidate_count=2,
            test_source_name="tests/api",
            source_name="api",
            func_name="target",
            include_files=["api", "shared"],
            verify_include_files=["api"],
            base_archive={},
            remaining_verify_budget=2,
            stage="initial",
            structured_context=context,
        )

        self.assertIn('action="expand"', response)
        self.assertEqual(chat_id, "chat-1")
        self.assertEqual(verify_used, 0)
        self.assertEqual(apply_calls, ["not valid XML"])

    def test_fix_stage_does_not_enable_initial_regen_pointer_gate(self):
        responses = [
            ("pub fn foo() { unsafe { let _ = 1; } }", "chat-1", {}),
            ("pub fn foo() { unsafe { let _ = 2; } }", "chat-2", {}),
        ]
        observed = []

        def call_llm_logged(**kwargs):
            return responses.pop(0)

        def apply_response_to_archive(response, *args, **kwargs):
            observed.append(kwargs["enforce_forbidden_tokens"])
            return {"src/foo": {"foo": response}}, ""

        selector = LlmCandidateSelector(
            call_llm_logged=call_llm_logged,
            apply_response_to_archive=apply_response_to_archive,
            build_module_sources=lambda archive, scope: ({"src_foo": archive["src/foo"]["foo"]}, []),
            verifier=_Verifier(),
            score_verify_result=lambda verify_result: (0, "success"),
            score_rust_style_penalty=lambda text: (0, "style=clean"),
            find_forbidden_c_pointer_tokens=lambda text: ["unsafe"] if "unsafe" in text else [],
            is_llm_transport_error=lambda text: False,
            logger=_Logger(),
            temperature_step=0.1,
            max_temperature=0.3,
            hard_reject_c_pointers=True,
        )

        response, _, verify_used = selector.select(
            prompt="repair foo",
            llm_model="fake-model",
            timeout_seconds=5,
            base_temperature=0.0,
            candidate_count=2,
            test_source_name="tests/foo",
            source_name="src/foo",
            func_name="foo",
            include_files=["src/foo"],
            verify_include_files=["src/foo"],
            base_archive={},
            remaining_verify_budget=2,
            stage="fix",
        )

        self.assertIn("unsafe", response)
        self.assertTrue(observed)
        self.assertTrue(all(value is False for value in observed))
        self.assertEqual(verify_used, 1)

    def test_initial_stage_filters_forbidden_pointer_candidate(self):
        responses = [
            ("pub fn foo() { unsafe { let _ = 1; } }", "chat-1", {}),
            ("pub fn foo() { let _ = 2; }", "chat-2", {}),
        ]

        def call_llm_logged(**kwargs):
            return responses.pop(0)

        def apply_response_to_archive(response, *args, **kwargs):
            self.assertFalse("unsafe" in response)
            self.assertTrue(kwargs["enforce_forbidden_tokens"])
            return {"src/foo": {"foo": response}}, ""

        selector = LlmCandidateSelector(
            call_llm_logged=call_llm_logged,
            apply_response_to_archive=apply_response_to_archive,
            build_module_sources=lambda archive, scope: ({"src_foo": archive["src/foo"]["foo"]}, []),
            verifier=_Verifier(),
            score_verify_result=lambda verify_result: (0, "success"),
            score_rust_style_penalty=lambda text: (0, "style=clean"),
            find_forbidden_c_pointer_tokens=lambda text: ["unsafe"] if "unsafe" in text else [],
            is_llm_transport_error=lambda text: False,
            logger=_Logger(),
            temperature_step=0.1,
            max_temperature=0.3,
            hard_reject_c_pointers=True,
        )

        response, chat_id, verify_used = selector.select(
            prompt="translate foo",
            llm_model="fake-model",
            timeout_seconds=5,
            base_temperature=0.0,
            candidate_count=2,
            test_source_name="tests/foo",
            source_name="src/foo",
            func_name="foo",
            include_files=["src/foo"],
            verify_include_files=["src/foo"],
            base_archive={},
            remaining_verify_budget=2,
            stage="initial",
        )

        self.assertEqual(response, "pub fn foo() { let _ = 2; }")
        self.assertEqual(chat_id, "chat-2")
        self.assertEqual(verify_used, 1)

    def test_candidate_verification_uses_staged_manifest_and_restores_state(self):
        responses = [
            ("pub fn render() { fastrand::bool(); }", "chat-1", {}),
            ("fn render() { bad", "chat-2", {}),
        ]

        def call_llm_logged(**kwargs):
            return responses.pop(0)

        def apply_response_to_archive(response, *args, **kwargs):
            if "bad" in response:
                return None, "parse failed"
            return {"raytrace": {"render": response}}, ""

        class ManifestVerifier:
            def __init__(self):
                self.manifest_sections = {"dependencies": {"serde": "1"}}
                self.observed = []

            def verify_modules(self, module_sources, crate_name):
                self.observed.append(dict(self.manifest_sections))
                return _VerifyResult()

        verifier = ManifestVerifier()
        candidate_manifest = {"dependencies": {"fastrand": "2"}}
        selector = LlmCandidateSelector(
            call_llm_logged=call_llm_logged,
            apply_response_to_archive=apply_response_to_archive,
            build_module_sources=lambda archive, scope: ({"raytrace": archive["raytrace"]["render"]}, []),
            verifier=verifier,
            score_verify_result=lambda verify_result: (0, "success"),
            score_rust_style_penalty=lambda text: (0, "style=clean"),
            find_forbidden_c_pointer_tokens=lambda text: [],
            is_llm_transport_error=lambda text: False,
            logger=_Logger(),
            temperature_step=0.1,
            max_temperature=0.3,
            hard_reject_c_pointers=False,
            manifest_sections_resolver=lambda archive: candidate_manifest,
        )

        response, _, used = selector.select(
            prompt="translate render",
            llm_model="fake-model",
            timeout_seconds=5,
            base_temperature=0.0,
            candidate_count=2,
            test_source_name="tests/raytrace",
            source_name="raytrace",
            func_name="render",
            include_files=["raytrace"],
            verify_include_files=["raytrace"],
            base_archive={},
            remaining_verify_budget=2,
            stage="initial",
        )

        self.assertIn("fastrand", response)
        self.assertEqual(used, 1)
        self.assertEqual(verifier.observed, [candidate_manifest])
        self.assertEqual(
            verifier.manifest_sections,
            {"dependencies": {"serde": "1"}},
        )

    def test_selects_verified_candidate_over_parse_failure(self):
        responses = [
            ("fn foo() { bad", "chat-1", {}),
            ("pub fn foo() -> i32 { 1 }", "chat-2", {}),
        ]

        def call_llm_logged(**kwargs):
            return responses.pop(0)

        def apply_response_to_archive(response, func_name, source_name, include_files, base_archive, **kwargs):
            if "bad" in response:
                return None, "parse failed"
            return {"src/foo": {"foo": response}}, ""

        def build_module_sources(archive, include_files):
            return {"src_foo": archive["src/foo"]["foo"]}, []

        verifier = _Verifier()
        selector = LlmCandidateSelector(
            call_llm_logged=call_llm_logged,
            apply_response_to_archive=apply_response_to_archive,
            build_module_sources=build_module_sources,
            verifier=verifier,
            score_verify_result=lambda verify_result: (0, "success"),
            score_rust_style_penalty=lambda text: (0, "style=clean"),
            find_forbidden_c_pointer_tokens=lambda text: [],
            is_llm_transport_error=lambda text: False,
            logger=_Logger(),
            temperature_step=0.1,
            max_temperature=0.3,
            hard_reject_c_pointers=True,
        )

        response, chat_id, verify_used = selector.select(
            prompt="translate foo",
            llm_model="fake-model",
            timeout_seconds=5,
            base_temperature=0.0,
            candidate_count=2,
            test_source_name="tests/foo",
            source_name="src/foo",
            func_name="foo",
            include_files=["src/foo"],
            verify_include_files=["src/foo"],
            base_archive={},
            remaining_verify_budget=2,
            stage="initial",
        )

        self.assertEqual(response, "pub fn foo() -> i32 { 1 }")
        self.assertEqual(chat_id, "chat-2")
        self.assertEqual(verify_used, 1)
        self.assertEqual(len(verifier.calls), 1)
        self.assertEqual(verifier.calls[0][0], {"src_foo": "pub fn foo() -> i32 { 1 }"})


if __name__ == "__main__":
    unittest.main()
