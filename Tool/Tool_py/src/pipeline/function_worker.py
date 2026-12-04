"""Single-function translation worker loop.

This module contains the high-risk retry/regeneration loop for one function.
The code is intentionally moved mostly as-is from `TranslationPipeline` so the
main algorithm stays stable while the pipeline class becomes easier to scan.
"""

import copy
import hashlib
import json
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Protocol, Set

from prompts import get_trajectory
from models.llm_model import (
    CONTEXT_LENGTH_EXCEEDED,
    DEFAULT_MAX_PROMPT_LENGTH,
    context_length_error_comment,
)
from utils import (
    Memory,
    build_rust_ast_inventory,
    is_rust_snippet_brace_balanced,
    normalize_rust_module_name,
    remove_markdown_code_block,
    split_rust_top_level_items_structural,
)
from pipeline.stats import (
    increment_roundtrip_verify_failure_count,
    increment_roundtrip_verify_success_count,
    increment_error_count,
    increment_regenerate_count,
    increment_retry_count,
)
from pipeline.module_repair import (
    ModuleItemRepairProtocol,
    ModuleRepairContext,
    ModuleRepairItem,
)
from pipeline.cargo_manifest_policy import CargoManifestPolicy
from pipeline.structured_translation import (
    StructuredDiagnostic,
    StructuredModuleName,
    StructuredTranslationContext,
    StructuredTranslationProtocol,
    StructuredUnit,
)
from pipeline.rust_module_names import RustModuleNameRegistry
from pipeline.function_identity import (
    canonical_rust_identifier,
    function_ref_name,
    function_ref_owner,
    make_function_ref,
    rust_identifier_spelling,
    rust_identifiers_equal,
)
from pipeline.function_retirement import (
    extract_function_signature,
    has_retirement_marker,
    is_function_retirable,
)


