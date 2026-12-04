import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.pretranslation_discovery import (
    PretranslationDiscoveryResult,
    PretranslationDiscoveryError,
    discover_before_translation,
    finalize_pretranslation_dependencies,
    resolve_executable_entry_source,
)


def _function_inventory():
    return {
        "schema_version": 1,
        "modules": [
            {"source": "app", "functions": ["fnref:app#main", "fnref:app#run"]},
            {"source": "test_app", "functions": ["fnref:test_app#main"]},
        ],
        "call_edges": [
            {"caller": "fnref:app#main", "callee": "fnref:app#run"},
        ],
    }


def _project_discovery(*, status="complete"):
    return {
        "schema_version": 1,
        "status": status,
        "project_kinds": ["command"],
        "analysis": "A command backed by replayed C behavior.",
        "build_targets": [],
        "run_targets": [],
        "existing_tests": [],
        "capabilities": [],
        "dependencies": [],
        "test_points": [],
        "verification_commands": [],
        "blockers": [],
        "inventory_fingerprint": "sha256:project",
        "verification_results": [],
        "pipeline_contract_version": 7,
        "acceptance_entry_source": "app",
    }


def _translation_context(*, gate_status="pass"):
    return {
        "schema_version": 1,
        "status": "complete" if gate_status == "pass" else gate_status,
        "project_kind": "executable",
        "project_summary": "Preserve the command behavior.",
        "module_summaries": [],
        "key_functions": [],
        "external_interfaces": [],
        "dependency_decisions": [],
        "discovery_fingerprint": "sha256:project",
        "function_index_fingerprint": "sha256:functions",
        "target_manifest_fingerprint": "sha256:target",
        "pipeline_contract_version": 1,
        "gate": {
            "status": gate_status,
            "blocking_interfaces": ["x11"] if gate_status == "blocked" else [],
            "partial_interfaces": ["optional_ui"] if gate_status == "partial" else [],
            "recommendations": [],
        },
    }


