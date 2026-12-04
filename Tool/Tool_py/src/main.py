import atexit
import asyncio
import copy
import hashlib
import json
import os
import random
import re
import shutil
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), os.path.pardir)))

from cargo_verifier import CargoVerifier
from clang_callgraph import clang_callgraph
from data_manager import DataManager
from logger import logger_init
from merge_c_h import get_last_source_id_map, process_files
from metrics import (
    calculate_compile_pass_rates,
    calculate_retry_pass_rates,
    configure_metric_excluded_functions,
)
from models.llm_model import generate_response
from pipeline.checkpoint import load_checkpoint, save_checkpoint
from pipeline.acceptance_evidence import (
    AcceptanceEvidenceError,
    load_acceptance_evidence,
)
from pipeline.compile_targets import prepare_compile_target
from pipeline.executable_acceptance import (
    BlackboxRepairSnapshotStore,
    _promote_original_c_replay_trust,
    _replay_generated_plan_against_discovered_c,
    generate_plan_with_cc_mini,
    materialize_host_acceptance_plan,
    materialize_generated_plan,
    register_blackbox_repair_validation_tool,
)
from pipeline.cargo_manifest_policy import CargoManifestPolicy
from pipeline.executable_blackbox import (
    case_has_target_timeout_evidence,
    materialize_generated_oracle_assets,
    normalize_acceptance_plan,
    run_acceptance_plan,
    snapshot_generated_oracle_assets,
    validate_acceptance_plan,
    write_blackbox_report,
)
from pipeline.executable_export import (
    find_main_entry_source,
    select_export_sources,
)
from pipeline.function_identity import canonical_rust_identifier
from pipeline.function_retirement import NON_RETIRABLE_FUNCTION_NAMES
from pipeline.project_discovery import (
    _cleanup_new_workspace_processes,
    _workspace_process_ids,
    discover_candidate_test_assets,
    infer_project_root,
)
from pipeline.pretranslation_discovery import (
    PretranslationDiscoveryResult,
    discover_before_translation,
    finalize_pretranslation_dependencies,
)
from pipeline.module_integration import (
    ModuleIntegrationValidationTool,
    bind_integration_cases,
    build_integration_groups,
    materialize_discovery_evidence,
    verified_discovery_cases,
    verified_discovery_test_points,
    write_integration_report,
)
from pipeline.delivery_audit import audit_rust_delivery
from pipeline.rr import BLACKBOX_RR_REPAIR_GUIDE, register_blackbox_rr_tools
from pipeline.rust_project_export import infer_rust_main_signature
from pipeline.rust_module_names import (
    RustModuleNameRegistry,
    rust_module_source_filename,
)
from pipeline.run_report import generate_translation_report
from pipeline.translation_pipeline import (
    TranslationPipeline,
    _apply_pipeline_stats,
    _current_pipeline_stats,
)
from pipeline.translation_context import apply_delivery_contract
from pipeline.stats import set_error_count
from parse_config import read_config, setup_project_directories


def active_error_count(all_error_funcs_content) -> int:
    return sum(
        len(funcs)
        for funcs in (all_error_funcs_content or {}).values()
        if isinstance(funcs, dict)
    )


def should_exclude_translation_target(source_name: str, excluded_sources: Set[str]) -> bool:
    if source_name in excluded_sources:
        return True
    if source_name.startswith("test-uncovered_"):
        base_source = source_name.replace("test-uncovered_", "", 1)
        return base_source in excluded_sources
    return False


def should_count_exported_tests(
    *,
    has_original_test_dir: bool,
    export_succeeded: bool,
) -> bool:
    """Do not mistake synthetic uncovered-source scaffolding for user tests."""
    return bool(has_original_test_dir and export_succeeded)


def resolve_source_paths(tmp_dir: str, excluded_files: List[str]) -> Tuple[List[str], List[str], List[str], List[str]]:
    test_json_dir = os.path.join(tmp_dir, "test_json")
    src_json_dir = os.path.join(tmp_dir, "src_json")

    test_paths = [os.path.join(test_json_dir, f) for f in os.listdir(test_json_dir)]
    src_paths = [os.path.join(src_json_dir, f) for f in os.listdir(src_json_dir)]

    test_names = [os.path.splitext(os.path.basename(f))[0] for f in test_paths]
    src_names = [os.path.splitext(os.path.basename(f))[0] for f in src_paths]

    source_paths = test_paths + src_paths
    source_names = [os.path.splitext(os.path.basename(p))[0] for p in source_paths]
    return source_paths, source_names, src_names, test_names


def _resolve_project_root(cfg, compile_commands_path: str) -> Tuple[str, str]:
    source_root = str(cfg["Paths"].get("src_dir", "") or "").strip()
    explicit_project_root = str(
        cfg["Paths"].get("project_root", "") or ""
    ).strip()
    if source_root:
        source_path = Path(source_root).resolve(strict=False)
        project_path = (
            Path(explicit_project_root).resolve(strict=False)
            if explicit_project_root
            else infer_project_root(
                source_path,
                compile_commands_path=compile_commands_path,
            )
        )
        return str(project_path), str(source_path)

    if explicit_project_root:
        project_path = Path(explicit_project_root).resolve(strict=False)
        return str(project_path), str(project_path)
    compile_root = os.path.dirname(os.path.abspath(compile_commands_path))
    return compile_root, compile_root


def _resolve_executable_project_root(cfg, compile_commands_path: str) -> Tuple[str, str]:
    """Compatibility alias for callers that still use the old stage-specific name."""

    return _resolve_project_root(cfg, compile_commands_path)


