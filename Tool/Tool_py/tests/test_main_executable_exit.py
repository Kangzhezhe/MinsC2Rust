import importlib
import configparser
import copy
import inspect
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))


main_module = importlib.import_module("main")


def test_explicit_project_root_keeps_public_assets_above_source_root(tmp_path):
    project_root = tmp_path / "case"
    source_root = project_root / "test_case"
    source_root.mkdir(parents=True)
    (project_root / "test_vectors").mkdir()
    compile_commands = tmp_path / "compile_commands.json"
    compile_commands.write_text("[]\n", encoding="utf-8")
    config = configparser.ConfigParser()
    config["Paths"] = {
        "project_root": str(project_root),
        "src_dir": str(source_root),
    }

    resolved_project, resolved_source = main_module._resolve_project_root(
        config,
        str(compile_commands),
    )

    assert Path(resolved_project) == project_root.resolve()
    assert Path(resolved_source) == source_root.resolve()


def test_blackbox_repair_process_lifecycle_helpers_are_imported():
    assert callable(main_module._workspace_process_ids)
    assert callable(main_module._cleanup_new_workspace_processes)


def test_pretranslation_stage_is_called_before_function_iteration():
    source = inspect.getsource(main_module.main)

    assert source.index("pretranslation_result = _run_pretranslation_stage") < source.index(
        "for test_source_name, funcs_depth in ordered_sources"
    )


def test_pretranslation_uses_pipeline_verifier_for_dependency_api_probes():
    source = inspect.getsource(main_module._run_pretranslation_stage)

    assert "dependency_verifier=pipeline.verifier" in source


def test_main_reuses_pretranslation_project_discovery_for_blackbox():
    source = inspect.getsource(main_module.main)

    assert "project_discovery = pretranslation_result.project_discovery" in source
    assert "discovery_root=pretranslation_discovery_root" in source
    assert "discover_project_with_cc_mini(" not in source


def test_module_integration_runs_after_plan_lock_and_before_project_blackbox():
    source = inspect.getsource(main_module.main)

    lock = source.index("_write_acceptance_plan_files(blackbox_root, plan)")
    integration = source.index("_run_module_integration_stage(", lock)
    blackbox = source.index(
        "executable_blackbox_report = run_acceptance_plan(plan, blackbox_root=blackbox_root)",
        integration,
    )

    assert lock < integration < blackbox


def test_module_integration_prompt_keeps_the_locked_contract_authoritative():
    task = main_module._build_module_integration_task(
        {
            "id": "group-1",
            "source": "core",
            "members": ["fnref:core#run", "fnref:core#dispatch"],
            "entry_points": ["fnref:core#run"],
            "dependencies": ["fnref:io#read"],
            "invariants": ["state transitions remain ordered"],
            "case_names": ["integration_case"],
        },
        {"status": "fail", "message": "observable output differs"},
        selected_cases=[{"name": "integration_case", "covers": ["core_path"]}],
    )

    assert "跨函数" in task
    assert "ValidateModuleIntegration" in task
    assert "acceptance_plan.lock.json" in task
    assert "不得修改" in task
    assert "不要执行任何 git 命令" in task
    assert "c_evidence" in task
    assert "tests/" in task
    assert "fail/incomplete" in task


def test_module_integration_prompt_allows_repair_to_maintain_discovery_tests():
    task = main_module._build_module_integration_task(
        {
            "id": "library-project",
            "source": "project",
            "members": ["fnref:lib#convert"],
            "entry_points": [],
            "dependencies": [],
            "invariants": [],
            "case_names": [],
        },
        {"status": "fail", "code": "no_integration_tests"},
        selected_cases=[],
        discovery_test_points=[
            {"id": "convert", "description": "converts one public API input"},
        ],
        discovery_cases=[
            {
                "command_id": "api_probe",
                "test_point_ids": ["convert"],
                "assertions": [{"expected": 7, "actual": 7}],
            }
        ],
        rust_workspace_surface={
            "rust_source_files": ["src/c_lib.rs", "src/lib.rs"],
            "src/lib.rs": "pub mod c_lib;\n",
        },
    )

    assert "原 C 上验证" in task
    assert "可以创建、修改或删除" in task
    assert "不要求每个 test point 固定对应" in task
    assert "最终验收是这些语义目标" in task
    assert "Rust 测试不属于受保护的 generated oracle" in task
    assert "tests/" in task
    assert "original-C-verified cases" in task
    assert "pub mod c_lib" in task
    assert "不等于 Rust module 路径" in task


def test_module_integration_prompt_keeps_delivery_manifest_targets_protected():
    task = main_module._build_module_integration_task(
        {
            "id": "library-project",
            "source": "project",
            "members": ["fnref:lib#convert"],
            "entry_points": ["fnref:lib#convert"],
            "dependencies": [],
            "invariants": [],
            "case_names": [],
        },
        {"status": "fail", "code": "missing_delivery_symbols"},
        selected_cases=[],
        delivery_contract={
            "artifact_kind": "cdylib",
            "required_exports": [{"symbol": "convert"}],
        },
    )

    assert "不要修改 Cargo.toml 的 [package]/[lib]/target" in task
    assert "独立构建 cdylib" in task


def test_library_without_exported_tests_writes_not_applicable_integration_report():
    with tempfile.TemporaryDirectory() as tmp:
        output_dir = Path(tmp) / "Output"
        result = main_module._run_module_integration_stage(
            pipeline=object(),
            results={},
            all_error_funcs_content={},
            output_dir=str(output_dir),
            export_root=str(output_dir / "verify_project"),
            export_sources=[],
            project_kind="library",
            entry_source="",
            pretranslation_result=SimpleNamespace(
                function_inventory={
                    "modules": [
                        {"source": "core", "functions": ["fnref:core#run"]},
                    ],
                    "call_edges": [],
                },
                translation_context={"module_summaries": [], "key_functions": []},
            ),
            plan=None,
            exported_tests=False,
            checkpoint_hook=lambda: None,
            logger=None,
        )

        report_path = output_dir / "module_integration" / "integration_report.json"
        saved = json.loads(report_path.read_text(encoding="utf-8"))
        assert result["status"] == "not_applicable"
        assert saved["status"] == "not_applicable"
        assert saved["message"] == "library export has no translated test modules"