class PretranslationDiscoveryTest(unittest.TestCase):
    def test_agent_exception_becomes_a_blocked_pretranslation_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch(
                "pipeline.pretranslation_discovery.discover_project_assets",
                return_value={"fingerprint": "sha256:project", "file_count": 1},
            ), mock.patch(
                "pipeline.pretranslation_discovery.load_cached_project_discovery",
                return_value=(None, "cache miss"),
            ), mock.patch(
                "pipeline.pretranslation_discovery.prepare_discovery_workspace",
                side_effect=lambda _project, discovery: Path(discovery) / "workspace",
            ), mock.patch(
                "pipeline.pretranslation_discovery.build_translation_function_inventory",
                return_value=_function_inventory(),
            ), mock.patch(
                "pipeline.pretranslation_discovery.fingerprint_translation_function_inventory",
                return_value="sha256:functions",
            ), mock.patch(
                "pipeline.pretranslation_discovery.discover_project_with_cc_mini",
                side_effect=RuntimeError("provider unavailable"),
            ):
                result = discover_before_translation(
                    agent_factory=lambda _workspace: object(),
                    data_manager=object(),
                    funcs_childs={},
                    project_kind="executable",
                    project_root=root,
                    source_root=root,
                    discovery_root=root / "discovery",
                    target_manifest={"target": "app"},
                    delivery_sources={"app"},
                )

            self.assertEqual(result.status, "blocked")
            self.assertIn("provider unavailable", result.message)
            self.assertTrue(
                (root / "discovery" / "pretranslation_report.json").is_file()
            )

    def test_dependency_finalization_blocks_before_translation_on_commit_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            context = _translation_context()
            context["external_interfaces"] = [
                {
                    "id": "x11",
                    "c_dependency": "libX11",
                    "role": "X11 integration",
                    "core": True,
                    "used_by_sources": ["app"],
                    "evidence": ["app.c"],
                }
            ]
            context["dependency_decisions"] = [
                {
                    "interface_id": "x11",
                    "strategy": "native_rust_crate",
                    "status": "approved",
                    "rationale": "Use x11rb",
                    "cargo_dependencies": {"x11rb": "0.13"},
                    "evidence": ["Cargo probe required"],
                }
            ]
            result = PretranslationDiscoveryResult(
                status="pass",
                message="",
                project_discovery=_project_discovery(),
                translation_context=context,
                project_inventory={"fingerprint": "sha256:project"},
                function_inventory=_function_inventory(),
                entry_source="app",
                discovery_root=str(root / "discovery"),
                workspace_root=str(root / "discovery" / "workspace"),
            )
            verifier = mock.Mock()
            verifier.manifest_sections = {"dependencies": {"existing": "1"}}
            previous_manifest = copy.deepcopy(verifier.manifest_sections)
            verifier.verify_modules.return_value = type(
                "Verification", (), {"success": True}
            )()
            commit = mock.Mock(
                return_value=type(
                    "Commit", (), {"ok": False, "message": "stale revision"}
                )()
            )

            updated = finalize_pretranslation_dependencies(
                result,
                verifier=verifier,
                commit_manifest=commit,
            )

            self.assertEqual(updated.status, "blocked")
            self.assertFalse(
                updated.translation_context["dependency_validation"]["ok"]
            )
            self.assertIn(
                "could not be committed",
                updated.translation_context["dependency_validation"]["message"],
            )
            self.assertEqual(verifier.manifest_sections, previous_manifest)

    def test_executable_entry_uses_delivery_sources_not_test_main(self):
        self.assertEqual(
            resolve_executable_entry_source(
                _function_inventory(),
                delivery_sources={"app"},
            ),
            "app",
        )

    def test_executable_entry_rejects_ambiguous_delivery_mains(self):
        inventory = _function_inventory()
        inventory["modules"].append(
            {"source": "other", "functions": ["fnref:other#main"]}
        )
        with self.assertRaisesRegex(
            PretranslationDiscoveryError,
            "exactly one C main",
        ):
            resolve_executable_entry_source(
                inventory,
                delivery_sources={"app", "other"},
            )

    def test_library_does_not_resolve_an_executable_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "discovery" / "workspace"
            workspace.mkdir(parents=True)
            project = _project_discovery()
            project.pop("acceptance_entry_source")
            context = _translation_context()
            context["project_kind"] = "library"

            with mock.patch(
                "pipeline.pretranslation_discovery.discover_project_assets",
                return_value={"fingerprint": "sha256:project", "file_count": 1},
            ), mock.patch(
                "pipeline.pretranslation_discovery.load_cached_project_discovery",
                return_value=(project, ""),
            ) as load_project, mock.patch(
                "pipeline.pretranslation_discovery.build_translation_function_inventory",
                return_value=_function_inventory(),
            ), mock.patch(
                "pipeline.pretranslation_discovery.fingerprint_translation_function_inventory",
                return_value="sha256:functions",
            ), mock.patch(
                "pipeline.pretranslation_discovery.load_cached_translation_context",
                return_value=(context, ""),
            ):
                result = discover_before_translation(
                    agent_factory=mock.Mock(),
                    data_manager=object(),
                    funcs_childs={},
                    project_kind="library",
                    project_root=root,
                    source_root=root,
                    discovery_root=root / "discovery",
                    target_manifest={"target": "lib"},
                    delivery_sources={"app", "test_app"},
                )

            self.assertEqual(result.entry_source, "")
            self.assertEqual(result.status, "pass")
            self.assertEqual(
                load_project.call_args.kwargs["acceptance_entry_source"],
                "",
            )

    def test_cached_project_and_context_do_not_create_an_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "discovery" / "workspace"
            workspace.mkdir(parents=True)
            agent_factory = mock.Mock()
            with mock.patch(
                "pipeline.pretranslation_discovery.discover_project_assets",
                return_value={"fingerprint": "sha256:project", "file_count": 1},
            ), mock.patch(
                "pipeline.pretranslation_discovery.load_cached_project_discovery",
                return_value=(_project_discovery(), ""),
            ), mock.patch(
                "pipeline.pretranslation_discovery.build_translation_function_inventory",
                return_value=_function_inventory(),
            ), mock.patch(
                "pipeline.pretranslation_discovery.fingerprint_translation_function_inventory",
                return_value="sha256:functions",
            ), mock.patch(
                "pipeline.pretranslation_discovery.load_cached_translation_context",
                return_value=(_translation_context(), ""),
            ):
                result = discover_before_translation(
                    agent_factory=agent_factory,
                    data_manager=object(),
                    funcs_childs={},
                    project_kind="executable",
                    project_root=root,
                    source_root=root,
                    discovery_root=root / "discovery",
                    target_manifest={"target": "app"},
                    delivery_sources={"app"},
                )

            self.assertEqual(result.status, "pass")
            agent_factory.assert_not_called()

    def test_cached_context_with_failed_api_probe_is_repaired_with_compiler_feedback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "discovery" / "workspace"
            workspace.mkdir(parents=True)
            cached_context = _translation_context()
            repaired_context = _translation_context()
            agent = object()
            with mock.patch(
                "pipeline.pretranslation_discovery.discover_project_assets",
                return_value={"fingerprint": "sha256:project", "file_count": 1},
            ), mock.patch(
                "pipeline.pretranslation_discovery.load_cached_project_discovery",
                return_value=(_project_discovery(), ""),
            ), mock.patch(
                "pipeline.pretranslation_discovery.build_translation_function_inventory",
                return_value=_function_inventory(),
            ), mock.patch(
                "pipeline.pretranslation_discovery.fingerprint_translation_function_inventory",
                return_value="sha256:functions",
            ), mock.patch(
                "pipeline.pretranslation_discovery.load_cached_translation_context",
                return_value=(cached_context, ""),
            ), mock.patch(
                "pipeline.pretranslation_discovery.probe_pretranslation_dependencies",
                return_value={
                    "ok": False,
                    "message": "Cargo API probe failed for x11: unsafe code is forbidden",
                },
            ), mock.patch(
                "pipeline.pretranslation_discovery.discover_translation_context_with_cc_mini",
                return_value=(repaired_context, ""),
            ) as repair_context:
                result = discover_before_translation(
                    agent_factory=lambda _workspace: agent,
                    data_manager=object(),
                    funcs_childs={},
                    project_kind="executable",
                    project_root=root,
                    source_root=root,
                    discovery_root=root / "discovery",
                    target_manifest={"target": "app"},
                    delivery_sources={"app"},
                    dependency_verifier=object(),
                )

            self.assertEqual(result.status, "pass")
            kwargs = repair_context.call_args.kwargs
            self.assertEqual(kwargs["initial_candidate"], cached_context)
            self.assertIn("unsafe code is forbidden", kwargs["initial_validation_error"])
            self.assertTrue(callable(kwargs["candidate_validator"]))

    def test_context_gate_is_returned_before_function_translation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "discovery" / "workspace"
            workspace.mkdir(parents=True)
            with mock.patch(
                "pipeline.pretranslation_discovery.discover_project_assets",
                return_value={"fingerprint": "sha256:project", "file_count": 1},
            ), mock.patch(
                "pipeline.pretranslation_discovery.load_cached_project_discovery",
                return_value=(_project_discovery(), ""),
            ), mock.patch(
                "pipeline.pretranslation_discovery.build_translation_function_inventory",
                return_value=_function_inventory(),
            ), mock.patch(
                "pipeline.pretranslation_discovery.fingerprint_translation_function_inventory",
                return_value="sha256:functions",
            ), mock.patch(
                "pipeline.pretranslation_discovery.load_cached_translation_context",
                side_effect=[(_translation_context(gate_status="blocked"), "")],
            ):
                result = discover_before_translation(
                    agent_factory=mock.Mock(),
                    data_manager=object(),
                    funcs_childs={},
                    project_kind="executable",
                    project_root=root,
                    source_root=root,
                    discovery_root=root / "discovery",
                    target_manifest={"target": "app"},
                    delivery_sources={"app"},
                )

            self.assertEqual(result.status, "blocked")
            report = json.loads(
                (root / "discovery" / "pretranslation_report.json").read_text()
            )
            self.assertEqual(report["status"], "blocked")

    def test_partial_context_is_non_blocking(self):
        context = _translation_context(gate_status="partial")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "discovery" / "workspace").mkdir(parents=True)
            with mock.patch(
                "pipeline.pretranslation_discovery.discover_project_assets",
                return_value={"fingerprint": "sha256:project", "file_count": 1},
            ), mock.patch(
                "pipeline.pretranslation_discovery.load_cached_project_discovery",
                return_value=(_project_discovery(status="partial"), ""),
            ), mock.patch(
                "pipeline.pretranslation_discovery.build_translation_function_inventory",
                return_value=_function_inventory(),
            ), mock.patch(
                "pipeline.pretranslation_discovery.fingerprint_translation_function_inventory",
                return_value="sha256:functions",
            ), mock.patch(
                "pipeline.pretranslation_discovery.load_cached_translation_context",
                return_value=(context, ""),
            ):
                result = discover_before_translation(
                    agent_factory=mock.Mock(),
                    data_manager=object(),
                    funcs_childs={},
                    project_kind="executable",
                    project_root=root,
                    source_root=root,
                    discovery_root=root / "discovery",
                    target_manifest={"target": "app"},
                    delivery_sources={"app"},
                )

            self.assertEqual(result.status, "partial")
            self.assertTrue(result.can_translate)


if __name__ == "__main__":
    unittest.main()
