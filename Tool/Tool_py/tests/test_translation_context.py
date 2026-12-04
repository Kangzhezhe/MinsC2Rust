import json
import sys
import tempfile
import unittest
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.translation_context import (
    TRANSLATION_CONTEXT_CONTRACT_VERSION,
    TRANSLATION_CONTEXT_ANALYSIS_POLICY_VERSION,
    TranslationContextSubmissionTool,
    TranslationContextValidationTool,
    TranslationContextView,
    _TranslationContextValidationState,
    apply_delivery_contract,
    apply_dependency_validation_result,
    build_translation_function_inventory,
    discover_translation_context_with_cc_mini,
    fingerprint_translation_function_inventory,
    load_cached_translation_context,
    materialize_translation_context,
    _build_translation_context_prompt,
    translation_context_gate,
    validate_translation_dependencies,
    validate_translation_context,
    write_translation_context,
)


def test_translation_context_contract_includes_dependency_api_probe_semantics():
    assert TRANSLATION_CONTEXT_CONTRACT_VERSION == 2


def test_translation_context_submission_tool_persists_structured_object():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "translation_context.json"
        tool = TranslationContextSubmissionTool(path)

        result = tool.execute(context={"status": "complete", "project_summary": "x"})

        assert not result.is_error
        assert json.loads(path.read_text(encoding="utf-8")) == {
            "status": "complete",
            "project_summary": "x",
        }


def test_translation_context_validation_tool_accepts_structured_ffi_decision():
    candidate = _candidate()
    candidate["dependency_decisions"][0].update(
        {
            "strategy": "ffi",
            "status": "proposed",
            "cargo_dependencies": {},
            "adapter_module": "platform_x11_ffi",
        }
    )
    tool = TranslationContextValidationTool(
        project_kind="executable",
        source_functions={"dwm": {"run"}, "util": {"die"}},
        discovery_fingerprint="sha256:discovery",
        function_index_fingerprint="sha256:functions",
        target_manifest_fingerprint="sha256:target",
        candidate_validator=None,
    )

    result = tool.execute(context=candidate)

    payload = json.loads(result.content)
    assert not result.is_error
    assert payload["status"] == "pass"
    assert "allow_ffi" not in payload["message"]


def test_translation_context_submission_requires_same_validated_candidate():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "translation_context.json"
        state = _TranslationContextValidationState()
        submit = TranslationContextSubmissionTool(path, validation_state=state)
        validate = TranslationContextValidationTool(
            project_kind="executable",
            source_functions={"dwm": {"run"}, "util": {"die"}},
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
            candidate_validator=lambda _context: {"ok": True},
            validation_state=state,
        )
        candidate = _candidate()

        before = submit.execute(context=candidate)
        accepted = validate.execute(context=candidate)
        after = submit.execute(context=candidate)
        changed = json.loads(json.dumps(candidate))
        changed["project_summary"] += " changed"
        stale = submit.execute(context=changed)

    assert before.is_error
    assert not accepted.is_error
    assert not after.is_error
    assert stale.is_error


class SequenceAgent:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.discovery_restrictions = []
        self.registered_tools = []

    def register_tools(self, tools):
        self.registered_tools.extend(tools)

    def restrict_to_workspace_for_discovery(
        self,
        workspace_root,
        *,
        allow_dependency_install=False,
    ):
        self.discovery_restrictions.append(
            (str(workspace_root), bool(allow_dependency_install))
        )

    def run_task(self, task, acceptance_criteria=None, extra_notes=""):
        self.calls.append((task, list(acceptance_criteria or [])))
        response = self.responses.pop(0)
        if isinstance(response, dict):
            return response
        return {"final_response": response, "error": ""}


class FakeDataManager:
    source_names = ["dwm", "util"]
    data = [
        {"extra": "", "main": "int main(void);", "run": "void run(void);"},
        {"extra": "", "die": "void die(void);"},
    ]