def _run_pretranslation_stage(
    *,
    pipeline,
    data_manager,
    funcs_childs,
    project_kind: str,
    project_root: str,
    source_root: str,
    discovery_root: str,
    target_manifest: Dict,
    delivery_sources: Set[str],
    params: Dict,
    logger,
) -> PretranslationDiscoveryResult:
    evidence_path = str(params.get("acceptance_evidence_path", "") or "").strip()
    host_acceptance_evidence = None
    if evidence_path:
        host_acceptance_evidence = load_acceptance_evidence(
            evidence_path,
            expected_project_kind=project_kind,
        )
    result = discover_before_translation(
        agent_factory=pipeline._get_cc_mini_agent_instance,
        data_manager=data_manager,
        funcs_childs=funcs_childs,
        project_kind=project_kind,
        project_root=project_root,
        source_root=source_root,
        discovery_root=discovery_root,
        target_manifest=target_manifest,
        delivery_sources=delivery_sources,
        allowed_capability_profiles=_blackbox_discovery_capability_profiles(params),
        max_repair_attempts=max(
            0,
            int(params.get("blackbox_discovery_max_repairs", 5) or 0),
        ),
        allow_dependency_install=bool(
            int(params.get("blackbox_discovery_allow_dependency_install", 1) or 0)
        ),
        dependency_verifier=pipeline.verifier,
        logger=logger,
        host_acceptance_evidence=host_acceptance_evidence,
    )
    result = finalize_pretranslation_dependencies(
        result,
        verifier=pipeline.verifier,
        commit_manifest=pipeline.commit_pretranslation_manifest,
    )
    contract_path = str(params.get("translation_contract_path", "") or "").strip()
    if contract_path and result.translation_context is not None:
        try:
            contract = json.loads(Path(contract_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            result = replace(
                result,
                status="blocked",
                message=f"cannot load translation delivery contract: {exc}",
            )
        else:
            effective_context, contract_errors = apply_delivery_contract(
                result.translation_context,
                result.function_inventory,
                contract,
            )
            if contract_errors:
                result = replace(
                    result,
                    status="blocked",
                    message="invalid translation delivery contract: "
                    + "; ".join(contract_errors),
                )
            else:
                result = replace(result, translation_context=effective_context)
    if result.translation_context is not None:
        pipeline.set_translation_context(result.translation_context)
    log = logger.warning if result.status == "partial" else logger.info
    if result.status == "blocked":
        log = logger.error
    log(
        "[PRETRANSLATION-RESULT] status=%s project=%s context=%s message=%s"
        % (
            result.status,
            str((result.project_discovery or {}).get("status", "not_run")),
            str((result.translation_context or {}).get("status", "not_run")),
            result.message,
        )
    )
    return result


def _blackbox_plan_attempt_limits(params: Dict) -> Tuple[int, int]:
    return (
        max(1, int(params.get("blackbox_plan_schema_max_attempts", 3) or 3)),
        max(1, int(params.get("blackbox_oracle_repair_max_attempts", 3) or 3)),
    )


def _blackbox_plan_validation_max_calls(params: Dict) -> int:
    """Return the in-session ValidateBlackboxPlan call budget.

    Keep the old schema-attempt setting as a compatibility alias. The new
    setting is intentionally a single budget because schema and original-C
    replay are now validated by the same tool in one CC-MINI session.
    """
    raw = params.get(
        "blackbox_plan_validation_max_calls",
        params.get("blackbox_plan_schema_max_attempts", 5),
    )
    return max(1, int(raw or 5))


def _blackbox_discovery_capability_profiles(params: Dict) -> Set[str]:
    raw = params.get("blackbox_discovery_capability_profiles", "loopback")
    if isinstance(raw, (list, tuple, set)):
        values = raw
    else:
        values = re.split(r"[,\s]+", str(raw or ""))
    return {str(value).strip() for value in values if str(value).strip()}


def _write_acceptance_plan_files(blackbox_root: str, plan: Dict) -> Tuple[str, str]:
    os.makedirs(blackbox_root, exist_ok=True)
    locked_plan = normalize_acceptance_plan(plan)
    if "generated_oracle_assets" not in locked_plan:
        locked_plan["generated_oracle_assets"] = snapshot_generated_oracle_assets(
            blackbox_root,
            plan=locked_plan,
        )
    if isinstance(plan, dict):
        plan.clear()
        plan.update(copy.deepcopy(locked_plan))
    plan_path = os.path.join(blackbox_root, "acceptance_plan.json")
    lock_path = os.path.join(blackbox_root, "acceptance_plan.lock.json")
    _atomic_write_json_file(plan_path, locked_plan)
    _atomic_write_json_file(lock_path, locked_plan)
    return plan_path, lock_path


def _atomic_write_json_file(path: str, payload: Dict) -> None:
    destination = os.path.abspath(path)
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    temporary = os.path.join(
        os.path.dirname(destination),
        f".{os.path.basename(destination)}.{os.getpid()}.{time.time_ns()}.tmp",
    )
    try:
        with open(temporary, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, destination)
    finally:
        try:
            if os.path.exists(temporary):
                os.unlink(temporary)
        except OSError:
            pass


def _prepare_blackbox_plan_workspace(blackbox_root: str) -> None:
    """Remove stale generated blackbox artifacts before asking for a new plan."""
    os.makedirs(blackbox_root, exist_ok=True)
    for name in (
        "acceptance_plan.json",
        "acceptance_plan.lock.json",
        "plan_candidate.json",
        "plan.json",
        "blackbox_report.json",
        "blackbox_report.md",
    ):
        path = os.path.join(blackbox_root, name)
        try:
            if os.path.isfile(path) or os.path.islink(path):
                os.unlink(path)
        except OSError:
            pass
    for name in (
        "discovery",
        "work",
        "roundtrip",
        "roundtrip_verify_project",
        "generated_oracles",
        "plan_attempts",
        "plan_validation",
        "repair_attempts",
        "repair_validation",
        "repair_snapshots",
        "repair_diagnostics",
    ):
        path = os.path.join(blackbox_root, name)
        try:
            if os.path.isdir(path):
                shutil.rmtree(path)
        except OSError:
            pass


def _mark_executable_run_in_progress(output_dir: str) -> None:
    """Invalidate a stale successful report before a new executable run starts."""
    payload = {
        "generated_at_epoch": time.time(),
        "status": "incomplete",
        "output_dir": os.path.abspath(output_dir),
        "summary": {},
        "verification": {},
        "blackbox": {
            "status": "incomplete",
            "semantic_status": "incomplete",
            "message": (
                "executable translation run is in progress or was interrupted "
                "before final report generation"
            ),
            "warnings": [],
        },
    }
    _atomic_write_json_file(os.path.join(output_dir, "report.json"), payload)
    markdown_path = os.path.join(output_dir, "report.md")
    temporary = markdown_path + f".{os.getpid()}.tmp"
    with open(temporary, "w", encoding="utf-8") as stream:
        stream.write(
            "# Translation Run\n\n"
            "- status: `incomplete`\n"
            "- blackbox: `incomplete`\n"
            "- message: executable run is in progress or was interrupted before "
            "final report generation\n"
        )
    os.replace(temporary, markdown_path)


_ORACLE_TRUST_RANK = {
    "T0_unverified": 0,
    "T1_agent_inferred": 1,
    "T2_generated_c_validated": 2,
    "T3_c_differential": 3,
    "T4_upstream_trusted": 4,
}

_PASS_RULE_STRENGTH = {
    "": 0,
    "returncode": 0,
    "stdout_eq": 2,
    "stderr_eq": 2,
    "stdout_contains_all": 2,
    "stderr_contains_all": 2,
    "process_eq": 3,
    "artifact_contains_all": 3,
    "artifact_bytes_tolerance": 3,
    "artifact_properties": 3,
    "script": 3,
}


def _blackbox_repair_report_context(report: Dict) -> Dict:
    """Keep complete non-pass case diagnostics while omitting successful case payloads."""
    payload = copy.deepcopy(report) if isinstance(report, dict) else {}
    cases = payload.get("cases")
    if not isinstance(cases, list):
        payload["cases"] = []
        return payload
    non_pass_cases = [
        case
        for case in cases
        if isinstance(case, dict) and str(case.get("status", "") or "") != "pass"
    ]
    payload["cases"] = non_pass_cases
    payload["omitted_pass_case_count"] = len(cases) - len(non_pass_cases)
    return payload


def _build_blackbox_repair_task(
    locked_plan: Dict,
    report: Dict,
    *,
    plan_candidate_path: str = "",
) -> str:
    plan_repair_instruction = ""
    if plan_candidate_path:
        plan_repair_instruction = (
            "[可选：修正 blackbox acceptance plan] 只有确认验收计划本身错误时才需要修正 plan。不得写修复总结、进度、blocking_issue 或 next_steps。"
            "如果失败来自 plan 自身（例如 shell 引号、args/cwd、错误的确定性预期或 pass rule），"
            "允许修复 plan。请把修改后的完整 JSON plan 写到：\n"
            f"{plan_candidate_path}\n"
            "不要直接编辑 acceptance_plan.lock.json；pipeline 会校验候选并重新锁定。"
            "不得删除原有 case、降低 oracle trust、把内容级 pass rule 降为 returncode，"
            "不得删除或伪造 project_discovery、case.covers、plan_analysis.test_point_coverage，"
            "也不得修改原 benchmark/测试。普通程序参数必须放在 case.args 数组中，"
            "不要依赖 shell 引号。若失败是因为正常用例缺少只读输入资源，使用 case.fixtures "
            "提交显式 source/destination 映射；不要修改 Rust 语义去绕过缺失资源。验证缺失资源的负向 case "
            "不得添加对应 fixture，并必须把路径列入 omit_required_assets。\n"
        )
    return (
        "你正在修复一个已经导出的 Rust executable Cargo project。\n"
        "可以修改当前 workspace 里的 Rust 工程文件，也可以按下面的受控协议提交 plan 候选；"
        "不能修改原 C benchmark 或测试脚本。\n"
        "当前 workspace 是流水线生成目录，不使用 Git 作为版本基线；不要执行任何 git 命令，"
        "也不要从父仓库、module_sources 或其他历史文件回退。需要撤销时，基于当前文件和验收反馈直接修改。\n"
        "generated_oracles 已按哈希和文件模式锁定，不得修改其内容、权限或路径。不得使用 fuser -k、"
        "killall、pkill、systemctl/service stop/restart 等命令影响宿主进程；服务资源冲突必须通过 plan 的"
        "隔离 capability 处理，能力不可用时交由 runner 报告 incomplete。\n"
        "目标是让当前 acceptance plan 的所有 deterministic blackbox cases 通过；"
        "pass/fail 由外部 runner 判定。\n"
        "除提交 plan 修正候选外，验收仍有 fail/incomplete 时，不得 finish 结束；必须继续修复并复验，直到全部通过。\n"
        + plan_repair_instruction
        + "\n"
        "若确认 locked plan 本身错误并已写入完整 plan 候选，不要继续用旧 plan 反复验收；"
        "可直接 finish 交给外层 pipeline 校验并重新锁定。未提交 plan 候选时仍必须完整验收通过。\n"
        "这是 C->Rust 生成结果的语义修复任务，不是当前样例的临时补丁任务。\n"
        "必须综合分析所有失败 case 的 stdout/stderr/returncode，定位模块级根因（例如 parser/bytecode/VM/IO/数值语义），不要只针对当前样例输入写特化逻辑。\n"
        "如果多个 case 暴露同一类语义错误，优先修正共享实现；不要通过删除输出、绕过执行、修改测试或更改 locked plan 来制造通过。\n"
        "遇到难以定位的运行时错误时，可以阅读 source_root 下的原始 C 源码，仅允许在 verify_project/tests/ 下创建或修改 "
        "blackbox_repair_*.rs 辅助测试，不得修改其他测试文件。辅助测试应针对当前失败 case 的具体语义不变量，优先使用确定性输入；"
        "必要时可以增加合理的测试依赖或使用 proptest。使用 cargo test --test <name> -- --nocapture 运行辅助测试。\n"
        "通过 run_rust_debug_script 验证出的有价值最小复现，鼓励整理为 blackbox_repair_*.rs 回归测试，而不是只保留临时脚本。\n"
        "辅助测试只用于定位和修复，不得修改、替代或降低 acceptance_plan.lock.json 的验收标准；"
        "修复完成前，临时测试必须通过或删除，有价值且通过的测试可以保留为回归测试；最终验收仍以 locked acceptance plan 为准。\n"
        "本 repair attempt 已自动保存 baseline，并在 cargo build 通过的正式验证后保存 buildable checkpoint。"
        "如果批量修改导致文件损坏，使用 RestoreBlackboxRepairSnapshot 恢复；不要从 module_sources 或 tmp/cargo_verify_* 猜测复制文件。"
        "恢复后必须重新调用 ValidateBlackboxRepair。\n"
        "不得删除或重命名 `source::main`；入口 source 的 `main` 必须保留原函数身份和真实实现。\n"
        "不得删除或改名已有函数。若函数确已被 safe Rust 所有权/API 完整取代，必须保留原签名并使用标准退休占位："
        "函数前写 `/// [translation-retired]`、`/// Reason: <单行原因>`、"
        "`/// Caller action: <单行调用方动作>`，函数体只写 `unimplemented!(\"translation-retired\")`；"
        "测试函数还要保留 #[test] 并添加 #[ignore]。不得仅因修复困难而退休。\n"
        "修复过程中应先自行运行相关 case、辅助测试或等价命令检查当前假设，不要求每次修改后运行完整验收。"
        "需要正式复验单个 case 时，可调用 ValidateBlackboxRepair(case_names=[\"case-name\"])；"
        "focused 结果不能用于 finish。完成修复后必须省略 case_names 运行完整验收，只有完整结果为 pass 才能 finish。\n\n"
        + BLACKBOX_RR_REPAIR_GUIDE
        + "\n"
        "[locked acceptance plan]\n"
        + json.dumps(locked_plan, ensure_ascii=False, indent=2)
        + "\n\n[last blackbox report: complete non-pass cases; pass cases omitted]\n"
        + json.dumps(
            _blackbox_repair_report_context(report),
            ensure_ascii=False,
            indent=2,
        )
        + "\n\n"
        "请先定位语义或构建失败原因，修改 verify_project 中的 Rust 代码，然后自行运行相关命令检查。"
    )


def _load_blackbox_plan_candidate(path: str) -> Tuple[Optional[Dict], str]:
    candidate_path = Path(path)
    if not candidate_path.is_file():
        return None, ""
    try:
        candidate = json.loads(candidate_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"plan candidate is not valid JSON: {exc}"
    if not isinstance(candidate, dict):
        return None, "plan candidate must be a JSON object"
    return candidate, ""


def _pass_rule_strength(case: Dict) -> int:
    rule = case.get("pass") or {}
    rule_type = str(rule.get("type", "") or "") if isinstance(rule, dict) else ""
    return _PASS_RULE_STRENGTH.get(rule_type, -1)


def _materialize_blackbox_repair_plan(
    current_plan: Dict,
    candidate: Dict,
    *,
    blackbox_root: str,
) -> Tuple[Optional[Dict], str]:
    current_cases = {
        str(case.get("name", "") or ""): case
        for case in (current_plan.get("cases") or [])
        if isinstance(case, dict) and str(case.get("name", "") or "")
    }
    candidate_cases = {
        str(case.get("name", "") or ""): case
        for case in (candidate.get("cases") or [])
        if isinstance(case, dict) and str(case.get("name", "") or "")
    }
    missing_cases = sorted(set(current_cases) - set(candidate_cases))
    if missing_cases:
        return None, "plan repair cannot remove existing cases: " + ", ".join(missing_cases)
    for name, old_case in current_cases.items():
        if _pass_rule_strength(candidate_cases[name]) < _pass_rule_strength(old_case):
            return None, f"plan repair cannot weaken pass rule for case {name}"

    rust_binary = current_plan.get("rust_binary") or {}
    crate_name = Path(str(rust_binary.get("path", "") or "verify_project")).name
    allow_weak = bool(
        ((current_plan.get("acceptance_policy") or {}).get("allow_weak_oracle_pass"))
    )
    try:
        repaired = materialize_generated_plan(
            candidate,
            project_root=str(current_plan.get("project_root", "") or ""),
            source_root=str(current_plan.get("source_root", "") or ""),
            rust_project_root=str(current_plan.get("rust_project_root", "") or ""),
            crate_name=crate_name or "verify_project",
            allow_weak_oracle_pass=allow_weak,
            project_discovery=current_plan.get("project_discovery"),
            capability_profiles=(current_plan.get("constraints") or {}).get(
                "capability_profiles", []
            ),
        )
    except ValueError as exc:
        return None, f"repaired plan materialization failed: {exc}"
    repaired["generated_oracle_assets"] = copy.deepcopy(
        current_plan.get("generated_oracle_assets") or []
    )

    validation = validate_acceptance_plan(
        repaired,
        blackbox_root=blackbox_root,
        require_locked_assets=True,
    )
    if not validation.ok:
        return None, "repaired plan validation failed: " + validation.message
    discovery = repaired.get("project_discovery")
    if isinstance(discovery, dict) and discovery:
        replay_error = _replay_generated_plan_against_discovered_c(
            repaired,
            project_discovery=discovery,
            validation_root=Path(blackbox_root),
        )
        if replay_error:
            return None, "repaired plan original C replay failed: " + replay_error
        repaired = _promote_original_c_replay_trust(repaired)
    old_trust = str(((current_plan.get("oracle") or {}).get("trust_level", "")) or "")
    new_trust = str(((repaired.get("oracle") or {}).get("trust_level", "")) or "")
    if _ORACLE_TRUST_RANK.get(new_trust, -1) < _ORACLE_TRUST_RANK.get(old_trust, -1):
        return None, f"plan repair cannot lower oracle trust from {old_trust} to {new_trust}"
    return repaired, ""


def _rewrite_locked_plan_for_roundtrip(locked_plan: Dict, *, roundtrip_project_root: str) -> Dict:
    plan = copy.deepcopy(locked_plan or {})
    old_root = str(plan.get("rust_project_root", "") or "").strip()
    new_root = os.path.abspath(roundtrip_project_root)

    def replace_value(value):
        if isinstance(value, dict):
            return {key: replace_value(inner) for key, inner in value.items()}
        if isinstance(value, list):
            return [replace_value(inner) for inner in value]
        if isinstance(value, str) and old_root:
            return value.replace(old_root, new_root)
        return value

    plan = replace_value(plan)
    plan["rust_project_root"] = new_root
    rust_binary = plan.get("rust_binary")
    if isinstance(rust_binary, dict):
        raw_path = str(rust_binary.get("path", "") or "").strip()
        if raw_path and old_root:
            old_path = Path(old_root).resolve(strict=False)
            candidate = Path(raw_path)
            if candidate.is_absolute():
                try:
                    rel = candidate.resolve(strict=False).relative_to(old_path)
                    rust_binary["path"] = str(Path(new_root) / rel)
                except ValueError:
                    pass
    return normalize_acceptance_plan(plan)


def _entry_bucket_fingerprint(archive: Dict[str, Dict[str, str]], entry_source: str) -> str:
    bucket = (archive or {}).get(entry_source, {}) or {}
    if not isinstance(bucket, dict):
        return ""
    normalized = {
        str(key): str(value or "")
        for key, value in bucket.items()
    }
    payload = json.dumps(
        normalized,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _read_verified_binary_wrapper(
    project_root: str,
    *,
    crate_name: str = "verify_project",
) -> Tuple[str, str]:
    wrapper_path = Path(project_root) / "src" / "bin" / f"{crate_name}.rs"
    try:
        wrapper_source = wrapper_path.read_text(encoding="utf-8")
    except OSError as exc:
        return "", f"read verified binary wrapper failed: {exc}"
    if not wrapper_source.strip():
        return "", "verified binary wrapper is empty"
    if not re.search(r"\bfn\s+main\s*\(", wrapper_source):
        return "", "verified binary wrapper does not define fn main"
    return wrapper_source, ""


def _build_executable_entrypoint_contract(
    *,
    archive: Dict[str, Dict[str, str]],
    entry_source: str,
    wrapper_source: str,
    crate_name: str = "verify_project",
) -> Dict:
    wrapper_text = str(wrapper_source or "")
    if not wrapper_text.strip():
        return {}
    return {
        "schema_version": 1,
        "entry_source": str(entry_source or ""),
        "crate_name": str(crate_name or "verify_project"),
        "entry_bucket_fingerprint": _entry_bucket_fingerprint(archive, entry_source),
        "wrapper_sha256": "sha256:" + hashlib.sha256(wrapper_text.encode("utf-8")).hexdigest(),
        "wrapper_source": wrapper_text,
    }


def _matching_executable_wrapper(
    contract: Dict,
    *,
    archive: Dict[str, Dict[str, str]],
    entry_source: str,
    crate_name: str = "verify_project",
) -> str:
    if not isinstance(contract, dict) or int(contract.get("schema_version", 0) or 0) != 1:
        return ""
    if str(contract.get("entry_source", "") or "") != str(entry_source or ""):
        return ""
    if str(contract.get("crate_name", "") or "") != str(crate_name or ""):
        return ""
    if str(contract.get("entry_bucket_fingerprint", "") or "") != _entry_bucket_fingerprint(
        archive,
        entry_source,
    ):
        return ""
    wrapper_source = str(contract.get("wrapper_source", "") or "")
    expected_digest = str(contract.get("wrapper_sha256", "") or "")
    actual_digest = "sha256:" + hashlib.sha256(wrapper_source.encode("utf-8")).hexdigest()
    if not wrapper_source.strip() or expected_digest != actual_digest:
        return ""
    return wrapper_source


def _verify_backfilled_executable_blackbox_roundtrip(
    *,
    pipeline,
    archive: Dict[str, Dict[str, str]],
    include_files: List[str],
    blackbox_root: str,
    locked_plan: Dict,
    entry_source: str,
    main_signature: Dict,
    binary_wrapper_source: str = "",
) -> Tuple[bool, str, Dict]:
    roundtrip_project_root = os.path.join(blackbox_root, "roundtrip_verify_project")
    roundtrip_blackbox_root = os.path.join(blackbox_root, "roundtrip")
    backfilled_main = str(
        ((archive or {}).get(entry_source, {}) or {}).get("main", "") or ""
    )
    roundtrip_main_signature = main_signature
    if not str(binary_wrapper_source or "").strip():
        roundtrip_main_signature = (
            infer_rust_main_signature(backfilled_main)
            if backfilled_main.strip()
            else main_signature
        )
    ok, msg = pipeline.export_archive_to_executable_project(
        archive=archive,
        include_files=include_files,
        output_project_path=roundtrip_project_root,
        crate_name="verify_project",
        entry_source=entry_source,
        main_signature=roundtrip_main_signature,
        binary_wrapper_source=binary_wrapper_source or None,
    )
    if not ok:
        message = "round-trip executable export failed: " + str(msg)
        return (
            False,
            message,
            {
                "schema_version": 1,
                "status": "incomplete",
                "semantic_status": "incomplete",
                "message": message,
                "cases": [],
            },
        )

    roundtrip_plan = _rewrite_locked_plan_for_roundtrip(
        locked_plan,
        roundtrip_project_root=roundtrip_project_root,
    )
    asset_validation = materialize_generated_oracle_assets(
        roundtrip_plan,
        source_blackbox_root=blackbox_root,
        destination_blackbox_root=roundtrip_blackbox_root,
    )
    if not asset_validation.ok:
        message = "round-trip oracle asset materialization failed: " + asset_validation.message
        return (
            False,
            message,
            {
                "schema_version": 1,
                "status": "incomplete",
                "semantic_status": "incomplete",
                "message": message,
                "cases": [],
            },
        )
    report = run_acceptance_plan(roundtrip_plan, blackbox_root=roundtrip_blackbox_root)
    if isinstance(report, dict) and report.get("status") == "pass":
        return True, "round-trip executable blackbox passed", report
    status = report.get("status", "unknown") if isinstance(report, dict) else "unknown"
    message = report.get("message", "") if isinstance(report, dict) else ""
    detail = f"round-trip executable blackbox failed: status={status}"
    if message:
        detail += f" message={message}"
    return False, detail, report if isinstance(report, dict) else {"status": status, "message": str(report)}


def _validate_repair_delivery(
    *, pipeline, results, export_sources, export_root, entry_source,
    main_signature, plan, call_root, blackbox_root,
) -> Dict:
    """Exercise the same archive export as finalization before allowing finish."""
    candidate = copy.deepcopy(results)
    try:
        ok, message, _, _, _ = _backfill_verify_project_sources(
            pipeline=pipeline, results=candidate, all_error_funcs_content={},
            verify_project_root=export_root, entry_source=entry_source,
        )
        if not ok:
            return {"status": "incomplete", "semantic_status": "incomplete", "message": message}
        wrapper, error = _read_verified_binary_wrapper(export_root)
        if error:
            return {"status": "incomplete", "semantic_status": "incomplete", "message": error}
        delivery_root = Path(call_root) / "delivery"
        assets = materialize_generated_oracle_assets(
            plan, source_blackbox_root=blackbox_root,
            destination_blackbox_root=delivery_root,
        )
        if not assets.ok:
            return {"status": "incomplete", "semantic_status": "incomplete", "message": assets.message}
        ok, message, report = _verify_backfilled_executable_blackbox_roundtrip(
            pipeline=pipeline, archive=candidate, include_files=export_sources,
            blackbox_root=str(delivery_root), locked_plan=plan,
            entry_source=entry_source, main_signature=main_signature,
            binary_wrapper_source=wrapper,
        )
        if not ok:
            report["message"] = message
        return report
    finally:
        pipeline.cc_mini_fallback.discard_candidate_module_sources(candidate)
        pipeline.cc_mini_fallback.discard_candidate_manifest_sections(candidate)


def _backfill_verify_project_sources(
    *,
    pipeline,
    results: Dict[str, Dict[str, str]],
    all_error_funcs_content: Dict[str, Dict[str, str]],
    verify_project_root: str,
    entry_source: str,
) -> Tuple[bool, str, List[str], List[str], List[str]]:
    src_dir = os.path.join(verify_project_root, "src")
    if not os.path.isdir(src_dir):
        return False, "verify_project/src does not exist", [], [], []

    module_names = RustModuleNameRegistry((results or {}).keys())
    normalized_to_source = {
        module_names.module_for_source(source_name): source_name
        for source_name in (results or {}).keys()
    }
    entry_module = (
        module_names.module_for_source(entry_source)
        if entry_source
        else "main"
    )
    source_file_to_source = {
        rust_module_source_filename(
            module_name,
            path_aliased_module=entry_module,
        ): source_name
        for module_name, source_name in normalized_to_source.items()
    }
    candidate_results = copy.deepcopy(results)
    cargo_path = Path(verify_project_root) / "Cargo.toml"
    manifest_sections = None
    if cargo_path.is_file():
        try:
            cargo_text = cargo_path.read_text(encoding="utf-8")
        except OSError as exc:
            return False, f"cannot read repair Cargo.toml: {exc}", [], [], []
        manifest = CargoManifestPolicy.validate_edit(cargo_text, cargo_text)
        if not manifest.ok:
            return False, manifest.message, [], [], []
        manifest_sections = manifest.sections
    backfilled: List[str] = []
    accepted_module_sources: Dict[str, str] = {}
    normalized_retirements: List[str] = []
    candidate_paths = [
        (path, source_file_to_source.get(path.name, ""))
        for path in sorted(Path(src_dir).glob("*.rs"))
        if path.name != "lib.rs"
    ]
    tests_dir = Path(verify_project_root) / "tests"
    if tests_dir.is_dir():
        for path in sorted(tests_dir.glob("*.rs")):
            source_name = normalized_to_source.get(path.stem, "")
            if not source_name:
                source_name = f"tests/{path.stem}"
            candidate_paths.append((path, source_name))

    for path, source_name in candidate_paths:
        if not source_name:
            continue
        try:
            module_text = path.read_text(encoding="utf-8")
        except OSError as exc:
            return False, f"read {path} failed: {exc}", backfilled, [], normalized_retirements
        module_text, normalized_names = (
            pipeline.cc_mini_fallback._normalize_stale_retirement_metadata(module_text)
        )
        normalized_retirements.extend(
            f"{source_name}::{name}" for name in normalized_names
        )
        rebuilt_bucket, error = pipeline.cc_mini_fallback._rebuild_bucket_from_module_text(
            source_name,
            module_text,
        )
        if error:
            return (
                False,
                f"backfill {source_name} failed: {error}",
                backfilled,
                [],
                normalized_retirements,
            )
        if rebuilt_bucket:
            candidate_results[source_name] = rebuilt_bucket
            backfilled.append(source_name)
            accepted_module_sources[source_name] = module_text

    removed_functions = pipeline.cc_mini_fallback._implicit_function_deletions(
        results,
        candidate_results,
        list(accepted_module_sources),
    )
    protected_removed_functions = []
    for identity in removed_functions:
        owner, separator, name = str(identity).rpartition("::")
        previous_code = str(((results.get(owner, {}) or {}).get(name, "")) or "")
        if (
            not separator
            or canonical_rust_identifier(name) in NON_RETIRABLE_FUNCTION_NAMES
            or re.search(r"(?m)^\s*#\s*\[\s*test\s*\]", previous_code)
        ):
            protected_removed_functions.append(identity)
    if protected_removed_functions:
        return (
            False,
            "blackbox backfill 删除了受保护函数身份: "
            + ", ".join(protected_removed_functions[:12]),
            [],
            removed_functions,
            normalized_retirements,
        )
    invalid_retirements = pipeline.cc_mini_fallback._invalid_retirement_placeholders(
        candidate_results,
        list(accepted_module_sources),
    )
    if invalid_retirements:
        return (
            False,
            "blackbox backfill 非法 retirement placeholder: "
            + "; ".join(invalid_retirements[:8]),
            [],
            removed_functions,
            normalized_retirements,
        )

    results.clear()
    results.update(candidate_results)
    for source_name in backfilled:
        all_error_funcs_content.pop(source_name, None)

    if accepted_module_sources:
        pipeline.cc_mini_fallback.stage_candidate_module_sources(
            results,
            accepted_module_sources,
        )
    if manifest_sections is not None:
        pipeline.cc_mini_fallback.stage_candidate_manifest_sections(results, manifest_sections)

    message = f"backfilled {len(backfilled)} sources"
    if removed_functions:
        message += (
            f"; accepted {len(removed_functions)} removed function identities "
            "subject to clean roundtrip blackbox verification"
        )
    if normalized_retirements:
        message += f"; normalized {len(normalized_retirements)} stale retirement annotations"
    return True, message, backfilled, removed_functions, normalized_retirements


def _executable_blackbox_exit_ok(project_kind: str, executable_blackbox_report: Optional[Dict]) -> bool:
    if str(project_kind or "library").strip().lower() != "executable":
        return True
    return isinstance(executable_blackbox_report, dict) and executable_blackbox_report.get("status") == "pass"


def _module_integration_exit_ok(
    project_kind: str,
    module_integration_report: Optional[Dict],
) -> bool:
    if str(project_kind or "library").strip().lower() == "executable":
        return True
    if not isinstance(module_integration_report, dict):
        return False
    return str(module_integration_report.get("status", "") or "") in {
        "pass",
        "not_applicable",
    }


def _apply_delivery_audit_to_blackbox_report(
    report: Dict,
    audit: Dict,
) -> None:
    report["delivery_audit"] = copy.deepcopy(audit)
    if str(audit.get("status", "") or "") == "pass":
        return

    details = []
    for violation in audit.get("violations") or []:
        if not isinstance(violation, dict):
            continue
        location = str(violation.get("path", "") or "")
        line = int(violation.get("line", 0) or 0)
        if line:
            location += f":{line}"
        details.append(
            str(violation.get("kind", "delivery_violation") or "delivery_violation")
            + (f"@{location}" if location else "")
        )
    summary = str(audit.get("message", "") or "delivery audit failed")
    if details:
        summary += ": " + ", ".join(details[:12])
    warnings = report.setdefault("warnings", [])
    if summary not in warnings:
        warnings.append(summary)
    previous = str(report.get("message", "") or "").strip()
    if (
        str(report.get("semantic_status", "") or "") == "pass"
        and previous == summary
    ):
        report["message"] = ""
        report["status"] = "pass"
        report["finalization_status"] = "pass"


def _blackbox_report_needs_rust_repair(report: Optional[Dict]) -> bool:
    if not isinstance(report, dict):
        return False
    if report.get("status") == "fail":
        return report.get("semantic_status") in {"fail", "not_run"}
    if report.get("status") != "incomplete":
        return False
    return any(
        isinstance(case, dict)
        and case.get("status") == "incomplete"
        and case_has_target_timeout_evidence(case)
        for case in report.get("cases") or []
    )


def _record_blackbox_revision_commit(report: Dict, commit_result) -> Tuple[bool, str]:
    ok = bool(getattr(commit_result, "ok", False))
    message = str(getattr(commit_result, "message", "") or "")
    report["revision_commit"] = {
        "ok": ok,
        "message": message,
    }
    return ok, message


def _normalize_blackbox_backfill_report_status(report: Dict) -> None:
    roundtrip = report.get("backfill_roundtrip")
    if (
        not str(report.get("message", "") or "").strip()
        and isinstance(roundtrip, dict)
        and roundtrip.get("ok") is False
    ):
        report["message"] = str(
            roundtrip.get("message", "")
            or "round-trip executable blackbox validation failed"
        )
    backfill = report.get("backfill")
    if (
        report.get("semantic_status") != "pass"
        or not isinstance(backfill, dict)
        or backfill.get("ok") is not False
    ):
        return

    report["status"] = "pass"
    report["finalization_status"] = "incomplete"
    warning = (
        "blackbox semantic validation passed, but backfill was not finalized: "
        + str(backfill.get("message", "") or "unknown backfill failure")
    )
    warnings = list(report.get("warnings") or [])
    if warning not in warnings:
        warnings.append(warning)
    report["warnings"] = warnings


def _build_module_integration_task(
    group: Dict,
    baseline_report: Dict,
    *,
    selected_cases: List[Dict],
    discovery_test_points: Optional[List[Dict]] = None,
    discovery_cases: Optional[List[Dict]] = None,
    rust_workspace_surface: Optional[Dict] = None,
    delivery_contract: Optional[Dict] = None,
) -> str:
    """Build the small cross-function repair prompt owned by the pipeline."""
    discovery_points = [
        copy.deepcopy(point)
        for point in discovery_test_points or []
        if isinstance(point, dict)
    ]
    discovery_test_guidance = ""
    verified_case_guidance = ""
    rust_surface_guidance = ""
    acceptance_guidance = (
        "可以在 `tests/` 下增加有价值的辅助 Rust 回归测试来定位不变量；它们只是辅助，最终标准仍是"
        "`acceptance_plan.lock.json`，不得降低或替代 locked plan。"
    )
    protected_asset_guidance = "不得修改原始 C、locked plan 或 generated oracle；"
    delivery_guidance = ""
    if delivery_contract:
        delivery_guidance = (
            "下面的外部交付契约是必须满足的产物接口；Rust 测试通过不能替代动态产物验收。\n"
            "不要修改 Cargo.toml 的 [package]/[lib]/target 等受保护区段，也不要设置 crate-type；"
            "ValidateModuleIntegration 会独立构建 cdylib。只修改 Rust 实现、测试及确有必要的依赖。\n"
            "[delivery contract]\n"
            + json.dumps(delivery_contract, ensure_ascii=False, indent=2)
            + "\n"
        )
    if discovery_points:
        discovery_test_guidance = (
            "下面的 discovery test points 已经在原 C 上验证。当前 library 没有原始测试；请根据当前 Rust "
            "公共 API 在 `tests/` 下创建有价值的回归测试。测试是可维护的开发资产，repair 可以创建、修改或删除"
            "不正确或不再适用的 Rust 测试；不要求每个 test point 固定对应一个测试函数或文件。"
            "最终验收是这些语义目标得到有效覆盖且 `cargo test --tests --quiet` 通过，不能通过降低断言来掩盖"
            "实现错误。具体输入输出只采用下方 verified cases，不得凭数学常识扩大测试范围。"
            "对应 discovery JSON 和 harness 源码位于只读 `c_evidence/discovery/`。\n"
            "[original-C-verified discovery test points]\n"
            + json.dumps(discovery_points, ensure_ascii=False, indent=2)
            + "\n"
        )
        acceptance_guidance = ""
        protected_asset_guidance = (
            "不得修改原始 C 证据；这些 `tests/` 下的 Rust 测试不属于受保护的 generated oracle，"
            "repair 可以维护它们；"
        )
    if discovery_cases:
        verified_case_guidance = (
            "以下 verified cases 是原 C 重放得到的命令级输入/输出证据。只依据这些观测和只读证据扩展测试，"
            "不要自行猜测未观测输入的期望值。完整文件位于 "
            "`c_evidence/discovery/verified_cases.json`。\n"
            "[original-C-verified cases]\n"
            + json.dumps(discovery_cases, ensure_ascii=False, indent=2)
            + "\n"
        )
    if rust_workspace_surface:
        rust_surface_guidance = (
            "C source owner 只表示证据归属，不等于 Rust module 路径。必须依据下面的实际 Rust crate "
            "surface 编写 import 和测试。\n[rust workspace surface]\n"
            + json.dumps(rust_workspace_surface, ensure_ascii=False, indent=2)
            + "\n"
        )
    return (
        "这是一个跨函数的模块整合修复任务。读取当前 Rust workspace、只读 `c_evidence/` 中的完整原 C/"
        "预处理/声明证据，以及下面的整合组和失败反馈。以组成员、依赖、不变量及验收 case/test point 为"
        "目标，允许跨函数或跨 Rust module 修复共享根因；不要只针对一个样例加特判。\n"
        "先运行相关 case 或等价命令，再调用 `ValidateModuleIntegration` 验收。验收仍有 fail/incomplete 时，"
        "不得 finish、总结或提交后续计划，必须继续修复并复验。完成后必须再次调用该工具，只有 pass 才能结束。\n"
        "本次 agent 会话最多调用 ValidateModuleIntegration 5 次；外层保留一次独立最终复验。\n"
        + acceptance_guidance
        + protected_asset_guidance
        + "不要执行任何 git 命令。\n"
        + discovery_test_guidance
        + verified_case_guidance
        + rust_surface_guidance
        + delivery_guidance
        + "[integration group]\n"
        + json.dumps(group, ensure_ascii=False, indent=2)
        + "\n[selected acceptance cases]\n"
        + json.dumps(selected_cases, ensure_ascii=False, indent=2)
        + "\n[baseline validation]\n"
        + json.dumps(baseline_report, ensure_ascii=False, indent=2)
        + "\n"
    )


def _rust_workspace_surface(workspace_root: str | os.PathLike[str]) -> Dict:
    root = Path(workspace_root)
    src = root / "src"
    files = sorted(
        path.relative_to(root).as_posix()
        for path in src.rglob("*.rs")
        if path.is_file()
    ) if src.is_dir() else []
    lib_rs = ""
    try:
        lib_rs = (src / "lib.rs").read_text(encoding="utf-8")
    except OSError:
        pass
    if len(lib_rs) > 20_000:
        lib_rs = lib_rs[:20_000] + "\n/* truncated; read src/lib.rs */\n"
    return {"rust_source_files": files, "src/lib.rs": lib_rs}


def _module_tool_payload(result: object) -> Dict:
    if isinstance(result, dict):
        return copy.deepcopy(result)
    content = getattr(result, "content", "")
    try:
        loaded = json.loads(str(content or ""))
    except (TypeError, json.JSONDecodeError):
        return {
            "status": "incomplete",
            "semantic_status": "incomplete",
            "message": "ValidateModuleIntegration returned invalid JSON",
        }
    return copy.deepcopy(loaded) if isinstance(loaded, dict) else {
        "status": "incomplete",
        "semantic_status": "incomplete",
        "message": "ValidateModuleIntegration returned a non-object result",
    }


def _run_module_integration_stage(
    *,
    pipeline,
    results: Dict[str, Dict[str, str]],
    all_error_funcs_content: Dict[str, Dict[str, str]],
    output_dir: str,
    export_root: str,
    export_sources: List[str],
    project_kind: str,
    entry_source: str,
    pretranslation_result,
    plan: Optional[Dict],
    exported_tests: bool,
    checkpoint_hook,
    logger,
) -> Dict:
    """Run one deterministic, non-blocking module integration stage."""
    integration_root = Path(output_dir) / "module_integration"
    if integration_root.exists():
        try:
            shutil.rmtree(integration_root)
        except OSError as exc:
            report = {
                "schema_version": 1,
                "status": "incomplete",
                "semantic_status": "incomplete",
                "message": f"cannot reset module integration output: {exc}",
                "groups": [],
            }
            write_integration_report(integration_root / "integration_report.json", report)
            return report
    integration_root.mkdir(parents=True, exist_ok=True)

    context = getattr(pretranslation_result, "translation_context", None)
    inventory = getattr(pretranslation_result, "function_inventory", None)
    project_discovery = getattr(pretranslation_result, "project_discovery", None)
    discovery_test_points = verified_discovery_test_points(project_discovery)
    discovery_cases = verified_discovery_cases(project_discovery)
    groups = build_integration_groups(
        inventory,
        translation_context=context,
        project_kind=project_kind,
        entry_source=entry_source,
    )
    if str(project_kind or "library").strip().lower() == "executable":
        groups = bind_integration_cases(groups, plan, entry_source=entry_source)
    groups_path = integration_root / "groups.json"
    write_integration_report(groups_path, {"schema_version": 1, "groups": groups})

    kind = str(project_kind or "library").strip().lower()
    host_validation: Dict = {}
    if kind == "library" and isinstance(project_discovery, dict):
        host_evidence = project_discovery.get("acceptance_evidence") or {}
        candidate_validation = (
            host_evidence.get("validation")
            if isinstance(host_evidence, dict)
            else None
        )
        if isinstance(candidate_validation, dict) and candidate_validation.get("argv"):
            host_validation = copy.deepcopy(candidate_validation)
    generate_discovery_tests = (
        kind == "library"
        and not exported_tests
        and bool(discovery_test_points)
        and not host_validation
    )
    has_discovery_semantic_validation = bool(
        generate_discovery_tests or host_validation
    )
    if has_discovery_semantic_validation:
        discovery_point_ids = {
            str(point.get("id", "") or "")
            for point in discovery_test_points
            if str(point.get("id", "") or "")
        }
        for group in groups:
            group["test_points"] = sorted(
                set(group.get("test_points") or []).union(discovery_point_ids)
            )
    integration_plan = copy.deepcopy(plan) if isinstance(plan, dict) else {
        "schema_version": 1,
        "project_kind": "library",
        "rust_project_root": str(Path(export_root).resolve(strict=False)),
        "cases": [],
    }
    if (
        kind == "library"
        and not exported_tests
        and not has_discovery_semantic_validation
    ):
        report = {
            "schema_version": 1,
            "status": "not_applicable",
            "semantic_status": "not_applicable",
            "message": "library export has no translated test modules",
            "groups": groups,
        }
        write_integration_report(integration_root / "integration_report.json", report)
        return report

    group_reports: List[Dict] = []
    for group in groups:
        group_id = str(group.get("id", "") or "group")
        case_names = [str(value) for value in group.get("case_names") or [] if str(value)]
        applicable = (
            bool(case_names)
            if kind == "executable"
            else bool(exported_tests or has_discovery_semantic_validation)
        )
        record: Dict = {
            "group": copy.deepcopy(group),
            "status": "not_applicable" if not applicable else "incomplete",
            "semantic_status": "not_applicable" if not applicable else "incomplete",
            "agent": {"ran": False},
        }
        if not applicable:
            record["message"] = "no locked acceptance case is attributable to this group"
            group_reports.append(record)
            continue

        group_root = integration_root / "groups" / group_id
        validation_root = group_root / "validation"
        archive_before_group = copy.deepcopy(results)
        errors_before_group = copy.deepcopy(all_error_funcs_content)
        snapshot_store = BlackboxRepairSnapshotStore(
            workspace_root=export_root,
            snapshot_root=group_root / "snapshots",
        )
        baseline_snapshot = snapshot_store.capture("baseline")
        record["baseline_snapshot"] = _module_tool_payload(baseline_snapshot)
        if record["baseline_snapshot"].get("status") != "pass":
            record["message"] = record["baseline_snapshot"].get("message", "snapshot failed")
            group_reports.append(record)
            continue

        validator = ModuleIntegrationValidationTool(
            plan=integration_plan,
            group=group,
            blackbox_root=Path(output_dir) / "blackbox",
            validation_root=validation_root,
            project_kind=kind,
            max_calls=6,
            require_integration_tests=generate_discovery_tests,
            host_validation=host_validation,
            delivery_contract=(context or {}).get("delivery_contract") or {},
            retired_functions=getattr(pipeline, "retired_functions", {}) or {},
        )
        baseline = _module_tool_payload(validator.execute())
        record["baseline_validation"] = baseline
        final_result = baseline
        cargo_before = ""
        try:
            cargo_before = (Path(export_root) / "Cargo.toml").read_text(encoding="utf-8")
        except OSError:
            pass
        agent = None
        if baseline.get("status") == "fail":
            agent = pipeline._get_cc_mini_agent_instance(export_root)
            if agent is None:
                record["message"] = "CC-MINI module integration agent unavailable"
            else:
                record["agent"]["ran"] = True
                try:
                    agent.register_tools([validator])
                except Exception as exc:
                    record["agent"]["error"] = f"tool registration failed: {type(exc).__name__}: {exc}"
                    agent = None
                if agent is not None:
                    repair_process_baseline = _workspace_process_ids(Path(export_root))
                    c_evidence_error = ""
                    try:
                        materialize_evidence = getattr(
                            pipeline.cc_mini_fallback,
                            "_materialize_c_evidence",
                            None,
                        )
                        if callable(materialize_evidence):
                            materialize_evidence(export_root)
                        materialize_discovery_evidence(project_discovery, export_root)
                    except Exception as exc:
                        c_evidence_error = f"C evidence unavailable: {type(exc).__name__}: {exc}"
                    selected_cases = [
                        copy.deepcopy(case)
                        for case in integration_plan.get("cases") or []
                        if isinstance(case, dict)
                        and str(case.get("name", "") or "") in case_names
                    ]
                    try:
                        repair_result = agent.run_task(
                            _build_module_integration_task(
                                group,
                                baseline,
                                selected_cases=selected_cases,
                                discovery_test_points=(
                                    discovery_test_points
                                    if generate_discovery_tests
                                    else []
                                ),
                                discovery_cases=(
                                    discovery_cases
                                    if has_discovery_semantic_validation
                                    else []
                                ),
                                rust_workspace_surface=_rust_workspace_surface(export_root),
                                delivery_contract=(context or {}).get("delivery_contract") or {},
                            ),
                            acceptance_criteria=[
                                "先运行相关命令，再调用 ValidateModuleIntegration；"
                                "仍有 fail/incomplete 时不得 finish。",
                            ],
                        )
                        record["agent"].update(
                            {
                                "success": bool((repair_result or {}).get("success", False)),
                                "error": str((repair_result or {}).get("error", "") or ""),
                            }
                        )
                    except Exception as exc:
                        record["agent"]["error"] = f"{type(exc).__name__}: {exc}"
                    finally:
                        try:
                            _cleanup_new_workspace_processes(
                                Path(export_root),
                                repair_process_baseline,
                            )
                        except Exception:
                            pass
                    final_result = _module_tool_payload(validator.execute_final())
                    if c_evidence_error:
                        record["agent"]["c_evidence_warning"] = c_evidence_error
        record["final_validation"] = final_result

        if final_result.get("status") == "pass" and not record["agent"].get("ran"):
            record["status"] = "pass"
            record["semantic_status"] = "pass"
            record["message"] = "module integration baseline passed"
        elif final_result.get("status") == "pass":
            cargo_after = ""
            try:
                cargo_after = (Path(export_root) / "Cargo.toml").read_text(encoding="utf-8")
            except OSError:
                pass
            manifest_edit = CargoManifestPolicy.validate_edit(cargo_before, cargo_after)
            if not manifest_edit.ok:
                record["status"] = "incomplete"
                record["semantic_status"] = "pass"
                record["message"] = manifest_edit.message
            else:
                backfill = _backfill_verify_project_sources(
                    pipeline=pipeline,
                    results=results,
                    all_error_funcs_content=all_error_funcs_content,
                    verify_project_root=export_root,
                    entry_source=entry_source,
                )
                record["backfill"] = {
                    "ok": backfill[0],
                    "message": backfill[1],
                    "sources": backfill[2],
                    "removed_functions": backfill[3],
                }
                if backfill[0]:
                    pipeline.cc_mini_fallback.stage_candidate_manifest_sections(
                        results,
                        manifest_edit.sections,
                    )
                    commit = pipeline.commit_archive_revision(
                        results,
                        include_files=export_sources,
                        origin="module_integration",
                        allow_private_use_binding_deletions=True,
                        allow_function_identity_deletions=bool(backfill[3]),
                    )
                    record["revision_commit"] = {
                        "ok": bool(getattr(commit, "ok", False)),
                        "message": str(getattr(commit, "message", "") or ""),
                    }
                    if record["revision_commit"]["ok"]:
                        record["status"] = "pass"
                        record["semantic_status"] = "pass"
                        record["message"] = "module integration passed and was committed"
                        try:
                            pipeline._refresh_retirement_statuses(results, allow_finalize=True)
                        except Exception:
                            pass
                        checkpoint_hook()
                    else:
                        record["status"] = "incomplete"
                        record["semantic_status"] = "pass"
                        record["message"] = record["revision_commit"]["message"]
                else:
                    record["status"] = "incomplete"
                    record["semantic_status"] = "pass"
                    record["message"] = backfill[1]

        if record.get("status") != "pass" and record.get("status") != "not_applicable":
            try:
                snapshot_store.restore("baseline")
            except Exception:
                pass
            try:
                pipeline.cc_mini_fallback.discard_candidate_module_sources(results)
                pipeline.cc_mini_fallback.discard_candidate_manifest_sections(results)
            except Exception:
                pass
            results.clear()
            results.update(copy.deepcopy(archive_before_group))
            all_error_funcs_content.clear()
            all_error_funcs_content.update(copy.deepcopy(errors_before_group))
        group_reports.append(record)

    actionable = [item for item in group_reports if item.get("status") != "not_applicable"]
    if not actionable:
        status = "not_applicable"
        semantic_status = "not_applicable"
    elif any(item.get("status") == "fail" for item in actionable):
        status = "fail"
        semantic_status = "fail"
    elif any(item.get("status") == "incomplete" for item in actionable):
        status = "incomplete"
        semantic_status = "incomplete"
    else:
        status = "pass"
        semantic_status = "pass"
    report = {
        "schema_version": 1,
        "status": status,
        "semantic_status": semantic_status,
        "message": "module integration stage completed",
        "generated_discovery_tests": generate_discovery_tests,
        "host_acceptance_validation": bool(host_validation),
        "discovery_test_point_ids": [
            str(point.get("id", "") or "")
            for point in discovery_test_points
            if str(point.get("id", "") or "")
        ],
        "groups": group_reports,
    }
    write_integration_report(integration_root / "integration_report.json", report)
    logger.info(
        "[MODULE-INTEGRATION-RESULT] status=%s groups=%d report=%s"
        % (status, len(group_reports), integration_root / "integration_report.json")
    )
    return report


async def main():
    if len(sys.argv) != 2:
        print("Usage: python src/main.py <config_path>")
        sys.exit(1)

    config_path = sys.argv[1]
    cfg = read_config(config_path)
    tmp_dir, output_dir, output_project_path, compile_commands_path, params, excluded_files = setup_project_directories(cfg)
    pretranslation_discovery_only = os.getenv(
        "PRETRANSLATION_DISCOVERY_ONLY",
        "",
    ).strip().lower() in {"1", "true", "yes", "on"}
    if (
        str(params.get("project_kind", "library") or "library").strip().lower()
        == "executable"
        and not pretranslation_discovery_only
    ):
        _mark_executable_run_in_progress(output_dir)
    compile_target_resolution = prepare_compile_target(cfg)
    normalized_compile_commands_path = os.path.join(tmp_dir, "compile_commands.normalized.json")

    llm_model = params.get('model', 'qwen')
    configure_metric_excluded_functions(params)

    include_dict, all_file_paths = process_files(
        normalized_compile_commands_path,
        tmp_dir,
        source_root=compile_target_resolution.source_root,
    )
    source_paths, source_names, src_names, test_names = resolve_source_paths(tmp_dir, excluded_files)

    has_test = cfg["Paths"].get("test_dir", "") != ""
    if not has_test:
        for test_name in test_names:
            include_dict[test_name] = src_names

    sorted_funcs_depth, funcs_childs, include_dict, include_dict_without_fn_pointer, all_pointer_funcs = clang_callgraph(
        normalized_compile_commands_path,
        include_dict,
        all_file_paths,
        has_test=has_test,
        func_result_dir=cfg["Paths"]["func_result_dir"],
        source_id_map=get_last_source_id_map(),
    )

    logger = logger_init(os.path.join(output_dir, "app.log"))
    data_manager = DataManager(
        source_paths,
        include_dict=include_dict,
        all_pointer_funcs=all_pointer_funcs,
        include_dict_without_fn_pointer=include_dict_without_fn_pointer,
        has_test=has_test,
    )

    ownership_index_path = os.path.join(output_dir, "ownership_non_function_index.json")
    ownership_suggestions: Dict[str, List[str]] = {}
    if os.path.exists(ownership_index_path):
        try:
            with open(ownership_index_path, "r", encoding="utf-8") as f:
                ownership_payload = json.load(f)
            suggestions = ownership_payload.get("suggestions", {}) if isinstance(ownership_payload, dict) else {}
            if isinstance(suggestions, dict):
                for key, value in suggestions.items():
                    if not isinstance(value, str):
                        continue
                    if "::" in key:
                        ownership_suggestions[key] = [value]
                    else:
                        ownership_suggestions[f"{key}::*"] = [value]
        except Exception:
            ownership_suggestions = {}

    checkpoint_state = load_checkpoint(output_dir)
    for checkpoint_warning in checkpoint_state.load_warnings:
        logger.warning(f"[CHECKPOINT-LOAD-WARNING] {checkpoint_warning}")
    results = checkpoint_state.results
    once_retry_count_dict = checkpoint_state.once_retry_count_dict
    all_error_funcs_content = checkpoint_state.all_error_funcs_content
    dependency_overrides = checkpoint_state.dependency_overrides
    pending_accepted = checkpoint_state.pending_accepted
    runtime_status = checkpoint_state.runtime_status
    source_runtime_status = checkpoint_state.source_runtime_status
    source_runtime_pass_cache = checkpoint_state.source_runtime_pass_cache
    repair_records = checkpoint_state.repair_records
    retired_functions = checkpoint_state.retired_functions
    executable_entrypoint = dict(checkpoint_state.executable_entrypoint or {})
    _apply_pipeline_stats(checkpoint_state.stats)
    keep_sandbox_on_failure = bool(int(params.get("keep_sandbox_on_failure", 0)))
    verify_timeout_seconds = int(params.get("verify_timeout_seconds", 60))
    verify_cache_enabled = bool(int(params.get("verify_cache_enabled", 1)))
    verifier = CargoVerifier(
        base_tmp_dir=tmp_dir,
        keep_sandbox_on_failure=keep_sandbox_on_failure,
        verify_timeout_seconds=verify_timeout_seconds,
        verify_cache_enabled=verify_cache_enabled,
    )
    verifier.dependency_overrides = dict(dependency_overrides)

    def checkpoint_hook():
        set_error_count(active_error_count(all_error_funcs_content))
        save_checkpoint(
            results,
            once_retry_count_dict,
            all_error_funcs_content,
            output_dir,
            stats=_current_pipeline_stats(),
            dependency_overrides=pipeline.project_dependency_overrides,
            pending_accepted=pending_accepted,
            runtime_status=runtime_status,
            source_runtime_status=source_runtime_status,
            source_runtime_pass_cache=source_runtime_pass_cache,
            repair_records=repair_records,
            module_sources=pipeline.module_source_snapshot(),
            module_revision=pipeline.module_revision_metadata(),
            cargo_manifest_sections=pipeline.cargo_manifest_sections_snapshot(),
            retired_functions=pipeline.retired_functions,
            executable_entrypoint=executable_entrypoint,
        )

    pipeline = TranslationPipeline(
        data_manager=data_manager,
        source_names=source_names,
        funcs_childs=funcs_childs,
        logger=logger,
        llm_model=llm_model,
        verifier=verifier,
        params=params,
        checkpoint_hook=checkpoint_hook,
        ownership_suggestions=ownership_suggestions,
        excluded_sources=set(excluded_files),
        output_dir=output_dir,
        pending_accepted=pending_accepted,
        runtime_status=runtime_status,
        source_runtime_status=source_runtime_status,
        source_runtime_pass_cache=source_runtime_pass_cache,
        repair_records=repair_records,
        module_sources=checkpoint_state.module_sources,
        module_revision=checkpoint_state.module_revision,
        cargo_manifest_sections=checkpoint_state.cargo_manifest_sections,
        retired_functions=retired_functions,
    )
    pipeline.initialize_module_sources(results)
    pipeline.project_dependency_overrides = dict(dependency_overrides)
    pipeline._sync_dependency_overrides_to_verifier()
    atexit.register(pipeline.close)

    start_time = time.time()
    elapsed_time: Optional[float] = None
    project_kind = str(
        params.get("project_kind", "library") or "library"
    ).strip().lower()
    project_root, source_root = _resolve_project_root(
        cfg,
        compile_commands_path,
    )
    blackbox_root = os.path.join(output_dir, "blackbox")
    if project_kind == "executable":
        if not pretranslation_discovery_only:
            _prepare_blackbox_plan_workspace(blackbox_root)
    pretranslation_discovery_root = os.path.join(output_dir, "discovery")
    try:
        try:
            pretranslation_result = _run_pretranslation_stage(
                pipeline=pipeline,
                data_manager=data_manager,
                funcs_childs=funcs_childs,
                project_kind=project_kind,
                project_root=project_root,
                source_root=source_root,
                discovery_root=pretranslation_discovery_root,
                target_manifest=compile_target_resolution.to_manifest(),
                delivery_sources={
                    name for name in src_names if name not in set(excluded_files)
                },
                params=params,
                logger=logger,
            )
        except AcceptanceEvidenceError as exc:
            Path(pretranslation_discovery_root).mkdir(parents=True, exist_ok=True)
            report_path = Path(pretranslation_discovery_root) / "pretranslation_report.json"
            report_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "status": "blocked",
                        "message": f"invalid host acceptance evidence: {exc}",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            logger.error(
                "[PRETRANSLATION-BLOCKED] report=%s message=%s"
                % (report_path, exc)
            )
            sys.exit(1)
        if not pretranslation_result.can_translate:
            logger.error(
                "[PRETRANSLATION-BLOCKED] report=%s message=%s"
                % (
                    os.path.join(
                        pretranslation_discovery_root,
                        "pretranslation_report.json",
                    ),
                    pretranslation_result.message,
                )
            )
            sys.exit(1)
        if pretranslation_discovery_only:
            logger.info(
                "[PRETRANSLATION-DISCOVERY-ONLY] complete; function translation and "
                "blackbox were not started"
            )
            return
        checkpoint_hook()

        target_sources_env = os.getenv("TARGET_TEST_SOURCES", "").strip()
        target_sources = {
            x.strip() for x in target_sources_env.split(",") if x.strip()
        }
        excluded_source_set = set(excluded_files)

        default_target_sources = {
            name
            for name in sorted_funcs_depth.keys()
            if not should_exclude_translation_target(name, excluded_source_set)
        }
        filtered_test_names = [name for name in test_names if name not in excluded_source_set]

        ordered_sources = list(sorted_funcs_depth.items())
        if target_sources:
            active_target_sources = {
                name
                for name in target_sources
                if not should_exclude_translation_target(name, excluded_source_set)
            }
            dropped_target_sources = sorted(target_sources - active_target_sources)
            if dropped_target_sources:
                logger.info(
                    "[TARGET-SOURCES] drop excluded targets: "
                    + ",".join(dropped_target_sources)
                )
        else:
            active_target_sources = default_target_sources

        ordered_sources = [
            (name, depth)
            for name, depth in ordered_sources
            if name in active_target_sources
            and not should_exclude_translation_target(name, excluded_source_set)
        ]
        if target_sources:
            logger.info(f"[TARGET-SOURCES] only process: {sorted(active_target_sources)}")
        else:
            logger.info(
                "[TARGET-SOURCES] skip top-level excluded modules: "
                + ",".join(sorted(excluded_source_set))
            )

        if pipeline.ablation_random_order:
            rng = random.Random(pipeline.ablation_random_seed)
            rng.shuffle(ordered_sources)
            logger.info(
                "[SOURCE-ORDER] random order seed=%d order=%s"
                % (
                    pipeline.ablation_random_seed,
                    ",".join(name for name, _ in ordered_sources[:20]),
                )
            )
        else:
            # Dependency-first scheduling across modules: translate providers before callers.
            source_name_set = {name for name, _ in ordered_sources}
            dep_depth_cache: Dict[str, int] = {}
            dep_depth_visiting: Set[str] = set()

            def _dependency_depth(source_name: str) -> int:
                cached = dep_depth_cache.get(source_name)
                if cached is not None:
                    return cached
                if source_name in dep_depth_visiting:
                    return 0

                dep_depth_visiting.add(source_name)
                max_depth = 0
                for dep in include_dict.get(source_name, []) or []:
                    if dep not in source_name_set or dep == source_name:
                        continue
                    max_depth = max(max_depth, _dependency_depth(dep) + 1)
                dep_depth_visiting.remove(source_name)
                dep_depth_cache[source_name] = max_depth
                return max_depth

            # Keep convergence signal (historical failures), but only inside the same dependency layer.
            ordered_sources.sort(
                key=lambda kv: (
                    _dependency_depth(kv[0]),
                    -len(all_error_funcs_content.get(kv[0], {})),
                ),
            )
            logger.info(
                "[SOURCE-ORDER] dependency-first order="
                + ",".join(
                    f"{name}(d={_dependency_depth(name)},err={len(all_error_funcs_content.get(name, {}))})"
                    for name, _ in ordered_sources[:20]
                )
            )

        for test_source_name, funcs_depth in ordered_sources:
            pipeline.process_test_source(
                test_source_name=test_source_name,
                funcs_depth=funcs_depth,
                results=results,
                all_error_funcs_content=all_error_funcs_content,
                once_retry_count_dict=once_retry_count_dict,
            )
            pipeline._mark_module_end(test_source_name)
            set_error_count(active_error_count(all_error_funcs_content))
            save_checkpoint(
                results,
                once_retry_count_dict,
                all_error_funcs_content,
                output_dir,
                stats=_current_pipeline_stats(),
                dependency_overrides=pipeline.project_dependency_overrides,
                pending_accepted=pending_accepted,
                runtime_status=runtime_status,
                source_runtime_status=source_runtime_status,
                source_runtime_pass_cache=source_runtime_pass_cache,
                repair_records=repair_records,
                module_sources=pipeline.module_source_snapshot(),
                module_revision=pipeline.module_revision_metadata(),
                cargo_manifest_sections=pipeline.cargo_manifest_sections_snapshot(),
                retired_functions=pipeline.retired_functions,
                executable_entrypoint=executable_entrypoint,
            )

        executable_blackbox_report: Optional[Dict] = None
        module_integration_report: Optional[Dict] = None
        delivery_audit_report: Optional[Dict] = None
        if pipeline.export_verify_project:
            export_sources = [name for name in src_names if name in results]
            test_sources = [name for name in results.keys() if pipeline._is_test_source(name)]
            if not export_sources:
                export_sources = [
                    name for name in results.keys() if not pipeline._is_test_source(name)
                ]
            export_root = os.path.join(output_dir, "verify_project")
            entry_source = ""
            if project_kind == "executable":
                translated_entry_source = find_main_entry_source(results) or ""
                expected_entry_source = pretranslation_result.entry_source
                if translated_entry_source == expected_entry_source:
                    entry_source = expected_entry_source
                else:
                    logger.error(
                        "[EXECUTABLE-ENTRY-MISMATCH] discovery=%s translated=%s"
                        % (
                            expected_entry_source or "<missing>",
                            translated_entry_source or "<missing-or-ambiguous>",
                        )
                    )
                export_sources = select_export_sources(
                    archive=results,
                    preferred_sources=export_sources,
                    entry_source=entry_source,
                    is_test_source=pipeline._is_test_source,
                )
                if entry_source:
                    main_signature = infer_rust_main_signature(
                        str((results.get(entry_source) or {}).get("main", "") or "")
                    )
                    logger.info(
                        "[EXECUTABLE-MAIN-SIGNATURE] source=%s style=%s"
                        % (entry_source, main_signature.get("style", ""))
                    )
                    restored_wrapper = _matching_executable_wrapper(
                        executable_entrypoint,
                        archive=results,
                        entry_source=entry_source,
                        crate_name="verify_project",
                    )
                    if restored_wrapper:
                        logger.info(
                            "[EXECUTABLE-WRAPPER-RESTORE] source=%s fingerprint=%s"
                            % (
                                entry_source,
                                executable_entrypoint.get("entry_bucket_fingerprint", ""),
                            )
                        )
                    ok, msg = pipeline.export_archive_to_executable_project(
                        archive=results,
                        include_files=export_sources,
                        output_project_path=export_root,
                        crate_name="verify_project",
                        entry_source=entry_source,
                        main_signature=main_signature,
                        binary_wrapper_source=restored_wrapper or None,
                    )
                else:
                    ok, msg = False, "executable export requires exactly one translated main function"
            else:
                ok, msg = pipeline.export_archive_to_project(
                    archive=results,
                    include_files=export_sources,
                    output_project_path=export_root,
                    crate_name="verify_project",
                )
            if ok:
                exported_tests = False
                if test_sources:
                    test_ok, test_msg = pipeline.export_archive_tests_to_project(
                        archive=results,
                        include_test_files=test_sources,
                        output_project_path=export_root,
                        crate_name="verify_project",
                    )
                    if test_ok:
                        exported_tests = should_count_exported_tests(
                            has_original_test_dir=has_test,
                            export_succeeded=True,
                        )
                        logger.info(f"[EXPORT-PROJECT-TESTS] root={export_root} {test_msg}")
                    else:
                        logger.warning(f"[EXPORT-PROJECT-TESTS-SKIP] {test_msg}")
                logger.info(f"[EXPORT-PROJECT] root={export_root} {msg}")
                if project_kind != "executable":
                    module_integration_report = _run_module_integration_stage(
                        pipeline=pipeline,
                        results=results,
                        all_error_funcs_content=all_error_funcs_content,
                        output_dir=output_dir,
                        export_root=export_root,
                        export_sources=export_sources,
                        project_kind=project_kind,
                        entry_source="",
                        pretranslation_result=pretranslation_result,
                        plan=None,
                        exported_tests=exported_tests,
                        checkpoint_hook=checkpoint_hook,
                        logger=logger,
                    )
                else:
                    _prepare_blackbox_plan_workspace(blackbox_root)
                    project_discovery = pretranslation_result.project_discovery
                    inventory = pretranslation_result.project_inventory
                    capability_profiles = _blackbox_discovery_capability_profiles(params)
                    candidate_scripts = discover_candidate_test_assets(inventory)
                    if project_discovery is None:
                        plan = None
                        plan_error = "pre-translation project discovery is unavailable"
                        logger.warning(f"[PROJECT-DISCOVERY-FAIL] {plan_error}")
                    elif str(project_discovery.get("status", "") or "") == "blocked":
                        plan = None
                        plan_error = "project discovery blocked: " + json.dumps(
                            project_discovery.get("blockers") or [],
                            ensure_ascii=False,
                        )
                        logger.warning(f"[PROJECT-DISCOVERY-BLOCKED] {plan_error}")
                    else:
                        logger.info(
                            "[PROJECT-DISCOVERY-PASS] status=%s test_points=%d assets=%d"
                            % (
                                project_discovery.get("status", ""),
                                len(project_discovery.get("test_points") or []),
                                len(candidate_scripts),
                            )
                        )
                        logger.info(
                            "[BLACKBOX-PLAN-REQ] project_root=%s discovered_assets=%d"
                            % (project_root, len(candidate_scripts))
                        )
                        host_evidence = project_discovery.get("acceptance_evidence")
                        plan = None
                        plan_error = ""
                        if isinstance(host_evidence, dict):
                            plan, plan_error = materialize_host_acceptance_plan(
                                host_evidence,
                                project_root=project_root,
                                source_root=source_root,
                                rust_project_root=export_root,
                                project_discovery=project_discovery,
                                capability_profiles=capability_profiles,
                            )
                            if plan is not None:
                                logger.info(
                                    "[BLACKBOX-PLAN-HOST-EVIDENCE] cases=%d"
                                    % len(plan.get("cases") or [])
                                )
                            else:
                                logger.warning(
                                    "[BLACKBOX-PLAN-HOST-EVIDENCE-FALLBACK] %s"
                                    % plan_error
                                )
                        if plan is None:
                            plan_agent = pipeline._get_cc_mini_agent_instance(blackbox_root)
                            plan_schema_attempts, oracle_repair_attempts = _blackbox_plan_attempt_limits(params)
                            plan, plan_error = generate_plan_with_cc_mini(
                                plan_agent,
                                project_root=project_root,
                                source_root=source_root,
                                rust_project_root=export_root,
                                candidate_scripts=candidate_scripts,
                                output_plan_path=os.path.join(blackbox_root, "acceptance_plan.json"),
                                discovery_root=pretranslation_discovery_root,
                                max_validation_attempts=plan_schema_attempts,
                                max_oracle_repair_attempts=oracle_repair_attempts,
                                max_validation_calls=_blackbox_plan_validation_max_calls(params),
                                allow_weak_oracle_pass=bool(
                                    int(params.get("blackbox_allow_weak_oracle_pass", 0) or 0)
                                ),
                                project_discovery=project_discovery,
                                capability_profiles=capability_profiles,
                            )
                    if plan is None:
                        executable_blackbox_report = {
                            "schema_version": 1,
                            "status": "incomplete",
                            "semantic_status": "incomplete",
                            "strategy": "",
                            "message": "acceptance plan generation failed: " + str(plan_error),
                            "build": {"status": "not_run", "result": None},
                            "cases": [],
                            "repair_attempts": [],
                        }
                        write_blackbox_report(executable_blackbox_report, blackbox_root=blackbox_root)
                        logger.warning(f"[BLACKBOX-PLAN-FAIL] {plan_error}")
                    else:
                        plan = normalize_acceptance_plan(plan)
                        validation = validate_acceptance_plan(plan, blackbox_root=blackbox_root)
                        if not validation.ok:
                            executable_blackbox_report = {
                                "schema_version": 1,
                                "status": "incomplete",
                                "semantic_status": "incomplete",
                                "strategy": plan.get("strategy", ""),
                                "message": "acceptance plan validation failed: " + validation.message,
                                "build": {"status": "not_run", "result": None},
                                "cases": [],
                                "repair_attempts": [],
                            }
                            write_blackbox_report(executable_blackbox_report, blackbox_root=blackbox_root)
                            logger.warning(f"[BLACKBOX-PLAN-INVALID] {validation.message}")
                        else:
                            _, lock_path = _write_acceptance_plan_files(blackbox_root, plan)
                            logger.info(f"[BLACKBOX-PLAN-LOCK] {lock_path}")
                            module_integration_report = _run_module_integration_stage(
                                pipeline=pipeline,
                                results=results,
                                all_error_funcs_content=all_error_funcs_content,
                                output_dir=output_dir,
                                export_root=export_root,
                                export_sources=export_sources,
                                project_kind=project_kind,
                                entry_source=entry_source,
                                pretranslation_result=pretranslation_result,
                                plan=plan,
                                exported_tests=exported_tests,
                                checkpoint_hook=checkpoint_hook,
                                logger=logger,
                            )
                            executable_blackbox_report = run_acceptance_plan(plan, blackbox_root=blackbox_root)
                            repair_attempts = []
                            repair_ran = False
                            max_blackbox_repairs = max(0, int(params.get("blackbox_repair_max_attempts", 5)))
                            for attempt in range(1, max_blackbox_repairs + 1):
                                if not _blackbox_report_needs_rust_repair(executable_blackbox_report):
                                    break
                                repair_ran = True
                                repair_agent = pipeline._get_cc_mini_agent_instance(export_root)
                                if repair_agent is None:
                                    repair_attempts.append(
                                        {
                                            "attempt": attempt,
                                            "status": "skipped",
                                            "message": "CC-MINI repair agent unavailable",
                                        }
                                    )
                                    break
                                repair_plan_dir = Path(blackbox_root) / "repair_attempts"
                                repair_plan_dir.mkdir(parents=True, exist_ok=True)
                                repair_plan_path = repair_plan_dir / f"plan-{attempt:04d}.json"
                                try:
                                    repair_plan_path.unlink(missing_ok=True)
                                except OSError:
                                    pass
                                logger.info(f"[BLACKBOX-REPAIR-REQ] attempt={attempt}/{max_blackbox_repairs}")
                                repair_validator = register_blackbox_repair_validation_tool(
                                    repair_agent,
                                    locked_plan_path=Path(blackbox_root)
                                    / "acceptance_plan.lock.json",
                                    blackbox_root=blackbox_root,
                                    validation_root=Path(blackbox_root)
                                    / "repair_validation"
                                    / f"attempt-{attempt:04d}",
                                    workspace_root=export_root,
                                    snapshot_root=Path(blackbox_root)
                                    / "repair_snapshots"
                                    / f"attempt-{attempt:04d}",
                                    plan_candidate_path=repair_plan_path,
                                )
                                repair_validator.delivery_validator = lambda current_plan, call_root: _validate_repair_delivery(
                                    pipeline=pipeline, results=results,
                                    export_sources=export_sources, export_root=export_root,
                                    entry_source=entry_source, main_signature=main_signature,
                                    plan=current_plan, call_root=call_root,
                                    blackbox_root=blackbox_root,
                                )
                                rr_toolset = None
                                rr_registration_error = ""
                                try:
                                    rr_toolset = register_blackbox_rr_tools(
                                        repair_agent,
                                        workspace_root=export_root,
                                        diagnostics_root=Path(blackbox_root)
                                        / "repair_diagnostics"
                                        / f"attempt-{attempt:04d}",
                                    )
                                except Exception as exc:
                                    rr_registration_error = (
                                        f"{type(exc).__name__}: {exc}"
                                    )
                                    logger.warning(
                                        "[BLACKBOX-RR-UNAVAILABLE] "
                                        f"attempt={attempt} {rr_registration_error}"
                                    )
                                baseline_snapshot = (
                                    repair_validator.baseline_snapshot or {}
                                )
                                baseline_log = (
                                    "[BLACKBOX-REPAIR-SNAPSHOT] "
                                    f"attempt={attempt} checkpoint=baseline "
                                    f"status={baseline_snapshot.get('status', 'fail')} "
                                    f"path={baseline_snapshot.get('snapshot_path', '')}"
                                )
                                if baseline_snapshot.get("status") == "pass":
                                    logger.info(baseline_log)
                                else:
                                    logger.warning(
                                        baseline_log
                                        + " message="
                                        + str(
                                            baseline_snapshot.get("message", "")
                                            or ""
                                        )
                                    )
                                repair_process_baseline = _workspace_process_ids(Path(export_root))
                                rr_diagnostics = {}
                                try:
                                    repair_result = repair_agent.run_task(
                                        _build_blackbox_repair_task(
                                            plan,
                                            executable_blackbox_report,
                                            plan_candidate_path=str(repair_plan_path),
                                        ),
                                        acceptance_criteria=[
                                            "修复后必须让 acceptance plan 通过；若 plan 本身有误，"
                                            "把完整候选写到指定 plan_candidate_path，由 pipeline 校验并重新锁定；"
                                            "未提交 plan 候选时，finish 前必须省略 case_names 调用 "
                                            "ValidateBlackboxRepair，且完整结果必须为 pass。",
                                        ],
                                    )
                                finally:
                                    if rr_toolset is not None:
                                        rr_diagnostics = rr_toolset.summary()
                                        rr_toolset.close()
                                    repair_leaked_processes = _cleanup_new_workspace_processes(
                                        Path(export_root),
                                        repair_process_baseline,
                                    )
                                plan_candidate, plan_candidate_error = _load_blackbox_plan_candidate(
                                    str(repair_plan_path)
                                )
                                plan_relocked = False
                                if plan_candidate is not None and not plan_candidate_error:
                                    repaired_plan, plan_candidate_error = _materialize_blackbox_repair_plan(
                                        plan,
                                        plan_candidate,
                                        blackbox_root=blackbox_root,
                                    )
                                    if repaired_plan is not None:
                                        plan = repaired_plan
                                        _, lock_path = _write_acceptance_plan_files(blackbox_root, plan)
                                        plan_relocked = True
                                        logger.info(
                                            f"[BLACKBOX-PLAN-RELOCK] attempt={attempt} path={lock_path}"
                                        )
                                if plan_candidate_error:
                                    logger.warning(
                                        f"[BLACKBOX-PLAN-REPAIR-REJECT] attempt={attempt} "
                                        f"{plan_candidate_error}"
                                    )
                                if not plan_relocked:
                                    # Ignore any direct lock-file edits and restore the authoritative plan.
                                    _write_acceptance_plan_files(blackbox_root, plan)
                                executable_blackbox_report = run_acceptance_plan(plan, blackbox_root=blackbox_root)
                                if plan_candidate_error:
                                    executable_blackbox_report["plan_repair_error"] = plan_candidate_error
                                repair_attempts.append(
                                    {
                                        "attempt": attempt,
                                        "agent_error": str((repair_result or {}).get("error", "") or ""),
                                        "leaked_processes_cleaned": repair_leaked_processes,
                                        "plan_candidate": str(repair_plan_path)
                                        if plan_candidate is not None
                                        else "",
                                        "plan_relocked": plan_relocked,
                                        "plan_error": plan_candidate_error,
                                        "post_status": executable_blackbox_report.get("status"),
                                        "post_semantic_status": executable_blackbox_report.get("semantic_status"),
                                        "repair_validation_calls": repair_validator.calls,
                                        "repair_baseline_snapshot": copy.deepcopy(
                                            repair_validator.baseline_snapshot
                                        ),
                                        "repair_latest_snapshot": copy.deepcopy(
                                            repair_validator.latest_snapshot
                                        ),
                                        "repair_validation_report": str(
                                            (repair_validator.last_result or {}).get(
                                                "report_path", ""
                                            )
                                        ),
                                        "rr_diagnostics": rr_diagnostics,
                                        "rr_registration_error": rr_registration_error,
                                    }
                                )
                            executable_blackbox_report["repair_attempts"] = repair_attempts
                            if executable_blackbox_report.get("status") == "pass" and repair_ran:
                                executable_blackbox_report["pre_backfill_status"] = "pass"
                                executable_blackbox_report["pre_backfill_semantic_status"] = str(
                                    executable_blackbox_report.get("semantic_status", "pass") or "pass"
                                )
                                (
                                    backfill_ok,
                                    backfill_msg,
                                    backfilled_sources,
                                    backfill_removed_functions,
                                    backfill_normalized_retirements,
                                ) = _backfill_verify_project_sources(
                                    pipeline=pipeline,
                                    results=results,
                                    all_error_funcs_content=all_error_funcs_content,
                                    verify_project_root=export_root,
                                    entry_source=entry_source,
                                )
                                executable_blackbox_report["backfill"] = {
                                    "ok": backfill_ok,
                                    "message": backfill_msg,
                                    "sources": backfilled_sources,
                                    "removed_functions": backfill_removed_functions,
                                    "normalized_retirements": backfill_normalized_retirements,
                                }
                                if backfill_ok and backfill_removed_functions:
                                    warnings = list(executable_blackbox_report.get("warnings") or [])
                                    warnings.append(
                                        "blackbox backfill accepted removed function identities: "
                                        + ", ".join(backfill_removed_functions[:12])
                                    )
                                    executable_blackbox_report["warnings"] = warnings
                                if backfill_ok and backfill_normalized_retirements:
                                    warnings = list(executable_blackbox_report.get("warnings") or [])
                                    warnings.append(
                                        "blackbox backfill normalized stale retirement annotations: "
                                        + ", ".join(backfill_normalized_retirements[:12])
                                    )
                                    executable_blackbox_report["warnings"] = warnings
                                if backfill_ok:
                                    verified_wrapper, wrapper_error = _read_verified_binary_wrapper(
                                        export_root,
                                        crate_name="verify_project",
                                    )
                                    if wrapper_error:
                                        roundtrip_ok = False
                                        roundtrip_msg = wrapper_error
                                        roundtrip_report = {
                                            "schema_version": 1,
                                            "status": "incomplete",
                                            "semantic_status": "not_run",
                                            "message": wrapper_error,
                                            "cases": [],
                                        }
                                    else:
                                        (
                                            roundtrip_ok,
                                            roundtrip_msg,
                                            roundtrip_report,
                                        ) = _verify_backfilled_executable_blackbox_roundtrip(
                                            pipeline=pipeline,
                                            archive=results,
                                            include_files=export_sources,
                                            blackbox_root=blackbox_root,
                                            locked_plan=plan,
                                            entry_source=entry_source,
                                            main_signature=main_signature,
                                            binary_wrapper_source=verified_wrapper,
                                        )
                                    executable_blackbox_report["backfill_roundtrip"] = {
                                        "ok": roundtrip_ok,
                                        "message": roundtrip_msg,
                                        "report": roundtrip_report,
                                    }
                                    finalization_ok = roundtrip_ok
                                    finalization_msg = roundtrip_msg
                                    if roundtrip_ok:
                                        revision_commit = pipeline.commit_archive_revision(
                                            results,
                                            include_files=export_sources,
                                            origin="blackbox_backfill",
                                            allow_private_use_binding_deletions=True,
                                            allow_function_identity_deletions=bool(
                                                backfill_removed_functions
                                            ),
                                        )
                                        finalization_ok, finalization_msg = _record_blackbox_revision_commit(
                                            executable_blackbox_report,
                                            revision_commit,
                                        )
                                    if not finalization_ok:
                                        pipeline.cc_mini_fallback.discard_candidate_module_sources(
                                            results
                                        )
                                        pipeline.cc_mini_fallback.discard_candidate_manifest_sections(results)
                                    if finalization_ok:
                                        executable_blackbox_report["finalization_status"] = "pass"
                                        pipeline._refresh_retirement_statuses(
                                            results,
                                            allow_finalize=True,
                                        )
                                        save_checkpoint(
                                            results,
                                            once_retry_count_dict,
                                            all_error_funcs_content,
                                            output_dir,
                                            stats=_current_pipeline_stats(),
                                            dependency_overrides=pipeline.project_dependency_overrides,
                                            pending_accepted=pending_accepted,
                                            runtime_status=runtime_status,
                                            source_runtime_status=source_runtime_status,
                                            source_runtime_pass_cache=source_runtime_pass_cache,
                                            repair_records=repair_records,
                                            module_sources=pipeline.module_source_snapshot(),
                                            module_revision=pipeline.module_revision_metadata(),
                                            cargo_manifest_sections=pipeline.cargo_manifest_sections_snapshot(),
                                            retired_functions=pipeline.retired_functions,
                                            executable_entrypoint=executable_entrypoint,
                                        )
                                        logger.info(
                                            f"[BLACKBOX-BACKFILL-PASS] {backfill_msg}; {roundtrip_msg}"
                                        )
                                    else:
                                        if not roundtrip_ok:
                                            roundtrip_status = str(
                                                (roundtrip_report or {}).get("status", "incomplete")
                                                or "incomplete"
                                            )
                                            roundtrip_semantic = str(
                                                (roundtrip_report or {}).get(
                                                    "semantic_status",
                                                    "incomplete",
                                                )
                                                or "incomplete"
                                            )
                                            executable_blackbox_report["status"] = roundtrip_status
                                            executable_blackbox_report["semantic_status"] = roundtrip_semantic
                                            executable_blackbox_report["finalization_status"] = roundtrip_status
                                        else:
                                            executable_blackbox_report["status"] = "incomplete"
                                            executable_blackbox_report["semantic_status"] = "pass"
                                            executable_blackbox_report["finalization_status"] = "incomplete"
                                        logger.warning(
                                            f"[BLACKBOX-BACKFILL-FINALIZE-FAIL] {finalization_msg}"
                                        )
                                else:
                                    executable_blackbox_report["status"] = "incomplete"
                                    executable_blackbox_report["semantic_status"] = "pass"
                                    executable_blackbox_report["finalization_status"] = "incomplete"
                                    logger.warning(f"[BLACKBOX-BACKFILL-FAIL] {backfill_msg}")
                            if executable_blackbox_report.get("status") == "pass":
                                accepted_wrapper, wrapper_error = _read_verified_binary_wrapper(
                                    export_root,
                                    crate_name="verify_project",
                                )
                                if accepted_wrapper:
                                    executable_entrypoint.clear()
                                    executable_entrypoint.update(
                                        _build_executable_entrypoint_contract(
                                            archive=results,
                                            entry_source=entry_source,
                                            wrapper_source=accepted_wrapper,
                                            crate_name="verify_project",
                                        )
                                    )
                                    logger.info(
                                        "[EXECUTABLE-WRAPPER-CHECKPOINT] source=%s fingerprint=%s"
                                        % (
                                            entry_source,
                                            executable_entrypoint.get(
                                                "entry_bucket_fingerprint",
                                                "",
                                            ),
                                        )
                                    )
                                elif wrapper_error:
                                    logger.warning(
                                        f"[EXECUTABLE-WRAPPER-CHECKPOINT-SKIP] {wrapper_error}"
                                    )
                                pipeline._refresh_retirement_statuses(
                                    results,
                                    allow_finalize=True,
                                )
                                checkpoint_hook()
                            _normalize_blackbox_backfill_report_status(
                                executable_blackbox_report
                            )
                            write_blackbox_report(executable_blackbox_report, blackbox_root=blackbox_root)
                            logger.info(
                                "[BLACKBOX-RESULT] status=%s semantic=%s"
                                % (
                                    executable_blackbox_report.get("status"),
                                    executable_blackbox_report.get("semantic_status"),
                                )
                            )
                delivery_audit_report = audit_rust_delivery(
                    export_root,
                    delivery_contract=(
                        getattr(pretranslation_result, "translation_context", None)
                        or {}
                    ).get("delivery_contract")
                    or {},
                    retired_functions=pipeline.retired_functions,
                    output_path=os.path.join(output_dir, "delivery_audit.json"),
                )
                audit_log = (
                    "[DELIVERY-DIAGNOSTICS] status=%s issues=%d report=%s"
                    % (
                        delivery_audit_report.get("status", "fail"),
                        len(delivery_audit_report.get("violations") or []),
                        os.path.join(output_dir, "delivery_audit.json"),
                    )
                )
                if delivery_audit_report.get("status") == "pass":
                    logger.info(audit_log)
                else:
                    logger.warning(audit_log)
                if isinstance(executable_blackbox_report, dict):
                    _apply_delivery_audit_to_blackbox_report(
                        executable_blackbox_report,
                        delivery_audit_report,
                    )
                    write_blackbox_report(
                        executable_blackbox_report,
                        blackbox_root=blackbox_root,
                    )
            else:
                logger.warning(f"[EXPORT-PROJECT-SKIP] {msg}")

        elapsed_time = time.time() - start_time
        set_error_count(active_error_count(all_error_funcs_content))
        h, rem = divmod(elapsed_time, 3600)
        m, s = divmod(rem, 60)
        logger.info(
            "Total time: %02d:%02d:%02d, retries=%d, regenerations=%d, errors=%d"
            % (
                int(h),
                int(m),
                int(s),
                _current_pipeline_stats().total_retry_count,
                _current_pipeline_stats().total_regenerate_count,
                _current_pipeline_stats().total_error_count,
            )
        )
        logger.info(
            f"Verify cache: enabled={int(verify_cache_enabled)} hits={getattr(verifier, 'cache_hits', 0)} misses={getattr(verifier, 'cache_misses', 0)}"
        )
        cost_csv_path = pipeline.write_cost_csv(output_dir, global_elapsed_seconds=elapsed_time)
        if cost_csv_path:
            logger.info(f"[COST-CSV] saved to {cost_csv_path}")

        calculate_compile_pass_rates(
            output_dir,
            results,
            sorted_funcs_depth,
            data_manager,
            list(active_target_sources),
        )
        calculate_retry_pass_rates(
            output_dir,
            results,
            include_dict,
            once_retry_count_dict,
            list(active_target_sources),
        )
        try:
            generate_run_report = bool(int(params.get("generate_run_report", 1)))
            report_verify_cargo_test = bool(int(params.get("report_verify_cargo_test", 1)))
        except Exception:
            generate_run_report = True
            report_verify_cargo_test = True
        if generate_run_report:
            try:
                report = generate_translation_report(
                    output_dir,
                    verify=report_verify_cargo_test,
                )
                logger.info(
                    "[RUN-REPORT] status=%s report_json=%s report_md=%s"
                    % (
                        report.get("status"),
                        report.get("artifacts", {}).get("report.json"),
                        report.get("artifacts", {}).get("report.md"),
                    )
                )
            except Exception as exc:
                logger.warning(f"[RUN-REPORT-FAIL] {exc}")
        if not _executable_blackbox_exit_ok(project_kind, executable_blackbox_report):
            sys.exit(1)
        if (
            pipeline.export_verify_project
            and not _module_integration_exit_ok(project_kind, module_integration_report)
        ):
            sys.exit(1)
    finally:
        try:
            pipeline.write_cost_csv(output_dir, global_elapsed_seconds=elapsed_time)
        except Exception:
            pass
        pipeline.close()


if __name__ == "__main__":
    asyncio.run(main())