@dataclass
class FunctionRunState:
    """Mutable state for one function translation attempt.

    This is the first explicit boundary around `process_func`. The long loop
    still exists, but helpers can now receive the exact state they need instead
    of reading and writing a broad pipeline `self` namespace.
    """

    test_source_name: str
    source_name: str
    func_name: str
    include_files: List[str]
    results: Dict[str, Dict[str, str]]
    all_error_funcs_content: Dict[str, Dict[str, str]]
    once_retry_count_dict: Dict[str, Dict[str, int]]
    pending_accepted: Dict[str, Dict[str, str]] = field(default_factory=dict)
    runtime_status: Dict[str, Dict[str, Dict[str, Any]]] = field(default_factory=dict)
    source_runtime_status: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    repair_records: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    retry_count: int = 0
    verify_invocations: int = 0
    func_start_time: float = 0.0
    last_template: str = ""
    last_feedback: str = ""
    last_detailed_compile_feedback: str = ""
    last_swe_feedback: str = ""
    last_verify_signature: str = ""
    committed_archive: Optional[Dict[str, Dict[str, str]]] = None
    working_archive: Optional[Dict[str, Dict[str, str]]] = None
    active_verify_include_files: List[str] = field(default_factory=list)
    last_verify_result: Any = None
    last_verify_scope: List[str] = field(default_factory=list)
    last_diagnostic_codes: Set[str] = field(default_factory=set)
    timeout_reached: bool = False
    forced_stop: bool = False
    forced_stop_reason: str = ""
    swe_regen_notes: List[str] = field(default_factory=list)
    editable_functions: List[str] = field(default_factory=list)
    loaded_function_refs: List[str] = field(default_factory=list)
    expandable_function_refs: List[str] = field(default_factory=list)
    scope_expansion_rounds: int = 0
    response_stage: str = "initial"
    response_allowed_functions: Optional[Set[str]] = None
    stagnant_verify_count: int = 0
    best_error_count: Optional[int] = None
    best_failing_archive: Optional[Dict[str, Dict[str, str]]] = None
    no_progress_retries: int = 0
    malformed_parse_retries: int = 0
    protocol_rejection_retries: int = 0
    repeat_signature_count: Dict[str, int] = field(default_factory=lambda: defaultdict(int))
    module_repair_context: Optional[ModuleRepairContext] = None
    structured_context: Optional[StructuredTranslationContext] = None
    structured_scope_drop_feedback: str = ""
    base_revision_id: str = ""
    cc_mini_fallback_requested: bool = False
    last_rejected_draft_context: str = ""

    def add_verify_invocations(self, amount: int) -> None:
        self.verify_invocations += int(amount or 0)

    def record_verify_feedback(
        self,
        *,
        summary_feedback: str,
        detailed_feedback: str = "",
        diagnostic_codes: Optional[Set[str]] = None,
        verify_result: Any = None,
        verify_scope: Optional[List[str]] = None,
    ) -> None:
        self.last_feedback = summary_feedback or ""
        self.last_detailed_compile_feedback = detailed_feedback or ""
        self.last_diagnostic_codes = set(diagnostic_codes or set())
        if verify_result is not None:
            self.last_verify_result = verify_result
        if verify_scope is not None:
            self.last_verify_scope = list(verify_scope)

    def request_stop(self, reason: str, feedback: str = "") -> None:
        self.forced_stop = True
        self.forced_stop_reason = str(reason or "")
        if feedback:
            self.last_feedback = feedback

    def clear_stop(self) -> None:
        self.forced_stop = False
        self.forced_stop_reason = ""

    def mark_timeout(self, feedback: str) -> None:
        self.timeout_reached = True
        self.last_feedback = feedback or ""

    def reset_retry_tracking(self) -> None:
        self.stagnant_verify_count = 0
        self.last_verify_signature = ""
        self.best_error_count = None
        self.best_failing_archive = None
        self.no_progress_retries = 0
        self.malformed_parse_retries = 0
        self.protocol_rejection_retries = 0

    def record_failed_candidate(
        self,
        candidate_archive: Dict[str, Dict[str, str]],
        *,
        error_count: int,
        has_new_destructive_ast_operation: bool,
        attempt_base_archive: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> bool:
        """Keep repair progress without retaining failed destructive edits."""
        if has_new_destructive_ast_operation:
            if self.best_error_count is None or error_count < self.best_error_count:
                self.best_error_count = error_count
            rollback_archive = (
                attempt_base_archive
                or self.best_failing_archive
                or self.committed_archive
                or self.working_archive
                or {}
            )
            self.working_archive = copy.deepcopy(rollback_archive)
            return True

        if self.best_error_count is None or error_count < self.best_error_count:
            self.best_error_count = error_count
            self.best_failing_archive = copy.deepcopy(candidate_archive)
            self.working_archive = candidate_archive
            return False

        self.working_archive = candidate_archive
        return False

    def record_swe_note(self, note: str, max_notes: int) -> None:
        text = (note or "").strip()
        if not text:
            return
        self.swe_regen_notes.append(text)
        self.swe_regen_notes = self.swe_regen_notes[-max(1, int(max_notes or 1)) :]


@dataclass(frozen=True)
class RuntimeTestRequest:
    """Input passed to the runtime test boundary after compile verification."""

    test_source_name: str
    source_name: str
    func_name: str
    include_files: List[str]
    archive: Dict[str, Dict[str, str]]
    manifest_sections: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class RuntimeTestResult:
    """Runtime test outcome, optionally carrying CC-MINI or test repair changes."""

    ok: bool
    message: str
    archive: Optional[Dict[str, Dict[str, str]]] = None
    manifest_sections: Optional[Dict[str, Any]] = None


class RuntimeTestRunner(Protocol):
    def run(self, request: RuntimeTestRequest) -> RuntimeTestResult:
        ...


@dataclass(frozen=True)
class RoundtripRepairRequest:
    """Input for immediate repair when archive backfill fails round-trip check."""

    state: FunctionRunState
    archive: Dict[str, Dict[str, str]]
    message: str
    manifest_sections: Optional[Dict[str, Any]] = None
    verify_result: Any = None
    attempt: int = 1
    max_attempts: int = 2


@dataclass(frozen=True)
class RoundtripRepairResult:
    """Outcome of one round-trip backfill repair attempt."""

    ok: bool
    archive: Optional[Dict[str, Dict[str, str]]] = None
    manifest_sections: Optional[Dict[str, Any]] = None
    message: str = ""


class RoundtripRepairRunner(Protocol):
    def run(self, request: RoundtripRepairRequest) -> RoundtripRepairResult:
        ...


class FailureRecordBuilder(Protocol):
    def build(self, **kwargs: Any) -> str:
        ...


class _LegacyRuntimeTestRunner:
    """Adapter that keeps the current TranslationPipeline behavior intact."""

    def __init__(self, pipeline):
        self.pipeline = pipeline

    def run(self, request: RuntimeTestRequest) -> RuntimeTestResult:
        ok, message, archive = self.pipeline._run_test_module_with_optional_swe_repair(
            test_source_name=request.test_source_name,
            source_name=request.source_name,
            func_name=request.func_name,
            include_files=request.include_files,
            archive=request.archive,
        )
        manifest_sections = request.manifest_sections
        if archive is not None:
            resolver = getattr(self.pipeline, "_candidate_manifest_sections", None)
            if callable(resolver):
                resolved = resolver(archive)
                if resolved is not None:
                    manifest_sections = resolved
        return RuntimeTestResult(
            ok=ok,
            message=message,
            archive=archive,
            manifest_sections=manifest_sections,
        )


class _LegacyFailureRecordBuilder:
    """Adapter for the existing failure-record formatter on TranslationPipeline."""

    def __init__(self, pipeline):
        self.pipeline = pipeline

    def build(self, **kwargs: Any) -> str:
        return self.pipeline._build_failure_record(**kwargs)


class _LegacyRoundtripRepairRunner:
    """Adapter that reuses the existing CC-MINI compile fallback for backfill repair."""

    def __init__(self, worker):
        self.worker = worker

    def run(self, request: RoundtripRepairRequest) -> RoundtripRepairResult:
        fallback = getattr(self.worker, "_attempt_cc_mini_agent_fallback", None)
        if not callable(fallback):
            return RoundtripRepairResult(ok=False, message="round-trip repair skipped: CC-MINI fallback unavailable")
        if request.verify_result is None:
            return RoundtripRepairResult(ok=False, message="round-trip repair skipped: verifier result unavailable")
        try:
            archive, message = fallback(
                test_source_name=request.state.test_source_name,
                source_name=request.state.source_name,
                func_name=request.state.func_name,
                include_files=list(request.state.include_files),
                base_archive=request.archive,
                verify_result=request.verify_result,
            )
        except Exception as exc:
            return RoundtripRepairResult(ok=False, message=f"round-trip repair exception: {exc}")
        manifest_sections = request.manifest_sections
        if archive is not None:
            resolver = getattr(self.worker, "_candidate_manifest_sections", None)
            if callable(resolver):
                resolved = resolver(archive)
                if resolved is not None:
                    manifest_sections = resolved
        return RoundtripRepairResult(
            ok=archive is not None,
            archive=archive,
            manifest_sections=manifest_sections,
            message=message or "",
        )


class FunctionTranslationWorker:
    """Run the translation, verification, repair, and fallback loop for one function."""

    def __init__(
        self,
        *,
        runtime_test_runner: Optional[RuntimeTestRunner] = None,
        roundtrip_repair_runner: Optional[RoundtripRepairRunner] = None,
        failure_record_builder: Optional[FailureRecordBuilder] = None,
        module_revision_committer=None,
        module_revision_resolver=None,
        manifest_sections_resolver=None,
        manifest_sections_snapshot=None,
        logger=None,
    ):
        self.runtime_test_runner = runtime_test_runner
        self.roundtrip_repair_runner = roundtrip_repair_runner
        self.failure_record_builder = failure_record_builder
        self.module_revision_committer = module_revision_committer
        self.module_revision_resolver = module_revision_resolver
        self.manifest_sections_resolver = manifest_sections_resolver
        self.manifest_sections_snapshot = manifest_sections_snapshot
        if logger is not None:
            self.logger = logger

    def _current_module_revision_id(self) -> str:
        resolver = getattr(self, "module_revision_resolver", None)
        if not callable(resolver):
            return ""
        metadata = resolver() or {}
        return str(metadata.get("revision_id", "") or "")

    @staticmethod
    def _structured_revision(archive: Dict[str, Dict[str, str]]) -> str:
        payload = json.dumps(archive or {}, ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha256(payload.encode("utf-8", errors="ignore")).hexdigest()
        return "R" + digest[:16]

    @classmethod
    def _structured_scope_revision(
        cls,
        archive: Dict[str, Dict[str, str]],
        loaded_function_refs: Iterable[str],
        expandable_function_refs: Iterable[str],
    ) -> str:
        payload = {
            "archive": cls._structured_revision(archive),
            "loaded": sorted(set(loaded_function_refs or [])),
            "expandable": sorted(set(expandable_function_refs or [])),
        }
        digest = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode(
                "utf-8",
                errors="ignore",
            )
        ).hexdigest()
        return "R" + digest[:16]

    @staticmethod
    def _structured_known_sources(
        archive: Dict[str, Dict[str, str]],
        include_files: List[str],
    ) -> tuple:
        ordered = []
        for source in list(include_files or []) + list((archive or {}).keys()):
            source = str(source or "").strip()
            if source and source not in ordered:
                ordered.append(source)
        return tuple(ordered)

    @staticmethod
    def _structured_module_names(sources: Iterable[str]) -> tuple:
        source_list = [
            str(source or "").strip()
            for source in sources
            if str(source or "").strip() and str(source or "").strip() != "Cargo.toml"
        ]
        registry = RustModuleNameRegistry(source_list)
        return tuple(
            StructuredModuleName(
                source=source,
                rust_module=registry.module_for_source(source),
            )
            for source in dict.fromkeys(source_list)
        )

    @staticmethod
    def _emitted_rust_function_name(code: str, fallback: str) -> str:
        match = re.search(
            r"\bfn\s+((?:r#)?[A-Za-z_][A-Za-z0-9_]*)\b",
            str(code or ""),
        )
        return match.group(1) if match else rust_identifier_spelling(fallback)

    def _resolve_structured_function_code(
        self,
        *,
        archive: Dict[str, Dict[str, str]],
        function_name: str,
        preferred_source: str,
        include_files: List[str],
    ) -> tuple[str, str, str, str]:
        storage_name = function_ref_name(function_name)
        owner = self._resolve_structured_function_owner(
            archive=archive,
            function_name=function_name,
            preferred_source=preferred_source,
            include_files=include_files,
        )
        if not owner:
            return "", storage_name, "", rust_identifier_spelling(storage_name)
        bucket = archive.get(owner, {}) or {}
        code = str(bucket.get(storage_name, "") or "")
        storage_key = storage_name
        if not code:
            for archive_key, candidate in bucket.items():
                if archive_key == "extra":
                    continue
                if rust_identifiers_equal(
                    self._emitted_rust_function_name(candidate, archive_key),
                    storage_name,
                ):
                    code = str(candidate or "")
                    storage_key = archive_key
                    break
        emitted_name = self._emitted_rust_function_name(code, storage_name)
        return owner, storage_key, code, emitted_name

    @staticmethod
    def _compact_function_symbol_summary(
        *,
        code: str,
        owner_extra: str,
    ) -> str:
        call_pattern = re.compile(
            r"(?<![A-Za-z0-9_.:])(?:[A-Za-z_][A-Za-z0-9_]*::)*"
            r"((?:r#)?[A-Za-z_][A-Za-z0-9_]*)\s*\("
        )
        ignored_calls = {
            "if",
            "for",
            "while",
            "loop",
            "match",
            "return",
            "Some",
            "None",
            "Ok",
            "Err",
        }
        calls = []
        for match in call_pattern.finditer(str(code or "")):
            name = match.group(1)
            canonical_name = name[2:] if name.startswith("r#") else name
            if (
                (not name.startswith("r#") and canonical_name in ignored_calls)
                or canonical_name in calls
            ):
                continue
            calls.append(canonical_name)
            if len(calls) >= 16:
                break

        declarations = []
        for item in split_rust_top_level_items_structural(
            str(owner_extra or ""),
            tmp_dir=None,
        ) or []:
            name = str(item.name or "").strip()
            if (
                item.item_type != "Function"
                and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                and re.search(rf"\b{re.escape(name)}\b", str(code or ""))
                and name not in declarations
            ):
                declarations.append(name)
                if len(declarations) >= 16:
                    break

        parts = []
        if calls:
            parts.append("calls: " + ", ".join(calls))
        if declarations:
            parts.append("module symbols: " + ", ".join(declarations))
        return "\n".join(parts) if parts else "symbols: (none detected)"

    def _build_function_summary_units(
        self,
        *,
        archive: Dict[str, Dict[str, str]],
        source_name: str,
        include_files: List[str],
        expandable_functions: Iterable[str],
        loaded_identities: Set[tuple[str, str]],
    ) -> List[StructuredUnit]:
        units: List[StructuredUnit] = []
        seen = set(loaded_identities)
        for function_name in expandable_functions or []:
            owner, storage_key, code, emitted_name = (
                self._resolve_structured_function_code(
                    archive=archive,
                    function_name=function_name,
                    preferred_source=source_name,
                    include_files=include_files,
                )
            )
            identity = (owner, function_ref_name(function_name))
            if not owner or not code.strip() or identity in seen:
                continue
            seen.add(identity)
            signature = extract_function_signature(code)
            if not signature:
                extractor = getattr(self, "_extract_function_signature", None)
                signature = extractor(code) if callable(extractor) else ""
            if not signature:
                continue
            symbols = self._compact_function_symbol_summary(
                code=code,
                owner_extra=str((archive.get(owner, {}) or {}).get("extra", "") or ""),
            )
            digest = hashlib.sha256(
                code.encode("utf-8", errors="ignore")
            ).hexdigest()[:12]
            summary = (
                f"{signature.rstrip(';')};\n"
                f"{symbols}\n"
                f"implementation: chars={len(code)} sha256={digest}"
            )
            units.append(
                StructuredUnit(
                    unit_id=f"X{len(units) + 1}",
                    owner=owner,
                    kind="function_summary",
                    name=emitted_name,
                    allow=("expand",),
                    code=summary,
                    storage_key=storage_key,
                )
            )
        return units

    def _function_ref_identity(
        self,
        *,
        archive: Dict[str, Dict[str, str]],
        function_ref: str,
        source_name: str,
        include_files: List[str],
    ) -> tuple[str, str]:
        name = function_ref_name(function_ref)
        owner = function_ref_owner(function_ref) or (
            self._resolve_structured_function_owner(
                archive=archive,
                function_name=function_ref,
                preferred_source=source_name,
                include_files=include_files,
            )
        )
        return owner, name

    def _sync_function_scope_state(
        self,
        run_state: FunctionRunState,
    ) -> None:
        loaded = []
        loaded_identities = set()
        for function_ref in run_state.editable_functions:
            identity = self._function_ref_identity(
                archive=run_state.working_archive or {},
                function_ref=function_ref,
                source_name=run_state.source_name,
                include_files=run_state.include_files,
            )
            if not all(identity) or identity in loaded_identities:
                continue
            loaded_identities.add(identity)
            loaded.append(make_function_ref(*identity))
        run_state.loaded_function_refs = loaded

        expandable = []
        seen_expandable = set()
        for function_ref in run_state.expandable_function_refs:
            identity = self._function_ref_identity(
                archive=run_state.working_archive or {},
                function_ref=function_ref,
                source_name=run_state.source_name,
                include_files=run_state.include_files,
            )
            if (
                not all(identity)
                or identity in loaded_identities
                or identity in seen_expandable
            ):
                continue
            seen_expandable.add(identity)
            expandable.append(make_function_ref(*identity))
        run_state.expandable_function_refs = expandable
        run_state.editable_functions = list(loaded)

    def _promote_scope_expansion_changes(
        self,
        *,
        run_state: FunctionRunState,
        context: StructuredTranslationContext,
        changes: Iterable[object],
    ) -> List[str]:
        units = context.unit_map()
        promoted = []
        for change in changes:
            if str(getattr(change, "action", "") or "") != "expand":
                continue
            unit = units.get(str(getattr(change, "ref", "") or ""))
            if unit is None or unit.kind != "function_summary":
                continue
            function_ref = make_function_ref(
                unit.owner,
                unit.storage_key or unit.name,
            )
            if function_ref not in run_state.editable_functions:
                run_state.editable_functions.append(function_ref)
                promoted.append(function_ref)
        self._sync_function_scope_state(run_state)
        return promoted

    @staticmethod
    def _handoff_scope_expansion_response(
        handoff_reason: str,
        context: Optional[StructuredTranslationContext],
    ) -> str:
        """Turn a handoff that names an available X* dependency into expansion."""
        if context is None or not str(handoff_reason or "").strip():
            return ""

        reason = str(handoff_reason or "")
        refs: List[str] = []
        for unit in context.units:
            if unit.kind != "function_summary" or "expand" not in unit.allow:
                continue
            aliases = (
                unit.unit_id,
                unit.name,
                f"{unit.owner}::{unit.name}",
            )
            if not any(
                re.search(
                    rf"(?<![A-Za-z0-9_]){re.escape(alias)}(?![A-Za-z0-9_])",
                    reason,
                    flags=re.IGNORECASE,
                )
                for alias in aliases
                if alias
            ):
                continue
            refs.append(unit.unit_id)

        if not refs:
            return ""
        units = "".join(f'<unit ref="{ref}" action="expand" />' for ref in refs)
        return f'<response v="1" rev="{context.revision}">{units}</response>'

    @staticmethod
    def _rejected_target_draft_context(
        context: Optional[StructuredTranslationContext],
        func_name: str,
        *,
        response: str = "",
    ) -> str:
        """Return only the rejected target draft, never unrelated invalid units."""
        if context is None:
            return ""
        if str(response or "").strip():
            recovered = StructuredTranslationProtocol().recover_rejected_unit_drafts(
                response,
                context,
            )
            for change in recovered:
                if change.kind not in {"function", "function_add"}:
                    continue
                if not rust_identifiers_equal(change.name, func_name):
                    continue
                code = str(change.code or "").strip()
                if code:
                    return (
                        f"Rejected target draft {change.owner}::{change.name}:\n{code}"
                    )
        for unit in context.units:
            if unit.kind != "draft_function":
                continue
            if not rust_identifiers_equal(unit.name, func_name):
                continue
            code = str(unit.code or "").strip()
            if code:
                return f"Rejected target draft {unit.owner}::{unit.name}:\n{code}"
        return ""

    def _resolve_structured_function_owner(
        self,
        *,
        archive: Dict[str, Dict[str, str]],
        function_name: str,
        preferred_source: str,
        include_files: List[str],
    ) -> str:
        storage_name = function_ref_name(function_name)
        explicit_owner = function_ref_owner(function_name)
        if (
            explicit_owner
            and explicit_owner in set(include_files)
            and explicit_owner in archive
        ):
            return explicit_owner
        data_manager = getattr(self, "data_manager", None)
        identity_owner = (
            data_manager.get_source_name_by_func_name(
                function_name,
                preferred_source=preferred_source,
                respect_scope=False,
            )
            if data_manager is not None
            else ""
        )
        if identity_owner and identity_owner in set(include_files):
            return identity_owner
        preferred_bucket = archive.get(preferred_source)
        if isinstance(preferred_bucket, dict) and storage_name in preferred_bucket:
            return preferred_source

        resolver = getattr(self, "_resolve_archive_owner_by_rust_function_name", None)
        if callable(resolver):
            owner = resolver(storage_name, archive, include_files)
            if owner:
                return owner

        matches = []
        for owner, bucket in (archive or {}).items():
            if not isinstance(bucket, dict):
                continue
            for archive_key, code in bucket.items():
                if archive_key == "extra":
                    continue
                emitted = self._emitted_rust_function_name(code, archive_key)
                if rust_identifiers_equal(
                    archive_key,
                    storage_name,
                ) or rust_identifiers_equal(emitted, storage_name):
                    matches.append(owner)
                    break
        unique = list(dict.fromkeys(matches))
        return unique[0] if len(unique) == 1 else ""

    @staticmethod
    def _structured_output_rules() -> str:
        return (
            "XML 回答协议（必须遵守）：\n"
            "最高优先级安全契约：safe Rust 是输出模式的结构约束，不是偏好或优化建议。"
            "请求中的 C 声明以及 R*/X* 只读 Rust 项可能包含 unsafe、裸指针或 c_void；"
            "它们只描述待迁移的旧接口，绝不构成照抄这些模式的许可。\n"
            "请求字段含义：id 是本轮引用句柄；owner 是 archive/source ID，只用于定位修改目标，不是 Rust import 路径；"
            "平级 `<module source=... rust=... import=... />` 给出唯一合法 Rust 模块名和 crate import 路径；"
            "新增 `use crate::...` 时必须逐字使用其中的 import，不要根据 owner 猜模块名；label 是 owner::name；"
            "allow 是该项允许的动作。allow=read 表示只读，禁止返回或修改。writable 之外的模块只读；"
            "唯一例外是 X* 的 expand 控制动作，它只请求加载函数正文，不直接修改模块。\n"
            "1. 整个回答必须是一个浅层 XML 文档，不要 Markdown、解释或 XML 之外的文字。"
            "通常 unit 直接包含代码；只有 action=retire 的 unit 包含 signature/reason/caller_action 三个子元素。\n"
            "2. 回答必须以 `<response` 开头；第一行必须是完整的 "
            "`<response v=\"1\" rev=\"COPY_REQUEST_REV\">`，其中 rev 原样复制请求的 rev。"
            "开始标签必须在第一个 `<unit>` 之前写出 `>`。最后一行必须是 `</response>`。\n"
            "3. 禁止只返回 `v=\"1\" rev=...` 后直接写 `<unit>`；禁止省略 `<response` 或它的 `>`。\n"
            "4. 只返回有修改的项。每项修改都必须写请求中已有的 ref，action 必须从该请求项的 allow 中选择："
            "`<unit ref=\"F1\" action=\"ALLOWED_ACTION\">RUST_CODE</unit>`。\n"
            "5. F* 使用 add/replace 时，unit 的 CDATA 中只能有一个完整函数定义；使用 retire 时按第15条返回结构化字段。"
            "模块级 use/struct/impl/static 等不能放进 F*；"
            "A* 是其 label 所示模块的新增槽位，需要新增时写 `<unit ref=\"A1\" action=\"add\">NEW_MODULE_ITEMS</unit>`。"
            "不要自行填写 owner。一个 A* unit 可包含一个或多个完整 Rust AST item，也可把相互依赖的"
            "新辅助函数与 use/struct/impl/static 等声明放在同一个 unit。A* 仍禁止 extern 块和 foreign function，"
            "并且不能覆盖已有函数；修改已有函数必须使用其普通 F* ref。"
            "已有函数使用普通 F* replace；新增顶层辅助函数使用 kind=function_add 且 "
            "repeatable=true 的 F* 能力句柄。可重复返回同一 ref 任意次，每个 unit 只能包含"
            "一个完整函数，并使用真实的新函数名。例如需要两个 helper 时，连续返回两个 "
            "`<unit ref=\"F2\" action=\"add\">...</unit>`。\n"
            "5.1. 生成阶段必须先完成目标函数的声明闭包；逐个检查 F* 的参数、返回类型、泛型约束、字段访问和函数体中使用的类型、"
            "type alias、trait、const/static、use 和 impl。若某个必要 Rust 声明在请求中的现有 M*/R* 项里不存在，"
            "必须在同一回答中使用对应 owner 的 A* 添加完整、可解析的 safe Rust 模块项；"
            "A* 可以包含多个相互依赖的新 helper 与非函数声明。"
            "不能假设后续函数会补声明；F* 或 retire 的 signature 不能先引用尚未存在的类型。"
            "如果通过安全接口替换旧 C 指针类型，必须在同一回答中同步替换直接依赖的 F*/M*，使整个声明闭包一致。\n"
            "6. 替换或删除已有 non-function 项必须使用请求提供的 M* ref；删除写 "
            "`<unit ref=\"M1\" action=\"delete\" />`。replace 必须保留该项原有的 trait/impl/module 内部成员；"
            "不要通过返回不完整定义来隐式删除成员。不得创建新模块或新 Rust 文件。\n"
            "7. P1 是 Cargo.toml 的依赖增量槽位。只有确实需要新增或更新外部 crate 时才返回 "
            "`<unit ref=\"P1\" action=\"add\">[dependencies] crate_name = \"version\"</unit>`，"
            "实际 TOML 内容和其他非 delete unit 一样放进 CDATA。"
            "P1 只能包含 `[dependencies]` 和本次新增或更新的依赖；系统会保留已有依赖。"
            "不要返回 package、workspace、lib、bin、features 或其他 Cargo section。\n"
            "8. 每个 add/replace unit 的内容都必须按请求中 unit 的示例放进 CDATA，并且代码必须完整可解析；"
            "retire unit 不返回代码体。每个 unit 都是原子事务：F* 混入 use/struct/其他函数，或 A* 尝试覆盖已有函数时，"
            "系统会拒绝整个回答，不会只保留其中一部分。\n"
            "9. 必须使用 safe Rust。禁止 `unsafe fn`、`unsafe {...}`、raw pointer（*mut/*const）、"
            "extern C、c_void、void* 以及 std::ffi/core::ffi/libc 的 FFI 风格实现。"
            "该禁令同时适用于 F*、A* 和 M*，不能先提交不安全类型再等待后续修复。"
            "若旧接口本身不安全，使用本轮提供的跨模块 F*/M*/A* 一次性重构受影响的类型和直接依赖；"
            "若当前 writable 范围内仍无法用安全抽象保持语义，必须返回 handoff，不要输出不安全实现。\n"
            "10. C 指针只表示源语义，不是 Rust 输出模板。常见安全映射：`const T*` -> `&T`/`&[T]`，"
            "`T*` -> `&mut T`/`&mut [T]`，`char*` -> `&str`/`String`，buffer+length -> slice/Vec。"
            "文件句柄使用 `std::fs::File` 的安全借用；不要使用 libc、FromRawFd、fstat 或裸 fd 转换。\n"
            "11. 小型且只在目标函数内使用的辅助逻辑优先写成 closure 或局部函数；"
            "如果辅助函数需要被其他函数调用，或应作为模块级 API 保存，可以将一个或多个全新 helper "
            "放入对应 owner 的 A*，也可以重复使用请求提供的 repeatable function_add F* 能力句柄。"
            "A* 和 function_add 都只能新增，不能覆盖已有函数；不要自行猜测新的 ref。\n"
            "11.1. X* 是间接关联函数的摘要，只包含完整签名、紧凑符号信息和实现指纹，不包含函数体。"
            "如果现有 F*/M*/A* 足以完成修改，不要返回 X*。如果确实必须查看或修改某个 X*，"
            "本轮只返回一个纯扩展回答，可同时列出所有需要的 X*："
            "`<response v=\"1\" rev=\"COPY_REQUEST_REV\"><unit ref=\"X1\" action=\"expand\" />"
            "<unit ref=\"X2\" action=\"expand\" /></response>`。"
            "expand unit 不得包含代码，也不能与代码修改、retire 或 handoff 混合。"
            "系统下一轮会把这些函数作为完整可写 F* 返回；不要猜测其函数体，也不要因摘要不足而 handoff。\n"
            "12. 优先使用请求中已有依赖和 Rust 标准库。若诊断明确显示所需外部 crate 未声明，"
            "必须在返回使用该 crate 的 Rust 代码时同时通过 P1 添加最小依赖；不要添加与诊断无关的 crate。\n"
            "13. 输出前自检：只使用下方列出的 writable ref；普通 F* 恰好一个完整函数；"
            "A* 只包含需要新增且完整可解析的模块项，其中的辅助函数名不得与已有函数冲突；"
            "逐个检查所有返回 unit，任何 unit 中都不得出现 unsafe、raw pointer、c_void、void* 或 extern C。"
            "如果只改 F1 会迫使它继续使用不安全签名，必须同步 replace 请求中提供的依赖 F*/M*，"
            "不要保留或复制旧指针接口。\n"
            "14. 修改共享数据表示时必须保持表示闭合：每个索引、句柄、ID 或引用都必须有明确的拥有者和解析机制，"
            "父子关系、根节点与节点存储必须采用同一种可解析模型。禁止提交只能编译、但无法从容器解析或更新关系的"
            "半成品表示；应在同一回答中同步修改所有受影响的 F*/M*。\n"
            "15. F* 若允许 retire，可在旧 C 函数已被安全 Rust 所有权/API 完整取代、C 专用 malloc/free 生命周期钩子已无调用必要、"
            "或测试只验证已不存在的 C 分配失败机制时退休。不能仅因实现困难、出现指针或暂时编译失败而退休。"
            "退休不是删除：返回 `<unit ref=\"F1\" action=\"retire\">`，内部必须含非空的 `<reason>REASON_XML_ESCAPED</reason>` "
            "和 `<caller_action>CALLER_ACTION_XML_ESCAPED</caller_action>`；如果请求中的该 F* 尚无 Rust 定义，还必须含 "
            "`<signature>SAFE_SIGNATURE_XML_ESCAPED</signature>`。这三个文本元素中的 &、<、> 都必须按 XML 转义。"
            "已有不安全签名需要迁移时也可提供安全新签名。"
            "不要返回函数体，系统会生成统一占位体；所有直接调用方必须按 caller_action 在同一事务或后续调度中改写，"
            "禁止重新启用已退休函数。测试退休后系统保留 #[test] 并增加 #[ignore]。\n"
            "正确回答骨架（RUST_* 表示放在 CDATA 中的完整 Rust 代码）：\n"
            "<response v=\"1\" rev=\"COPY_REQUEST_REV\">\n"
            "  <unit ref=\"F1\" action=\"ALLOWED_ACTION\">RUST_FUNCTION</unit>\n"
            "  <unit ref=\"A1\" action=\"add\">RUST_NEW_MODULE_ITEMS</unit>\n"
            "  <unit ref=\"P1\" action=\"add\">[dependencies] DEPENDENCY_PATCH</unit>\n"
            "</response>\n"
            "作用域扩展回答骨架：\n"
            "<response v=\"1\" rev=\"COPY_REQUEST_REV\">\n"
            "  <unit ref=\"X1\" action=\"expand\" />\n"
            "</response>\n"
            "退休回答骨架：\n"
            "<response v=\"1\" rev=\"COPY_REQUEST_REV\">\n"
            "  <unit ref=\"F1\" action=\"retire\">\n"
            "    <signature>pub fn obsolete(input: &amp;mut State)</signature>\n"
            "    <reason>状态已由 State 的所有权管理，旧释放钩子不再有语义作用。</reason>\n"
            "    <caller_action>删除调用；让 State 在作用域结束时自动释放。</caller_action>\n"
            "  </unit>\n"
            "</response>\n"
            "若当前 writable 范围不足，只返回："
            "`<response v=\"1\" rev=\"COPY_REQUEST_REV\"><handoff>ROOT_CAUSE_XML_ESCAPED</handoff></response>`。"
            "handoff 根因必须是合法 XML 文本：`&`、`<`、`>` 分别写成 `&amp;`、`&lt;`、`&gt;`。"
            "例如 Rust 的 `Option<Box<Node>>` 应写成 `Option&lt;Box&lt;Node&gt;&gt;`，"
            "`&T` 应写成 `&amp;T`；不能把这些符号原样放入 `<handoff>`。"
        )

    def _build_writable_non_function_units(
        self,
        *,
        archive: Dict[str, Dict[str, str]],
        writable_sources: List[str],
    ) -> tuple[List[StructuredUnit], List[ModuleRepairItem]]:
        """Expose existing module items as stable replace targets during generation."""
        params = getattr(self, "params", {}) or {}
        item_limit = max(
            1,
            int(params.get("structured_editable_non_function_limit", 24)),
        )
        char_limit = max(
            4000,
            int(params.get("structured_editable_non_function_chars", 32000)),
        )
        units: List[StructuredUnit] = []
        context_items: List[ModuleRepairItem] = []
        used_chars = 0

        for owner in writable_sources:
            extra = str((archive.get(owner, {}) or {}).get("extra", "") or "")
            parsed_items = split_rust_top_level_items_structural(extra, tmp_dir=None) or []
            identities = [
                (item.item_type, item.name, item.cfg_key, item.canonical)
                for item in parsed_items
                if item.item_type != "Function" and item.code.strip()
            ]
            identity_counts = {
                identity: identities.count(identity) for identity in set(identities)
            }
            for item in parsed_items:
                if item.item_type == "Function" or not item.code.strip():
                    continue
                identity = (item.item_type, item.name, item.cfg_key, item.canonical)
                # An ambiguous duplicate cannot be safely addressed by the current
                # structural replacement primitive; leave it readonly for repair.
                if identity_counts.get(identity, 0) != 1:
                    continue
                if len(units) >= item_limit or used_chars + len(item.code) > char_limit:
                    return units, context_items
                handle = f"M{len(units) + 1}"
                canonical_hash = hashlib.sha256(
                    f"{item.item_type}:{item.canonical}".encode(
                        "utf-8", errors="ignore"
                    )
                ).hexdigest()
                units.append(
                    StructuredUnit(
                        unit_id=handle,
                        owner=owner,
                        kind=item.item_type,
                        name=item.name,
                        allow=("replace", "delete"),
                        code=item.code.strip(),
                    )
                )
                context_items.append(
                    ModuleRepairItem(
                        handle=handle,
                        source_name=owner,
                        item_type=item.item_type,
                        name=item.name,
                        cfg_key=item.cfg_key,
                        canonical_hash=canonical_hash,
                        code=item.code,
                        occurrence=0,
                    )
                )
                used_chars += len(item.code)
        return units, context_items

    def _append_function_add_slots(
        self,
        units: List[StructuredUnit],
        writable_sources: List[str],
        function_index: int,
    ) -> int:
        """Add one repeatable helper-function capability per writable module."""
        for owner in writable_sources:
            units.append(
                StructuredUnit(
                    unit_id=f"F{function_index}",
                    owner=owner,
                    kind="function_add",
                    name="new_helper",
                    allow=("add",),
                    code="",
                    repeatable=True,
                )
            )
            function_index += 1
        return function_index

    @staticmethod
    def _function_unit_actions(name: str, has_existing_code: bool) -> tuple[str, ...]:
        implementation_action = "replace" if has_existing_code else "add"
        if is_function_retirable(name):
            return implementation_action, "retire"
        return (implementation_action,)

    @staticmethod
    def _target_function_action_instruction(unit: StructuredUnit) -> str:
        implementation_action = unit.allow[0]
        if "retire" in unit.allow:
            return (
                f'F1 must use action="{implementation_action}" for an implementation, '
                'or action="retire" when the retirement criteria are met.'
            )
        return (
            f'F1 must use action="{implementation_action}" and return a complete '
            f'implementation. Function {unit.name} is a program entrypoint and cannot be retired.'
        )

    def _collect_shared_declaration_function_refs(
        self,
        *,
        source_name: str,
        target_name: str,
        archive: Dict[str, Dict[str, str]],
        include_files: List[str],
    ) -> List[str]:
        """Return completed functions coupled to shared module declarations.

        A replaceable struct/type/trait is a module-level contract. Functions
        that mention that contract must be available in the same edit scope;
        otherwise a locally valid declaration change can leave already emitted
        callers on an incompatible representation. Cross-module expansion only
        follows explicit crate imports, avoiding global guesses from common type
        names such as Node or Item.
        """
        if source_name not in set(include_files or []):
            return []
        bucket = archive.get(source_name)
        if not isinstance(bucket, dict):
            return []

        declaration_names: Set[str] = set()
        extra = str(bucket.get("extra", "") or "")
        for item in split_rust_top_level_items_structural(extra, tmp_dir=None) or []:
            if item.item_type == "Function" or not item.code.strip():
                continue
            name = str(item.name or "").strip()
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                declaration_names.add(name)
        if not declaration_names:
            return []

        registry = RustModuleNameRegistry(archive.keys())
        source_module = registry.module_for_source(source_name)
        refs: List[str] = []
        owners = [source_name] + [
            owner
            for owner in include_files or []
            if owner != source_name and owner in archive
        ]
        for owner in owners:
            owner_bucket = archive.get(owner)
            if not isinstance(owner_bucket, dict):
                continue
            relevant_names = set(declaration_names)
            if owner != source_name:
                imported_names: Set[str] = set()
                owner_extra = str(owner_bucket.get("extra", "") or "")
                for item in split_rust_top_level_items_structural(
                    owner_extra,
                    tmp_dir=None,
                ) or []:
                    if item.item_type != "Use":
                        continue
                    compact = re.sub(r"\s+", "", item.code)
                    if f"crate::{source_module}" not in compact:
                        continue
                    imported_names.update(
                        name
                        for name in declaration_names
                        if re.search(rf"\b{re.escape(name)}\b", item.code)
                    )
                relevant_names = imported_names
            if not relevant_names:
                continue

            for archive_name, code in owner_bucket.items():
                if archive_name == "extra" or (
                    owner == source_name and archive_name == target_name
                ):
                    continue
                code_text = str(code or "")
                if not code_text.strip():
                    continue
                if any(
                    re.search(rf"\b{re.escape(name)}\b", code_text)
                    for name in relevant_names
                ):
                    refs.append(
                        make_function_ref(owner, function_ref_name(archive_name))
                    )
        return refs

    @staticmethod
    def _structured_writable_ref_summary(units: Iterable[StructuredUnit]) -> str:
        writable = []
        expandable = []
        for unit in units:
            if "expand" in unit.allow:
                expandable.append(f"{unit.unit_id}={unit.owner}::{unit.name}")
                continue
            actions = [action for action in unit.allow if action != "read"]
            if actions:
                suffix = "(repeatable)" if unit.repeatable else ""
                writable.append(f"{unit.unit_id}={'/'.join(actions)}{suffix}")
        refs = ", ".join(writable) if writable else "(none)"
        summary = (
            f"Writable refs this request: {refs}. "
            "只允许返回这些 ref；不要返回未列出的 ref，也不要猜测新的 M*/A*/F*/P* 句柄。"
        )
        if expandable:
            summary += (
                " Expandable function summaries: "
                + ", ".join(expandable)
                + ". X* 只能使用 expand，且必须单独作为纯扩展回答返回。"
            )
        return summary

    @staticmethod
    def _structured_function_name_summary(units: Iterable[StructuredUnit]) -> str:
        functions = [
            f"{unit.unit_id}={unit.name}"
            for unit in units
            if unit.kind == "function" and unit.name
        ]
        helper_slots = [
            unit.unit_id
            for unit in units
            if unit.kind == "function_add" and unit.name
        ]
        if not functions:
            summary = ""
        else:
            summary = (
                "Exact function names: " + ", ".join(functions) + ". "
                "函数名是接口契约，必须逐字保持大小写；不要自动改成 snake_case。"
                "这些已有函数只能使用对应普通 F* unit 的 add/replace；"
                "不要用 function_add 槽位覆盖已有函数。"
            )
        if helper_slots:
            summary += (
                (" " if summary else "")
                + "repeatable function_add capabilities: "
                + ", ".join(helper_slots)
                + ". 可重复使用同一 ref 新增任意数量的顶层辅助函数；"
                "每个 unit 仍只能包含一个完整函数，新函数名由函数定义决定。"
            )
        raw_names = [
            unit.name
            for unit in units
            if unit.kind == "function" and str(unit.name or "").startswith("r#")
        ]
        if raw_names:
            summary += (
                (" " if summary else "")
                + "Rust raw identifier spellings are mandatory for: "
                + ", ".join(raw_names)
                + ". `r#` 只是 Rust 关键字转义，不属于 C 函数身份；"
                "函数声明和所有 Rust 调用必须保留该拼写，禁止改名。"
            )
        return summary

    @staticmethod
    def _should_request_protocol_fallback(
        *,
        enabled: bool,
        rejection_tag: str,
        rejection_retries: int,
        retry_limit: int,
    ) -> bool:
        return (
            bool(enabled)
            and rejection_tag == "PROTOCOL-REJECT"
            and rejection_retries >= max(1, int(retry_limit or 1))
        )

    @staticmethod
    def _structured_rejection_log_tag(message: str) -> str:
        normalized = str(message or "").lower()
        if normalized.startswith("handoff_to_swe:"):
            return "LLM-HANDOFF"
        if (
            "违反 safe rust 约束" in normalized
            or "包含被禁止类型" in normalized
            or "forbidden safe rust" in normalized
        ):
            return "POLICY-REJECT"
        if "repair 响应未改变任何函数或模块项" in normalized:
            return "REPAIR-NOOP"
        return "PROTOCOL-REJECT"

    @staticmethod
    def _generation_response_requires_regen(
        response_stage: str,
        rejection_tag: str,
    ) -> bool:
        return (
            str(response_stage or "").lower() in {"initial", "regen"}
            and rejection_tag == "POLICY-REJECT"
        )

    @staticmethod
    def _structured_code_for_trajectory(
        response: str,
        context: Optional[StructuredTranslationContext],
    ) -> str:
        if context is None:
            return str(response or "")
        parsed = StructuredTranslationProtocol().parse_response(response, context)
        if not parsed.is_structured or parsed.error:
            return str(response or "")
        code = "\n\n".join(
            change.code.strip()
            for change in parsed.changes
            if change.code.strip()
        )
        return code or str(response or "")

    def _build_initial_structured_context(
        self,
        *,
        prompt_ctx,
        archive: Dict[str, Dict[str, str]],
        source_name: str,
        func_name: str,
        include_files: List[str],
        editable_functions: Optional[List[str]] = None,
        expandable_functions: Optional[List[str]] = None,
        instruction_notes: Optional[List[str]] = None,
        readonly_dependency_signature_hints: str = "",
    ) -> StructuredTranslationContext:
        units = [
            unit
            for unit in list(getattr(prompt_ctx, "structured_units", []) or [])
            if not (
                unit.language == "rust"
                and unit.kind.lower()
                in {"function", "function_add", "function_summary"}
            )
        ]
        existing_code = str((archive.get(source_name, {}) or {}).get(func_name, "") or "")
        target = StructuredUnit(
            unit_id="F1",
            owner=source_name,
            kind="function",
            name=self._emitted_rust_function_name(existing_code, func_name),
            allow=self._function_unit_actions(func_name, bool(existing_code.strip())),
            code=existing_code,
            storage_key=func_name,
        )
        target_index = next(
            (index for index, unit in enumerate(units) if unit.unit_id == "F1"),
            -1,
        )
        if target_index >= 0:
            units[target_index] = target
        else:
            units.insert(0, target)
        writable_sources = [source_name]
        seen_function_identities = {(source_name, func_name)}
        function_index = 2
        for function_name in editable_functions or []:
            storage_name = function_ref_name(function_name)
            ref_owner = function_ref_owner(function_name)
            if storage_name == func_name and (
                not ref_owner or ref_owner == source_name
            ):
                continue
            owner, storage_key, existing, emitted_name = (
                self._resolve_structured_function_code(
                    archive=archive,
                    function_name=function_name,
                    preferred_source=source_name,
                    include_files=include_files,
                )
            )
            if not owner:
                owner = self.data_manager.get_source_name_by_func_name(
                    function_name,
                    preferred_source=source_name,
                    respect_scope=False,
                )
            if not owner:
                continue
            identity = (owner, storage_name)
            if identity in seen_function_identities:
                continue
            seen_function_identities.add(identity)
            units.append(
                StructuredUnit(
                    unit_id=f"F{function_index}",
                    owner=owner,
                    kind="function",
                    name=emitted_name,
                    allow=self._function_unit_actions(storage_name, bool(existing.strip())),
                    code=existing,
                    storage_key=storage_key,
                )
            )
            function_index += 1
            if owner not in writable_sources:
                writable_sources.append(owner)

        units.extend(
            self._build_function_summary_units(
                archive=archive,
                source_name=source_name,
                include_files=include_files,
                expandable_functions=expandable_functions or [],
                loaded_identities=seen_function_identities,
            )
        )

        # Non-function declarations selected by the AST relevance pass often
        # define the shared type contract even when their module has no direct
        # call-graph edge. Make those existing modules writable as well so a
        # safe migration can update the contract instead of copying it locally.
        include_set = set(include_files)
        for unit in units:
            if (
                unit.language == "rust"
                and unit.kind.lower()
                not in {"function", "function_add", "function_summary"}
                and unit.owner in archive
                and unit.owner in include_set
                and unit.owner not in writable_sources
            ):
                writable_sources.append(unit.owner)

        function_index = self._append_function_add_slots(
            units,
            writable_sources,
            function_index,
        )

        editable_module_units, editable_module_items = (
            self._build_writable_non_function_units(
                archive=archive,
                writable_sources=writable_sources,
            )
        )
        editable_module_codes = {
            (unit.owner, unit.code.strip()) for unit in editable_module_units
        }
        units = [
            unit
            for unit in units
            if not (
                unit.language == "rust"
                and unit.kind.lower()
                not in {"function", "function_add", "function_summary"}
                and (unit.owner, unit.code.strip()) in editable_module_codes
            )
        ]
        units.extend(editable_module_units)
        for add_index, owner in enumerate(writable_sources, start=1):
            units.append(
                StructuredUnit(
                    unit_id=f"A{add_index}",
                    owner=owner,
                    kind="module_items",
                    name="new_module_items",
                    allow=("add",),
                    code="",
                )
            )
        units.append(self._cargo_dependencies_unit(archive))

        known_sources = list(self._structured_known_sources(archive, include_files))
        if "Cargo.toml" not in known_sources:
            known_sources.append("Cargo.toml")

        instruction_parts = [
            str(getattr(prompt_ctx, "structured_instruction", "") or "").strip(),
            self._structured_output_rules(),
            (
                "本轮只把目标函数、直接依赖和显式扩展过的函数作为完整 writable F*。"
                "其他间接调用或共享声明关联函数仅以 X* 签名摘要提供；确需其正文或修改权限时先请求 expand。"
                "M* 是现存非函数 AST 项的完整替换入口；当旧类型、type alias、trait、impl、static 或 use "
                "迫使函数使用裸指针时，应通过 M* replace 与相关 F* 同轮完成安全接口族改写。"
                "A* 仅用于确实新增的模块项，不要用 A* 重复定义已有 M* 或 F* 项。"
                "A* 可以一次加入多个相互依赖的新辅助函数及非函数声明；也可以使用请求中提供的 "
                "repeatable function_add F* 能力句柄逐个新增辅助函数。"
            ),
            (
                "间接依赖符号表（只读，仅用于解析名称和调用签名）：\n"
                + readonly_dependency_signature_hints.strip()
                if readonly_dependency_signature_hints.strip()
                else ""
            ),
            self._structured_writable_ref_summary(units),
            self._structured_function_name_summary(units),
            self._target_function_action_instruction(target),
        ]
        instruction_parts.extend(
            str(note or "").strip()
            for note in (instruction_notes or [])
            if str(note or "").strip()
        )
        module_context = ModuleRepairContext(
            items=editable_module_items,
            default_source_name=source_name,
        )
        return StructuredTranslationContext(
            mode="gen",
            revision=self._structured_scope_revision(
                archive,
                [
                    make_function_ref(unit.owner, unit.storage_key or unit.name)
                    for unit in units
                    if unit.kind == "function" and unit.allow != ("read",)
                ],
                expandable_functions or [],
            ),
            writable_sources=tuple(writable_sources + ["Cargo.toml"]),
            known_sources=tuple(known_sources),
            units=tuple(units),
            module_names=self._structured_module_names(known_sources),
            instruction="\n".join(part for part in instruction_parts if part),
            target_unit_id="F1",
            allow_legacy_response=False,
            require_referenced_changes=True,
            module_repair_context=module_context,
        )

    def _build_repair_structured_context(
        self,
        *,
        prompt_ctx,
        archive: Dict[str, Dict[str, str]],
        source_name: str,
        func_name: str,
        include_files: List[str],
        editable_functions: List[str],
        repair_context: ModuleRepairContext,
        diagnostics: List[object],
        module_to_source: Dict[str, str],
        compile_feedback: str,
        trajectory_context: str = "",
        instruction_notes: Optional[List[str]] = None,
        previous_response: str = "",
        previous_context: Optional[StructuredTranslationContext] = None,
        expandable_functions: Optional[List[str]] = None,
        readonly_dependency_signature_hints: str = "",
    ) -> StructuredTranslationContext:
        units: List[StructuredUnit] = []
        writable_sources = []
        ordered_editable = [func_name]
        ordered_editable.extend(
            name
            for name in (editable_functions or [])
            if name
            and not (
                function_ref_name(name) == function_ref_name(func_name)
                and (
                    not function_ref_owner(name)
                    or function_ref_owner(name) == source_name
                )
            )
        )

        function_index = 1
        seen_function_identities = set()
        for function_name in ordered_editable:
            owner = self._resolve_structured_function_owner(
                archive=archive,
                function_name=function_name,
                preferred_source=source_name,
                include_files=include_files,
            )
            if not owner and function_name == func_name:
                owner = source_name
            if not owner:
                continue
            storage_name = function_ref_name(function_name)
            identity = (owner, storage_name)
            if identity in seen_function_identities:
                continue
            seen_function_identities.add(identity)
            bucket = archive.get(owner, {}) or {}
            code = str(bucket.get(storage_name, "") or "")
            storage_key = storage_name
            if not code:
                for archive_key, candidate in bucket.items():
                    if archive_key == "extra":
                        continue
                    if rust_identifiers_equal(
                        self._emitted_rust_function_name(candidate, archive_key),
                        storage_name,
                    ):
                        code = str(candidate or "")
                        storage_key = archive_key
                        break
            emitted_name = self._emitted_rust_function_name(code, function_name)
            units.append(
                StructuredUnit(
                    unit_id=f"F{function_index}",
                    owner=owner,
                    kind="function",
                    name=emitted_name,
                    allow=self._function_unit_actions(storage_name, bool(code.strip())),
                    code=code,
                    storage_key=storage_key,
                )
            )
            function_index += 1
            if owner not in writable_sources:
                writable_sources.append(owner)

        units.extend(
            self._build_function_summary_units(
                archive=archive,
                source_name=source_name,
                include_files=include_files,
                expandable_functions=expandable_functions or [],
                loaded_identities=seen_function_identities,
            )
        )

        repair_codes = set()
        for item in list(repair_context.items or []):
            units.append(
                StructuredUnit(
                    unit_id=item.handle,
                    owner=item.source_name,
                    kind=item.item_type,
                    name=item.name,
                    allow=("replace", "delete"),
                    code=item.code,
                )
            )
            repair_codes.add((item.source_name, item.code.strip()))
            if item.source_name not in writable_sources:
                writable_sources.append(item.source_name)

        function_index = self._append_function_add_slots(
            units,
            writable_sources,
            function_index,
        )

        for add_index, owner in enumerate(writable_sources, start=1):
            units.append(
                StructuredUnit(
                    unit_id=f"A{add_index}",
                    owner=owner,
                    kind="module_items",
                    name="new_module_items",
                    allow=("add",),
                    code="",
                )
            )
        units.append(self._cargo_dependencies_unit(archive))
        if "Cargo.toml" not in writable_sources:
            writable_sources.append("Cargo.toml")

        for original in list(getattr(prompt_ctx, "structured_units", []) or []):
            if original.language == "c" and not any(
                unit.unit_id == original.unit_id for unit in units
            ):
                units.append(original)

        relevant_sources = list(writable_sources)
        for dependency in list(getattr(prompt_ctx, "dependency_rust_sources", []) or []):
            if dependency in archive and dependency not in relevant_sources:
                relevant_sources.append(dependency)

        structured_diagnostics = []
        for diagnostic in list(diagnostics or [])[:20]:
            module_name = str(getattr(diagnostic, "module", "") or "")
            owner = module_to_source.get(module_name, "")
            if not owner:
                module_names = RustModuleNameRegistry(archive.keys())
                owner = next(
                    (
                        candidate
                        for candidate in archive
                        if module_names.module_for_source(candidate) == module_name
                    ),
                    source_name,
                )
            if owner in archive and owner not in relevant_sources:
                relevant_sources.append(owner)
            rendered = str(getattr(diagnostic, "rendered", "") or "").strip()
            message = rendered or str(getattr(diagnostic, "message", "") or "").strip()
            structured_diagnostics.append(
                StructuredDiagnostic(
                    code=str(getattr(diagnostic, "code", "") or ""),
                    owner=owner,
                    line=int(getattr(diagnostic, "line", 0) or 0),
                    message=message[:6000],
                )
            )

        rust_context_chars = 0
        readonly_index = 1
        for owner in relevant_sources:
            bucket = archive.get(owner)
            if not isinstance(bucket, dict):
                continue
            extra = str(bucket.get("extra", "") or "")
            for item in split_rust_top_level_items_structural(extra, tmp_dir=None) or []:
                if item.item_type == "Function" or not item.code.strip():
                    continue
                if (owner, item.code.strip()) in repair_codes:
                    continue
                if rust_context_chars + len(item.code) > 24000:
                    continue
                units.append(
                    StructuredUnit(
                        unit_id=f"R{readonly_index}",
                        owner=owner,
                        kind=item.item_type,
                        name=item.name,
                        allow=("read",),
                        code=item.code.strip(),
                    )
                )
                readonly_index += 1
                rust_context_chars += len(item.code)

        draft_count = 0
        if previous_response and previous_context is not None:
            previous = StructuredTranslationProtocol().parse_response(
                previous_response,
                previous_context,
            )
            if previous.is_structured and not previous.error:
                for change in previous.changes:
                    if not change.code.strip():
                        continue
                    draft_count += 1
                    units.append(
                        StructuredUnit(
                            unit_id=f"D{draft_count}",
                            owner=change.owner,
                            kind=f"draft_{change.kind or 'module_items'}",
                            name=change.name or change.ref or f"draft_{draft_count}",
                            allow=("read",),
                            code=change.code.strip(),
                        )
                    )

        instruction_parts = [
            "Repair the compiler errors with the smallest coherent change. Keep function names and signatures stable unless a diagnostic requires a change.",
            self._structured_output_rules(),
            (
                "完整 F* 仅包含当前目标、直接依赖、诊断要求和已显式 expand 的函数。"
                "X* 只提供间接共享函数的签名摘要；只有确实需要其正文或修改权限时才请求 expand。"
            ),
            self._structured_writable_ref_summary(units),
            self._structured_function_name_summary(units),
            (
                "间接依赖符号表（只读，仅用于解析名称和调用签名）：\n"
                + readonly_dependency_signature_hints.strip()
                if readonly_dependency_signature_hints.strip()
                else ""
            ),
            (
                self._target_function_action_instruction(units[0])
                if units and units[0].unit_id == "F1"
                else ""
            ),
            str(compile_feedback or "").strip(),
        ]
        missing_declaration_requirements = []
        for diagnostic in structured_diagnostics:
            message = str(diagnostic.message or "")
            for kind in ("type", "value"):
                marker = f"cannot find {kind} `"
                cursor = 0
                while True:
                    start = message.find(marker, cursor)
                    if start < 0:
                        break
                    name_start = start + len(marker)
                    name_end = message.find("`", name_start)
                    if name_end < 0:
                        break
                    name = message[name_start:name_end].strip()
                    cursor = name_end + 1
                    if not name or not name.isidentifier():
                        continue
                    add_ref = next(
                        (
                            unit.unit_id
                            for unit in units
                            if unit.kind == "module_items"
                            and unit.owner == diagnostic.owner
                            and "add" in unit.allow
                        ),
                        "the matching owner A*",
                    )
                    requirement = (
                        f"{kind} `{name}` is missing from Rust owner `{diagnostic.owner}`. "
                        f"If any returned F* still references it, this response must also use {add_ref} "
                        "or a matching M* to add/replace its complete safe Rust declaration or import. "
                        "Do not defer this declaration to a later function."
                    )
                    if requirement not in missing_declaration_requirements:
                        missing_declaration_requirements.append(requirement)
        if missing_declaration_requirements:
            instruction_parts.append(
                "Required declaration closure for this repair:\n"
                + "\n".join(
                    f"- {requirement}"
                    for requirement in missing_declaration_requirements
                )
            )
        if draft_count:
            instruction_parts.append(
                "D* units are the previous rejected draft and are read-only. Correct their reported problem by returning updated F*/A* units; do not copy forbidden code unchanged."
            )
        if trajectory_context.strip():
            instruction_parts.append(
                "Previous failed attempts to avoid:\n" + trajectory_context.strip()
            )
        instruction_parts.extend(
            str(note or "").strip()
            for note in (instruction_notes or [])
            if str(note or "").strip()
        )

        known_sources = list(self._structured_known_sources(archive, include_files))
        if "Cargo.toml" not in known_sources:
            known_sources.append("Cargo.toml")
        return StructuredTranslationContext(
            mode="repair",
            revision=self._structured_scope_revision(
                archive,
                [
                    make_function_ref(unit.owner, unit.storage_key or unit.name)
                    for unit in units
                    if unit.kind == "function" and unit.allow != ("read",)
                ],
                expandable_functions or [],
            ),
            writable_sources=tuple(writable_sources),
            known_sources=tuple(known_sources),
            units=tuple(units),
            module_names=self._structured_module_names(known_sources),
            diagnostics=tuple(structured_diagnostics),
            instruction="\n".join(part for part in instruction_parts if part),
            target_unit_id="F1",
            allow_legacy_response=False,
            require_referenced_changes=True,
            module_repair_context=repair_context,
        )

    def _rebuild_structured_context_after_expansion(
        self,
        *,
        prompt_ctx,
        run_state: FunctionRunState,
        instruction_notes: List[str],
    ) -> StructuredTranslationContext:
        archive = run_state.working_archive or {}
        readonly_hints = self._build_readonly_dependency_signature_hints(
            run_state.test_source_name,
            run_state.editable_functions,
            archive,
            run_state.include_files,
            run_state.source_name,
        )
        current = run_state.structured_context
        if current is not None and current.mode == "repair":
            repair_scope = (
                run_state.last_verify_scope
                or run_state.active_verify_include_files
                or run_state.include_files
            )
            _, module_to_source = self._build_module_sources(
                archive,
                repair_scope,
            )
            repair_context = run_state.module_repair_context
            if repair_context is None:
                repair_context = ModuleRepairContext(
                    items=[],
                    default_source_name=run_state.source_name,
                )
            return self._build_repair_structured_context(
                prompt_ctx=prompt_ctx,
                archive=archive,
                source_name=run_state.source_name,
                func_name=run_state.func_name,
                include_files=run_state.include_files,
                editable_functions=run_state.editable_functions,
                expandable_functions=run_state.expandable_function_refs,
                repair_context=repair_context,
                diagnostics=list(
                    getattr(run_state.last_verify_result, "diagnostics", []) or []
                ),
                module_to_source=module_to_source,
                compile_feedback=self._compose_model_compile_feedback(
                    run_state.last_feedback,
                    run_state.last_detailed_compile_feedback,
                ),
                instruction_notes=instruction_notes,
                readonly_dependency_signature_hints=readonly_hints,
            )
        return self._build_initial_structured_context(
            prompt_ctx=prompt_ctx,
            archive=archive,
            source_name=run_state.source_name,
            func_name=run_state.func_name,
            include_files=run_state.include_files,
            editable_functions=run_state.editable_functions,
            expandable_functions=run_state.expandable_function_refs,
            instruction_notes=instruction_notes,
            readonly_dependency_signature_hints=readonly_hints,
        )

    def _runtime_test_runner(self) -> RuntimeTestRunner:
        runner = getattr(self, "runtime_test_runner", None)
        if runner is not None:
            return runner
        return _LegacyRuntimeTestRunner(self)

    def _failure_record_builder(self) -> FailureRecordBuilder:
        builder = getattr(self, "failure_record_builder", None)
        if builder is not None:
            return builder
        return _LegacyFailureRecordBuilder(self)

    def _roundtrip_repair_runner(self) -> Optional[RoundtripRepairRunner]:
        runner = getattr(self, "roundtrip_repair_runner", None)
        if runner is not None:
            return runner
        if not bool(getattr(self, "enable_cc_mini_agent_fallback", False)):
            return None
        if not callable(getattr(self, "_attempt_cc_mini_agent_fallback", None)):
            return None
        return _LegacyRoundtripRepairRunner(self)

    def _should_retry_initial_llm_with_fallback(self) -> bool:
        return bool(getattr(self, "enable_llm_response_fallback", True))

    @staticmethod
    def _migrate_unique_checkpoint_alias(
        source_bucket: Dict[str, str],
        target_name: str,
        *,
        known_function_names: Optional[Set[str]] = None,
    ) -> str:
        if not isinstance(source_bucket, dict) or not target_name:
            return ""
        if target_name in source_bucket:
            return ""

        def identity(name: str) -> str:
            return canonical_rust_identifier(name).casefold()

        known_names = {
            canonical_rust_identifier(name)
            for name in (known_function_names or set())
            if canonical_rust_identifier(name)
        }

        target_identity = identity(target_name)
        matches = []
        for archive_key, code in source_bucket.items():
            if archive_key == "extra":
                continue
            inventory = build_rust_ast_inventory(str(code or "")) or []
            emitted_names = [
                canonical_rust_identifier(item.name)
                for item in inventory
                if item.item_type == "Function" and item.name
            ]
            emitted_name = emitted_names[0] if len(emitted_names) == 1 else ""
            if (
                identity(archive_key) == target_identity
                or identity(emitted_name) == target_identity
            ):
                candidate_names = {
                    canonical_rust_identifier(archive_key),
                    canonical_rust_identifier(emitted_name),
                }
                candidate_names.discard("")
                if known_names and any(
                    name != canonical_rust_identifier(target_name)
                    and name in known_names
                    for name in candidate_names
                ):
                    continue
                matches.append(archive_key)

        if len(matches) != 1:
            return ""
        old_key = matches[0]
        source_bucket[target_name] = source_bucket.pop(old_key)
        return old_key

    def _scheduled_source_function_names(
        self,
        test_source_name: str,
        source_name: str,
    ) -> Set[str]:
        names: Set[str] = set()
        data_manager_sources = list(
            getattr(self.data_manager, "source_names", []) or []
        )
        data_manager_files = list(getattr(self.data_manager, "data", []) or [])
        if source_name in data_manager_sources:
            source_index = data_manager_sources.index(source_name)
            if source_index < len(data_manager_files):
                source_data = data_manager_files[source_index]
                if isinstance(source_data, dict):
                    names.update(
                        name for name in source_data if name != "extra"
                    )

        for scheduled in (self.funcs_childs.get(test_source_name, {}) or {}):
            scheduled_name = function_ref_name(scheduled)
            scheduled_owner = function_ref_owner(scheduled)
            if scheduled_owner:
                if scheduled_owner == source_name:
                    names.add(scheduled_name)
                continue
            try:
                mapped_owner = self.data_manager.get_source_name_by_func_name(
                    scheduled,
                    respect_scope=False,
                )
            except Exception:
                mapped_owner = ""
            if mapped_owner == source_name:
                names.add(scheduled_name)
        return names

    def _discard_rejected_candidate_state(
        self,
        state: FunctionRunState,
        *archives: Optional[Dict[str, Dict[str, str]]],
    ) -> None:
        seen: Set[int] = set()
        for archive in archives:
            if not archive or id(archive) in seen:
                continue
            seen.add(id(archive))
            getattr(
                self,
                "_discard_candidate_manifest_sections",
                lambda _archive: None,
            )(archive)
            getattr(
                self,
                "_discard_candidate_module_sources",
                lambda _archive: None,
            )(archive)
            getattr(
                self,
                "_discard_module_repair_deletions",
                lambda _archive: None,
            )(archive)
            self._clear_pending_for_archive(
                archive,
                state.include_files,
                state.pending_accepted,
            )

    def _prepare_commit_failure_for_regeneration(
        self,
        run_state: FunctionRunState,
        *,
        fallback_message: str = "",
    ) -> str:
        status = (
            run_state.runtime_status.get(run_state.source_name, {})
            .get(run_state.func_name, {})
        )
        detail = str(status.get("message", "") or "").strip()
        if not detail:
            detail = "候选通过编译，但最终 runtime/roundtrip/module revision 验收失败"
        feedback = "最终提交验收失败，必须基于已提交版本重新修复: " + detail
        run_state.last_feedback = feedback
        run_state.last_detailed_compile_feedback = detail
        run_state.last_diagnostic_codes = {"FINAL_COMMIT"}
        run_state.last_verify_result = None
        run_state.last_swe_feedback = "\n".join(
            part for part in (fallback_message, feedback) if str(part or "").strip()
        )
        run_state.record_swe_note(
            run_state.last_swe_feedback,
            getattr(self, "swe_regen_assist_max_notes", 3),
        )
        return feedback

    def _context_limit_error_comment(
        self,
        *,
        stage: str,
        prompt: str,
        max_prompt_chars: Optional[int] = None,
    ) -> str:
        if max_prompt_chars is None:
            max_prompt_chars = getattr(self, "max_prompt_chars", DEFAULT_MAX_PROMPT_LENGTH)
        return context_length_error_comment(
            prompt_chars=len(prompt or ""),
            max_prompt_chars=max_prompt_chars,
            stage=stage,
        )

    def _record_context_limit_feedback(
        self,
        state: FunctionRunState,
        *,
        stage: str,
        prompt: str,
        max_prompt_chars: Optional[int] = None,
    ) -> str:
        message = self._context_limit_error_comment(
            stage=stage,
            prompt=prompt,
            max_prompt_chars=max_prompt_chars,
        )
        state.last_feedback = message
        state.last_detailed_compile_feedback = message
        self._log_warning(
            f"[LLM-CONTEXT-LIMIT] {state.test_source_name}:{state.func_name} "
            f"{message.removeprefix('// ').strip()}"
        )
        return message

    def _log_info(self, message: str) -> None:
        logger = getattr(self, "logger", None)
        if logger is not None and hasattr(logger, "info"):
            logger.info(message)

    def _log_warning(self, message: str) -> None:
        logger = getattr(self, "logger", None)
        if logger is not None and hasattr(logger, "warning"):
            logger.warning(message)

    @classmethod
    def _archive_defines_scheduled_function(
        cls,
        archive: Dict[str, Dict[str, str]],
        source_name: str,
        func_name: str,
    ) -> bool:
        target = str(func_name or "").strip()
        if not target or target == "__source_complete__":
            return True
        bucket = (archive or {}).get(source_name, {}) or {}
        for stored_name, code in bucket.items():
            if stored_name == "extra":
                continue
            emitted_name = cls._emitted_rust_function_name(code, stored_name)
            if rust_identifiers_equal(stored_name, target) and rust_identifiers_equal(
                emitted_name,
                target,
            ):
                return True
        return False

    def _record_missing_scheduled_function(
        self,
        *,
        state: FunctionRunState,
        archive: Dict[str, Dict[str, str]],
        stage: str,
        swe_feedback: str = "",
    ) -> None:
        message = (
            f"{stage} archive 缺少本轮目标函数 "
            f"{state.source_name}::{state.func_name}; cargo check 通过不能替代目标存在性验收"
        )
        self._record_runtime_status(
            runtime_status=state.runtime_status,
            source_runtime_status=state.source_runtime_status,
            source_name=state.source_name,
            func_name=state.func_name,
            test_source_name=state.test_source_name,
            status="acceptance_contract_failed",
            message=message,
        )
        increment_error_count()
        state.all_error_funcs_content.setdefault(state.source_name, {})[
            state.func_name
        ] = self._failure_record_builder().build(
            template_code=(archive or {}).get(state.source_name, {}).get(
                state.func_name,
                "",
            ),
            summary_feedback="验收结果缺少本轮目标函数",
            detailed_compile_feedback=message,
            swe_feedback=swe_feedback,
        )
        self._log_warning(
            f"[ACCEPTED-TARGET-MISSING] {state.test_source_name}:{state.func_name} "
            f"stage={stage}"
        )

    @staticmethod
    def _commit_successful_archive(
        archive: Dict[str, Dict[str, str]],
        include_files: List[str],
        results: Dict[str, Dict[str, str]],
        all_error_funcs_content: Dict[str, Dict[str, str]],
        once_retry_count_dict: Dict[str, Dict[str, int]],
        source_name: str,
        func_name: str,
        retry_count: int,
    ) -> None:
        for src in include_files:
            if src in archive:
                results[src] = archive[src]

        FunctionTranslationWorker._clear_function_error_record(
            all_error_funcs_content,
            source_name,
            func_name,
        )

        once_retry_count_dict.setdefault(source_name, {})[func_name] = retry_count

    @staticmethod
    def _clear_function_error_record(
        all_error_funcs_content: Dict[str, Dict[str, str]],
        source_name: str,
        func_name: str,
    ) -> bool:
        source_errors = all_error_funcs_content.get(source_name, {})
        if func_name not in source_errors:
            return False
        del source_errors[func_name]
        if not source_errors and source_name in all_error_funcs_content:
            del all_error_funcs_content[source_name]
        return True

    @staticmethod
    def _merge_runtime_archive_results(
        runtime_archive: Optional[Dict[str, Dict[str, str]]],
        include_files: List[str],
        results: Dict[str, Dict[str, str]],
        all_error_funcs_content: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> None:
        """Merge runtime-test repairs back into checkpoint state.

        CC-MINI repairs run against a real Cargo project, so a successful runtime
        archive may contain fixes for more than the function currently being
        processed. When those fixed functions are merged into `results`, stale
        checkpoint error records for the same functions must be cleared as well;
        otherwise `results.json` and `all_error_funcs_content.json` disagree.
        """
        if runtime_archive is None:
            return
        for src in include_files:
            if src in runtime_archive:
                results[src] = runtime_archive[src]
                if all_error_funcs_content is None:
                    continue
                source_errors = all_error_funcs_content.get(src, {})
                for repaired_func in runtime_archive[src]:
                    source_errors.pop(repaired_func, None)
                if not source_errors and src in all_error_funcs_content:
                    del all_error_funcs_content[src]

    @staticmethod
    def _build_runtime_test_archive(
        stable_results: Dict[str, Dict[str, str]],
        accepted_archive: Dict[str, Dict[str, str]],
        include_files: List[str],
    ) -> Dict[str, Dict[str, str]]:
        runtime_archive = copy.deepcopy(stable_results)
        for src in include_files:
            if src in accepted_archive:
                runtime_archive[src] = copy.deepcopy(accepted_archive[src])
        return runtime_archive

    @staticmethod
    def _stage_pending_accepted(
        accepted_archive: Dict[str, Dict[str, str]],
        include_files: List[str],
        pending_accepted: Dict[str, Dict[str, str]],
    ) -> None:
        for src in include_files:
            if src in accepted_archive:
                pending_accepted[src] = copy.deepcopy(accepted_archive[src])

    @staticmethod
    def _clear_pending_for_archive(
        archive: Optional[Dict[str, Dict[str, str]]],
        include_files: List[str],
        pending_accepted: Dict[str, Dict[str, str]],
    ) -> None:
        if not archive:
            return
        for src in include_files:
            if src not in archive:
                continue
            pending_source = pending_accepted.get(src)
            if not isinstance(pending_source, dict):
                continue
            for func_name in archive[src]:
                pending_source.pop(func_name, None)
            if not pending_source and src in pending_accepted:
                del pending_accepted[src]

    @staticmethod
    def _archive_hash(archive: Optional[Dict[str, Dict[str, str]]]) -> str:
        payload = json.dumps(archive or {}, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def _record_runtime_status(
        *,
        runtime_status: Dict[str, Dict[str, Dict[str, Any]]],
        source_runtime_status: Dict[str, Dict[str, Any]],
        source_name: str,
        func_name: str,
        test_source_name: str,
        status: str,
        message: str,
    ) -> None:
        runtime_status.setdefault(source_name, {})[func_name] = {
            "status": status,
            "test_source": test_source_name,
            "message": message,
        }
        source_records = runtime_status.get(source_name, {})
        failed = sum(
            1
            for item in source_records.values()
            if item.get("status") in {"runtime_failed", "roundtrip_compile_failed"}
        )
        passed = sum(1 for item in source_records.values() if item.get("status") == "runtime_passed")
        deferred = sum(
            1
            for item in source_records.values()
            if item.get("status") == "runtime_deferred_source_complete"
        )
        if failed:
            source_status = "has_runtime_failures"
        elif passed:
            source_status = "runtime_ok"
        elif deferred:
            source_status = "runtime_deferred_source_complete"
        else:
            source_status = "runtime_ok"
        source_runtime_status[source_name] = {
            "status": source_status,
            "failed": failed,
            "passed": passed,
            "deferred": deferred,
        }

    @staticmethod
    def _record_runtime_repair(
        *,
        repair_records: Dict[str, List[Dict[str, Any]]],
        source_name: str,
        runtime_before: Dict[str, Dict[str, str]],
        runtime_after: Dict[str, Dict[str, str]],
        include_files: List[str],
        message: str,
    ) -> None:
        modified_files = [
            src
            for src in include_files
            if runtime_after.get(src) != runtime_before.get(src)
        ]
        if not modified_files:
            return
        bucket = repair_records.setdefault(source_name, [])
        bucket.append(
            {
                "attempt": len(bucket) + 1,
                "trigger": "runtime_repair",
                "failure_kind": "cargo_test",
                "modified_files": modified_files,
                "acceptance_command": "runtime_test_runner",
                "returncode": 0,
                "backfill_status": "merged",
                "archive_hash_before": FunctionTranslationWorker._archive_hash(runtime_before),
                "archive_hash_after": FunctionTranslationWorker._archive_hash(runtime_after),
                "summary": (message or "")[:500],
            }
        )

    @staticmethod
    def _record_roundtrip_backfill_repair(
        *,
        repair_records: Dict[str, List[Dict[str, Any]]],
        source_name: str,
        archive_before: Dict[str, Dict[str, str]],
        archive_after: Dict[str, Dict[str, str]],
        include_files: List[str],
        attempt: int,
        message: str,
    ) -> None:
        modified_files = [
            src
            for src in include_files
            if archive_after.get(src) != archive_before.get(src)
        ]
        if not modified_files:
            return
        bucket = repair_records.setdefault(source_name, [])
        bucket.append(
            {
                "attempt": len(bucket) + 1,
                "repair_attempt": int(attempt or 0),
                "trigger": "roundtrip_backfill_repair",
                "failure_kind": "roundtrip_compile",
                "modified_files": modified_files,
                "acceptance_command": "cargo check --tests --quiet",
                "returncode": 0,
                "backfill_status": "merged",
                "archive_hash_before": FunctionTranslationWorker._archive_hash(archive_before),
                "archive_hash_after": FunctionTranslationWorker._archive_hash(archive_after),
                "summary": (message or "")[:500],
            }
        )

    def _roundtrip_backfill_repair_max_attempts(self) -> int:
        params = getattr(self, "params", {}) or {}
        raw_value = getattr(
            self,
            "roundtrip_backfill_repair_max_attempts",
            params.get("roundtrip_backfill_repair_max_attempts", 2),
        )
        try:
            return max(0, int(raw_value))
        except (TypeError, ValueError):
            return 2

    def _candidate_manifest_sections(
        self,
        archive: Dict[str, Dict[str, str]],
    ) -> Optional[Dict[str, Any]]:
        resolver = getattr(self, "manifest_sections_resolver", None)
        if callable(resolver):
            sections = resolver(archive)
            if sections is not None:
                return copy.deepcopy(sections)
        snapshot = getattr(self, "manifest_sections_snapshot", None)
        if callable(snapshot):
            sections = snapshot()
            if sections is not None:
                return copy.deepcopy(sections)
        return None

    @staticmethod
    def _candidate_revision_changed(
        *,
        before_archive: Optional[Dict[str, Dict[str, str]]],
        after_archive: Optional[Dict[str, Dict[str, str]]],
        before_manifest: Optional[Dict[str, Any]],
        after_manifest: Optional[Dict[str, Any]],
    ) -> bool:
        return before_archive != after_archive or (before_manifest or {}) != (after_manifest or {})

    def _cargo_dependencies_unit(
        self,
        archive: Dict[str, Dict[str, str]],
    ) -> StructuredUnit:
        sections = self._candidate_manifest_sections(archive) or {}
        return StructuredUnit(
            unit_id="P1",
            owner="Cargo.toml",
            kind="cargo_dependencies",
            name="dependencies",
            allow=("add",),
            code=CargoManifestPolicy.render_dependency_section(sections),
            language="toml",
        )

    def _run_compile_roundtrip_verification_detail(
        self,
        *,
        archive: Dict[str, Dict[str, str]],
        state: FunctionRunState,
        manifest_sections: Optional[Dict[str, Any]] = None,
    ) -> tuple[bool, str, Any]:
        verifier = getattr(self, "_verify_archive_with_strategy", None)
        if not callable(verifier):
            return True, "round-trip compile verification skipped: verifier unavailable", None

        verify_kwargs = {
            "archive": archive,
            "source_name": state.source_name,
            "include_files": state.include_files,
            "crate_name": f"roundtrip_{normalize_rust_module_name(state.source_name)}_{normalize_rust_module_name(state.func_name)}",
            "remaining_budget": 2,
            "log_label": f"roundtrip:{state.source_name}:{state.func_name}",
            "force_fresh": True,
        }
        if manifest_sections is None:
            manifest_sections = self._candidate_manifest_sections(archive)
        if manifest_sections is not None:
            verify_kwargs["manifest_sections"] = manifest_sections

        try:
            verify_result, used_verify, stage, used_scope = verifier(**verify_kwargs)
        except TypeError as exc:
            # Keep injected legacy verifiers usable while the production verifier
            # adopts the explicit fresh-check option.
            if "force_fresh" not in str(exc):
                increment_roundtrip_verify_failure_count()
                return False, f"round-trip cargo check exception: {exc}", None
            verify_kwargs.pop("force_fresh", None)
            try:
                verify_result, used_verify, stage, used_scope = verifier(**verify_kwargs)
            except Exception as retry_exc:
                increment_roundtrip_verify_failure_count()
                return False, f"round-trip cargo check exception: {retry_exc}", None
        except Exception as exc:
            increment_roundtrip_verify_failure_count()
            return False, f"round-trip cargo check exception: {exc}", None

        if verify_result is not None and getattr(verify_result, "success", False):
            increment_roundtrip_verify_success_count()
            self._log_info(
                f"[ROUNDTRIP-CHECK-PASS] {state.source_name}:{state.func_name} stage={stage} used={used_verify} scope={len(used_scope or [])}"
            )
            return True, "round-trip cargo check passed", verify_result

        increment_roundtrip_verify_failure_count()
        if verify_result is None:
            return False, "round-trip cargo check failed: no verifier result", None
        summarize = getattr(verify_result, "summarize_for_llm", None)
        if callable(summarize):
            try:
                detail = summarize(max_items=10)
            except TypeError:
                detail = summarize()
        else:
            detail = str(verify_result)
        return False, "round-trip cargo check failed: " + str(detail), verify_result

    def _run_compile_roundtrip_verification(
        self,
        *,
        archive: Dict[str, Dict[str, str]],
        state: FunctionRunState,
    ) -> tuple[bool, str]:
        ok, message, _verify_result = self._run_compile_roundtrip_verification_detail(
            archive=archive,
            state=state,
        )
        return ok, message

    def _repair_roundtrip_backfill(
        self,
        *,
        state: FunctionRunState,
        archive: Dict[str, Dict[str, str]],
        message: str,
        verify_result: Any,
        manifest_sections: Optional[Dict[str, Any]],
    ) -> tuple[bool, Dict[str, Dict[str, str]], str, Optional[Dict[str, Any]]]:
        runner = self._roundtrip_repair_runner()
        max_attempts = self._roundtrip_backfill_repair_max_attempts()
        if runner is None or max_attempts <= 0:
            return False, archive, message, manifest_sections

        current_archive = archive
        current_message = message
        current_verify_result = verify_result
        current_manifest = copy.deepcopy(manifest_sections)
        for attempt in range(1, max_attempts + 1):
            self._log_info(
                f"[ROUNDTRIP-BACKFILL-REPAIR-REQ] {state.source_name}:{state.func_name} attempt={attempt}/{max_attempts}"
            )
            before_archive = current_archive
            try:
                repair_result = runner.run(
                    RoundtripRepairRequest(
                        state=state,
                        archive=current_archive,
                        message=current_message,
                        manifest_sections=current_manifest,
                        verify_result=current_verify_result,
                        attempt=attempt,
                        max_attempts=max_attempts,
                    )
                )
            except Exception as exc:
                current_message = f"round-trip backfill repair exception: {exc}"
                self._log_warning(
                    f"[ROUNDTRIP-BACKFILL-REPAIR-FAIL] {state.source_name}:{state.func_name} attempt={attempt}/{max_attempts} {current_message[:260]}"
                )
                continue

            if not repair_result.ok or not repair_result.archive:
                current_message = repair_result.message or "round-trip backfill repair produced no accepted archive"
                self._log_warning(
                    f"[ROUNDTRIP-BACKFILL-REPAIR-FAIL] {state.source_name}:{state.func_name} attempt={attempt}/{max_attempts} {current_message[:260]}"
                )
                continue

            repaired_archive = repair_result.archive
            repaired_manifest = copy.deepcopy(repair_result.manifest_sections)
            if repaired_manifest is None:
                repaired_manifest = self._candidate_manifest_sections(repaired_archive)
            if repaired_manifest is None:
                repaired_manifest = copy.deepcopy(current_manifest)
            verify_ok, verify_message, next_verify_result = self._run_compile_roundtrip_verification_detail(
                archive=repaired_archive,
                state=state,
                manifest_sections=repaired_manifest,
            )
            if verify_ok:
                self._record_roundtrip_backfill_repair(
                    repair_records=state.repair_records,
                    source_name=state.source_name,
                    archive_before=before_archive,
                    archive_after=repaired_archive,
                    include_files=state.include_files,
                    attempt=attempt,
                    message=repair_result.message or verify_message,
                )
                self._log_info(
                    f"[ROUNDTRIP-BACKFILL-REPAIR-PASS] {state.source_name}:{state.func_name} attempt={attempt}/{max_attempts}"
                )
                return True, repaired_archive, verify_message, repaired_manifest

            current_archive = repaired_archive
            current_message = verify_message
            current_verify_result = next_verify_result
            current_manifest = repaired_manifest
            self._log_warning(
                f"[ROUNDTRIP-BACKFILL-REPAIR-FAIL] {state.source_name}:{state.func_name} attempt={attempt}/{max_attempts} {verify_message[:260]}"
            )

        return False, current_archive, current_message, current_manifest

    def _commit_verified_translation_and_check_runtime_tests(
        self,
        *,
        accepted_archive: Dict[str, Dict[str, str]],
        include_files: List[str],
        results: Dict[str, Dict[str, str]],
        all_error_funcs_content: Dict[str, Dict[str, str]],
        once_retry_count_dict: Dict[str, Dict[str, int]],
        source_name: str,
        test_source_name: str,
        func_name: str,
        retry_count: int,
        verify_invocations: int,
        func_start_time: float,
        success_log_label: str,
        runtime_failure_log_label: str,
        success_detail: str = "",
        swe_feedback: str = "",
    ) -> bool:
        """Compatibility wrapper for old call sites inside `process_func`."""
        state = FunctionRunState(
            test_source_name=test_source_name,
            source_name=source_name,
            func_name=func_name,
            include_files=include_files,
            results=results,
            all_error_funcs_content=all_error_funcs_content,
            once_retry_count_dict=once_retry_count_dict,
            pending_accepted=getattr(self, "pending_accepted", {}),
            runtime_status=getattr(self, "runtime_status", {}),
            source_runtime_status=getattr(self, "source_runtime_status", {}),
            repair_records=getattr(self, "repair_records", {}),
            retry_count=retry_count,
            verify_invocations=verify_invocations,
            func_start_time=func_start_time,
            base_revision_id=self._current_module_revision_id(),
        )
        return self.commit_accepted_translation(
            state=state,
            accepted_archive=accepted_archive,
            success_log_label=success_log_label,
            runtime_failure_log_label=runtime_failure_log_label,
            success_detail=success_detail,
            swe_feedback=swe_feedback,
        )

    def commit_accepted_translation(
        self,
        *,
        state: FunctionRunState,
        accepted_archive: Dict[str, Dict[str, str]],
        success_log_label: str,
        runtime_failure_log_label: str,
        success_detail: str = "",
        swe_feedback: str = "",
    ) -> bool:
        """Commit a compile-accepted translation, then enforce runtime-test parity.

        The compile verifier and runtime tests are intentionally separate stages.
        Runtime checking and failure formatting are injected dependencies, which
        makes this behavior testable without subclassing the worker or replacing
        private methods.
        """
        if not self._archive_defines_scheduled_function(
            accepted_archive,
            state.source_name,
            state.func_name,
        ):
            self._record_missing_scheduled_function(
                state=state,
                archive=accepted_archive,
                stage="accepted",
                swe_feedback=swe_feedback,
            )
            return False

        self._stage_pending_accepted(
            accepted_archive,
            state.include_files,
            state.pending_accepted,
        )
        state.once_retry_count_dict.setdefault(state.source_name, {})[
            state.func_name
        ] = state.retry_count
        runtime_archive = self._build_runtime_test_archive(
            state.results,
            accepted_archive,
            state.include_files,
        )
        accepted_manifest = self._candidate_manifest_sections(accepted_archive)
        runtime_result = self._runtime_test_runner().run(
            RuntimeTestRequest(
                test_source_name=state.test_source_name,
                source_name=state.source_name,
                func_name=state.func_name,
                include_files=list(state.include_files),
                archive=runtime_archive,
                manifest_sections=accepted_manifest,
            )
        )
        if not runtime_result.ok:
            self._record_runtime_status(
                runtime_status=state.runtime_status,
                source_runtime_status=state.source_runtime_status,
                source_name=state.source_name,
                func_name=state.func_name,
                test_source_name=state.test_source_name,
                status="runtime_failed",
                message=runtime_result.message,
            )
            increment_error_count()
            template_code = accepted_archive.get(state.source_name, {}).get(
                state.func_name,
                state.pending_accepted.get(state.source_name, {}).get(state.func_name, ""),
            )
            failure_kwargs = {
                "template_code": template_code,
                "summary_feedback": "cargo check 通过，但 cargo test 未通过",
                "detailed_compile_feedback": runtime_result.message,
            }
            if swe_feedback:
                failure_kwargs["swe_feedback"] = swe_feedback
            state.all_error_funcs_content.setdefault(state.source_name, {})[
                state.func_name
            ] = self._failure_record_builder().build(**failure_kwargs)
            self._log_warning(
                f"[{runtime_failure_log_label}] {state.test_source_name}:{state.func_name} {runtime_result.message[:260]}"
            )
            return False

        roundtrip_archive = runtime_result.archive or accepted_archive
        if not self._archive_defines_scheduled_function(
            roundtrip_archive,
            state.source_name,
            state.func_name,
        ):
            self._record_missing_scheduled_function(
                state=state,
                archive=roundtrip_archive,
                stage="runtime",
                swe_feedback=swe_feedback,
            )
            return False
        roundtrip_manifest = copy.deepcopy(runtime_result.manifest_sections)
        if roundtrip_manifest is None:
            roundtrip_manifest = self._candidate_manifest_sections(roundtrip_archive)
        if roundtrip_manifest is None:
            roundtrip_manifest = copy.deepcopy(accepted_manifest)
        roundtrip_ok, roundtrip_message, roundtrip_verify_result = self._run_compile_roundtrip_verification_detail(
            archive=roundtrip_archive,
            state=state,
            manifest_sections=roundtrip_manifest,
        )
        roundtrip_repaired = False
        if not roundtrip_ok:
            (
                roundtrip_repaired,
                roundtrip_archive,
                roundtrip_message,
                roundtrip_manifest,
            ) = self._repair_roundtrip_backfill(
                state=state,
                archive=roundtrip_archive,
                message=roundtrip_message,
                verify_result=roundtrip_verify_result,
                manifest_sections=roundtrip_manifest,
            )
            roundtrip_ok = roundtrip_repaired
        if not roundtrip_ok:
            self._record_runtime_status(
                runtime_status=state.runtime_status,
                source_runtime_status=state.source_runtime_status,
                source_name=state.source_name,
                func_name=state.func_name,
                test_source_name=state.test_source_name,
                status="roundtrip_compile_failed",
                message=roundtrip_message,
            )
            increment_error_count()
            template_code = roundtrip_archive.get(state.source_name, {}).get(
                state.func_name,
                accepted_archive.get(state.source_name, {}).get(state.func_name, ""),
            )
            failure_kwargs = {
                "template_code": template_code,
                "summary_feedback": "cargo check 通过，但回灌 round-trip cargo check 未通过",
                "detailed_compile_feedback": roundtrip_message,
            }
            if swe_feedback:
                failure_kwargs["swe_feedback"] = swe_feedback
            state.all_error_funcs_content.setdefault(state.source_name, {})[
                state.func_name
            ] = self._failure_record_builder().build(**failure_kwargs)
            self._log_warning(
                f"[ROUNDTRIP-CHECK-FAIL] {state.source_name}:{state.func_name} {roundtrip_message[:260]}"
            )
            return False

        if not self._archive_defines_scheduled_function(
            roundtrip_archive,
            state.source_name,
            state.func_name,
        ):
            self._record_missing_scheduled_function(
                state=state,
                archive=roundtrip_archive,
                stage="roundtrip",
                swe_feedback=swe_feedback,
            )
            return False

        module_revision_committer = getattr(self, "module_revision_committer", None)
        if callable(module_revision_committer):
            commit_kwargs = {
                "include_files": state.include_files,
                "origin": "roundtrip_backfill_repair" if roundtrip_repaired else "translation",
                "allowed_function_replacements": {state.source_name: 1},
            }
            if state.base_revision_id:
                commit_kwargs["expected_parent_revision_id"] = state.base_revision_id
            if roundtrip_manifest is not None:
                commit_kwargs["manifest_sections"] = copy.deepcopy(roundtrip_manifest)
            commit_result = module_revision_committer(roundtrip_archive, **commit_kwargs)
            if not getattr(commit_result, "ok", False):
                self._discard_rejected_candidate_state(
                    state,
                    accepted_archive,
                    roundtrip_archive,
                )
                commit_message = str(
                    getattr(commit_result, "message", "module revision commit failed")
                    or "module revision commit failed"
                )
                self._record_runtime_status(
                    runtime_status=state.runtime_status,
                    source_runtime_status=state.source_runtime_status,
                    source_name=state.source_name,
                    func_name=state.func_name,
                    test_source_name=state.test_source_name,
                    status="module_commit_failed",
                    message=commit_message,
                )
                increment_error_count()
                template_code = roundtrip_archive.get(state.source_name, {}).get(
                    state.func_name,
                    accepted_archive.get(state.source_name, {}).get(state.func_name, ""),
                )
                state.all_error_funcs_content.setdefault(state.source_name, {})[
                    state.func_name
                ] = self._failure_record_builder().build(
                    template_code=template_code,
                    summary_feedback="cargo check 通过，但完整模块 revision 提交失败",
                    detailed_compile_feedback=commit_message,
                    swe_feedback=swe_feedback,
                )
                self._log_warning(
                    f"[MODULE-REVISION-COMMIT-FAIL] {state.source_name}:{state.func_name} {commit_message[:260]}"
                )
                return False

        self._commit_successful_archive(
            roundtrip_archive,
            state.include_files,
            state.results,
            state.all_error_funcs_content,
            state.once_retry_count_dict,
            state.source_name,
            state.func_name,
            state.retry_count,
        )
        runtime_merge_archive = runtime_result.archive
        if roundtrip_repaired:
            runtime_merge_archive = roundtrip_archive
        self._merge_runtime_archive_results(
            runtime_merge_archive,
            state.include_files,
            state.results,
            state.all_error_funcs_content,
        )
        sync_archive = getattr(self, "_sync_archive_from_module_revision", None)
        if callable(sync_archive):
            synced_sources = sync_archive(state.results)
            if synced_sources:
                self._log_info(
                    f"[MODULE-REVISION-SYNC-AFTER-COMMIT] {state.test_source_name}:"
                    f"{state.func_name} sources={','.join(synced_sources[:12])}"
                )
        if runtime_result.archive is not None:
            self._record_runtime_repair(
                repair_records=state.repair_records,
                source_name=state.source_name,
                runtime_before=runtime_archive,
                runtime_after=runtime_result.archive,
                include_files=state.include_files,
                message=runtime_result.message,
            )
        self._clear_pending_for_archive(
            roundtrip_archive,
            state.include_files,
            state.pending_accepted,
        )
        runtime_status = (
            "runtime_deferred_source_complete"
            if "deferred to source completion" in str(runtime_result.message or "")
            else "runtime_passed"
        )
        self._record_runtime_status(
            runtime_status=state.runtime_status,
            source_runtime_status=state.source_runtime_status,
            source_name=state.source_name,
            func_name=state.func_name,
            test_source_name=state.test_source_name,
            status=runtime_status,
            message=runtime_result.message,
        )

        detail = f" {success_detail.strip()}" if success_detail else ""
        self._log_info(
            f"[{success_log_label}] {state.test_source_name}:{state.func_name} verify_invocations={state.verify_invocations} elapsed={time.time() - state.func_start_time:.1f}s{detail} runtime={runtime_result.message}"
        )
        return True

    def record_final_failure(self, state: FunctionRunState) -> None:
        """Persist the terminal failure for one function attempt."""
        increment_error_count()
        state.all_error_funcs_content.setdefault(state.source_name, {})[
            state.func_name
        ] = self._failure_record_builder().build(
            template_code=state.last_template,
            summary_feedback=state.last_feedback,
            detailed_compile_feedback=state.last_detailed_compile_feedback,
            swe_feedback=state.last_swe_feedback,
        )
        self._log_warning(
            f"[FAIL] {state.test_source_name}:{state.func_name} "
            f"verify_invocations={state.verify_invocations} "
            f"elapsed={time.time() - state.func_start_time:.1f}s "
            f"last_signature={state.last_verify_signature[:180]} "
            f"{state.last_feedback[:300]}"
        )

    def _build_cc_mini_related_c_context(
        self,
        *,
        source_name: str,
        func_name: str,
        source_index: int,
        funcs_child: Dict[str, List[str]],
    ) -> str:
        """Provide CC-MINI a bounded semantic neighborhood, including untranslated C."""
        data = getattr(self.data_manager, "data", []) or []
        if source_index < 0 or source_index >= len(data):
            return ""
        source_bucket = data[source_index]
        if not isinstance(source_bucket, dict):
            return ""
        c_names = [name for name in source_bucket if name != "extra"]
        name_set = {func_name}
        for _ in range(2):
            expanded = set(name_set)
            for parent, children in (funcs_child or {}).items():
                parent_name = function_ref_name(parent)
                child_names = {function_ref_name(child) for child in (children or [])}
                if parent_name in name_set or child_names & name_set:
                    expanded.add(parent_name)
                    expanded.update(child_names)
            name_set = expanded
        ordered_names = [func_name]
        ordered_names.extend(
            name for name in c_names if name != func_name and name in name_set
        )
        if len(ordered_names) == 1:
            ordered_names.extend(name for name in c_names if name != func_name)

        chunks: List[str] = []
        total_chars = 0
        for name in ordered_names:
            definition = str(source_bucket.get(name, "") or "").strip()
            if not definition:
                continue
            rendered = f"[original C definition] {source_name}::{name}\n{definition}"
            if total_chars and total_chars + len(rendered) > 30000:
                break
            chunks.append(rendered)
            total_chars += len(rendered)
        extra = str(source_bucket.get("extra", "") or "").strip()
        if extra and total_chars + len(extra) <= 38000:
            chunks.append("[source declarations and context]\n" + extra)
        return "\n\n".join(chunks)

    def _handoff_context_limit_to_cc_mini(
        self,
        *,
        run_state: FunctionRunState,
        cc_mini_source_context: str,
        prompt: str,
        stage: str,
        include_files: List[str],
        results: Dict[str, Dict[str, str]],
        all_error_funcs_content: Dict[str, Dict[str, str]],
        once_retry_count_dict: Dict[str, Dict[str, int]],
        func_start_time: float,
    ) -> bool:
        failure_context = self._record_context_limit_feedback(
            run_state,
            stage=stage,
            prompt=prompt,
        )
        if not self.enable_cc_mini_agent_fallback:
            return False
        self.logger.info(
            f"[CC-MINI-FALLBACK-REQ] {run_state.test_source_name}:{run_state.func_name} "
            f"stage={stage} reason=context_limit"
        )
        fallback_archive, fallback_msg = self._attempt_cc_mini_agent_fallback(
            test_source_name=run_state.test_source_name,
            source_name=run_state.source_name,
            func_name=run_state.func_name,
            include_files=include_files,
            base_archive=run_state.working_archive,
            verify_result=run_state.last_verify_result,
            failure_context=failure_context,
            target_source_context=cc_mini_source_context,
            rejected_draft_context="",
        )
        if fallback_archive is None:
            run_state.last_feedback = fallback_msg or failure_context
            return False
        return self._commit_verified_translation_and_check_runtime_tests(
            accepted_archive=fallback_archive,
            include_files=include_files,
            results=results,
            all_error_funcs_content=all_error_funcs_content,
            once_retry_count_dict=once_retry_count_dict,
            source_name=run_state.source_name,
            test_source_name=run_state.test_source_name,
            func_name=run_state.func_name,
            retry_count=0,
            verify_invocations=run_state.verify_invocations,
            func_start_time=func_start_time,
            success_log_label="CC-MINI-FALLBACK-PASS",
            runtime_failure_log_label="CC-MINI-FALLBACK-PASS-BUT-TEST-FAIL",
            success_detail=fallback_msg,
        )

    def process_func(
        self,
        test_source_name: str,
        func_name: str,
        depth: int,
        results: Dict[str, Dict[str, str]],
        all_error_funcs_content: Dict[str, Dict[str, str]],
        once_retry_count_dict: Dict[str, Dict[str, int]],
    ) -> None:
        func_start_time = time.time()
        function_ref = func_name
        func_name = function_ref_name(function_ref)
        full_funcs_child = self.funcs_childs[test_source_name]
        funcs_child = dict(full_funcs_child)
        funcs_child[func_name] = list(
            full_funcs_child.get(function_ref, full_funcs_child.get(func_name, [])) or []
        )
        target_c_source, target_c_extra, i = self.data_manager.get_content(function_ref)
        if i == -1 or i not in self.data_manager.include_files_indices:
            return

        source_name = self.source_names[i]
        cc_mini_source_context = self._build_cc_mini_related_c_context(
            source_name=source_name,
            func_name=func_name,
            source_index=i,
            funcs_child=full_funcs_child,
        )
        if not cc_mini_source_context:
            cc_mini_source_context = "\n\n".join(
                part
                for part in (str(target_c_source or "").strip(), str(target_c_extra or "").strip())
                if part
            )
        sync_archive = getattr(self, "_sync_archive_from_module_revision", None)
        if callable(sync_archive):
            synced_sources = sync_archive(results)
            if synced_sources:
                self._log_info(
                    f"[MODULE-REVISION-SYNC] {test_source_name}:{func_name} "
                    f"sources={','.join(synced_sources[:12])}"
                )
        if self._is_excluded_source_name(source_name):
            self.logger.info(
                f"[SKIP-EXCLUDED-SOURCE] {test_source_name}:{func_name} source={source_name}"
            )
            return
        self.logger.info(f"[START] {test_source_name}:{func_name} depth={depth} source={source_name}")

        # Guard test-owned functions from force execution when direct deps are unfinished.
        # Do not apply this gate to dependency-module functions scheduled under a test source.
        if self._is_test_source(test_source_name) and self._is_test_source(source_name):
            unmet = self._collect_unfinished_direct_callees(
                test_source_name=test_source_name,
                func_name=function_ref,
                results=results,
                all_error_funcs_content=all_error_funcs_content,
            )
            if unmet:
                source_errors = all_error_funcs_content.setdefault(source_name, {})
                if func_name not in source_errors:
                    source_errors[func_name] = (
                        "// 依赖函数未完成，跳过本轮: " + ", ".join(unmet[:8])
                    )
                self.logger.info(
                    f"[SKIP-BLOCKED-DEPS] {test_source_name}:{func_name} waiting_on={','.join(unmet[:6])}"
                )
                return

        # Auto-heal poisoned checkpoints: malformed snippets should be retranslated.
        source_bucket = results.get(source_name, {})
        migrated_alias = self._migrate_unique_checkpoint_alias(
            source_bucket,
            func_name,
            known_function_names=self._scheduled_source_function_names(
                test_source_name,
                source_name,
            ),
        )
        if migrated_alias:
            self.logger.info(
                f"[CHECKPOINT-FN-ALIAS] {source_name}:{func_name} migrated_key={migrated_alias}"
            )
        existing_extra = source_bucket.get("extra", "")
        if existing_extra and not is_rust_snippet_brace_balanced(existing_extra):
            self.logger.warning(f"[RESET-BAD-EXTRA] {source_name} dropping malformed extra block from checkpoint")
            del source_bucket["extra"]
        elif existing_extra and self.hard_reject_c_pointers:
            forbidden_extra_hits = self._find_forbidden_c_pointer_tokens(existing_extra)
            if forbidden_extra_hits:
                self.logger.warning(
                    f"[KEEP-FORBIDDEN-EXTRA] {source_name} preserving checkpoint extra despite forbidden tokens={','.join(forbidden_extra_hits)}"
                )

        existing_fn = source_bucket.get(func_name, "")
        if (
            existing_fn.strip()
            and has_retirement_marker(existing_fn)
            and not is_function_retirable(func_name)
        ):
            self.logger.warning(
                f"[RESET-NONRETIRABLE-FN] {source_name}:{func_name} "
                "dropping invalid entrypoint retirement placeholder"
            )
            del source_bucket[func_name]
            getattr(self, "retired_functions", {}).pop(function_ref, None)
            existing_fn = ""
        retirement_notes_builder = getattr(self, "_retirement_notes_for_caller", None)
        retirement_notes = (
            retirement_notes_builder(test_source_name, function_ref, results)
            if callable(retirement_notes_builder)
            else []
        )
        is_placeholder_existing_fn = self._is_cycle_placeholder_function(existing_fn)
        has_valid_existing_fn = (
            bool(existing_fn.strip())
            and is_rust_snippet_brace_balanced(existing_fn)
            and not is_placeholder_existing_fn
        )
        if is_placeholder_existing_fn:
            self.logger.info(
                f"[PLACEHOLDER-RETRY] {source_name}:{func_name} keep placeholder for continuation"
            )
        elif existing_fn.strip() and not has_valid_existing_fn:
            self.logger.warning(
                f"[RESET-BAD-FN] {source_name}:{func_name} dropping malformed function from checkpoint"
            )
            del source_bucket[func_name]
        elif existing_fn.strip() and self.hard_reject_c_pointers:
            forbidden_fn_hits = self._find_forbidden_c_pointer_tokens(existing_fn)
            if forbidden_fn_hits:
                self.logger.warning(
                    f"[KEEP-FORBIDDEN-FN] {source_name}:{func_name} preserving checkpoint function despite forbidden tokens={','.join(forbidden_fn_hits)}"
                )
        has_recorded_failure = func_name in all_error_funcs_content.get(source_name, {})

        if func_name in self.excluded_function_names:
            self.logger.info(
                f"[SKIP] {test_source_name}:{func_name} in excluded_functions"
            )
            return

        # Highest-priority guard: keep translated checkpoint code stable across reruns.
        if has_valid_existing_fn and not retirement_notes:
            if self._clear_function_error_record(all_error_funcs_content, source_name, func_name):
                self.logger.info(
                    f"[CLEAR-STALE-ERROR] {source_name}:{func_name} valid checkpoint function"
                )
            self.logger.info(
                f"[SKIP-EXISTING] {test_source_name}:{func_name} preserve existing checkpoint function"
            )
            return
        if has_valid_existing_fn and retirement_notes:
            self.logger.info(
                f"[RETIREMENT-CALLER-REWRITE] {test_source_name}:{func_name} "
                f"dependencies={len(retirement_notes)}"
            )

        if self.skip_failed_functions and has_recorded_failure:
            self.logger.info(
                f"[SKIP-FAILED] {test_source_name}:{func_name} skip_failed_functions=1"
            )
            return

        prompt_ctx = self._build_initial_prompt_context(func_name, source_name, results, funcs_child)
        if prompt_ctx is None:
            all_error_funcs_content.setdefault(source_name, {})[func_name] = "// 上下文构建失败"
            increment_error_count()
            return

        cycle_peer_refs = self._cycle_probe_stub_plan.pop((test_source_name, function_ref), [])
        cycle_stub_note = ""
        if cycle_peer_refs:
            cycle_stub_note = self._build_cycle_stub_prompt_note(
                test_source_name=test_source_name,
                source_name=source_name,
                cycle_peers=cycle_peer_refs,
                results=results,
            )
            if cycle_stub_note:
                prompt_ctx.prompt += "\n\n" + cycle_stub_note + "\n"

        if is_placeholder_existing_fn:
            prompt_ctx.prompt += (
                "\n\n当前目标函数是循环占位实现，请在本轮必须补全真实函数体：\n"
                f"1) 移除 `{self._cycle_placeholder_marker}` 与 `unimplemented!/todo!`。\n"
                "2) 保持函数名与签名不变，仅补全正确主体。\n"
                "3) 若仍依赖环内其他函数，可保留其占位体，后续轮次会继续补全。\n"
            )

        max_retries = min(7 + depth * 2, self.params["max_retries"])
        max_regenerations = min(4 + depth, self.params["max_regenerations"])
        if self.ablation_disable_feedback_loop:
            max_retries = 1
            max_regenerations = 1
        if func_name.startswith("test_"):
            max_retries = min(max_retries, 10)

        include_files = list(self.data_manager.all_include_files)
        run_state = FunctionRunState(
            test_source_name=test_source_name,
            source_name=source_name,
            func_name=func_name,
            include_files=include_files,
            results=results,
            all_error_funcs_content=all_error_funcs_content,
            once_retry_count_dict=once_retry_count_dict,
            pending_accepted=getattr(self, "pending_accepted", {}),
            runtime_status=getattr(self, "runtime_status", {}),
            source_runtime_status=getattr(self, "source_runtime_status", {}),
            repair_records=getattr(self, "repair_records", {}),
            retry_count=0,
            verify_invocations=0,
            func_start_time=func_start_time,
            base_revision_id=self._current_module_revision_id(),
        )
        verify_include_files = self._collect_archive_verify_sources(results, source_name, include_files)
        run_state.active_verify_include_files = list(verify_include_files)
        focus_modules = {
            RustModuleNameRegistry(results.keys()).module_for_source(source_name)
        }
        run_state.committed_archive = copy.deepcopy(results)
        run_state.working_archive = copy.deepcopy(results)
        component_function_refs = [function_ref] + list(cycle_peer_refs)
        direct_dependency_refs = self._collect_next_round_editable_candidates(
            test_source_name,
            component_function_refs,
            run_state.working_archive,
            include_files,
            preferred_source=source_name,
            max_depth=1,
        )
        # Every direct dependency belongs to the initial editable component.
        # Truncating this list leaves calls visible in C while withholding the
        # corresponding F* unit, which no structured response can repair.
        # The configured limit still bounds later diagnostic-driven expansion.
        for dependency_ref in direct_dependency_refs:
            dependency_name = function_ref_name(dependency_ref)
            dependency_owner = function_ref_owner(dependency_ref) or self._resolve_structured_function_owner(
                archive=run_state.working_archive,
                function_name=dependency_ref,
                preferred_source=source_name,
                include_files=include_files,
            )
            dependency_key = (
                make_function_ref(dependency_owner, dependency_name)
                if dependency_owner and dependency_name
                else ""
            )
            if dependency_key in getattr(self, "retired_functions", {}):
                continue
            if dependency_ref not in component_function_refs:
                component_function_refs.append(dependency_ref)
        try:
            summary_dependency_depth = max(
                2,
                int(
                    self.params.get(
                        "structured_summary_dependency_depth",
                        self.params.get("structured_editable_dependency_depth", 2),
                    )
                    or 2
                ),
            )
        except (TypeError, ValueError):
            summary_dependency_depth = 2
        indirect_dependency_refs = self._collect_next_round_editable_candidates(
            test_source_name,
            [function_ref] + list(cycle_peer_refs),
            run_state.working_archive,
            include_files,
            preferred_source=source_name,
            max_depth=summary_dependency_depth,
        )
        shared_declaration_refs = self._collect_shared_declaration_function_refs(
            source_name=source_name,
            target_name=func_name,
            archive=run_state.working_archive,
            include_files=include_files,
        )
        expandable_function_refs = []
        for shared_ref in indirect_dependency_refs + shared_declaration_refs:
            if (
                shared_ref not in component_function_refs
                and shared_ref not in expandable_function_refs
            ):
                expandable_function_refs.append(shared_ref)
        run_state.loaded_function_refs = list(component_function_refs)
        run_state.expandable_function_refs = list(expandable_function_refs)
        run_state.editable_functions = list(component_function_refs)
        self._sync_function_scope_state(run_state)
        run_state.response_allowed_functions = {
            function_ref_name(name) for name in run_state.editable_functions
        }
        readonly_dependency_signature_hints = self._build_readonly_dependency_signature_hints(
            test_source_name,
            run_state.editable_functions,
            run_state.working_archive,
            include_files,
            source_name,
        )
        initial_instruction_notes = list(retirement_notes)
        if cycle_stub_note:
            initial_instruction_notes.append(cycle_stub_note)
        if is_placeholder_existing_fn:
            initial_instruction_notes.append(
                "The target is a cycle placeholder. Replace todo!/unimplemented! and the placeholder marker with a complete implementation while preserving its signature."
            )
        run_state.structured_context = self._build_initial_structured_context(
            prompt_ctx=prompt_ctx,
            archive=run_state.working_archive,
            source_name=source_name,
            func_name=func_name,
            include_files=include_files,
            editable_functions=run_state.editable_functions,
            expandable_functions=run_state.expandable_function_refs,
            instruction_notes=initial_instruction_notes,
            readonly_dependency_signature_hints=readonly_dependency_signature_hints,
        )
        initial_units = list(run_state.structured_context.units)
        self.logger.info(
            f"[INITIAL-EDITABLE-SCOPE] {test_source_name}:{func_name} "
            "functions="
            + ",".join(
                f"{unit.unit_id}:{unit.owner}::{unit.name}"
                for unit in initial_units
                if unit.kind.lower() == "function" and "read" not in unit.allow
            )
            + " modules="
            + ",".join(
                owner
                for owner in run_state.structured_context.writable_sources
                if owner != "Cargo.toml"
            )
            + f" module_items={sum(1 for unit in initial_units if unit.unit_id.startswith('M'))}"
            + f" expandable={sum(1 for unit in initial_units if unit.kind == 'function_summary')}"
        )
        run_state.module_repair_context = run_state.structured_context.module_repair_context
        prompt_ctx.prompt = run_state.structured_context.render_request()
        candidate_verify_invocations = 0

        trajectory_memory = Memory(max_size=5, memory_type="Trajectory")
        llm_start = time.time()
        init_llm_timeout = self._compute_llm_timeout(func_start_time)
        if init_llm_timeout < self.min_llm_timeout_seconds:
            run_state.last_feedback = (
                f"函数处理超时: {func_name} 剩余预算不足，放弃首次生成（remaining={self._remaining_func_seconds(func_start_time):.1f}s）"
            )
            self.record_final_failure(run_state)
            return
        self.logger.info(
            f"[LLM-REQ] {test_source_name}:{func_name} model={self.llm_model} prompt_chars={len(prompt_ctx.prompt)} timeout={init_llm_timeout}s"
        )
        response, selected_chat_id, candidate_verify_invocations = self._generate_candidates_and_pick_best(
            prompt=prompt_ctx.prompt,
            llm_model=self.llm_model,
            timeout_seconds=init_llm_timeout,
            base_temperature=0.0,
            candidate_count=self.multi_candidate_count,
            test_source_name=test_source_name,
            source_name=source_name,
            func_name=func_name,
            include_files=include_files,
            verify_include_files=run_state.active_verify_include_files,
            base_archive=run_state.working_archive,
            remaining_verify_budget=self.max_verify_invocations_per_func,
            stage="initial",
            module_repair_context=run_state.module_repair_context,
            structured_context=run_state.structured_context,
        )
        run_state.add_verify_invocations(candidate_verify_invocations)
        self.logger.info(
            f"[LLM-RESP] {test_source_name}:{func_name} chat_id={selected_chat_id} elapsed={time.time() - llm_start:.1f}s response_chars={len(response) if response else 0} candidate_verify_used={candidate_verify_invocations}"
        )
        if response == CONTEXT_LENGTH_EXCEEDED:
            if self._handoff_context_limit_to_cc_mini(
                run_state=run_state,
                cc_mini_source_context=cc_mini_source_context,
                prompt=prompt_ctx.prompt,
                stage="initial",
                include_files=include_files,
                results=results,
                all_error_funcs_content=all_error_funcs_content,
                once_retry_count_dict=once_retry_count_dict,
                func_start_time=func_start_time,
            ):
                return
            all_error_funcs_content.setdefault(source_name, {})[func_name] = run_state.last_feedback
            increment_error_count()
            return
        if self._is_llm_transport_error(response) and self._should_retry_initial_llm_with_fallback():
            fallback_model = self._fallback_model_name()
            fallback_timeout = max(self.min_llm_timeout_seconds, min(init_llm_timeout, 60))
            self.logger.warning(
                f"[LLM-ERROR] {test_source_name}:{func_name} first response unusable, retry with model={fallback_model}"
            )
            response, fallback_chat_id, _ = self._call_llm_logged(
                prompt=prompt_ctx.prompt,
                llm_model=fallback_model,
                timeout_seconds=fallback_timeout,
                temperature=0.0,
                test_source_name=test_source_name,
                source_name=source_name,
                func_name=func_name,
                stage="initial-fallback",
            )
            self.logger.info(
                f"[LLM-RESP-FALLBACK] {test_source_name}:{func_name} chat_id={fallback_chat_id} model={fallback_model} timeout={fallback_timeout}s response_chars={len(response) if response else 0}"
            )
            if response == CONTEXT_LENGTH_EXCEEDED:
                if self._handoff_context_limit_to_cc_mini(
                    run_state=run_state,
                    cc_mini_source_context=cc_mini_source_context,
                    prompt=prompt_ctx.prompt,
                    stage="initial-fallback",
                    include_files=include_files,
                    results=results,
                    all_error_funcs_content=all_error_funcs_content,
                    once_retry_count_dict=once_retry_count_dict,
                    func_start_time=func_start_time,
                ):
                    return
                all_error_funcs_content.setdefault(source_name, {})[func_name] = run_state.last_feedback
                increment_error_count()
                return
            if self._is_llm_transport_error(response):
                run_state.last_feedback = f"LLM 首次生成失败: {(response or '').strip()[:240]}"
                self.record_final_failure(run_state)
                return
        elif self._is_llm_transport_error(response):
            run_state.last_feedback = f"LLM 首次生成失败: {(response or '').strip()[:240]}"
            self.record_final_failure(run_state)
            return

        run_state.last_verify_scope = list(run_state.active_verify_include_files)
        max_global_stagnant = int(
            self.params.get("max_global_stagnant_retries", self.max_stagnant_retries + 3)
        )

        direct_regen_requested = False
        for regenerate_idx in range(max_regenerations):
            direct_regen_requested = False
            run_state.reset_retry_tracking()
            for retry_idx in range(max_retries):
                elapsed_func = time.time() - func_start_time
                if elapsed_func > self.max_func_seconds:
                    run_state.mark_timeout(
                        f"函数处理超时: {func_name} 已运行 {elapsed_func:.1f}s, 超过 max_func_seconds={self.max_func_seconds}s"
                    )
                    self.logger.warning(f"[FUNC-TIMEOUT] {test_source_name}:{func_name} {run_state.last_feedback}")
                    break

                self.logger.info(
                    f"[RETRY] {test_source_name}:{func_name} retry={retry_idx + 1}/{max_retries} regen={regenerate_idx + 1}/{max_regenerations}"
                )
                clean_response = remove_markdown_code_block(response)
                scope_expansion_error = ""
                while run_state.structured_context is not None:
                    structured_response = StructuredTranslationProtocol().parse_response(
                        clean_response,
                        run_state.structured_context,
                    )
                    expansion_changes = (
                        [
                            change
                            for change in structured_response.changes
                            if change.action == "expand"
                        ]
                        if structured_response.is_structured
                        and not structured_response.error
                        else []
                    )
                    if not expansion_changes:
                        break
                    max_expansion_rounds = max(
                        1,
                        int(
                            self.params.get(
                                "structured_scope_expansion_max_rounds",
                                8,
                            )
                            or 8
                        ),
                    )
                    if run_state.scope_expansion_rounds >= max_expansion_rounds:
                        scope_expansion_error = (
                            "structured scope expansion limit reached; request all "
                            f"required X* refs together (limit={max_expansion_rounds})"
                        )
                        break
                    promoted = self._promote_scope_expansion_changes(
                        run_state=run_state,
                        context=run_state.structured_context,
                        changes=expansion_changes,
                    )
                    if not promoted:
                        scope_expansion_error = (
                            "scope expansion did not promote any function; use only "
                            "X* refs present in the current request"
                        )
                        break
                    run_state.scope_expansion_rounds += 1
                    run_state.response_allowed_functions = {
                        function_ref_name(name)
                        for name in run_state.editable_functions
                    }
                    run_state.structured_context = (
                        self._rebuild_structured_context_after_expansion(
                            prompt_ctx=prompt_ctx,
                            run_state=run_state,
                            instruction_notes=list(initial_instruction_notes)
                            + list(run_state.swe_regen_notes),
                        )
                    )
                    run_state.module_repair_context = (
                        run_state.structured_context.module_repair_context
                    )
                    expanded_prompt = run_state.structured_context.render_request()
                    expansion_timeout = self._compute_llm_timeout(func_start_time)
                    if expansion_timeout < self.min_llm_timeout_seconds:
                        scope_expansion_error = (
                            "function timeout budget exhausted while expanding "
                            "structured function scope"
                        )
                        break
                    self.logger.info(
                        f"[SCOPE-EXPAND-REQ] {test_source_name}:{func_name} "
                        f"round={run_state.scope_expansion_rounds}/{max_expansion_rounds} "
                        f"promoted={','.join(promoted)} "
                        f"loaded={len(run_state.loaded_function_refs)} "
                        f"remaining={len(run_state.expandable_function_refs)} "
                        f"prompt_chars={len(expanded_prompt)}"
                    )
                    response, expansion_chat_id, _ = self._call_llm_logged(
                        prompt=expanded_prompt,
                        llm_model=self.llm_model,
                        timeout_seconds=expansion_timeout,
                        temperature=0.0,
                        test_source_name=test_source_name,
                        source_name=source_name,
                        func_name=func_name,
                        stage=f"{run_state.response_stage}-scope-expand",
                    )
                    self.logger.info(
                        f"[SCOPE-EXPAND-RESP] {test_source_name}:{func_name} "
                        f"chat_id={expansion_chat_id} "
                        f"response_chars={len(response) if response else 0}"
                    )
                    if response == CONTEXT_LENGTH_EXCEEDED:
                        scope_expansion_error = self._record_context_limit_feedback(
                            run_state,
                            stage=f"{run_state.response_stage}-scope-expand",
                            prompt=expanded_prompt,
                        )
                        break
                    if self._is_llm_transport_error(response):
                        scope_expansion_error = (
                            "LLM scope expansion request failed: "
                            + str(response or "").strip()[:240]
                        )
                        break
                    clean_response = remove_markdown_code_block(response)
                attempt_base_archive = copy.deepcopy(run_state.working_archive)
                deletion_snapshot = getattr(
                    self,
                    "_candidate_module_repair_deletions",
                    lambda _archive: {},
                )(run_state.working_archive)
                candidate_manifest_before = self._candidate_manifest_sections(
                    run_state.working_archive
                )
                if scope_expansion_error:
                    candidate_results, merge_error = None, scope_expansion_error
                else:
                    candidate_results, merge_error = self._apply_response_to_archive(
                        clean_response,
                        func_name,
                        source_name,
                        include_files,
                        run_state.working_archive,
                        allowed_function_names=run_state.response_allowed_functions,
                        enforce_forbidden_tokens=(
                            self.hard_reject_c_pointers
                            and run_state.response_stage in {"initial", "regen"}
                        ),
                        module_repair_context=run_state.module_repair_context,
                        structured_context=run_state.structured_context,
                    )
                consume_scope_notes = getattr(
                    self,
                    "_consume_structured_scope_drop_notes",
                    lambda: [],
                )
                run_state.structured_scope_drop_feedback = "\n".join(
                    consume_scope_notes()
                )
                candidate_has_new_destructive_ast_operation = False
                if candidate_results is not None and not merge_error:
                    candidate_deletions = getattr(
                        self,
                        "_candidate_module_repair_deletions",
                        lambda _archive: {},
                    )(candidate_results)
                    candidate_has_new_destructive_ast_operation = (
                        candidate_deletions != deletion_snapshot
                    )
                    persistence_error = getattr(
                        self,
                        "_validate_archive_candidate_persistence",
                        lambda _before, _after, _include: "",
                    )(
                        attempt_base_archive,
                        candidate_results,
                        include_files,
                    )
                    if persistence_error:
                        merge_error = persistence_error
                        candidate_has_new_destructive_ast_operation = True
                        getattr(
                            self,
                            "_discard_module_repair_deletions",
                            lambda _archive: None,
                        )(candidate_results)
                        getattr(
                            self,
                            "_discard_candidate_manifest_sections",
                            lambda _archive: None,
                        )(candidate_results)
                        getattr(
                            self,
                            "_discard_candidate_module_sources",
                            lambda _archive: None,
                        )(candidate_results)

                module_repair_noop = (
                    not merge_error
                    and run_state.response_stage == "fix"
                    and run_state.module_repair_context is not None
                    and ModuleItemRepairProtocol.is_noop_repair(
                        context=run_state.module_repair_context,
                        before=run_state.working_archive,
                        after=candidate_results,
                    )
                    and not self._candidate_revision_changed(
                        before_archive=run_state.working_archive,
                        after_archive=candidate_results,
                        before_manifest=candidate_manifest_before,
                        after_manifest=(
                            self._candidate_manifest_sections(candidate_results)
                            if candidate_results is not None
                            else candidate_manifest_before
                        ),
                    )
                )
                if module_repair_noop:
                    no_op_message = (
                        "repair 响应未改变任何函数或模块项；如需删除冲突项，"
                        "请使用 prompt 中已有的 M* ref："
                        "<unit ref=\"Mx\" action=\"delete\" />"
                    )
                    run_state.no_progress_retries += 1
                    self.logger.info(
                        f"[MODULE-REPAIR-NOOP] {test_source_name}:{func_name} "
                        f"no_progress={run_state.no_progress_retries}"
                    )
                    if (
                        self.enable_cc_mini_agent_fallback
                        and run_state.last_verify_result is not None
                        and not run_state.last_verify_result.success
                        and run_state.no_progress_retries >= self.module_noop_handoff_retries
                    ):
                        run_state.request_stop("early_fallback", no_op_message)
                        self.logger.info(
                            f"[EARLY-FALLBACK-MODULE-NOOP] {test_source_name}:{func_name}"
                        )
                        break
                    merge_error = no_op_message

                if merge_error:
                    rejected_draft = self._rejected_target_draft_context(
                        run_state.structured_context,
                        func_name,
                        response=clean_response,
                    )
                    if rejected_draft:
                        run_state.last_rejected_draft_context = rejected_draft
                    run_state.last_feedback = merge_error
                    run_state.last_diagnostic_codes = set()
                    run_state.no_progress_retries += 1
                    is_malformed_output = self._is_malformed_target_output_failure(merge_error)
                    if is_malformed_output:
                        run_state.malformed_parse_retries += 1
                    else:
                        run_state.malformed_parse_retries = 0
                    rejection_tag = self._structured_rejection_log_tag(merge_error)
                    if rejection_tag == "PROTOCOL-REJECT":
                        run_state.protocol_rejection_retries += 1
                    else:
                        run_state.protocol_rejection_retries = 0
                    self.logger.info(
                        f"[{rejection_tag}] {test_source_name}:{func_name} "
                        f"{merge_error[:200]}"
                    )

                    if rejection_tag == "LLM-HANDOFF":
                        handoff_feedback = self._clip_text(merge_error, 1200)
                        expansion_response = self._handoff_scope_expansion_response(
                            handoff_feedback,
                            run_state.structured_context,
                        )
                        if expansion_response:
                            response = expansion_response
                            self.logger.info(
                                f"[LLM-HANDOFF-SCOPE-EXPAND] {test_source_name}:{func_name} "
                                f"stage={run_state.response_stage}"
                            )
                            continue
                        if self.enable_cc_mini_agent_fallback:
                            run_state.cc_mini_fallback_requested = True
                            run_state.request_stop(
                                "early_fallback",
                                "生成阶段模型主动请求转交 CC-MINI: " + handoff_feedback,
                            )
                            self.logger.info(
                                f"[LLM-HANDOFF-CC-MINI] {test_source_name}:{func_name} "
                                f"stage={run_state.response_stage} {handoff_feedback[:260]}"
                            )
                            break
                        self.logger.info(
                            f"[LLM-HANDOFF-NO-CC-MINI] {test_source_name}:{func_name} "
                            f"stage={run_state.response_stage}"
                        )
                        break

                    if self._generation_response_requires_regen(
                        run_state.response_stage,
                        rejection_tag,
                    ):
                        safety_regen_limit = max(1, int(self.safety_gate_reject_retries))
                        repeated_safety_rejection = (
                            regenerate_idx + 1 >= safety_regen_limit
                        )
                        regen_note = self._clip_text(
                            "上一轮生成结果被安全策略硬拒绝；不要重发相同实现或只改写语法。"
                            "先定位不安全模式的来源：若来自函数签名或共享 type/struct/trait，"
                            "必须同时 replace 本轮提供的相关 M* 和所有受影响 F*，改成借用、"
                            "slice、Vec、Option、泛型或安全句柄；不要为了保持 C 指针签名而继续"
                            "输出 *mut/*const、c_void 或 unsafe。若请求没有覆盖完成安全迁移所需"
                            "的定义，只返回 XML handoff。\n"
                            + merge_error,
                            self.swe_regen_assist_note_max_chars,
                        ).strip()
                        if regen_note:
                            run_state.record_swe_note(
                                regen_note,
                                self.swe_regen_assist_max_notes,
                            )
                        if repeated_safety_rejection:
                            if self.enable_cc_mini_agent_fallback:
                                run_state.cc_mini_fallback_requested = True
                                run_state.request_stop(
                                    "early_fallback",
                                    "连续生成候选未通过 safe Rust 策略，转交 CC-MINI: "
                                    + self._clip_text(merge_error, 600),
                                )
                                self.logger.info(
                                    f"[GEN-SAFETY-REJECT-HANDOFF] {test_source_name}:{func_name} "
                                    f"rejections={regenerate_idx + 1} limit={safety_regen_limit}"
                                )
                            else:
                                self.logger.info(
                                    f"[GEN-SAFETY-REJECT-LIMIT] {test_source_name}:{func_name} "
                                    f"rejections={regenerate_idx + 1} limit={safety_regen_limit}"
                                )
                            break
                        else:
                            direct_regen_requested = True
                            self.logger.info(
                                f"[GEN-SAFETY-REJECT-REGEN] {test_source_name}:{func_name} "
                                f"stage={run_state.response_stage}"
                            )
                            break

                    if (
                        merge_error
                        and self._should_request_protocol_fallback(
                            enabled=self.enable_cc_mini_agent_fallback,
                            rejection_tag=rejection_tag,
                            rejection_retries=run_state.protocol_rejection_retries,
                            retry_limit=self.parse_fail_handoff_retries,
                        )
                    ):
                        run_state.cc_mini_fallback_requested = True
                        run_state.request_stop(
                            "early_fallback",
                            f"连续 {run_state.protocol_rejection_retries} 次候选未通过结构化协议/AST 合并，提前转交 CC-MINI fallback: "
                            + self._clip_text(merge_error, 180)
                        )
                        self.logger.info(
                            f"[EARLY-FALLBACK-PROTOCOL] {test_source_name}:{func_name} {run_state.last_feedback}"
                        )
                        break

                    if (
                        merge_error
                        and run_state.no_progress_retries >= self.no_progress_regen_retries
                    ):
                        self.logger.info(
                            f"[EARLY-REGEN-NOPROGRESS-PARSE] {test_source_name}:{func_name} no progress for {run_state.no_progress_retries} parse retries"
                        )
                        break
                if not merge_error:
                    run_state.malformed_parse_retries = 0
                    run_state.protocol_rejection_retries = 0
                    # Keep latest parsable archive so next fix prompt can patch incrementally.
                    run_state.working_archive = candidate_results
                    self._refresh_cycle_placeholder_state(
                        test_source_name=test_source_name,
                        results=run_state.working_archive,
                        focus_funcs=set(cycle_peer_refs + [function_ref]),
                    )
                    run_state.active_verify_include_files = self._collect_archive_verify_sources(
                        candidate_results,
                        source_name,
                        include_files,
                    )
                    if run_state.verify_invocations >= self.max_verify_invocations_per_func:
                        run_state.request_stop(
                            "verify_budget",
                            f"verify 调用次数达到上限({self.max_verify_invocations_per_func})，提前停止当前函数。"
                        )
                        self.logger.info(
                            f"[EARLY-STOP] {test_source_name}:{func_name} {run_state.last_feedback}"
                        )
                        break
                    verify_start = time.time()
                    primary_scope, secondary_scope = self._resolve_verify_scopes(
                        archive=candidate_results,
                        source_name=source_name,
                        include_files=include_files,
                    )
                    self.logger.info(
                        f"[VERIFY-REQ] {test_source_name}:{func_name} archive_scope={len(run_state.active_verify_include_files)} primary_scope={len(primary_scope)} secondary_scope={len(secondary_scope)} budget_remain={max(0, self.max_verify_invocations_per_func - run_state.verify_invocations)}"
                    )
                    verify_result, used_verify, verify_stage, used_scope = self._verify_archive_with_strategy(
                        archive=candidate_results,
                        source_name=source_name,
                        include_files=include_files,
                        crate_name=f"verify_{normalize_rust_module_name(test_source_name)}",
                        remaining_budget=max(0, self.max_verify_invocations_per_func - run_state.verify_invocations),
                        log_label=f"{test_source_name}:{func_name}",
                    )
                    if verify_result is None:
                        run_state.request_stop(
                            "verify_budget",
                            f"verify 调用次数达到上限({self.max_verify_invocations_per_func})，提前停止当前函数。"
                        )
                        self.logger.info(
                            f"[EARLY-STOP] {test_source_name}:{func_name} {run_state.last_feedback}"
                        )
                        break

                    run_state.add_verify_invocations(used_verify)
                    run_state.last_verify_result = verify_result
                    run_state.last_verify_scope = list(used_scope)
                    self.logger.info(
                        f"[VERIFY-RESP] {test_source_name}:{func_name} elapsed={time.time() - verify_start:.1f}s success={verify_result.success} diagnostics={len(verify_result.diagnostics)} stage={verify_stage} cache_hit={int(getattr(verify_result, 'cache_hit', False))} used_verify={used_verify} scope={len(used_scope)}"
                    )
                    if not verify_result.success:
                        self.logger.info(
                            f"[VERIFY-SANDBOX] {test_source_name}:{func_name} sandbox={verify_result.sandbox_dir}"
                        )

                    if verify_result.success:
                        target_after = candidate_results.get(source_name, {}).get(func_name, "")
                        if self._is_cycle_placeholder_function(target_after):
                            run_state.last_feedback = (
                                f"目标函数 {func_name} 仍为占位实现（包含 unimplemented/todo），继续补全真实函数体。"
                            )
                            run_state.last_diagnostic_codes = {"PLACEHOLDER"}
                            run_state.no_progress_retries += 1
                            self.logger.info(
                                f"[VERIFY-PLACEHOLDER] {test_source_name}:{func_name} placeholder target cannot pass"
                            )
                            # The current response cannot become valid through another
                            # identical verify. Regenerate from committed state instead.
                            break

                        active_cycle_set = self._cycle_placeholder_active.get(test_source_name, set())
                        if func_name in active_cycle_set:
                            active_cycle_set.discard(func_name)
                            if not active_cycle_set and test_source_name in self._cycle_placeholder_active:
                                del self._cycle_placeholder_active[test_source_name]
                        committed = self._commit_verified_translation_and_check_runtime_tests(
                            accepted_archive=candidate_results,
                            include_files=include_files,
                            results=results,
                            all_error_funcs_content=all_error_funcs_content,
                            once_retry_count_dict=once_retry_count_dict,
                            source_name=source_name,
                            test_source_name=test_source_name,
                            func_name=func_name,
                            retry_count=retry_idx,
                            verify_invocations=run_state.verify_invocations,
                            func_start_time=func_start_time,
                            success_log_label="PASS",
                            runtime_failure_log_label="PASS-BUT-TEST-FAIL",
                            success_detail=f"retries={retry_idx} regenerations={regenerate_idx}",
                        )
                        if committed:
                            return
                        self._prepare_commit_failure_for_regeneration(run_state)
                        self.logger.info(
                            f"[FINAL-COMMIT-NEXT-REGEN] {test_source_name}:{func_name} "
                            f"{run_state.last_feedback[:260]}"
                        )
                        break

                    if verify_stage == "layered-full":
                        run_state.last_feedback = verify_result.summarize_for_llm(
                            max_items=25,
                            focus_modules=focus_modules,
                        )
                        run_state.last_diagnostic_codes = self._extract_diagnostic_codes(
                            verify_result
                        )
                        run_state.last_detailed_compile_feedback = (
                            self._format_verify_diagnostics_for_debug(
                                verify_result,
                                focus_modules=focus_modules,
                            )
                        )
                        run_state.request_stop(
                            "early_fallback",
                            "局部 owner/dependency 验证已通过，但全量集成验证失败；"
                            "该跨模块 blocker 交给一次 CC-MINI 处理。",
                        )
                        self.logger.info(
                            f"[EARLY-FALLBACK-INTEGRATION] {test_source_name}:{func_name} "
                            f"diagnostics={len(verify_result.diagnostics)}"
                        )
                        break

                    if self._is_verify_timeout(verify_result):
                        if (not self.verify_full_archive) and len(run_state.active_verify_include_files) > 1:
                            run_state.active_verify_include_files = [source_name]
                            self.logger.info(
                                f"[VERIFY-SCOPE-SHRINK] {test_source_name}:{func_name} timeout -> source-only verify"
                            )
                        run_state.last_feedback = (
                            f"cargo verify 超时(returncode={verify_result.returncode})，"
                            f"下轮继续并使用更小验证范围。"
                        )
                        run_state.last_detailed_compile_feedback = self._format_verify_diagnostics_for_debug(
                            verify_result,
                            focus_modules=focus_modules,
                            max_items=6,
                            max_rendered_chars=300,
                        )
                        if run_state.last_detailed_compile_feedback:
                            self.logger.info(
                                f"[VERIFY-TIMEOUT-DETAIL] {test_source_name}:{func_name}\n{run_state.last_detailed_compile_feedback}"
                            )
                        run_state.last_diagnostic_codes = {"TIMEOUT"}
                        continue

                    run_state.last_feedback = verify_result.summarize_for_llm(max_items=25, focus_modules=focus_modules)
                    run_state.last_diagnostic_codes = self._extract_diagnostic_codes(verify_result)
                    self.logger.info(f"[VERIFY-FAIL] {test_source_name}:{func_name} {run_state.last_feedback[:260]}")
                    current_error_count = sum(
                        1 for d in (verify_result.diagnostics or []) if (getattr(d, "level", "") or "") == "error"
                    )
                    previous_best_error_count = run_state.best_error_count
                    rolled_back_destructive_candidate = run_state.record_failed_candidate(
                        candidate_results,
                        error_count=current_error_count,
                        has_new_destructive_ast_operation=(
                            candidate_has_new_destructive_ast_operation
                        ),
                        attempt_base_archive=attempt_base_archive,
                    )
                    if (
                        previous_best_error_count is None
                        or current_error_count < previous_best_error_count
                    ):
                        run_state.no_progress_retries = 0
                    else:
                        run_state.no_progress_retries += 1
                    if rolled_back_destructive_candidate:
                        getattr(
                            self,
                            "_discard_module_repair_deletions",
                            lambda _archive: None,
                        )(candidate_results)
                        getattr(
                            self,
                            "_discard_candidate_manifest_sections",
                            lambda _archive: None,
                        )(candidate_results)
                        getattr(
                            self,
                            "_discard_candidate_module_sources",
                            lambda _archive: None,
                        )(candidate_results)
                        self.logger.info(
                            f"[ROLLBACK-FAILED-DESTRUCTIVE-AST] {test_source_name}:{func_name} "
                            f"errors={current_error_count} restored_attempt_base=1"
                        )
                    self.logger.info(
                        f"[PROGRESS] {test_source_name}:{func_name} errors={current_error_count} best={run_state.best_error_count} no_progress={run_state.no_progress_retries}/{self.no_progress_regen_retries}"
                    )
                    run_state.last_detailed_compile_feedback = self._format_verify_diagnostics_for_debug(
                        verify_result,
                        focus_modules=focus_modules,
                    )
                    if run_state.last_detailed_compile_feedback:
                        self.logger.info(
                            f"[VERIFY-DETAIL] {test_source_name}:{func_name}\n{run_state.last_detailed_compile_feedback}"
                        )

                    if self._is_structural_syntax_failure(run_state.last_feedback):
                        committed_extra = (run_state.committed_archive or {}).get(source_name, {}).get("extra", "")
                        run_state.working_archive.setdefault(source_name, {})["extra"] = committed_extra
                        self.logger.info(
                            f"[ROLLBACK-EXTRA] {test_source_name}:{func_name} structural syntax error -> reset module extra"
                        )

                    if self._is_test_source(source_name) and self._is_unresolved_symbol_failure(run_state.last_diagnostic_codes, run_state.last_feedback):
                        alias_archive, alias_info = self._auto_alias_missing_test_values(
                            run_state.working_archive,
                            source_name,
                            include_files,
                            run_state.last_feedback,
                        )
                        if alias_archive is not None:
                            self.logger.info(
                                f"[AUTO-ALIAS] {test_source_name}:{func_name} {alias_info}"
                            )
                            run_state.working_archive = alias_archive
                            if run_state.verify_invocations >= self.max_verify_invocations_per_func:
                                run_state.request_stop(
                                    "verify_budget",
                                    f"verify 调用次数达到上限({self.max_verify_invocations_per_func})，提前停止自动别名修复。"
                                )
                                self.logger.info(
                                    f"[EARLY-STOP] {test_source_name}:{func_name} {run_state.last_feedback}"
                                )
                                break
                            alias_verify, alias_used_verify, alias_stage, alias_scope = self._verify_archive_with_strategy(
                                archive=alias_archive,
                                source_name=source_name,
                                include_files=include_files,
                                crate_name=f"verify_{normalize_rust_module_name(test_source_name)}_alias",
                                remaining_budget=max(0, self.max_verify_invocations_per_func - run_state.verify_invocations),
                                log_label=f"{test_source_name}:{func_name}:alias",
                            )
                            if alias_verify is None:
                                run_state.request_stop(
                                    "verify_budget",
                                    f"verify 调用次数达到上限({self.max_verify_invocations_per_func})，提前停止自动别名修复。"
                                )
                                self.logger.info(
                                    f"[EARLY-STOP] {test_source_name}:{func_name} {run_state.last_feedback}"
                                )
                                break
                            run_state.add_verify_invocations(alias_used_verify)
                            run_state.last_verify_result = alias_verify
                            run_state.last_verify_scope = list(alias_scope)
                            self.logger.info(
                                f"[VERIFY-AUTO-ALIAS] {test_source_name}:{func_name} success={alias_verify.success} diagnostics={len(alias_verify.diagnostics)} stage={alias_stage} cache_hit={int(getattr(alias_verify, 'cache_hit', False))} used_verify={alias_used_verify}"
                            )
                            if alias_verify.success:
                                committed = self._commit_verified_translation_and_check_runtime_tests(
                                    accepted_archive=alias_archive,
                                    include_files=include_files,
                                    results=results,
                                    all_error_funcs_content=all_error_funcs_content,
                                    once_retry_count_dict=once_retry_count_dict,
                                    source_name=source_name,
                                    test_source_name=test_source_name,
                                    func_name=func_name,
                                    retry_count=retry_idx,
                                    verify_invocations=run_state.verify_invocations,
                                    func_start_time=func_start_time,
                                    success_log_label="PASS-AUTO-ALIAS",
                                    runtime_failure_log_label="PASS-AUTO-ALIAS-BUT-TEST-FAIL",
                                    success_detail=f"retries={retry_idx} regenerations={regenerate_idx}",
                                )
                                if committed:
                                    return
                                self._prepare_commit_failure_for_regeneration(run_state)
                                self.logger.info(
                                    f"[FINAL-COMMIT-NEXT-REGEN] {test_source_name}:{func_name} "
                                    f"{run_state.last_feedback[:260]}"
                                )
                                break

                            run_state.last_feedback = alias_verify.summarize_for_llm(max_items=25, focus_modules=focus_modules)
                            run_state.last_diagnostic_codes = self._extract_diagnostic_codes(alias_verify)
                            run_state.last_detailed_compile_feedback = self._format_verify_diagnostics_for_debug(
                                alias_verify,
                                focus_modules=focus_modules,
                            )
                            self.logger.info(
                                f"[VERIFY-FAIL-AUTO-ALIAS] {test_source_name}:{func_name} {run_state.last_feedback[:260]}"
                            )
                        elif alias_info:
                            self.logger.info(
                                f"[AUTO-ALIAS-SKIP] {test_source_name}:{func_name} {alias_info}"
                            )

                        if self._is_unresolved_symbol_failure(run_state.last_diagnostic_codes, run_state.last_feedback):
                            placeholder_archive, placeholder_info = self._auto_inject_missing_test_value_placeholders(
                                run_state.working_archive,
                                source_name,
                                include_files,
                                run_state.last_feedback,
                            )
                            if placeholder_archive is not None:
                                self.logger.info(
                                    f"[AUTO-PLACEHOLDER] {test_source_name}:{func_name} {placeholder_info}"
                                )
                                run_state.working_archive = placeholder_archive
                                if run_state.verify_invocations >= self.max_verify_invocations_per_func:
                                    run_state.request_stop(
                                        "verify_budget",
                                        f"verify 调用次数达到上限({self.max_verify_invocations_per_func})，提前停止占位符修复。"
                                    )
                                    self.logger.info(
                                        f"[EARLY-STOP] {test_source_name}:{func_name} {run_state.last_feedback}"
                                    )
                                    break
                                placeholder_verify, placeholder_used_verify, placeholder_stage, placeholder_scope = self._verify_archive_with_strategy(
                                    archive=placeholder_archive,
                                    source_name=source_name,
                                    include_files=include_files,
                                    crate_name=f"verify_{normalize_rust_module_name(test_source_name)}_placeholder",
                                    remaining_budget=max(0, self.max_verify_invocations_per_func - run_state.verify_invocations),
                                    log_label=f"{test_source_name}:{func_name}:placeholder",
                                )
                                if placeholder_verify is None:
                                    run_state.request_stop(
                                        "verify_budget",
                                        f"verify 调用次数达到上限({self.max_verify_invocations_per_func})，提前停止占位符修复。"
                                    )
                                    self.logger.info(
                                        f"[EARLY-STOP] {test_source_name}:{func_name} {run_state.last_feedback}"
                                    )
                                    break
                                run_state.add_verify_invocations(placeholder_used_verify)
                                run_state.last_verify_result = placeholder_verify
                                run_state.last_verify_scope = list(placeholder_scope)
                                self.logger.info(
                                    f"[VERIFY-AUTO-PLACEHOLDER] {test_source_name}:{func_name} success={placeholder_verify.success} diagnostics={len(placeholder_verify.diagnostics)} stage={placeholder_stage} cache_hit={int(getattr(placeholder_verify, 'cache_hit', False))} used_verify={placeholder_used_verify}"
                                )
                                if placeholder_verify.success:
                                    committed = self._commit_verified_translation_and_check_runtime_tests(
                                        accepted_archive=placeholder_archive,
                                        include_files=include_files,
                                        results=results,
                                        all_error_funcs_content=all_error_funcs_content,
                                        once_retry_count_dict=once_retry_count_dict,
                                        source_name=source_name,
                                        test_source_name=test_source_name,
                                        func_name=func_name,
                                        retry_count=retry_idx,
                                        verify_invocations=run_state.verify_invocations,
                                        func_start_time=func_start_time,
                                        success_log_label="PASS-AUTO-PLACEHOLDER",
                                        runtime_failure_log_label="PASS-AUTO-PLACEHOLDER-BUT-TEST-FAIL",
                                        success_detail=f"retries={retry_idx} regenerations={regenerate_idx}",
                                    )
                                    if committed:
                                        return
                                    self._prepare_commit_failure_for_regeneration(run_state)
                                    self.logger.info(
                                        f"[FINAL-COMMIT-NEXT-REGEN] {test_source_name}:{func_name} "
                                        f"{run_state.last_feedback[:260]}"
                                    )
                                    break

                                run_state.last_feedback = placeholder_verify.summarize_for_llm(max_items=25, focus_modules=focus_modules)
                                run_state.last_diagnostic_codes = self._extract_diagnostic_codes(placeholder_verify)
                                run_state.last_detailed_compile_feedback = self._format_verify_diagnostics_for_debug(
                                    placeholder_verify,
                                    focus_modules=focus_modules,
                                )
                                self.logger.info(
                                    f"[VERIFY-FAIL-AUTO-PLACEHOLDER] {test_source_name}:{func_name} {run_state.last_feedback[:260]}"
                                )
                            elif placeholder_info:
                                self.logger.info(
                                    f"[AUTO-PLACEHOLDER-SKIP] {test_source_name}:{func_name} {placeholder_info}"
                                )

                    if self._is_test_source(source_name) and self._is_missing_constructor_failure(run_state.last_feedback):
                        ctor_archive, ctor_info = self._auto_inject_missing_new_constructor(
                            run_state.working_archive,
                            source_name,
                            run_state.last_feedback,
                        )
                        if ctor_archive is not None:
                            self.logger.info(
                                f"[AUTO-CTOR] {test_source_name}:{func_name} {ctor_info}"
                            )
                            run_state.working_archive = ctor_archive
                            if run_state.verify_invocations >= self.max_verify_invocations_per_func:
                                run_state.request_stop(
                                    "verify_budget",
                                    f"verify 调用次数达到上限({self.max_verify_invocations_per_func})，提前停止构造器修复。"
                                )
                                self.logger.info(
                                    f"[EARLY-STOP] {test_source_name}:{func_name} {run_state.last_feedback}"
                                )
                                break
                            ctor_verify, ctor_used_verify, ctor_stage, ctor_scope = self._verify_archive_with_strategy(
                                archive=ctor_archive,
                                source_name=source_name,
                                include_files=include_files,
                                crate_name=f"verify_{normalize_rust_module_name(test_source_name)}_ctor",
                                remaining_budget=max(0, self.max_verify_invocations_per_func - run_state.verify_invocations),
                                log_label=f"{test_source_name}:{func_name}:ctor",
                            )
                            if ctor_verify is None:
                                run_state.request_stop(
                                    "verify_budget",
                                    f"verify 调用次数达到上限({self.max_verify_invocations_per_func})，提前停止构造器修复。"
                                )
                                self.logger.info(
                                    f"[EARLY-STOP] {test_source_name}:{func_name} {run_state.last_feedback}"
                                )
                                break
                            run_state.add_verify_invocations(ctor_used_verify)
                            run_state.last_verify_result = ctor_verify
                            run_state.last_verify_scope = list(ctor_scope)
                            self.logger.info(
                                f"[VERIFY-AUTO-CTOR] {test_source_name}:{func_name} success={ctor_verify.success} diagnostics={len(ctor_verify.diagnostics)} stage={ctor_stage} cache_hit={int(getattr(ctor_verify, 'cache_hit', False))} used_verify={ctor_used_verify}"
                            )
                            if ctor_verify.success:
                                committed = self._commit_verified_translation_and_check_runtime_tests(
                                    accepted_archive=ctor_archive,
                                    include_files=include_files,
                                    results=results,
                                    all_error_funcs_content=all_error_funcs_content,
                                    once_retry_count_dict=once_retry_count_dict,
                                    source_name=source_name,
                                    test_source_name=test_source_name,
                                    func_name=func_name,
                                    retry_count=retry_idx,
                                    verify_invocations=run_state.verify_invocations,
                                    func_start_time=func_start_time,
                                    success_log_label="PASS-AUTO-CTOR",
                                    runtime_failure_log_label="PASS-AUTO-CTOR-BUT-TEST-FAIL",
                                    success_detail=f"retries={retry_idx} regenerations={regenerate_idx}",
                                )
                                if committed:
                                    return
                                self._prepare_commit_failure_for_regeneration(run_state)
                                self.logger.info(
                                    f"[FINAL-COMMIT-NEXT-REGEN] {test_source_name}:{func_name} "
                                    f"{run_state.last_feedback[:260]}"
                                )
                                break

                            run_state.last_feedback = ctor_verify.summarize_for_llm(max_items=25, focus_modules=focus_modules)
                            run_state.last_diagnostic_codes = self._extract_diagnostic_codes(ctor_verify)
                            run_state.last_detailed_compile_feedback = self._format_verify_diagnostics_for_debug(
                                ctor_verify,
                                focus_modules=focus_modules,
                            )
                            self.logger.info(
                                f"[VERIFY-FAIL-AUTO-CTOR] {test_source_name}:{func_name} {run_state.last_feedback[:260]}"
                            )
                        elif ctor_info:
                            self.logger.info(
                                f"[AUTO-CTOR-SKIP] {test_source_name}:{func_name} {ctor_info}"
                            )

                    if (
                        self.enable_cc_mini_agent_fallback
                        and self.swe_fast_fallback_on_unresolved_symbol
                        and not rolled_back_destructive_candidate
                        and (retry_idx + 1) >= self.unresolved_symbol_handoff_retries
                        and self._is_unresolved_symbol_failure(run_state.last_diagnostic_codes, run_state.last_feedback)
                    ):
                        run_state.request_stop(
                            "early_fallback",
                            "检测到重复未解析符号错误(E0422/E0425/E0433)，提前转交 CC-MINI fallback: "
                            + run_state.last_feedback[:200]
                        )
                        self.logger.info(
                            f"[EARLY-FALLBACK] {test_source_name}:{func_name} {run_state.last_feedback}"
                        )
                        break

                    signature = self._normalize_feedback_signature(run_state.last_feedback)
                    if signature and signature == run_state.last_verify_signature:
                        run_state.stagnant_verify_count += 1
                    else:
                        run_state.last_verify_signature = signature
                        run_state.stagnant_verify_count = 1

                    if signature:
                        run_state.repeat_signature_count[signature] += 1
                        self.logger.info(
                            f"[DIAG-SIGNATURE] {test_source_name}:{func_name} signature={signature[:220]} stagnant={run_state.stagnant_verify_count} repeat={run_state.repeat_signature_count[signature]}"
                        )
                        if run_state.repeat_signature_count[signature] >= max_global_stagnant:
                            run_state.last_feedback = (
                                f"重复诊断达到 {run_state.repeat_signature_count[signature]} 次，提前进入下一轮再生成: {signature[:200]}"
                            )
                            # Give regeneration a fresh chance instead of hard-stopping the function.
                            run_state.repeat_signature_count.clear()
                            self.logger.info(
                                f"[EARLY-REGEN-DIAG] {test_source_name}:{func_name} {run_state.last_feedback}"
                            )
                            break

                    if run_state.stagnant_verify_count >= self.max_stagnant_retries:
                        self.logger.info(
                            f"[EARLY-REGEN] {test_source_name}:{func_name} repeated same diagnostics {run_state.stagnant_verify_count} times"
                        )
                        break

                    if run_state.no_progress_retries >= self.no_progress_regen_retries:
                        self.logger.info(
                            f"[EARLY-REGEN-NOPROGRESS] {test_source_name}:{func_name} no progress for {run_state.no_progress_retries} retries"
                        )
                        break

                increment_retry_count()
                if retry_idx == max_retries - 1:
                    break

                prompt_archive = run_state.working_archive
                required_editable_functions = self._collect_required_editable_functions(
                    run_state.last_verify_result,
                    prompt_archive,
                    run_state.last_verify_scope or run_state.active_verify_include_files,
                    func_name,
                )
                next_round_editable_candidates = self._collect_next_round_editable_candidates(
                    test_source_name,
                    required_editable_functions + run_state.editable_functions,
                    prompt_archive,
                    include_files,
                    preferred_source=source_name,
                )
                run_state.editable_functions = self._reconcile_editable_functions(
                    run_state.editable_functions,
                    required=required_editable_functions,
                    add_names=next_round_editable_candidates,
                    remove_names=[],
                    archive=prompt_archive,
                    include_files=include_files,
                    pinned_names=set(run_state.loaded_function_refs),
                    next_round_candidate_names=next_round_editable_candidates,
                    preferred_source=source_name,
                )
                self._sync_function_scope_state(run_state)
                repair_scope = (
                    run_state.last_verify_scope
                    or run_state.active_verify_include_files
                    or include_files
                )
                repair_module_sources, repair_module_to_source = self._build_module_sources(
                    prompt_archive,
                    repair_scope,
                )
                repair_context = ModuleItemRepairProtocol().build_context(
                    archive=prompt_archive,
                    module_sources=repair_module_sources,
                    module_to_source=repair_module_to_source,
                    diagnostics=list(
                        getattr(run_state.last_verify_result, "diagnostics", []) or []
                    ),
                    default_source_name=source_name,
                )
                run_state.module_repair_context = repair_context
                if repair_context.items:
                    self.logger.info(
                        f"[MODULE-REPAIR-CONTEXT] {test_source_name}:{func_name} "
                        + ",".join(
                            f"{item.handle}={item.item_type}:{item.name}"
                            for item in repair_context.items
                        )
                    )
                run_state.last_template = self._build_editable_fix_template(
                    prompt_archive,
                    run_state.editable_functions,
                    include_files,
                    source_name,
                    diagnostic_codes=run_state.last_diagnostic_codes,
                )
                trajectory_response = self._structured_code_for_trajectory(
                    clean_response,
                    run_state.structured_context,
                )
                trajectory = get_trajectory(
                    run_state.last_template,
                    trajectory_response,
                    run_state.last_feedback,
                    self.llm_model,
                )
                trajectory_memory.add(trajectory)

                model_compile_feedback = self._compose_model_compile_feedback(
                    run_state.last_feedback,
                    run_state.last_detailed_compile_feedback,
                )
                if run_state.structured_scope_drop_feedback:
                    model_compile_feedback += (
                        "\nAST scope normalization applied by the system:\n"
                        + run_state.structured_scope_drop_feedback
                    )
                detail_for_model = self._strip_cargo_check_raw(run_state.last_detailed_compile_feedback)
                self.logger.info(
                    f"[MODEL-FEEDBACK] {test_source_name}:{func_name} summary_chars={len(run_state.last_feedback)} detail_chars={len(detail_for_model)} mixed_chars={len(model_compile_feedback)}"
                )

                trajectory_context = self._clip_text(trajectory_memory.get_context(), 900).strip()
                repair_instruction_notes = list(retirement_notes)
                if cycle_stub_note:
                    repair_instruction_notes.append(cycle_stub_note)
                run_state.structured_context = self._build_repair_structured_context(
                    prompt_ctx=prompt_ctx,
                    archive=prompt_archive,
                    source_name=source_name,
                    func_name=func_name,
                    include_files=include_files,
                    editable_functions=run_state.editable_functions,
                    expandable_functions=run_state.expandable_function_refs,
                    repair_context=repair_context,
                    diagnostics=list(
                        getattr(run_state.last_verify_result, "diagnostics", []) or []
                    ),
                    module_to_source=repair_module_to_source,
                    compile_feedback=model_compile_feedback,
                    trajectory_context=trajectory_context,
                    instruction_notes=repair_instruction_notes,
                    previous_response=clean_response if merge_error else "",
                    previous_context=run_state.structured_context,
                    readonly_dependency_signature_hints=self._build_readonly_dependency_signature_hints(
                        test_source_name,
                        run_state.editable_functions,
                        prompt_archive,
                        include_files,
                        source_name,
                    ),
                )
                fix_prompt = run_state.structured_context.render_request()

                fix_llm_timeout = self._compute_llm_timeout(func_start_time)
                if fix_llm_timeout < self.min_llm_timeout_seconds:
                    run_state.mark_timeout(
                        f"函数处理超时: {func_name} 剩余预算不足，放弃继续修复（remaining={self._remaining_func_seconds(func_start_time):.1f}s）"
                    )
                    self.logger.warning(f"[FUNC-TIMEOUT] {test_source_name}:{func_name} {run_state.last_feedback}")
                    break

                # Keep one verify slot for the next retry's actual commit check.
                fix_picker_verify_budget = max(
                    0,
                    self.max_verify_invocations_per_func - run_state.verify_invocations - 1,
                )
                fix_temperature = min(0.02 * (retry_idx + 1), 0.2)
                response, fix_chat_id, fix_candidate_verify_used = self._generate_candidates_and_pick_best(
                    prompt=fix_prompt,
                    llm_model=self.llm_model,
                    timeout_seconds=fix_llm_timeout,
                    base_temperature=fix_temperature,
                    candidate_count=self.fix_multi_candidate_count,
                    test_source_name=test_source_name,
                    source_name=source_name,
                    func_name=func_name,
                    include_files=include_files,
                    verify_include_files=run_state.active_verify_include_files,
                    base_archive=run_state.working_archive,
                    remaining_verify_budget=fix_picker_verify_budget,
                    stage="fix",
                    allowed_function_names={
                        function_ref_name(name)
                        for name in run_state.editable_functions
                    },
                    module_repair_context=run_state.module_repair_context,
                    structured_context=run_state.structured_context,
                )
                run_state.response_stage = "fix"
                run_state.add_verify_invocations(fix_candidate_verify_used)
                self.logger.info(
                    f"[LLM-FIX-RESP] {test_source_name}:{func_name} chat_id={fix_chat_id} timeout={fix_llm_timeout}s response_chars={len(response) if response else 0} candidate_verify_used={fix_candidate_verify_used}"
                )
                run_state.response_allowed_functions = {
                    function_ref_name(name)
                    for name in run_state.editable_functions
                }
                normalized_fix_response = remove_markdown_code_block(response)
                structured_fix = StructuredTranslationProtocol().parse_response(
                    normalized_fix_response,
                    run_state.structured_context,
                )
                if structured_fix.is_structured:
                    handoff_reason = structured_fix.handoff
                    editable_add_names = []
                    editable_remove_names = []
                    response = normalized_fix_response
                else:
                    normalized_fix_response, handoff_reason = self._extract_swe_handoff_directive(
                        normalized_fix_response
                    )
                    stripped_fix_response, editable_add_names, editable_remove_names = self._extract_editable_function_directives(
                        normalized_fix_response
                    )
                    response = stripped_fix_response or normalized_fix_response
                if editable_add_names or editable_remove_names:
                    next_round_editable_candidates = self._collect_next_round_editable_candidates(
                        test_source_name,
                        run_state.editable_functions,
                        run_state.working_archive,
                        include_files,
                        preferred_source=source_name,
                    )
                    run_state.editable_functions = self._reconcile_editable_functions(
                        run_state.editable_functions,
                        required=[func_name],
                        add_names=editable_add_names,
                        remove_names=editable_remove_names,
                        archive=run_state.working_archive,
                        include_files=include_files,
                        pinned_names=set(run_state.loaded_function_refs),
                        next_round_candidate_names=next_round_editable_candidates,
                        preferred_source=source_name,
                    )
                    self._sync_function_scope_state(run_state)
                    self.logger.info(
                        f"[EDITABLE-FNS] {test_source_name}:{func_name} after-llm add={editable_add_names} remove={editable_remove_names} current={run_state.editable_functions}"
                    )

                if handoff_reason:
                    reason_text = self._clip_text(handoff_reason, 260)
                    expansion_response = self._handoff_scope_expansion_response(
                        handoff_reason,
                        run_state.structured_context,
                    )
                    if expansion_response:
                        response = expansion_response
                        self.logger.info(
                            f"[LLM-HANDOFF-SCOPE-EXPAND] {test_source_name}:{func_name} "
                            "stage=fix"
                        )
                        continue
                    if self.enable_cc_mini_agent_fallback:
                        run_state.cc_mini_fallback_requested = True
                        run_state.request_stop(
                            "early_fallback",
                            "repair 阶段模型主动请求转交 CC-MINI: " + reason_text,
                        )
                        self.logger.info(
                            f"[LLM-HANDOFF-CC-MINI] {test_source_name}:{func_name} {reason_text}"
                        )
                        break
                    self.logger.info(
                        f"[LLM-HANDOFF-CC-MINI-IGNORED] {test_source_name}:{func_name} {reason_text}"
                    )
                    break

                if response == CONTEXT_LENGTH_EXCEEDED:
                    self._record_context_limit_feedback(
                        run_state,
                        stage="fix",
                        prompt=fix_prompt,
                    )
                    break
                if self._is_llm_transport_error(response):
                    self.logger.warning(
                        f"[LLM-ERROR] {test_source_name}:{func_name} fix stage failed, switch to regeneration"
                    )
                    break

            if run_state.timeout_reached:
                break

            early_fallback_stop = run_state.forced_stop and run_state.forced_stop_reason == "early_fallback"

            if (
                self.enable_swe_regen_assist
                and self.enable_cc_mini_agent_fallback
                and run_state.last_verify_result is not None
                and not run_state.last_verify_result.success
                and not early_fallback_stop
                and not direct_regen_requested
                and (
                    regenerate_idx + 1 >= self.swe_regen_assist_min_regeneration
                    or regenerate_idx == max_regenerations - 1
                )
            ):
                self.logger.info(
                    f"[CC-MINI-REGEN-ASSIST-REQ] {test_source_name}:{func_name} "
                    f"stage={run_state.response_stage} regen={regenerate_idx + 1}/{max_regenerations}"
                )
                assist_archive, assist_msg, assist_note = self._attempt_cc_mini_agent_regen_assist(
                    test_source_name=test_source_name,
                    source_name=source_name,
                    func_name=func_name,
                    include_files=include_files,
                    base_archive=run_state.working_archive,
                    verify_result=run_state.last_verify_result,
                    summary_feedback=run_state.last_feedback,
                    detailed_feedback=run_state.last_detailed_compile_feedback,
                )
                if assist_msg:
                    self.logger.info(
                        f"[CC-MINI-REGEN-ASSIST] {test_source_name}:{func_name} {assist_msg}"
                    )
                if assist_archive is not None:
                    committed = self._commit_verified_translation_and_check_runtime_tests(
                        accepted_archive=assist_archive,
                        include_files=include_files,
                        results=results,
                        all_error_funcs_content=all_error_funcs_content,
                        once_retry_count_dict=once_retry_count_dict,
                        source_name=source_name,
                        test_source_name=test_source_name,
                        func_name=func_name,
                        retry_count=max_retries,
                        verify_invocations=run_state.verify_invocations,
                        func_start_time=func_start_time,
                        success_log_label="PASS-CC-MINI-REGEN-ASSIST",
                        runtime_failure_log_label="PASS-CC-MINI-REGEN-ASSIST-BUT-TEST-FAIL",
                    )
                    if committed:
                        return
                    assist_note = self._prepare_commit_failure_for_regeneration(
                        run_state,
                        fallback_message=assist_msg,
                    )
                    self.logger.info(
                        f"[CC-MINI-REGEN-ASSIST-COMMIT-FAIL] "
                        f"{test_source_name}:{func_name} {assist_note[:260]}"
                    )
                if assist_note:
                    run_state.record_swe_note(assist_note, self.swe_regen_assist_max_notes)
                    self.logger.info(
                        f"[CC-MINI-REGEN-NOTE] {test_source_name}:{func_name} notes={len(run_state.swe_regen_notes)}"
                    )

            # EARLY-FALLBACK: try one CC-MINI fallback before moving to next regeneration.
            # On failure, persist a concise note so next regeneration can avoid repeating it.
            if (
                early_fallback_stop
                and regenerate_idx < max_regenerations - 1
                and self.enable_cc_mini_agent_fallback
                and (
                    run_state.last_verify_result is None
                    or not run_state.last_verify_result.success
                )
            ):
                fallback_archive, fallback_msg = self._attempt_cc_mini_agent_fallback(
                    test_source_name=test_source_name,
                    source_name=source_name,
                    func_name=func_name,
                    include_files=include_files,
                    base_archive=run_state.working_archive,
                    verify_result=run_state.last_verify_result,
                    failure_context="\n".join(
                        part
                        for part in (
                            run_state.last_feedback,
                            run_state.last_detailed_compile_feedback,
                            *run_state.swe_regen_notes,
                        )
                        if str(part or "").strip()
                    ),
                    target_source_context=cc_mini_source_context,
                    rejected_draft_context=(
                        self._rejected_target_draft_context(
                            run_state.structured_context,
                            func_name,
                        )
                        or run_state.last_rejected_draft_context
                    ),
                )
                if fallback_archive is not None:
                    committed = self._commit_verified_translation_and_check_runtime_tests(
                        accepted_archive=fallback_archive,
                        include_files=include_files,
                        results=results,
                        all_error_funcs_content=all_error_funcs_content,
                        once_retry_count_dict=once_retry_count_dict,
                        source_name=source_name,
                        test_source_name=test_source_name,
                        func_name=func_name,
                        retry_count=max_retries,
                        verify_invocations=run_state.verify_invocations,
                        func_start_time=func_start_time,
                        success_log_label="CC-MINI-FALLBACK-PASS",
                        runtime_failure_log_label="CC-MINI-FALLBACK-PASS-BUT-TEST-FAIL",
                        success_detail=fallback_msg,
                        swe_feedback=fallback_msg,
                    )
                    if committed:
                        return
                    fallback_msg = self._prepare_commit_failure_for_regeneration(
                        run_state,
                        fallback_message=fallback_msg,
                    )
                    self.logger.info(
                        f"[CC-MINI-FALLBACK-COMMIT-FAIL] "
                        f"{test_source_name}:{func_name} {fallback_msg[:260]}"
                    )

                run_state.last_swe_feedback = fallback_msg
                self.logger.info(
                    f"[CC-MINI-FALLBACK-FAIL] {test_source_name}:{func_name} {fallback_msg}"
                )
                fallback_note = self._clip_text(
                    "CC-MINI fallback 失败，下一轮请避免同类策略:\n"
                    + (fallback_msg or ""),
                    self.swe_regen_assist_note_max_chars,
                ).strip()
                if fallback_note:
                    run_state.record_swe_note(fallback_note, self.swe_regen_assist_max_notes)
                    self.logger.info(
                        f"[CC-MINI-REGEN-NOTE] {test_source_name}:{func_name} notes={len(run_state.swe_regen_notes)}"
                    )

                # Consume this early-stop and continue to regeneration path below.
                run_state.clear_stop()
                self.logger.info(
                    f"[EARLY-FALLBACK-NEXT-REGEN] {test_source_name}:{func_name} fallback failed, skip current regen and continue"
                )

            if run_state.forced_stop:
                break

            increment_regenerate_count()
            if regenerate_idx == max_regenerations - 1:
                break

            # Regeneration starts a fresh attempt from committed state.
            run_state.working_archive = copy.deepcopy(run_state.committed_archive)

            regen_model = self.llm_model
            if self.params.get("enable_multi_models") and regenerate_idx == 0:
                regen_model = "zhipu"

            regen_llm_timeout = self._compute_llm_timeout(func_start_time)
            if regen_llm_timeout < self.min_llm_timeout_seconds:
                run_state.mark_timeout(
                    f"函数处理超时: {func_name} 剩余预算不足，放弃再生成（remaining={self._remaining_func_seconds(func_start_time):.1f}s）"
                )
                self.logger.warning(f"[FUNC-TIMEOUT] {test_source_name}:{func_name} {run_state.last_feedback}")
                break

            regen_temperature = min(0.1 * (regenerate_idx + 1), 0.3)
            regen_instruction_notes = list(run_state.swe_regen_notes)
            regen_instruction_notes.extend(retirement_notes)
            if cycle_stub_note:
                regen_instruction_notes.append(cycle_stub_note)
            run_state.structured_context = self._build_initial_structured_context(
                prompt_ctx=prompt_ctx,
                archive=run_state.working_archive,
                source_name=source_name,
                func_name=func_name,
                include_files=include_files,
                editable_functions=run_state.editable_functions,
                expandable_functions=run_state.expandable_function_refs,
                instruction_notes=regen_instruction_notes,
                readonly_dependency_signature_hints=self._build_readonly_dependency_signature_hints(
                    test_source_name,
                    run_state.editable_functions,
                    run_state.working_archive,
                    include_files,
                    source_name,
                ),
            )
            run_state.module_repair_context = run_state.structured_context.module_repair_context
            regen_prompt = run_state.structured_context.render_request()
            run_state.active_verify_include_files = self._collect_archive_verify_sources(
                run_state.working_archive,
                source_name,
                include_files,
            )
            response, regen_chat_id, regen_verify_used = self._generate_candidates_and_pick_best(
                prompt=regen_prompt,
                llm_model=regen_model,
                timeout_seconds=regen_llm_timeout,
                base_temperature=regen_temperature,
                candidate_count=self.multi_candidate_count,
                test_source_name=test_source_name,
                source_name=source_name,
                func_name=func_name,
                include_files=include_files,
                verify_include_files=run_state.active_verify_include_files,
                base_archive=run_state.working_archive,
                remaining_verify_budget=max(
                    0,
                    self.max_verify_invocations_per_func - run_state.verify_invocations,
                ),
                stage="regen",
                allowed_function_names={
                    function_ref_name(name)
                    for name in run_state.editable_functions
                },
                module_repair_context=run_state.module_repair_context,
                structured_context=run_state.structured_context,
            )
            run_state.response_stage = "regen"
            run_state.add_verify_invocations(regen_verify_used)
            run_state.response_allowed_functions = {
                function_ref_name(name)
                for name in run_state.editable_functions
            }
            self.logger.info(
                f"[LLM-REGEN-RESP] {test_source_name}:{func_name} chat_id={regen_chat_id} regen_model={regen_model} timeout={regen_llm_timeout}s response_chars={len(response) if response else 0} candidate_verify_used={regen_verify_used}"
            )
            if response == CONTEXT_LENGTH_EXCEEDED:
                self._record_context_limit_feedback(
                    run_state,
                    stage="regen",
                    prompt=regen_prompt,
                )
                break
            if self._is_llm_transport_error(response):
                self.logger.warning(
                    f"[LLM-ERROR] {test_source_name}:{func_name} regeneration failed: {(response or '').strip()[:180]}"
                )
                continue

        if (
            self.enable_cc_mini_agent_fallback
            and (
                run_state.cc_mini_fallback_requested
                or (
                    run_state.last_verify_result is not None
                    and not run_state.last_verify_result.success
                )
            )
        ):
            self.logger.info(
                f"[CC-MINI-FALLBACK-REQ] {test_source_name}:{func_name} "
                f"stage={run_state.response_stage} reason=attempts_exhausted"
            )
            fallback_archive, fallback_msg = self._attempt_cc_mini_agent_fallback(
                test_source_name=test_source_name,
                source_name=source_name,
                func_name=func_name,
                include_files=include_files,
                base_archive=run_state.working_archive,
                verify_result=run_state.last_verify_result,
                failure_context="\n".join(
                    part
                    for part in (
                        run_state.last_feedback,
                        run_state.last_detailed_compile_feedback,
                        *run_state.swe_regen_notes,
                    )
                    if str(part or "").strip()
                ),
                target_source_context=cc_mini_source_context,
                rejected_draft_context=(
                    self._rejected_target_draft_context(
                        run_state.structured_context,
                        func_name,
                    )
                    or run_state.last_rejected_draft_context
                ),
            )
            if fallback_archive is not None:
                committed = self._commit_verified_translation_and_check_runtime_tests(
                    accepted_archive=fallback_archive,
                    include_files=include_files,
                    results=results,
                    all_error_funcs_content=all_error_funcs_content,
                    once_retry_count_dict=once_retry_count_dict,
                    source_name=source_name,
                    test_source_name=test_source_name,
                    func_name=func_name,
                    retry_count=max_retries,
                    verify_invocations=run_state.verify_invocations,
                    func_start_time=func_start_time,
                    success_log_label="CC-MINI-FALLBACK-PASS",
                    runtime_failure_log_label="CC-MINI-FALLBACK-PASS-BUT-TEST-FAIL",
                    success_detail=fallback_msg,
                    swe_feedback=fallback_msg,
                )
                if not committed:
                    self._prepare_commit_failure_for_regeneration(
                        run_state,
                        fallback_message=fallback_msg,
                    )
                return
            run_state.last_swe_feedback = fallback_msg
            self.logger.info(
                f"[CC-MINI-FALLBACK-FAIL] {test_source_name}:{func_name} {fallback_msg}"
            )

        run_state.retry_count = max_retries
        self.record_final_failure(run_state)