def test_library_with_verified_discovery_points_can_generate_editable_rust_tests():
    with tempfile.TemporaryDirectory() as tmp:
        output_dir = Path(tmp) / "Output"
        export_root = output_dir / "verify_project"
        (export_root / "src").mkdir(parents=True)
        (export_root / "Cargo.toml").write_text(
            "[package]\n"
            'name = "generated_discovery_test"\n'
            'version = "0.1.0"\n'
            'edition = "2021"\n'
            "\n[lib]\n"
            'path = "src/lib.rs"\n',
            encoding="utf-8",
        )
        (export_root / "src" / "lib.rs").write_text(
            "pub fn answer() -> i32 { 42 }\n",
            encoding="utf-8",
        )

        class RepairAgent:
            def register_tools(self, tools):
                self.tools = tools

            def run_task(self, task, *, acceptance_criteria):
                assert "原 C 上验证" in task
                assert acceptance_criteria
                tests_dir = export_root / "tests"
                tests_dir.mkdir()
                (tests_dir / "api_regression.rs").write_text(
                    "#[test]\n"
                    "fn public_api_matches_discovered_behavior() {\n"
                    "    assert_eq!(generated_discovery_test::answer(), 42);\n"
                    "}\n",
                    encoding="utf-8",
                )
                return {"success": True}

        class Fallback:
            def _materialize_c_evidence(self, _workspace):
                return None

            def stage_candidate_manifest_sections(self, _results, _sections):
                return None

        agent = RepairAgent()
        commit_calls = []

        def commit_archive_revision(*_args, **kwargs):
            commit_calls.append(kwargs)
            return SimpleNamespace(ok=True, message="committed")

        pipeline = SimpleNamespace(
            cc_mini_fallback=Fallback(),
            _get_cc_mini_agent_instance=lambda _workspace: agent,
            commit_archive_revision=commit_archive_revision,
            _refresh_retirement_statuses=lambda *_args, **_kwargs: None,
        )
        checkpoint_calls = []
        discovery = {
            "test_points": [
                {
                    "id": "public_api",
                    "priority": "required",
                    "description": "the public API returns the discovered value",
                },
            ],
            "verification_results": [
                {
                    "id": "c_api_probe",
                    "ok": True,
                    "verified_test_point_ids": ["public_api"],
                },
            ],
        }

        with mock.patch.object(
            main_module,
            "_backfill_verify_project_sources",
            return_value=(True, "ok", [], ["core::answer"], []),
        ):
            result = main_module._run_module_integration_stage(
                pipeline=pipeline,
                results={},
                all_error_funcs_content={},
                output_dir=str(output_dir),
                export_root=str(export_root),
                export_sources=[],
                project_kind="library",
                entry_source="",
                pretranslation_result=SimpleNamespace(
                    function_inventory={
                        "modules": [
                            {"source": "core", "functions": ["fnref:core#answer"]},
                        ],
                        "call_edges": [],
                    },
                    translation_context={"module_summaries": [], "key_functions": []},
                    project_discovery=discovery,
                ),
                plan=None,
                exported_tests=False,
                checkpoint_hook=lambda: checkpoint_calls.append(True),
                logger=SimpleNamespace(info=lambda _message: None),
            )

        assert result["status"] == "pass"
        assert result["generated_discovery_tests"] is True
        assert result["discovery_test_point_ids"] == ["public_api"]
        assert result["groups"][0]["agent"]["ran"] is True
        assert (export_root / "tests" / "api_regression.rs").is_file()
        assert checkpoint_calls == [True]
        assert commit_calls[0]["allow_function_identity_deletions"] is True


def test_library_host_acceptance_does_not_require_generated_rust_tests():
    with tempfile.TemporaryDirectory() as tmp:
        output_dir = Path(tmp) / "Output"
        export_root = output_dir / "verify_project"
        (export_root / "src").mkdir(parents=True)
        (export_root / "Cargo.toml").write_text(
            "[package]\n"
            'name = "host_validated_library"\n'
            'version = "0.1.0"\n'
            'edition = "2021"\n'
            "\n[lib]\n"
            'path = "src/lib.rs"\n',
            encoding="utf-8",
        )
        (export_root / "src/lib.rs").write_text(
            "pub fn answer() -> i32 { 42 }\n",
            encoding="utf-8",
        )
        discovery = {
            "test_points": [],
            "verification_results": [],
            "acceptance_evidence": {
                "schema_version": 1,
                "source": "upstream",
                "project_kind": "library",
                "validation": {
                    "argv": [
                        sys.executable,
                        "-c",
                        "import sys; sys.exit(0)",
                    ],
                    "timeout_seconds": 30,
                },
                "cases": [
                    {
                        "id": "answer",
                        "disposition": "required",
                        "evidence": ["tests/answer.json"],
                        "input": {"lib_state_in": {"value": 42}},
                        "expected": {"lib_state_out": {"returns": 42}},
                    }
                ],
            },
        }

        result = main_module._run_module_integration_stage(
            pipeline=SimpleNamespace(retired_functions={}),
            results={},
            all_error_funcs_content={},
            output_dir=str(output_dir),
            export_root=str(export_root),
            export_sources=[],
            project_kind="library",
            entry_source="",
            pretranslation_result=SimpleNamespace(
                function_inventory={
                    "modules": [
                        {"source": "core", "functions": ["fnref:core#answer"]},
                    ],
                    "call_edges": [],
                },
                translation_context={"module_summaries": [], "key_functions": []},
                project_discovery=discovery,
            ),
            plan=None,
            exported_tests=False,
            checkpoint_hook=lambda: None,
            logger=SimpleNamespace(info=lambda _message: None),
        )

        assert result["status"] == "pass"
        assert result["host_acceptance_validation"] is True
        assert result["generated_discovery_tests"] is False
        assert not (export_root / "tests").exists()


def test_pretranslation_discovery_is_stored_outside_blackbox_for_all_projects():
    source = inspect.getsource(main_module.main)

    assert 'pretranslation_discovery_root = os.path.join(output_dir, "discovery")' in source
    assert 'os.path.join(blackbox_root, "discovery")' not in source


def test_discovery_only_mode_exits_after_pretranslation_before_function_loop():
    source = inspect.getsource(main_module.main)

    stage = source.index("pretranslation_result = _run_pretranslation_stage")
    discovery_only = source.index("if pretranslation_discovery_only:")
    function_loop = source.index("for test_source_name, funcs_depth in ordered_sources")
    assert stage < discovery_only < function_loop


def test_excluding_test_driver_keeps_uncovered_source_translation_target():
    excluded_sources = {"hello", "test-c4"}

    assert main_module.should_exclude_translation_target("test-c4", excluded_sources)
    assert not main_module.should_exclude_translation_target("test-uncovered_c4", excluded_sources)


def test_excluding_source_also_excludes_its_uncovered_translation_target():
    assert main_module.should_exclude_translation_target("test-uncovered_c4", {"c4"})


def test_synthetic_uncovered_test_scaffolding_does_not_count_as_exported_tests():
    assert not main_module.should_count_exported_tests(
        has_original_test_dir=False,
        export_succeeded=True,
    )
    assert main_module.should_count_exported_tests(
        has_original_test_dir=True,
        export_succeeded=True,
    )


def test_library_run_does_not_require_blackbox_report():
    assert main_module._executable_blackbox_exit_ok("library", None)