class FakeVerifier:
    def __init__(self, success=True, successes=None):
        self.manifest_sections = {"dependencies": {"existing": "1"}}
        self.success = success
        self.successes = list(successes or [])
        self.seen_sections = None
        self.seen_modules = []

    def verify_modules(self, modules, crate_name="translation_sandbox"):
        self.seen_sections = json.loads(json.dumps(self.manifest_sections))
        self.seen_modules.append(json.loads(json.dumps(modules)))
        success = self.successes.pop(0) if self.successes else self.success
        return type(
            "Result",
            (),
            {
                "success": success,
                "raw_output": "" if success else "dependency resolution failed",
                "summarize_for_llm": lambda self, **_kwargs: "dependency resolution failed",
            },
        )()


class EmptyDiagnosticVerifier(FakeVerifier):
    def verify_modules(self, modules, crate_name="translation_sandbox"):
        self.seen_sections = json.loads(json.dumps(self.manifest_sections))
        self.seen_modules.append(json.loads(json.dumps(modules)))
        return type(
            "Result",
            (),
            {
                "success": False,
                "returncode": 101,
                "raw_output": "failed to download dependency index",
                "summarize_for_llm": lambda self, **_kwargs: "No diagnostics.",
            },
        )()


def _candidate():
    return {
        "schema_version": 1,
        "status": "complete",
        "project_kind": "executable",
        "project_summary": "An X11 window manager with one long-running event loop.",
        "module_summaries": [
            {
                "source": "dwm",
                "role": "Owns window-manager state and dispatches X11 events.",
                "invariants": ["Events must come from the X server."],
                "evidence": ["dwm.c:run"],
            },
            {
                "source": "util",
                "role": "Allocation and fatal-error helpers.",
                "invariants": [],
                "evidence": ["util.c"],
            },
        ],
        "key_functions": [
            {
                "source": "dwm",
                "function": "run",
                "role": "Consume and dispatch real X11 events until shutdown.",
                "side_effects": ["Reads the X11 connection."],
                "invariants": ["Must not synthesize an endless Unknown event stream."],
                "external_interface_ids": ["x11"],
                "evidence": ["dwm.c:run"],
            }
        ],
        "external_interfaces": [
            {
                "id": "x11",
                "c_dependency": "libX11",
                "role": "Window-system connection, events, windows, and properties.",
                "core": True,
                "used_by_sources": ["dwm"],
                "evidence": ["config.mk links -lX11", "dwm.c includes Xlib.h"],
            }
        ],
        "dependency_decisions": [
            {
                "interface_id": "x11",
                "strategy": "native_rust_crate",
                "status": "approved",
                "rationale": "Use a safe Rust X11 protocol implementation.",
                "cargo_dependencies": {"x11rb": "0.13"},
                "api_probe": "use x11rb as _;",
                "adapter_module": "platform_x11",
                "evidence": ["cargo metadata probe"],
            }
        ],
    }


def test_delivery_contract_resolves_export_and_renders_authoritative_abi_requirement():
    context = _candidate()
    inventory = {
        "modules": [
            {"source": "lib", "functions": ["fnref:lib#bin2hex"]},
        ],
        "call_edges": [],
    }
    contract = {
        "artifact_kind": "cdylib",
        "required_exports": [
            {
                "function": "bin2hex",
                "symbol": "bin2hex",
                "abi": "C",
                "preserve_c_signature": True,
            }
        ],
    }

    effective, errors = apply_delivery_contract(context, inventory, contract)

    assert errors == []
    export = effective["delivery_contract"]["required_exports"][0]
    assert export["source"] == "lib"
    rendered = TranslationContextView(effective).render_for_function("lib", "bin2hex")
    assert "外部交付契约（必须满足）" in rendered
    assert "bin2hex" in rendered
    assert "extern \"C\"" in rendered
    assert "不能替代" in rendered