def test_executable_run_requires_blackbox_report():
    assert not main_module._executable_blackbox_exit_ok("executable", None)


def test_executable_run_requires_passing_blackbox_report():
    assert main_module._executable_blackbox_exit_ok("executable", {"status": "pass"})
    assert not main_module._executable_blackbox_exit_ok("executable", {"status": "fail"})
    assert not main_module._executable_blackbox_exit_ok("executable", {"status": "incomplete"})


def test_delivery_audit_failure_warns_without_overriding_passing_blackbox():
    report = {
        "status": "pass",
        "semantic_status": "pass",
        "message": "all cases passed",
    }
    audit = {
        "status": "fail",
        "message": "delivery audit found 2 violation(s)",
        "violations": [
            {"kind": "unsafe_block", "path": "src/main.rs", "line": 4},
            {"kind": "native_link", "path": "Cargo.toml", "line": 0},
        ],
    }

    main_module._apply_delivery_audit_to_blackbox_report(report, audit)

    assert report["status"] == "pass"
    assert report["semantic_status"] == "pass"
    assert "finalization_status" not in report
    assert report["delivery_audit"]["status"] == "fail"
    assert "unsafe_block" in " ".join(report["warnings"])


def test_delivery_audit_merge_removes_legacy_audit_owned_failure():
    audit = {
        "status": "fail",
        "message": "delivery audit found 1 violation(s)",
        "violations": [],
    }
    report = {
        "status": "fail",
        "semantic_status": "pass",
        "finalization_status": "fail",
        "message": "delivery audit found 1 violation(s)",
    }

    main_module._apply_delivery_audit_to_blackbox_report(report, audit)

    assert report["status"] == "pass"
    assert report["finalization_status"] == "pass"
    assert report["message"] == ""
    assert report["warnings"] == ["delivery audit found 1 violation(s)"]


def test_delivery_audit_merge_does_not_change_semantic_failure():
    report = {
        "status": "fail",
        "semantic_status": "fail",
        "finalization_status": "fail",
        "message": "runtime output mismatch",
    }
    audit = {
        "status": "fail",
        "message": "delivery diagnostics incomplete",
        "violations": [],
    }

    main_module._apply_delivery_audit_to_blackbox_report(report, audit)

    assert report["status"] == "fail"
    assert report["semantic_status"] == "fail"
    assert report["message"] == "runtime output mismatch"
    assert report["warnings"] == ["delivery diagnostics incomplete"]


def test_only_executable_failures_trigger_rust_repair():
    assert not main_module._blackbox_report_needs_rust_repair({"status": "pass", "semantic_status": "pass"})
    assert not main_module._blackbox_report_needs_rust_repair(
        {"status": "incomplete", "semantic_status": "incomplete", "message": "oracle trust level is T1"}
    )
    assert not main_module._blackbox_report_needs_rust_repair(
        {
            "status": "incomplete",
            "semantic_status": "incomplete",
            "cases": [
                {
                    "status": "incomplete",
                    "pass_evaluation": {
                        "mismatches": ["report_missing"],
                        "script_result": {"stderr": "oracle crashed"},
                    },
                }
            ],
        }
    )
    assert main_module._blackbox_report_needs_rust_repair(
        {
            "status": "incomplete",
            "semantic_status": "incomplete",
            "cases": [
                {
                    "status": "incomplete",
                    "pass_evaluation": {
                        "mismatches": ["report_missing"],
                        "script_result": {
                            "stderr": (
                                "subprocess.TimeoutExpired: Command "
                                "'/tmp/rust-invocation-contract.py' timed out after 10 seconds"
                            )
                        },
                    },
                }
            ],
        }
    )
    assert main_module._blackbox_report_needs_rust_repair(
        {"status": "fail", "semantic_status": "fail", "message": "stdout mismatch"}
    )
    assert main_module._blackbox_report_needs_rust_repair(
        {"status": "fail", "semantic_status": "not_run", "message": "rust build failed"}
    )


def test_blackbox_plan_attempt_limits_are_independent_from_rust_repairs():
    schema_attempts, oracle_attempts = main_module._blackbox_plan_attempt_limits(
        {
            "blackbox_plan_schema_max_attempts": "4",
            "blackbox_oracle_repair_max_attempts": "5",
            "blackbox_repair_max_attempts": "9",
        }
    )

    assert schema_attempts == 4
    assert oracle_attempts == 5


def test_blackbox_repair_task_requires_general_semantic_repair():
    plan = {
        "project_kind": "executable",
        "strategy": "existing_scripts",
        "cases": [
            {"name": "loop_case", "command": "bash tests/t0 {rust_binary}"},
            {"name": "boolean_case", "command": "bash tests/t1 {rust_binary}"},
        ],
    }
    report = {
        "status": "fail",
        "cases": [
            {"name": "loop_case", "status": "fail", "result": {"stdout": "", "stderr": "timeout"}},
            {"name": "boolean_case", "status": "fail", "result": {"stdout": "result: 1\n"}},
        ],
    }

    task = main_module._build_blackbox_repair_task(
        plan,
        report,
        plan_candidate_path="/tmp/blackbox-plan-candidate.json",
    )

    assert "语义" in task
    assert "所有失败 case" in task
    assert "不要只针对当前样例" in task
    assert "允许修复 plan" in task
    assert "/tmp/blackbox-plan-candidate.json" in task
    assert "case.args" in task
    assert "case.fixtures" in task
    assert "不得删除原有 case" in task
    assert "不使用 Git 作为版本基线" in task
    assert "不要执行任何 git 命令" in task
    assert "不要从父仓库、module_sources 或其他历史文件回退" in task
    assert "验收仍有 fail/incomplete 时，不得 finish 结束" in task
    assert "修复过程中应先自行运行相关 case、辅助测试或等价命令检查当前假设" in task
    assert "不要求每次修改后运行完整验收" in task
    assert "case_names" in task
    assert "省略 case_names" in task
    assert "最终验收仍以 locked acceptance plan 为准" in task
    assert "原始 C 源码" in task
    assert "仅允许在 verify_project/tests/ 下创建或修改 blackbox_repair_*.rs" in task
    assert "不得修改其他测试文件" in task
    assert "blackbox_repair_*.rs" in task
    assert "cargo test --test <name> -- --nocapture" in task
    assert "run_rust_debug_script" in task
    assert "整理为 blackbox_repair_*.rs 回归测试" in task
    assert "必要时可以增加合理的测试依赖或使用 proptest" in task
    assert "不得修改、替代或降低 acceptance_plan.lock.json 的验收标准" in task
    assert "临时测试必须通过或删除" in task
    assert "有价值且通过的测试可以保留为回归测试" in task
    assert "RestoreBlackboxRepairSnapshot" in task
    assert "不要从 module_sources 或 tmp/cargo_verify_* 猜测复制文件" in task
    assert "恢复后必须重新调用 ValidateBlackboxRepair" in task
    assert "不得删除或重命名 `source::main`" in task
    assert "RRRecord" in task
    assert "RRRecordBlackboxCase" not in task
    assert "expected_returncode" not in task
    assert "[RR 调试参考]" in task
    assert "崩溃/信号" in task
    assert "错误输出/返回值" in task
    assert "数据损坏" in task
    assert "变量进入作用域" in task
    assert "direction=reverse" in task
    assert "terminal" in task
    assert "重新创建 replay session" in task
    rr_guide = main_module.BLACKBOX_RR_REPAIR_GUIDE
    assert "ValidateBlackboxRepair" not in rr_guide
    assert "先排除" not in rr_guide
    assert "仅用于" not in rr_guide
    assert "必须" not in rr_guide
    assert "优先" not in rr_guide


def test_backfill_failure_is_warning_after_semantic_pass():
    report = {
        "status": "incomplete",
        "semantic_status": "pass",
        "backfill": {
            "ok": False,
            "message": "blackbox backfill 删除了受保护函数身份: c4::main",
        },
        "finalization_status": "incomplete",
        "warnings": ["existing warning"],
    }

    main_module._normalize_blackbox_backfill_report_status(report)

    assert report["status"] == "pass"
    assert report["semantic_status"] == "pass"
    assert report["finalization_status"] == "incomplete"
    assert report["warnings"] == [
        "existing warning",
        (
            "blackbox semantic validation passed, but backfill was not finalized: "
            "blackbox backfill 删除了受保护函数身份: c4::main"
        ),
    ]


def test_roundtrip_failure_is_exposed_as_the_top_level_message():
    report = {
        "status": "fail",
        "semantic_status": "fail",
        "message": "",
        "backfill_roundtrip": {
            "ok": False,
            "message": "round-trip executable blackbox failed: status=fail",
            "report": {"status": "fail"},
        },
    }

    main_module._normalize_blackbox_backfill_report_status(report)

    assert report["message"] == "round-trip executable blackbox failed: status=fail"


def test_backfill_report_status_normalization_ignores_other_outcomes():
    semantic_failure = {
        "status": "incomplete",
        "semantic_status": "fail",
        "backfill": {"ok": False, "message": "backfill failed"},
    }
    successful_backfill = {
        "status": "pass",
        "semantic_status": "pass",
        "backfill": {"ok": True, "message": "backfilled"},
    }

    main_module._normalize_blackbox_backfill_report_status(semantic_failure)
    main_module._normalize_blackbox_backfill_report_status(successful_backfill)

    assert semantic_failure == {
        "status": "incomplete",
        "semantic_status": "fail",
        "backfill": {"ok": False, "message": "backfill failed"},
    }
    assert successful_backfill == {
        "status": "pass",
        "semantic_status": "pass",
        "backfill": {"ok": True, "message": "backfilled"},
    }


def test_blackbox_repair_task_keeps_complete_non_pass_cases_without_front_truncation():
    plan = {
        "project_kind": "executable",
        "strategy": "inline",
        "cases": [{"name": "late_failure", "command": "{rust_binary}"}],
    }
    tail_marker = "TARGET_TIMEOUT_TRACEBACK_END"
    report = {
        "status": "incomplete",
        "semantic_status": "incomplete",
        "message": "target timeout",
        "cases": [
            {
                "name": "passing_case",
                "status": "pass",
                "result": {"stdout": "PASS_CASE_PAYLOAD_SHOULD_BE_OMITTED"},
            },
            {
                "name": "late_failure",
                "status": "incomplete",
                "result": {"stderr": ("x" * 15_000) + tail_marker},
                "pass_evaluation": {
                    "mismatches": ["report_missing"],
                    "report_status": "missing",
                },
            },
        ],
    }

    task = main_module._build_blackbox_repair_task(plan, report)

    assert tail_marker in task
    assert "late_failure" in task
    assert "PASS_CASE_PAYLOAD_SHOULD_BE_OMITTED" not in task
    assert '"omitted_pass_case_count": 1' in task


def _repairable_blackbox_plan(root: Path):
    return {
        "schema_version": 1,
        "project_kind": "executable",
        "strategy": "inline",
        "status": "draft",
        "plan_analysis": {
            "oracle_suitability": [],
            "coverage_assessment": {
                "candidate_scripts_count": 0,
                "integration_coverage": "sufficient",
                "covered_functional_areas": ["expression parsing"],
                "missing_functional_areas": [],
                "supplemental_cases_added": ["parens"],
                "reason": "Deterministic expression result.",
            },
            "selected_strategy_reason": "Inline semantic check.",
        },
        "project_root": str(root),
        "source_root": str(root / "src"),
        "rust_project_root": str(root / "verify_project"),
        "rust_binary": {
            "build_command": "cargo build --quiet",
            "path": "target/debug/verify_project",
            "timeout_seconds": 300,
        },
        "oracle": {
            "kind": "agent_inferred",
            "trust_level": "T1_agent_inferred",
            "build_command": "",
            "binary_path": "",
            "timeout_seconds": 120,
        },
        "acceptance_policy": {"allow_weak_oracle_pass": True},
        "cases": [
            {
                "name": "parens",
                "kind": "command",
                "command": "{rust_binary} '(1+2)*3'",
                "cwd": "{work_dir}",
                "timeout_seconds": 30,
                "pass": {
                    "type": "stdout_contains_all",
                    "contains": ["result: 9"],
                    "expected_returncode": 0,
                },
            }
        ],
        "constraints": {
            "may_modify_original_benchmark": False,
            "may_modify_original_tests": False,
            "repair_may_modify_plan": True,
        },
    }


def test_blackbox_plan_repair_can_replace_shell_quoting_with_args():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "src").mkdir()
        (root / "verify_project").mkdir()
        current = _repairable_blackbox_plan(root)
        candidate = copy.deepcopy(current)
        candidate["cases"][0]["command"] = "{rust_binary}"
        candidate["cases"][0]["args"] = ["(1+2)*3"]

        repaired, error = main_module._materialize_blackbox_repair_plan(
            current,
            candidate,
            blackbox_root=str(root / "blackbox"),
        )

        assert error == ""
        assert repaired is not None
        assert repaired["cases"][0]["args"] == ["(1+2)*3"]
        assert repaired["constraints"]["repair_may_modify_plan"] is True
        assert repaired["project_root"] == str(root.resolve())


def test_blackbox_plan_repair_cannot_remove_cases_or_weaken_pass_rules():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "src").mkdir()
        (root / "verify_project").mkdir()
        current = _repairable_blackbox_plan(root)

        removed = copy.deepcopy(current)
        removed["cases"] = []
        repaired, error = main_module._materialize_blackbox_repair_plan(
            current,
            removed,
            blackbox_root=str(root / "blackbox"),
        )
        assert repaired is None
        assert "cannot remove existing cases" in error

        weakened = copy.deepcopy(current)
        weakened["cases"][0]["pass"] = {"type": "returncode", "expected": 0}
        repaired, error = main_module._materialize_blackbox_repair_plan(
            current,
            weakened,
            blackbox_root=str(root / "blackbox"),
        )
        assert repaired is None
        assert "cannot weaken pass rule" in error