def test_delivery_contract_rejects_ambiguous_export_owner():
    inventory = {
        "modules": [
            {"source": "first", "functions": ["fnref:first#run"]},
            {"source": "second", "functions": ["fnref:second#run"]},
        ],
        "call_edges": [],
    }

    _effective, errors = apply_delivery_contract(
        _candidate(),
        inventory,
        {
            "artifact_kind": "cdylib",
            "required_exports": [
                {
                    "function": "run",
                    "symbol": "run",
                    "abi": "C",
                    "preserve_c_signature": True,
                }
            ],
        },
    )

    assert any("matches 2 functions" in error for error in errors)


class TranslationContextTest(unittest.TestCase):
    def setUp(self):
        self.functions = {
            "dwm": {"run", "setup", "main"},
            "util": {"ecalloc", "die"},
        }

    def test_materializes_verified_function_identities_and_fingerprints(self):
        context, errors = materialize_translation_context(
            _candidate(),
            project_kind="executable",
            source_functions=self.functions,
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
        )

        self.assertEqual(errors, [])
        self.assertEqual(context["key_functions"][0]["identity"], "fnref:dwm#run")
        self.assertEqual(context["discovery_fingerprint"], "sha256:discovery")
        self.assertEqual(context["function_index_fingerprint"], "sha256:functions")
        self.assertEqual(context["target_manifest_fingerprint"], "sha256:target")
        self.assertEqual(context["gate"]["status"], "pass")

    def test_project_owned_function_is_not_an_external_dependency(self):
        candidate = _candidate()
        candidate["status"] = "blocked"
        candidate["external_interfaces"].append(
            {
                "id": "run",
                "c_dependency": "dwm",
                "role": "Project-owned exported function.",
                "core": True,
                "used_by_sources": ["dwm"],
                "evidence": ["dwm.c:run"],
            }
        )
        candidate["dependency_decisions"].append(
            {
                "interface_id": "run",
                "strategy": "ffi",
                "status": "blocked",
                "rationale": "Mistakenly treated the project function as FFI.",
                "cargo_dependencies": {},
                "adapter_module": "ffi_run",
                "evidence": ["dwm.c:run"],
            }
        )
        candidate["key_functions"][0]["external_interface_ids"].append("run")

        context, errors = materialize_translation_context(
            candidate,
            project_kind="executable",
            source_functions=self.functions,
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
        )

        self.assertEqual(errors, [])
        self.assertEqual(
            [item["id"] for item in context["external_interfaces"]],
            ["x11"],
        )
        self.assertEqual(
            [item["interface_id"] for item in context["dependency_decisions"]],
            ["x11"],
        )
        self.assertEqual(
            context["key_functions"][0]["external_interface_ids"],
            ["x11"],
        )
        self.assertEqual(context["status"], "complete")
        self.assertEqual(context["gate"]["status"], "pass")

    def test_non_key_function_inherits_module_external_migration_without_key_semantics(self):
        context, errors = materialize_translation_context(
            _candidate(),
            project_kind="executable",
            source_functions=self.functions,
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
        )
        self.assertEqual(errors, [])

        rendered = TranslationContextView(context).render_for_function(
            "dwm",
            "setup",
        )

        self.assertIn("[模块外部边界 x11]", rendered)
        self.assertIn("x11rb", rendered)
        self.assertNotIn("[当前关键函数语义]", rendered)
        self.assertNotIn("Consume and dispatch real X11 events", rendered)

    def test_rejects_unknown_key_function_and_unknown_module(self):
        candidate = _candidate()
        candidate["key_functions"][0]["function"] = "missing"
        candidate["module_summaries"][0]["source"] = "invented"

        errors = validate_translation_context(
            candidate,
            project_kind="executable",
            source_functions=self.functions,
        )

        self.assertTrue(any("unknown source: invented" in error for error in errors))
        self.assertTrue(any("unknown function: dwm::missing" in error for error in errors))

    def test_rejects_project_kind_mismatch(self):
        errors = validate_translation_context(
            _candidate(),
            project_kind="library",
            source_functions=self.functions,
        )

        self.assertTrue(any("project_kind must equal configured delivery kind library" in e for e in errors))

    def test_core_ffi_is_a_valid_dependency_strategy(self):
        candidate = _candidate()
        candidate["dependency_decisions"][0].update(
            {
                "strategy": "ffi",
                "status": "proposed",
                "cargo_dependencies": {},
                "rationale": "No safe Rust implementation was found.",
            }
        )

        gate = translation_context_gate(candidate)

        self.assertEqual(gate["status"], "pass")
        self.assertEqual(gate["blocking_interfaces"], [])
        self.assertFalse(any("allow_ffi" in item for item in gate["recommendations"]))

    def test_ffi_adapter_module_is_recommended_but_not_required(self):
        candidate = _candidate()
        candidate["dependency_decisions"][0].update(
            {
                "strategy": "ffi",
                "status": "proposed",
                "cargo_dependencies": {"libc": "0.2"},
                "adapter_module": "",
            }
        )

        errors = validate_translation_context(
            candidate,
            project_kind="executable",
            source_functions=self.functions,
        )

        self.assertEqual(errors, [])

    def test_materialization_accepts_ffi_without_a_policy_switch(self):
        candidate = _candidate()
        candidate["dependency_decisions"][0].update(
            {
                "strategy": "ffi",
                "status": "proposed",
                "cargo_dependencies": {},
                "adapter_module": "platform_x11_ffi",
            }
        )

        context, errors = materialize_translation_context(
            candidate,
            project_kind="executable",
            source_functions=self.functions,
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
        )

        self.assertEqual(errors, [])
        self.assertEqual(context["dependency_decisions"][0]["strategy"], "ffi")

    def test_prompt_keeps_ffi_available_and_host_probe_responsibilities_explicit(self):
        prompt = _build_translation_context_prompt(
            workspace=Path("/tmp/workspace"),
            candidate_path=Path("/tmp/workspace/_discovery/translation_context.json"),
            project_discovery={},
            function_inventory={},
            project_kind="executable",
            discovery_evidence_path=Path("/tmp/workspace/_discovery/discovery.json"),
            function_inventory_path=Path("/tmp/workspace/_discovery/functions.json"),
        )

        self.assertNotIn("allow_ffi", prompt)
        self.assertIn("FFI adapter", prompt)
        self.assertIn("Cargo 编译由 pipeline host", prompt)
        self.assertIn("ValidateTranslationContext", prompt)
        self.assertIn("不要求逐 API 或 drop-in 等价", prompt)
        self.assertIn("需要重构都不能单独作为 unsupported", prompt)

    def test_approved_safe_crate_decision_requires_a_compilable_api_probe(self):
        candidate = _candidate()
        candidate["dependency_decisions"][0].pop("api_probe")

        errors = validate_translation_context(
            candidate,
            project_kind="executable",
            source_functions=self.functions,
        )

        self.assertTrue(any("approved Cargo strategy requires api_probe" in e for e in errors))

    def test_explicitly_allowed_ffi_dependencies_are_probed(self):
        candidate = _candidate()
        candidate["dependency_decisions"][0].update(
            {
                "strategy": "ffi",
                "status": "proposed",
                "cargo_dependencies": {"libc": "0.2"},
                "adapter_module": "platform_x11_ffi",
            }
        )
        context, errors = materialize_translation_context(
            candidate,
            project_kind="executable",
            source_functions=self.functions,
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
        )

        self.assertEqual(errors, [])
        self.assertEqual(
            TranslationContextView(context).cargo_dependencies(),
            {"libc": "0.2"},
        )

    def test_core_unsupported_strategy_blocks_but_non_core_is_partial(self):
        candidate = _candidate()
        decision = candidate["dependency_decisions"][0]
        decision.update({"strategy": "unsupported", "status": "blocked", "cargo_dependencies": {}})

        core_gate = translation_context_gate(candidate)
        candidate["external_interfaces"][0]["core"] = False
        optional_gate = translation_context_gate(candidate)

        self.assertEqual(core_gate["status"], "blocked")
        self.assertEqual(optional_gate["status"], "partial")

    def test_cache_is_reused_only_for_exact_evidence_fingerprints(self):
        context, errors = materialize_translation_context(
            _candidate(),
            project_kind="executable",
            source_functions=self.functions,
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
        )
        self.assertEqual(errors, [])

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "translation_context.json"
            write_translation_context(path, context)

            loaded, error = load_cached_translation_context(
                path,
                project_kind="executable",
                source_functions=self.functions,
                discovery_fingerprint="sha256:discovery",
                function_index_fingerprint="sha256:functions",
                target_manifest_fingerprint="sha256:target",
            )
            stale, stale_error = load_cached_translation_context(
                path,
                project_kind="executable",
                source_functions=self.functions,
                discovery_fingerprint="sha256:changed",
                function_index_fingerprint="sha256:functions",
                target_manifest_fingerprint="sha256:target",
            )

        self.assertEqual(error, "")
        self.assertEqual(loaded["key_functions"][0]["identity"], "fnref:dwm#run")
        self.assertIsNone(stale)
        self.assertIn("discovery fingerprint changed", stale_error)

    def test_known_legacy_context_is_revalidated_and_migrated_without_agent(self):
        context, errors = materialize_translation_context(
            _candidate(),
            project_kind="executable",
            source_functions=self.functions,
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
        )
        self.assertEqual(errors, [])
        context["pipeline_contract_version"] = 1

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "translation_context.json"
            write_translation_context(path, context)

            loaded, error = load_cached_translation_context(
                path,
                project_kind="executable",
                source_functions=self.functions,
                discovery_fingerprint="sha256:discovery",
                function_index_fingerprint="sha256:functions",
                target_manifest_fingerprint="sha256:target",
            )

            self.assertEqual(error, "")
            self.assertEqual(
                loaded["pipeline_contract_version"],
                TRANSLATION_CONTEXT_CONTRACT_VERSION,
            )
            self.assertEqual(
                loaded["analysis_policy_version"],
                TRANSLATION_CONTEXT_ANALYSIS_POLICY_VERSION,
            )
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8"))["pipeline_contract_version"],
                TRANSLATION_CONTEXT_CONTRACT_VERSION,
            )

    def test_old_blocked_context_is_reanalyzed_when_migration_policy_changes(self):
        candidate = _candidate()
        candidate["dependency_decisions"][0].update(
            {
                "strategy": "unsupported",
                "status": "blocked",
                "cargo_dependencies": {},
            }
        )
        context, errors = materialize_translation_context(
            candidate,
            project_kind="executable",
            source_functions=self.functions,
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
        )
        self.assertEqual(errors, [])
        context["analysis_policy_version"] = 1

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "translation_context.json"
            write_translation_context(path, context)

            loaded, error = load_cached_translation_context(
                path,
                project_kind="executable",
                source_functions=self.functions,
                discovery_fingerprint="sha256:discovery",
                function_index_fingerprint="sha256:functions",
                target_manifest_fingerprint="sha256:target",
            )

            self.assertIsNone(loaded)
            self.assertIn("analysis policy changed", error)

    def test_prompt_view_selects_project_module_function_and_interface_context(self):
        context, errors = materialize_translation_context(
            _candidate(),
            project_kind="executable",
            source_functions=self.functions,
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
        )
        self.assertEqual(errors, [])

        view = TranslationContextView(context)
        run_prompt = view.render_for_function("dwm", "run")
        helper_prompt = view.render_for_function("util", "ecalloc")

        self.assertIn("X11 window manager", run_prompt)
        self.assertIn("dispatches X11 events", run_prompt)
        self.assertIn("Must not synthesize", run_prompt)
        self.assertIn("x11rb", run_prompt)
        self.assertIn("dwm.c:run", run_prompt)
        self.assertIn("config.mk links -lX11", run_prompt)
        self.assertIn("cargo metadata probe", run_prompt)
        self.assertIn("use x11rb as _;", run_prompt)
        self.assertNotIn("Allocation and fatal-error helpers", run_prompt)
        self.assertIn("Allocation and fatal-error helpers", helper_prompt)
        self.assertNotIn("Must not synthesize", helper_prompt)
        self.assertNotIn("x11rb", helper_prompt)

    def test_prompt_view_does_not_present_proposed_dependency_as_approved(self):
        candidate = _candidate()
        candidate["dependency_decisions"][0]["status"] = "proposed"
        context, errors = materialize_translation_context(
            candidate,
            project_kind="executable",
            source_functions=self.functions,
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
        )
        self.assertEqual(errors, [])

        rendered = TranslationContextView(context).render_for_function("dwm", "run")

        self.assertIn("候选迁移策略", rendered)
        self.assertNotIn("已批准迁移策略", rendered)

    def test_function_inventory_uses_stable_identities_and_call_edges(self):
        inventory = build_translation_function_inventory(
            FakeDataManager(),
            {
                "dwm": {
                    "fnref:dwm#main": ["fnref:dwm#run", "fnref:util#die"],
                    "fnref:dwm#run": [],
                }
            },
        )

        self.assertEqual(
            inventory["modules"][0]["functions"],
            ["fnref:dwm#main", "fnref:dwm#run"],
        )
        self.assertEqual(
            inventory["call_edges"],
            [
                {"caller": "fnref:dwm#main", "callee": "fnref:dwm#run"},
                {"caller": "fnref:dwm#main", "callee": "fnref:util#die"},
            ],
        )
        first = fingerprint_translation_function_inventory(inventory)
        second = fingerprint_translation_function_inventory(
            build_translation_function_inventory(FakeDataManager(), {"dwm": {}})
        )
        self.assertNotEqual(first, second)

    def test_agent_repairs_unknown_function_and_persists_materialized_context(self):
        invalid = _candidate()
        invalid["key_functions"][0]["function"] = "invented"
        agent = SequenceAgent(
            [json.dumps(invalid), json.dumps(_candidate()), json.dumps(_candidate())]
        )
        dependency_results = [
            {
                "ok": False,
                "message": "Cargo API probe failed for x11: unsafe code is forbidden",
                "failed_interface_ids": ["x11"],
            },
            {"ok": True, "message": "validated Cargo APIs for interfaces: x11"},
        ]
        inventory = build_translation_function_inventory(
            FakeDataManager(),
            {"dwm": {"fnref:dwm#main": ["fnref:dwm#run"]}},
        )
        discovery = {
            "status": "complete",
            "analysis": "Original C behavior was replayed.",
            "inventory_fingerprint": "sha256:discovery",
            "dependencies": [],
            "test_points": [],
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            workspace.mkdir()
            (workspace / "_discovery").mkdir()
            original = root / "original"
            original.mkdir()
            (original / "compile_commands.json").write_text("[]", encoding="utf-8")
            discovery["target_manifest"] = {
                "source_root": str(original),
                "compile_database_path": str(original / "compile_commands.json"),
                "artifact": str(original / "dwm"),
                "source_files": [str(original / "dwm.c")],
            }
            context, error = discover_translation_context_with_cc_mini(
                agent,
                workspace_root=workspace,
                context_root=root / "context",
                project_discovery=discovery,
                function_inventory=inventory,
                project_kind="executable",
                target_manifest_fingerprint="sha256:target",
                max_repair_attempts=2,
                candidate_validator=lambda _context: dependency_results.pop(0),
            )
            saved = json.loads(
                (root / "context" / "translation_context.json").read_text(
                    encoding="utf-8"
                )
            )
            validation = json.loads(
                (root / "context" / "attempts" / "validation-0001.json").read_text(
                    encoding="utf-8"
                )
            )
            discovery_evidence = json.loads(
                (
                    workspace
                    / "_discovery"
                    / "project_discovery.evidence.json"
                ).read_text(encoding="utf-8")
            )
            function_evidence = json.loads(
                (
                    workspace
                    / "_discovery"
                    / "translation_function_inventory.json"
                ).read_text(encoding="utf-8")
            )

        self.assertEqual(error, "")
        self.assertEqual(context["key_functions"][0]["identity"], "fnref:dwm#run")
        self.assertEqual(saved["gate"]["status"], "pass")
        self.assertIn("unknown function: dwm::invented", validation["errors"][0])
        self.assertEqual(len(agent.calls), 3)
        self.assertIn("unsafe code is forbidden", agent.calls[2][0])
        self.assertEqual(
            [tool.name for tool in agent.registered_tools],
            ["SubmitTranslationContext", "ValidateTranslationContext"],
        )
        self.assertEqual(
            agent.discovery_restrictions,
            [(str(workspace), False)],
        )
        self.assertIn("普通纯函数不要生成函数语义文本", agent.calls[0][0])
        self.assertIn("function 字段只填写裸函数名", agent.calls[0][0])
        self.assertIn("必须提供 api_probe", agent.calls[0][0])
        self.assertIn("环境限制只能标记 partial", agent.calls[0][0])
        self.assertIn("project_discovery.evidence.json", agent.calls[0][0])
        self.assertIn("translation_function_inventory.json", agent.calls[0][0])
        self.assertIn("fnref:dwm#run", agent.calls[0][0])
        self.assertNotIn(str(original), agent.calls[0][0])
        self.assertEqual(
            discovery_evidence["target_manifest"]["source_root"],
            str(workspace),
        )
        self.assertIn("上一轮", agent.calls[1][0])
        self.assertEqual(discovery_evidence["inventory_fingerprint"], "sha256:discovery")
        self.assertEqual(function_evidence["schema_version"], 1)

    def test_agent_recovers_candidate_from_executed_validation_tool_call(self):
        candidate = _candidate()
        agent = SequenceAgent(
            [
                {
                    "final_response": "analysis finished without a JSON body",
                    "error": "",
                    "tool_calls": [
                        {
                            "name": "ValidateTranslationContext",
                            "args": {"context": candidate},
                            "result": {"status": "pass"},
                        }
                    ],
                }
            ]
        )
        inventory = build_translation_function_inventory(
            FakeDataManager(),
            {"dwm": {"fnref:dwm#main": ["fnref:dwm#run"]}},
        )
        discovery = {
            "status": "complete",
            "analysis": "Original C behavior was replayed.",
            "inventory_fingerprint": "sha256:discovery",
            "dependencies": [],
            "test_points": [],
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            (workspace / "_discovery").mkdir(parents=True)
            context, error = discover_translation_context_with_cc_mini(
                agent,
                workspace_root=workspace,
                context_root=root / "context",
                project_discovery=discovery,
                function_inventory=inventory,
                project_kind="executable",
                target_manifest_fingerprint="sha256:target",
                max_repair_attempts=0,
                candidate_validator=lambda _context: {"ok": True},
            )
            saved_attempt = json.loads(
                (root / "context" / "attempts" / "attempt-0001.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual(error, "")
        self.assertEqual(context["project_summary"], candidate["project_summary"])
        self.assertEqual(saved_attempt["project_summary"], candidate["project_summary"])

    def test_dependency_probe_merges_without_restricting_existing_or_later_dependencies(self):
        context, errors = materialize_translation_context(
            _candidate(),
            project_kind="executable",
            source_functions=self.functions,
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
        )
        self.assertEqual(errors, [])
        verifier = FakeVerifier(success=True)

        result = validate_translation_dependencies(context, verifier=verifier)

        self.assertTrue(result["ok"])
        self.assertEqual(
            result["manifest_sections"]["dependencies"],
            {"existing": "1", "x11rb": "0.13"},
        )
        self.assertEqual(
            verifier.seen_sections["dependencies"],
            {"existing": "1", "x11rb": "0.13"},
        )
        self.assertEqual(verifier.manifest_sections, result["manifest_sections"])

    def test_dependency_validation_compiles_claimed_api_and_attributes_failure(self):
        context, errors = materialize_translation_context(
            _candidate(),
            project_kind="executable",
            source_functions=self.functions,
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
        )
        self.assertEqual(errors, [])
        verifier = FakeVerifier(successes=[True, False])

        result = validate_translation_dependencies(context, verifier=verifier)

        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_interface_ids"], ["x11"])
        self.assertEqual(len(verifier.seen_modules), 2)
        self.assertIn(
            "use x11rb as _;",
            verifier.seen_modules[1]["translation_dependency_api_probe"],
        )
        self.assertTrue(
            verifier.seen_modules[1]["translation_dependency_api_probe"].startswith(
                "#![forbid(unsafe_code)]"
            )
        )

    def test_failed_dependency_probe_restores_previous_manifest(self):
        context, errors = materialize_translation_context(
            _candidate(),
            project_kind="executable",
            source_functions=self.functions,
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
        )
        self.assertEqual(errors, [])
        verifier = FakeVerifier(success=False)
        before = json.loads(json.dumps(verifier.manifest_sections))

        result = validate_translation_dependencies(context, verifier=verifier)

        self.assertFalse(result["ok"])
        self.assertIn("dependency resolution failed", result["message"])
        self.assertEqual(verifier.manifest_sections, before)

    def test_failed_dependency_probe_uses_raw_output_when_cargo_has_no_json_diagnostics(self):
        context, errors = materialize_translation_context(
            _candidate(),
            project_kind="executable",
            source_functions=self.functions,
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
        )
        self.assertEqual(errors, [])

        result = validate_translation_dependencies(
            context,
            verifier=EmptyDiagnosticVerifier(),
        )

        self.assertFalse(result["ok"])
        self.assertIn("failed to download dependency index", result["message"])
        self.assertIn("returncode=101", result["message"])

    def test_failed_dependency_probe_blocks_core_interface(self):
        context, errors = materialize_translation_context(
            _candidate(),
            project_kind="executable",
            source_functions=self.functions,
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
        )
        self.assertEqual(errors, [])

        updated = apply_dependency_validation_result(
            context,
            {
                "ok": False,
                "message": "Cargo could not resolve x11rb",
                "added_dependencies": ["x11rb"],
                "manifest_sections": {},
            },
        )

        self.assertEqual(updated["dependency_decisions"][0]["status"], "blocked")
        self.assertEqual(updated["gate"]["status"], "blocked")
        self.assertIn("x11", updated["gate"]["blocking_interfaces"])
        self.assertFalse(updated["dependency_validation"]["ok"])

    def test_failed_dependency_probe_marks_optional_interface_partial(self):
        candidate = _candidate()
        candidate["external_interfaces"][0]["core"] = False
        context, errors = materialize_translation_context(
            candidate,
            project_kind="executable",
            source_functions=self.functions,
            discovery_fingerprint="sha256:discovery",
            function_index_fingerprint="sha256:functions",
            target_manifest_fingerprint="sha256:target",
        )
        self.assertEqual(errors, [])

        updated = apply_dependency_validation_result(
            context,
            {
                "ok": False,
                "message": "Cargo could not resolve x11rb",
                "added_dependencies": ["x11rb"],
                "manifest_sections": {},
            },
        )

        self.assertEqual(updated["gate"]["status"], "partial")
        self.assertIn("x11", updated["gate"]["partial_interfaces"])


if __name__ == "__main__":
    unittest.main()