def test_blackbox_plan_repair_reports_discovery_contract_conflict_without_raising():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "src").mkdir()
        (root / "verify_project").mkdir()
        current = _repairable_blackbox_plan(root)
        contract = {
            "transport": "x11",
            "client_input_before_first_output": False,
            "observed_sequence": ["target publishes EWMH properties"],
            "evidence": ["verified on the original C target"],
        }
        current["project_discovery"] = {
            "schema_version": 1,
            "status": "complete",
            "inventory_fingerprint": "sha256:test",
            "run_targets": [
                {
                    "id": "service",
                    "kind": "service",
                    "lifecycle": "long_running",
                    "argv": ["./program"],
                    "cwd": ".",
                    "interaction_contract": contract,
                }
            ],
            "test_points": [],
        }
        current["cases"][0]["run_target_id"] = "service"
        current["cases"][0]["interaction_contract"] = copy.deepcopy(contract)
        candidate = copy.deepcopy(current)
        candidate["cases"][0]["interaction_contract"]["observed_sequence"] = [
            "external fixture publishes EWMH properties"
        ]

        repaired, error = main_module._materialize_blackbox_repair_plan(
            current,
            candidate,
            blackbox_root=str(root / "blackbox"),
        )

        assert repaired is None
        assert "interaction_contract conflicts with discovery run target service" in error


def test_blackbox_plan_repair_must_replay_against_original_c_before_relocking():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        blackbox_root = root / "blackbox"
        workspace = blackbox_root / "discovery" / "workspace"
        workspace.mkdir(parents=True)
        (root / "src").mkdir()
        (root / "verify_project").mkdir()
        c_binary = workspace / "program"
        c_binary.write_text("#!/usr/bin/env bash\nprintf 'original\\n'\n", encoding="utf-8")
        c_binary.chmod(0o700)
        discovery = {
            "schema_version": 1,
            "status": "complete",
            "inventory_fingerprint": "sha256:test",
            "run_targets": [{"id": "main", "argv": ["./program"], "cwd": "."}],
            "test_points": [
                {
                    "id": "output",
                    "priority": "required",
                    "description": "program output",
                    "verified_on_c": True,
                }
            ],
        }
        current = _repairable_blackbox_plan(root)
        current["project_discovery"] = discovery
        current["plan_analysis"]["discovery_fingerprint"] = "sha256:test"
        current["plan_analysis"]["test_point_coverage"] = [
            {
                "test_point_id": "output",
                "status": "covered",
                "case_names": ["parens"],
                "rationale": "Checks the observed output.",
            }
        ]
        current["cases"][0] = {
            "name": "parens",
            "kind": "command",
            "command": "{rust_binary}",
            "args": [],
            "run_target_id": "main",
            "covers": ["output"],
            "cwd": "{work_dir}",
            "timeout_seconds": 30,
            "pass": {
                "type": "stdout_contains_all",
                "contains": ["invented"],
                "expected_returncode": 0,
            },
        }

        repaired, error = main_module._materialize_blackbox_repair_plan(
            current,
            copy.deepcopy(current),
            blackbox_root=str(blackbox_root),
        )

        assert repaired is None
        assert "repaired plan original C replay failed" in error
        assert "parens" in error


def test_blackbox_backfill_uses_repaired_module_as_complete_authority():
    with tempfile.TemporaryDirectory() as tmp:
        verify_root = Path(tmp) / "verify_project"
        src_dir = verify_root / "src"
        src_dir.mkdir(parents=True)
        repaired_text = "pub fn main() -> i32 { 0 }\n\npub fn obsolete() {}\n"
        (src_dir / "c_main.rs").write_text(repaired_text, encoding="utf-8")

        coordinator = mock.Mock()
        coordinator._normalize_stale_retirement_metadata.return_value = (repaired_text, [])
        coordinator._rebuild_bucket_from_module_text.side_effect = (
            lambda source_name, module_text: (
                {
                    "main": "pub fn main() -> i32 { 0 }\n",
                    "obsolete": "pub fn obsolete() {}\n",
                },
                "",
            )
        )
        coordinator._implicit_function_deletions.return_value = []
        coordinator._invalid_retirement_placeholders.return_value = []
        pipeline = mock.Mock(cc_mini_fallback=coordinator)
        results = {
            "main": {
                "main": "pub fn main() -> i32 { 1 }\n",
                "obsolete": "pub fn obsolete() {}\n",
            }
        }
        errors = {"main": {"main": "old failure"}}

        ok, message, sources, removed_functions, normalized_retirements = main_module._backfill_verify_project_sources(
            pipeline=pipeline,
            results=results,
            all_error_funcs_content=errors,
            verify_project_root=str(verify_root),
            entry_source="main",
        )

        assert ok, message
        assert sources == ["main"]
        assert removed_functions == []
        assert normalized_retirements == []
        assert results["main"] == {
            "main": "pub fn main() -> i32 { 0 }\n",
            "obsolete": "pub fn obsolete() {}\n",
        }
        assert "main" not in errors
        coordinator._rebuild_bucket_from_module_text.assert_called_once_with(
            "main",
            repaired_text,
        )
        coordinator.stage_candidate_module_sources.assert_called_once_with(
            results,
            {"main": repaired_text},
        )


def test_backfill_preserves_profile_and_dependencies(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/main.rs").write_text("pub fn main() {}\n")
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname="sample"\nversion="0.1.0"\n'
        '[dependencies]\naes="0.8"\n[profile.dev]\nopt-level=3\n'
    )
    coordinator = mock.Mock()
    coordinator._normalize_stale_retirement_metadata.side_effect = lambda text: (text, [])
    coordinator._rebuild_bucket_from_module_text.side_effect = lambda owner, text: ({"main": text}, "")
    coordinator._implicit_function_deletions.return_value = []
    coordinator._invalid_retirement_placeholders.return_value = []
    results = {"main": {"main": "pub fn main() {}"}}
    ok, message, *_ = main_module._backfill_verify_project_sources(
        pipeline=SimpleNamespace(cc_mini_fallback=coordinator), results=results,
        all_error_funcs_content={}, verify_project_root=str(tmp_path), entry_source="",
    )
    assert ok, message
    coordinator.stage_candidate_manifest_sections.assert_called_once_with(
        results, {"dependencies": {"aes": "0.8"}, "profile": {"dev": {"opt-level": 3}}},
    )


def test_module_backfill_resolves_reserved_lib_filename_and_persists_tests():
    with tempfile.TemporaryDirectory() as tmp:
        verify_root = Path(tmp) / "verify_project"
        src_dir = verify_root / "src"
        tests_dir = verify_root / "tests"
        src_dir.mkdir(parents=True)
        tests_dir.mkdir()
        repaired_lib = '#[no_mangle]\npub extern "C" fn convert() -> i32 { 0 }\n'
        repaired_test = "#[test]\nfn test_convert() { assert_eq!(1, 1); }\n"
        (src_dir / "c_lib.rs").write_text(repaired_lib, encoding="utf-8")
        (tests_dir / "test_uncovered_lib.rs").write_text(
            repaired_test,
            encoding="utf-8",
        )

        coordinator = mock.Mock()
        coordinator._normalize_stale_retirement_metadata.side_effect = (
            lambda text: (text, [])
        )
        coordinator._rebuild_bucket_from_module_text.side_effect = (
            lambda source_name, module_text: (
                {"convert": module_text}
                if source_name == "lib"
                else {"test_convert": module_text},
                "",
            )
        )
        coordinator._implicit_function_deletions.return_value = []
        coordinator._invalid_retirement_placeholders.return_value = []
        pipeline = mock.Mock(cc_mini_fallback=coordinator)
        results = {
            "lib": {"convert": "pub fn convert() -> i32 { 1 }\n"},
            "test-uncovered_lib": {"test_convert": "// empty test\n"},
        }

        ok, message, sources, _, _ = main_module._backfill_verify_project_sources(
            pipeline=pipeline,
            results=results,
            all_error_funcs_content={},
            verify_project_root=str(verify_root),
            entry_source="",
        )

        assert ok, message
        assert sources == ["lib", "test-uncovered_lib"]
        assert results["lib"]["convert"] == repaired_lib
        assert results["test-uncovered_lib"]["test_convert"] == repaired_test
        coordinator.stage_candidate_module_sources.assert_called_once_with(
            results,
            {
                "lib": repaired_lib,
                "test-uncovered_lib": repaired_test,
            },
        )


def test_module_backfill_persists_new_agent_regression_test():
    with tempfile.TemporaryDirectory() as tmp:
        verify_root = Path(tmp) / "verify_project"
        (verify_root / "src").mkdir(parents=True)
        tests_dir = verify_root / "tests"
        tests_dir.mkdir()
        repaired_test = "#[test]\nfn regression() { assert!(true); }\n"
        (tests_dir / "agent_regression.rs").write_text(
            repaired_test,
            encoding="utf-8",
        )

        coordinator = mock.Mock()
        coordinator._normalize_stale_retirement_metadata.return_value = (
            repaired_test,
            [],
        )
        coordinator._rebuild_bucket_from_module_text.return_value = (
            {"regression": repaired_test},
            "",
        )
        coordinator._implicit_function_deletions.return_value = []
        coordinator._invalid_retirement_placeholders.return_value = []
        pipeline = mock.Mock(cc_mini_fallback=coordinator)
        results = {"lib": {"convert": "pub fn convert() {}\n"}}

        ok, message, sources, _, _ = main_module._backfill_verify_project_sources(
            pipeline=pipeline,
            results=results,
            all_error_funcs_content={},
            verify_project_root=str(verify_root),
            entry_source="",
        )

        assert ok, message
        assert sources == ["tests/agent_regression"]
        assert results["tests/agent_regression"]["regression"] == repaired_test


def test_library_module_integration_exit_requires_pass_or_not_applicable():
    assert main_module._module_integration_exit_ok(
        "library", {"status": "pass"}
    )
    assert main_module._module_integration_exit_ok(
        "library", {"status": "not_applicable"}
    )
    assert not main_module._module_integration_exit_ok(
        "library", {"status": "incomplete"}
    )
    assert not main_module._module_integration_exit_ok("library", None)
    assert main_module._module_integration_exit_ok(
        "executable", {"status": "incomplete"}
    )


def test_blackbox_backfill_accepts_removed_function_identity_for_roundtrip():
    with tempfile.TemporaryDirectory() as tmp:
        verify_root = Path(tmp) / "verify_project"
        src_dir = verify_root / "src"
        src_dir.mkdir(parents=True)
        repaired_text = "pub fn main() -> i32 { 0 }\n"
        (src_dir / "c_main.rs").write_text(repaired_text, encoding="utf-8")

        coordinator = mock.Mock()
        coordinator._normalize_stale_retirement_metadata.return_value = (repaired_text, [])
        coordinator._rebuild_bucket_from_module_text.return_value = (
            {"main": repaired_text},
            "",
        )
        coordinator._implicit_function_deletions.return_value = ["main::obsolete"]
        coordinator._invalid_retirement_placeholders.return_value = []
        pipeline = mock.Mock(cc_mini_fallback=coordinator)
        results = {
            "main": {
                "main": "pub fn main() -> i32 { 1 }\n",
                "obsolete": "pub fn obsolete() {}\n",
            }
        }

        ok, message, sources, removed_functions, normalized_retirements = (
            main_module._backfill_verify_project_sources(
                pipeline=pipeline,
                results=results,
                all_error_funcs_content={},
                verify_project_root=str(verify_root),
                entry_source="main",
            )
        )

        assert ok, message
        assert sources == ["main"]
        assert removed_functions == ["main::obsolete"]
        assert normalized_retirements == []
        assert "obsolete" not in results["main"]
        assert "subject to clean roundtrip" in message
        coordinator.stage_candidate_module_sources.assert_called_once_with(
            results,
            {"main": repaired_text},
        )


def test_blackbox_backfill_still_rejects_removed_entrypoint_identity():
    with tempfile.TemporaryDirectory() as tmp:
        verify_root = Path(tmp) / "verify_project"
        src_dir = verify_root / "src"
        src_dir.mkdir(parents=True)
        (src_dir / "c_main.rs").write_text(
            "pub fn replacement() -> i32 { 0 }\n",
            encoding="utf-8",
        )

        coordinator = mock.Mock()
        coordinator._normalize_stale_retirement_metadata.return_value = (
            "pub fn replacement() -> i32 { 0 }\n",
            [],
        )
        coordinator._rebuild_bucket_from_module_text.return_value = (
            {"replacement": "pub fn replacement() -> i32 { 0 }\n"},
            "",
        )
        coordinator._implicit_function_deletions.return_value = ["main::main"]
        pipeline = mock.Mock(cc_mini_fallback=coordinator)
        results = {"main": {"main": "pub fn main() -> i32 { 0 }\n"}}

        ok, message, sources, removed_functions, normalized_retirements = (
            main_module._backfill_verify_project_sources(
                pipeline=pipeline,
                results=results,
                all_error_funcs_content={},
                verify_project_root=str(verify_root),
                entry_source="main",
            )
        )

        assert not ok
        assert "受保护函数身份" in message
        assert sources == []
        assert removed_functions == ["main::main"]
        assert normalized_retirements == []
        assert "main" in results["main"]
        coordinator.stage_candidate_module_sources.assert_not_called()


def test_blackbox_backfill_still_rejects_removed_test_identity():
    with tempfile.TemporaryDirectory() as tmp:
        verify_root = Path(tmp) / "verify_project"
        src_dir = verify_root / "src"
        src_dir.mkdir(parents=True)
        repaired_text = "pub fn main() -> i32 { 0 }\n"
        (src_dir / "c_main.rs").write_text(repaired_text, encoding="utf-8")

        coordinator = mock.Mock()
        coordinator._normalize_stale_retirement_metadata.return_value = (repaired_text, [])
        coordinator._rebuild_bucket_from_module_text.return_value = (
            {"main": repaired_text},
            "",
        )
        coordinator._implicit_function_deletions.return_value = ["main::test_behavior"]
        pipeline = mock.Mock(cc_mini_fallback=coordinator)
        results = {
            "main": {
                "main": "pub fn main() -> i32 { 0 }\n",
                "test_behavior": "#[test]\npub fn test_behavior() {}\n",
            }
        }

        ok, message, _, _, normalized_retirements = main_module._backfill_verify_project_sources(
            pipeline=pipeline,
            results=results,
            all_error_funcs_content={},
            verify_project_root=str(verify_root),
            entry_source="main",
        )

        assert not ok
        assert "main::test_behavior" in message
        assert "test_behavior" in results["main"]
        assert normalized_retirements == []


def test_blackbox_backfill_normalizes_stale_retirement_metadata():
    with tempfile.TemporaryDirectory() as tmp:
        verify_root = Path(tmp) / "verify_project"
        src_dir = verify_root / "src"
        src_dir.mkdir(parents=True)
        repaired_text = (
            "/// [translation-retired]\n"
            "/// Reason: old\n"
            "/// Caller action: old\n"
            "pub fn main() -> i32 { 0 }\n"
        )
        (src_dir / "c_main.rs").write_text(repaired_text, encoding="utf-8")

        coordinator = mock.Mock()
        coordinator._normalize_stale_retirement_metadata.return_value = (
            "pub fn main() -> i32 { 0 }\n",
            ["main"],
        )
        coordinator._rebuild_bucket_from_module_text.return_value = (
            {"main": "pub fn main() -> i32 { 0 }\n"},
            "",
        )
        coordinator._implicit_function_deletions.return_value = []
        coordinator._invalid_retirement_placeholders.return_value = []
        pipeline = mock.Mock(cc_mini_fallback=coordinator)
        results = {"main": {"main": "pub fn main() -> i32 { 1 }\n"}}

        ok, message, _, _, normalized_retirements = (
            main_module._backfill_verify_project_sources(
                pipeline=pipeline,
                results=results,
                all_error_funcs_content={},
                verify_project_root=str(verify_root),
                entry_source="main",
            )
        )

        assert ok, message
        assert normalized_retirements == ["main::main"]
        assert "normalized 1 stale retirement annotations" in message
        coordinator.stage_candidate_module_sources.assert_called_once_with(
            results,
            {"main": "pub fn main() -> i32 { 0 }\n"},
        )


def test_write_acceptance_plan_files_persists_canonical_strategy():
    with tempfile.TemporaryDirectory() as tmp:
        plan = {
            "project_kind": "executable",
            "strategy": "custom_command",
            "rust_project_root": str(Path(tmp) / "verify_project"),
            "rust_binary": {"build_command": "true", "path": "/bin/true"},
            "cases": [],
        }

        with mock.patch.object(main_module.os, "replace", wraps=main_module.os.replace) as replace:
            plan_path, lock_path = main_module._write_acceptance_plan_files(tmp, plan)

        saved_plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
        saved_lock = json.loads(Path(lock_path).read_text(encoding="utf-8"))
        assert saved_plan["strategy"] == "inline"
        assert saved_lock["strategy"] == "inline"
        assert replace.call_count == 2
        assert not list(Path(tmp).glob(".*.tmp"))


def test_prepare_blackbox_plan_workspace_removes_stale_generated_artifacts():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        stale_files = [
            "acceptance_plan.json",
            "acceptance_plan.lock.json",
            "plan.json",
            "blackbox_report.json",
            "blackbox_report.md",
        ]
        for name in stale_files:
            (root / name).write_text("stale", encoding="utf-8")
        stale_dirs = (
            "discovery",
            "work",
            "roundtrip",
            "roundtrip_verify_project",
            "generated_oracles",
            "plan_attempts",
            "repair_attempts",
            "repair_snapshots",
            "repair_validation",
            "repair_diagnostics",
        )
        for name in stale_dirs:
            directory = root / name
            directory.mkdir()
            (directory / "old.txt").write_text("stale", encoding="utf-8")
        keep = root / "manual_note.txt"
        keep.write_text("keep", encoding="utf-8")

        main_module._prepare_blackbox_plan_workspace(str(root))

        for name in stale_files:
            assert not (root / name).exists()
        for name in stale_dirs:
            assert not (root / name).exists()
        assert keep.read_text(encoding="utf-8") == "keep"


class _RoundtripPipeline:
    def __init__(self, ok=True):
        self.ok = ok
        self.calls = []

    def export_archive_to_executable_project(self, **kwargs):
        self.calls.append(kwargs)
        return self.ok, "exported" if self.ok else "export failed"


def test_backfilled_executable_blackbox_roundtrip_exports_archive_and_runs_locked_plan():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        blackbox_root = root / "blackbox"
        old_project = root / "old_verify_project"
        old_project.mkdir()
        pipeline = _RoundtripPipeline()
        plan = {
            "project_kind": "executable",
            "strategy": "existing_scripts",
            "rust_project_root": str(old_project),
            "rust_binary": {
                "build_command": "cargo build --quiet",
                "path": str(old_project / "target/debug/verify_project"),
            },
            "cases": [],
        }

        with mock.patch.object(
            main_module,
            "run_acceptance_plan",
            return_value={"status": "pass", "semantic_status": "pass"},
        ) as run_plan:
            ok, msg, report = main_module._verify_backfilled_executable_blackbox_roundtrip(
                pipeline=pipeline,
                archive={"main": {"main": "pub fn main() -> i32 { 0 }\n"}},
                include_files=["main"],
                blackbox_root=str(blackbox_root),
                locked_plan=plan,
                entry_source="main",
                main_signature={"style": "returns_i32"},
            )

        assert ok
        assert "passed" in msg
        assert report["status"] == "pass"
        assert len(pipeline.calls) == 1
        roundtrip_root = blackbox_root / "roundtrip_verify_project"
        assert pipeline.calls[0]["output_project_path"] == str(roundtrip_root)
        assert pipeline.calls[0]["main_signature"] == {"style": "no_args_i32"}
        roundtrip_plan = run_plan.call_args.args[0]
        assert roundtrip_plan["rust_project_root"] == str(roundtrip_root)
        assert roundtrip_plan["rust_binary"]["path"] == str(roundtrip_root / "target/debug/verify_project")
        assert run_plan.call_args.kwargs["blackbox_root"] == str(blackbox_root / "roundtrip")


def test_backfilled_roundtrip_materializes_locked_generated_oracle_assets():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        blackbox_root = root / "blackbox"
        generated = blackbox_root / "generated_oracles"
        old_project = root / "old_verify_project"
        generated.mkdir(parents=True)
        old_project.mkdir()
        harness = generated / "harness.py"
        harness.write_text("print('oracle')\n", encoding="utf-8")
        plan = {
            "project_kind": "executable",
            "strategy": "inline",
            "rust_project_root": str(old_project),
            "rust_binary": {
                "build_command": "cargo build --quiet",
                "path": str(old_project / "target/debug/verify_project"),
            },
            "cases": [
                {
                    "name": "harness",
                    "command": "python3",
                    "args": ["{blackbox_root}/generated_oracles/harness.py"],
                }
            ],
        }
        main_module._write_acceptance_plan_files(str(blackbox_root), plan)
        pipeline = _RoundtripPipeline()

        with mock.patch.object(
            main_module,
            "run_acceptance_plan",
            return_value={"status": "pass", "semantic_status": "pass"},
        ):
            ok, msg, _ = main_module._verify_backfilled_executable_blackbox_roundtrip(
                pipeline=pipeline,
                archive={"main": {"main": "pub fn main() -> i32 { 0 }\n"}},
                include_files=["main"],
                blackbox_root=str(blackbox_root),
                locked_plan=plan,
                entry_source="main",
                main_signature={"style": "returns_i32"},
            )

        assert ok, msg
        copied = blackbox_root / "roundtrip" / "generated_oracles" / "harness.py"
        assert copied.read_bytes() == harness.read_bytes()
        assert copied.stat().st_mode & 0o777 == harness.stat().st_mode & 0o777


def test_backfilled_roundtrip_reinfers_main_signature_after_repair():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        pipeline = _RoundtripPipeline()
        archive = {
            "raytrace": {
                "main": "pub fn main() -> Result<(), String> { Ok(()) }\n"
            }
        }
        plan = {
            "project_kind": "executable",
            "strategy": "inline",
            "rust_project_root": str(root / "old"),
            "rust_binary": {
                "build_command": "true",
                "path": str(root / "old/target/debug/verify_project"),
            },
            "cases": [],
        }

        with mock.patch.object(
            main_module,
            "run_acceptance_plan",
            return_value={"status": "pass", "semantic_status": "pass"},
        ):
            ok, _, _ = main_module._verify_backfilled_executable_blackbox_roundtrip(
                pipeline=pipeline,
                archive=archive,
                include_files=["raytrace"],
                blackbox_root=str(root / "blackbox"),
                locked_plan=plan,
                entry_source="raytrace",
                main_signature={"style": "no_args_i32"},
            )

        assert ok
        assert pipeline.calls[0]["main_signature"] == {"style": "no_args_result"}


def test_backfilled_roundtrip_uses_verified_custom_wrapper_without_signature_guessing():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        pipeline = _RoundtripPipeline()
        archive = {
            "c4": {
                "main": "pub fn main(state: &mut State) -> i64 { 0 }\n"
            }
        }
        wrapper = """fn main() {
    let mut state = verify_project::c4::State::default();
    let code = verify_project::c4::main(&mut state);
    std::process::exit(code as i32);
}
"""
        plan = {
            "project_kind": "executable",
            "strategy": "inline",
            "rust_project_root": str(root / "old"),
            "rust_binary": {
                "build_command": "true",
                "path": str(root / "old/target/debug/verify_project"),
            },
            "cases": [],
        }

        with mock.patch.object(
            main_module,
            "run_acceptance_plan",
            return_value={"status": "pass", "semantic_status": "pass"},
        ):
            ok, _, _ = main_module._verify_backfilled_executable_blackbox_roundtrip(
                pipeline=pipeline,
                archive=archive,
                include_files=["c4"],
                blackbox_root=str(root / "blackbox"),
                locked_plan=plan,
                entry_source="c4",
                main_signature={"style": "argv_ref_i32"},
                binary_wrapper_source=wrapper,
            )

        assert ok
        assert pipeline.calls[0]["binary_wrapper_source"] == wrapper
        assert pipeline.calls[0]["main_signature"] == {"style": "argv_ref_i32"}


def test_executable_entrypoint_contract_only_restores_matching_archive():
    archive = {"c4": {"main": "pub fn main(state: &mut State) -> i64 { 0 }\n"}}
    wrapper = "fn main() {}\n"
    contract = main_module._build_executable_entrypoint_contract(
        archive=archive,
        entry_source="c4",
        wrapper_source=wrapper,
    )

    assert main_module._matching_executable_wrapper(
        contract,
        archive=archive,
        entry_source="c4",
    ) == wrapper

    changed = copy.deepcopy(archive)
    changed["c4"]["main"] = "pub fn main(state: &mut State) -> i64 { 1 }\n"
    assert main_module._matching_executable_wrapper(
        contract,
        archive=changed,
        entry_source="c4",
    ) == ""


def test_backfilled_executable_blackbox_roundtrip_fails_on_reexport_failure():
    with tempfile.TemporaryDirectory() as tmp:
        pipeline = _RoundtripPipeline(ok=False)

        ok, msg, report = main_module._verify_backfilled_executable_blackbox_roundtrip(
            pipeline=pipeline,
            archive={"main": {"main": "pub fn main() -> i32 { 0 }\n"}},
            include_files=["main"],
            blackbox_root=str(Path(tmp) / "blackbox"),
            locked_plan={
                "project_kind": "executable",
                "rust_project_root": "/old",
                "rust_binary": {"build_command": "cargo build --quiet", "path": "target/debug/verify_project"},
            },
            entry_source="main",
            main_signature={"style": "returns_i32"},
        )

    assert not ok
    assert "export failed" in msg
    assert report["status"] == "incomplete"


def test_revision_commit_result_does_not_overwrite_passed_roundtrip():
    report = {
        "backfill_roundtrip": {
            "ok": True,
            "message": "round-trip executable blackbox passed",
            "report": {"status": "pass"},
        }
    }

    ok, message = main_module._record_blackbox_revision_commit(
        report,
        type(
            "CommitResult",
            (),
            {"ok": False, "message": "implicit AST item deletion", "revision": None},
        )(),
    )

    assert not ok
    assert message == "implicit AST item deletion"
    assert report["backfill_roundtrip"]["ok"] is True
    assert report["revision_commit"] == {
        "ok": False,
        "message": "implicit AST item deletion",
    }
