"""Evidence-bound semantic guidance prepared before function translation."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Mapping

from jsonschema import Draft202012Validator

from .function_identity import (
    function_ref_name,
    function_ref_owner,
    make_function_ref,
)


TRANSLATION_CONTEXT_SCHEMA_VERSION = 1
TRANSLATION_CONTEXT_CONTRACT_VERSION = 2
TRANSLATION_CONTEXT_ANALYSIS_POLICY_VERSION = 4
TRANSLATION_CONTEXT_SCHEMA_PATH = Path(__file__).with_name(
    "translation_context.schema.json"
)
_MATERIALIZED_FIELDS = {
    "discovery_fingerprint",
    "function_index_fingerprint",
    "target_manifest_fingerprint",
    "pipeline_contract_version",
    "gate",
    "dependency_validation",
    "analysis_policy_version",
}


class _TranslationContextToolResult:
    def __init__(self, payload: Mapping[str, Any], *, is_error: bool = False) -> None:
        self.content = json.dumps(dict(payload), ensure_ascii=False)
        self.is_error = bool(is_error)


def _translation_context_candidate_digest(context: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        dict(context),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class _TranslationContextValidationState:
    def __init__(self) -> None:
        self.validated_digest = ""

    def clear(self) -> None:
        self.validated_digest = ""

    def accept(self, context: Mapping[str, Any]) -> None:
        self.validated_digest = _translation_context_candidate_digest(context)

    def accepts(self, context: Mapping[str, Any]) -> bool:
        return bool(self.validated_digest) and self.validated_digest == (
            _translation_context_candidate_digest(context)
        )


class TranslationContextSubmissionTool:
    """Atomically persist one structured translation-context candidate."""

    name = "SubmitTranslationContext"
    description = (
        "Submit the complete translation context as a JSON object. The pipeline writes "
        "it to the fixed candidate path and returns a compact confirmation. Use this "
        "instead of Write for translation_context.json."
    )
    input_schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "context": {
                "type": "object",
                "description": "Complete translation-context JSON object required by the task schema.",
            }
        },
        "required": ["context"],
    }

    def __init__(
        self,
        candidate_path: os.PathLike[str] | str,
        *,
        validation_state: _TranslationContextValidationState | None = None,
    ) -> None:
        self.candidate_path = Path(candidate_path).resolve(strict=False)
        self.validation_state = validation_state

    def is_read_only(self) -> bool:
        return False

    def to_api_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }

    def execute(self, *, context: Any) -> _TranslationContextToolResult:
        if not isinstance(context, Mapping):
            return _TranslationContextToolResult(
                {
                    "status": "fail",
                    "message": "context must be a JSON object",
                },
                is_error=True,
            )
        if self.validation_state is not None and not self.validation_state.accepts(
            context
        ):
            message = (
                "context must pass ValidateTranslationContext in this session before "
                "submission"
                if not self.validation_state.validated_digest
                else "context changed after ValidateTranslationContext passed; validate "
                "this exact JSON object again before submission"
            )
            return _TranslationContextToolResult(
                {"status": "fail", "errors": [message]},
                is_error=True,
            )
        try:
            write_translation_context(self.candidate_path, dict(context))
        except (OSError, TypeError, ValueError) as exc:
            return _TranslationContextToolResult(
                {
                    "status": "fail",
                    "message": f"cannot write translation context: {type(exc).__name__}: {exc}",
                },
                is_error=True,
            )
        return _TranslationContextToolResult(
            {
                "status": "pass",
                "path": str(self.candidate_path),
                "top_level_keys": sorted(str(key) for key in context.keys()),
                "message": "translation context submitted; finish when analysis is complete",
            }
        )


class TranslationContextValidationTool:
    """Validate a context candidate with the same host-side gates as submission."""

    name = "ValidateTranslationContext"
    description = (
        "Validate a complete translation-context JSON object before submission. "
        "Runs schema, safety-policy, and host Cargo dependency/API probes without "
        "committing dependencies or modifying the candidate file."
    )
    input_schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "context": {
                "type": "object",
                "description": "Complete translation-context JSON object to validate.",
            }
        },
        "required": ["context"],
    }

    def __init__(
        self,
        *,
        project_kind: str,
        source_functions: Mapping[str, set[str]],
        discovery_fingerprint: str,
        function_index_fingerprint: str,
        target_manifest_fingerprint: str,
        candidate_validator: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None,
        validation_state: _TranslationContextValidationState | None = None,
    ) -> None:
        self.project_kind = project_kind
        self.source_functions = source_functions
        self.discovery_fingerprint = discovery_fingerprint
        self.function_index_fingerprint = function_index_fingerprint
        self.target_manifest_fingerprint = target_manifest_fingerprint
        self.candidate_validator = candidate_validator
        self.validation_state = validation_state

    def is_read_only(self) -> bool:
        return True

    def to_api_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }

    def execute(self, *, context: Any) -> _TranslationContextToolResult:
        if self.validation_state is not None:
            self.validation_state.clear()
        materialized, errors = materialize_translation_context(
            context,
            project_kind=self.project_kind,
            source_functions=self.source_functions,
            discovery_fingerprint=self.discovery_fingerprint,
            function_index_fingerprint=self.function_index_fingerprint,
            target_manifest_fingerprint=self.target_manifest_fingerprint,
        )
        if errors:
            return _TranslationContextToolResult(
                {"status": "fail", "errors": list(dict.fromkeys(errors))},
                is_error=True,
            )
        if self.candidate_validator is not None:
            try:
                validation = dict(self.candidate_validator(materialized) or {})
            except Exception as exc:
                validation = {
                    "ok": False,
                    "message": f"host candidate validation failed: {type(exc).__name__}: {exc}",
                }
            if validation.get("ok") is not True:
                return _TranslationContextToolResult(
                    {
                        "status": "fail",
                        "errors": [
                            str(
                                validation.get("message", "")
                                or "host Cargo dependency/API validation failed"
                            )
                        ],
                    },
                    is_error=True,
                )
        if self.validation_state is not None:
            self.validation_state.accept(context)
        return _TranslationContextToolResult(
            {
                "status": "pass",
                "message": "context satisfies schema and host dependency validation",
            }
        )


@lru_cache(maxsize=1)
def load_translation_context_schema() -> dict[str, Any]:
    schema = json.loads(TRANSLATION_CONTEXT_SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return schema


def render_translation_context_schema() -> str:
    return json.dumps(
        load_translation_context_schema(),
        ensure_ascii=False,
        separators=(",", ": "),
    )


def build_translation_function_inventory(data_manager, funcs_childs) -> dict[str, Any]:
    modules: list[dict[str, Any]] = []
    source_functions: dict[str, set[str]] = {}
    source_names = list(getattr(data_manager, "source_names", []) or [])
    source_data = list(getattr(data_manager, "data", []) or [])
    for index, source in enumerate(source_names):
        bucket = source_data[index] if index < len(source_data) else {}
        names = {
            str(name)
            for name in (bucket.keys() if isinstance(bucket, dict) else [])
            if str(name) and str(name) != "extra"
        }
        source_functions[str(source)] = names
        modules.append(
            {
                "source": str(source),
                "functions": [
                    make_function_ref(str(source), name) for name in sorted(names)
                ],
            }
        )

    owners_by_name: dict[str, list[str]] = {}
    for source, names in source_functions.items():
        for name in names:
            owners_by_name.setdefault(name, []).append(source)

    def canonical(value: Any, graph_source: str) -> str:
        owner = function_ref_owner(value)
        name = function_ref_name(value)
        if not owner and name in source_functions.get(graph_source, set()):
            owner = graph_source
        if not owner:
            owners = owners_by_name.get(name, [])
            if len(owners) == 1:
                owner = owners[0]
        return make_function_ref(owner, name) if owner and name else ""

    edges: set[tuple[str, str]] = set()
    for graph_source, graph in (funcs_childs or {}).items():
        if not isinstance(graph, dict):
            continue
        for parent, children in graph.items():
            caller = canonical(parent, str(graph_source))
            if not caller:
                continue
            for child in children or []:
                callee = canonical(child, str(graph_source))
                if callee and callee != caller:
                    edges.add((caller, callee))
    return {
        "schema_version": 1,
        "modules": modules,
        "call_edges": [
            {"caller": caller, "callee": callee}
            for caller, callee in sorted(edges)
        ],
    }


def fingerprint_translation_function_inventory(inventory: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        inventory,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def source_functions_from_inventory(
    inventory: Mapping[str, Any],
) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for module in inventory.get("modules") or []:
        if not isinstance(module, Mapping):
            continue
        source = str(module.get("source", "") or "")
        if not source:
            continue
        result[source] = {
            function_ref_name(value)
            for value in module.get("functions") or []
            if function_ref_name(value)
        }
    return result


def discover_translation_context_with_cc_mini(
    agent,
    *,
    workspace_root: os.PathLike[str] | str,
    context_root: os.PathLike[str] | str,
    project_discovery: Mapping[str, Any],
    function_inventory: Mapping[str, Any],
    project_kind: str,
    target_manifest_fingerprint: str,
    max_repair_attempts: int = 3,
    candidate_validator: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    initial_candidate: Mapping[str, Any] | None = None,
    initial_validation_error: str = "",
) -> tuple[dict[str, Any] | None, str]:
    if agent is None:
        return None, "translation discovery agent is unavailable"
    workspace = Path(workspace_root).resolve(strict=False)
    root = Path(context_root).resolve(strict=False)
    attempts_root = root / "attempts"
    attempts_root.mkdir(parents=True, exist_ok=True)
    candidate_path = workspace / "_discovery" / "translation_context.json"
    candidate_path.parent.mkdir(parents=True, exist_ok=True)
    discovery_evidence_path = (
        workspace / "_discovery" / "project_discovery.evidence.json"
    )
    function_inventory_path = (
        workspace / "_discovery" / "translation_function_inventory.json"
    )
    prompt_project_discovery = _workspace_bound_project_discovery(
        project_discovery,
        workspace=workspace,
    )
    write_translation_context(discovery_evidence_path, prompt_project_discovery)
    write_translation_context(function_inventory_path, function_inventory)
    discovery_fingerprint = str(
        project_discovery.get("inventory_fingerprint", "") or ""
    )
    function_fingerprint = fingerprint_translation_function_inventory(
        function_inventory
    )
    source_functions = source_functions_from_inventory(function_inventory)
    previous = (
        _model_candidate(initial_candidate)
        if isinstance(initial_candidate, Mapping)
        else None
    )
    repair_error = str(initial_validation_error or "").strip()
    max_attempts = 1 + max(0, int(max_repair_attempts or 0))
    restrict_tools = getattr(agent, "restrict_to_workspace_for_discovery", None)
    if not callable(restrict_tools):
        return None, "translation discovery agent does not provide workspace isolation"
    register_tools = getattr(agent, "register_tools", None)
    validation_state: _TranslationContextValidationState | None = None
    if callable(register_tools):
        validation_state = _TranslationContextValidationState()
        register_tools(
            [
                TranslationContextSubmissionTool(
                    candidate_path,
                    validation_state=validation_state,
                ),
                TranslationContextValidationTool(
                    project_kind=project_kind,
                    source_functions=source_functions,
                    discovery_fingerprint=discovery_fingerprint,
                    function_index_fingerprint=function_fingerprint,
                    target_manifest_fingerprint=target_manifest_fingerprint,
                    candidate_validator=candidate_validator,
                    validation_state=validation_state,
                ),
            ]
        )
    restrict_tools(str(workspace), allow_dependency_install=False)

    for attempt in range(1, max_attempts + 1):
        if validation_state is not None:
            validation_state.clear()
        try:
            candidate_path.unlink()
        except FileNotFoundError:
            pass
        task = _build_translation_context_prompt(
            workspace=workspace,
            candidate_path=candidate_path,
            project_discovery=prompt_project_discovery,
            function_inventory=function_inventory,
            project_kind=project_kind,
            discovery_evidence_path=discovery_evidence_path,
            function_inventory_path=function_inventory_path,
        )
        if repair_error:
            previous_text = json.dumps(previous or {}, ensure_ascii=False, indent=2)
            task += (
                "\n\n上一轮 translation context 未通过校验。请保留正确分析，"
                "修正全部错误后覆盖文件并返回完整 JSON。\n"
                f"校验错误：{repair_error}\n"
                f"上一轮候选：\n{previous_text[:20000]}\n"
            )
        result = agent.run_task(
            task,
            acceptance_criteria=[
                "translation_context.json 必须符合提示中的完整 JSON Schema。",
                "关键函数只能从给定稳定函数身份清单中选择。",
                "普通纯函数不得生成函数语义文本。",
                "外部接口必须有迁移决策和源码、构建或运行证据。",
                "批准的第三方 Rust API probe 必须在 forbid(unsafe_code) 下通过 Cargo 编译。",
                "若存在已知安全 Rust 候选，必须先用 ValidateTranslationContext 验证最小 API probe，不能因非 drop-in 或需要重构而直接判 unsupported。",
                "不得把无法迁移的核心接口伪装为已实现。",
            ],
        )
        response = str((result or {}).get("final_response", "") or "")
        response_candidate = _extract_json_object(response)
        file_candidate, file_error = _read_json_object(candidate_path)
        candidates: list[dict[str, Any]] = []
        tool_candidates = _translation_context_tool_candidates(result)
        for candidate in (
            file_candidate,
            *reversed(tool_candidates),
            response_candidate,
        ):
            if isinstance(candidate, dict) and candidate not in candidates:
                candidates.append(candidate)

        errors: list[str] = []
        accepted: dict[str, Any] | None = None
        for candidate in candidates:
            context, validation_errors = materialize_translation_context(
                candidate,
                project_kind=project_kind,
                source_functions=source_functions,
                discovery_fingerprint=discovery_fingerprint,
                function_index_fingerprint=function_fingerprint,
                target_manifest_fingerprint=target_manifest_fingerprint,
            )
            if validation_errors:
                errors.extend(validation_errors)
                previous = copy.deepcopy(candidate)
                continue
            if candidate_validator is not None:
                try:
                    candidate_validation = dict(candidate_validator(context) or {})
                except Exception as exc:
                    candidate_validation = {
                        "ok": False,
                        "message": (
                            "translation context candidate validation failed: "
                            f"{type(exc).__name__}: {exc}"
                        ),
                    }
                if candidate_validation.get("ok") is not True:
                    errors.append(
                        str(
                            candidate_validation.get("message", "")
                            or "Cargo dependency/API validation failed"
                        )
                    )
                    previous = copy.deepcopy(candidate)
                    continue
            accepted = context
            break
        if not candidates:
            errors.append(
                str((result or {}).get("error", "") or "agent returned no translation context JSON")
            )
            if file_error:
                errors.append(file_error)

        attempt_payload = accepted or previous or (candidates[0] if candidates else {})
        write_translation_context(
            attempts_root / f"attempt-{attempt:04d}.json",
            attempt_payload,
        )
        write_translation_context(
            attempts_root / f"validation-{attempt:04d}.json",
            {
                "attempt": attempt,
                "status": "accepted" if accepted is not None else "rejected",
                "errors": list(dict.fromkeys(error for error in errors if error)),
            },
        )
        if response:
            (attempts_root / f"attempt-{attempt:04d}.response.txt").write_text(
                response,
                encoding="utf-8",
            )
        if accepted is not None:
            write_translation_context(root / "translation_context.json", accepted)
            return accepted, ""
        repair_error = "; ".join(
            dict.fromkeys(error for error in errors if error)
        ) or "translation context validation failed"

    return None, (
        f"translation context discovery failed after {max_attempts} attempts: "
        + repair_error
    )


def _build_translation_context_prompt(
    *,
    workspace: Path,
    candidate_path: Path,
    project_discovery: Mapping[str, Any],
    function_inventory: Mapping[str, Any],
    project_kind: str,
    discovery_evidence_path: Path,
    function_inventory_path: Path,
) -> str:
    discovery_summary = _bounded_prompt_value(project_discovery)
    function_summary = _bounded_prompt_value(function_inventory)
    return (
        "你是 C 到安全 Rust 转译的项目前置语义分析 agent。当前阶段只分析原 C 项目，"
        "不要读取任何 Rust 输出，也不要开始逐函数转译。\n"
        f"配置指定的唯一交付类型是 {project_kind}，该配置是权威边界。"
        "测试 runner 中的 main 不会把 library 变成 executable。\n"
        "基于已重放的 project discovery、原 C 源码、构建参数和函数调用图，输出项目摘要、"
        "模块职责、覆盖主要功能的关键函数、外部接口及 Rust 迁移决策。"
        "关键函数只能从 function inventory 的稳定 fnref 身份中选择；普通纯函数不要生成函数语义文本。\n"
        "function inventory 中由选定源码定义的函数是项目内部实现或公开导出，不是 external interface；"
        "不得仅因其 C API 使用指针就把它建模为外部依赖。原 C 在部分输入上存在未定义行为时，应把该输入域"
        "记录为限制；只要有定义输入域的核心语义能够用安全 Rust 实现，就不能仅据此标为 blocked。\n"
        "key_functions 中 source 与 function 分开填写：function 字段只填写裸函数名，"
        "例如 fnref:dwm#run 应写 source=dwm、function=run，不要把完整 fnref 填入 function。\n"
        "优先选择提供安全公开 API 的原生 Rust crate 或安全 wrapper crate。可以提出 Cargo 依赖，"
        "若目标语义可直接用 Rust 标准库或简短的安全 Rust 实现完成，应选择 rust_reimplementation，"
        "不要仅为替代局部循环、格式转换或数据搬运而引入第三方 crate。"
        "后续转译和 repair agent 仍可增加其他合理依赖。若核心功能只能通过 FFI 或暂时无法迁移，"
        "必须如实使用 ffi/unsupported，不得写成 approved 的安全实现。"
        "安全迁移不要求逐 API 或 drop-in 等价：允许组合多个安全 crate、用协议级 API 替代 C wrapper，"
        "以及跨模块重新设计状态、事件、绘制或 I/O 边界。代码生成、低层 API、工作量较大或需要重构"
        "都不能单独作为 unsupported 的证据。只有目标语义能力确实无法由安全 Rust 实现时才能阻断；"
        "已知存在合理安全候选时，必须先构造最小 api_probe 并调用 ValidateTranslationContext 验证。"
        "使用第三方 Cargo 依赖且 status=approved 的安全方案必须提供 api_probe："
        "它是可独立编译的最小 Rust module items，必须实际引用所声称的具体安全 API；"
        "只写 use crate_name 或证明包可下载不够。pipeline 会用声明的依赖并启用"
        " #![forbid(unsafe_code)] 编译该 probe，因此 probe 本身不得使用 unsafe 或 FFI。"
        "FFI adapter 是可用迁移方案；如选择它，应在 dependency decision 中如实记录边界、依赖和证据，"
        "但不需要额外的用户开关。adapter_module 可用于说明隔离位置，但不是验收前提。\n"
        + "依赖 API probe 的 Cargo 编译由 pipeline host 在提交后执行；discovery sandbox 中没有 Cargo 时，"
        "不要把该环境限制当作依赖或迁移策略失败，也不要因此改选 FFI。\n"
        "若 host Cargo probe 明确报告 registry、下载、TLS 或网络基础设施错误，不要原样重试同一 approved 候选："
        "能由标准库实现时改为无依赖 rust_reimplementation；确需该依赖时将决策标为 proposed、"
        "省略尚未验证的 api_probe，并将整体状态标为 partial，使后续阶段保留该建议而不伪装已验证。\n"
        "status=complete 表示关键语义和接口迁移均有充分证据；环境限制只能标记 partial，"
        "不能据此声明核心功能无法迁移；blocked 仅用于核心迁移策略确实不可交付。\n"
        "evidence 必须指向源码、构建文件、原测试或已重放行为；无证据推断不能写成硬不变量。"
        "不要为 adapter 生成目标函数占位实现。\n"
        f"workspace_root: {workspace}\n"
        f"translation_context_json_path: {candidate_path}\n"
        f"完整 project discovery evidence: {discovery_evidence_path}\n"
        f"完整稳定函数与调用图索引: {function_inventory_path}\n"
        "必须读取上述两个完整 JSON 文件；下面仅是合法的有界摘要，不能替代完整索引。\n"
        "提交时必须调用 SubmitTranslationContext，并把完整候选作为 context 参数传入。"
        "不要用 Write 创建或覆盖 translation_context.json。\n"
        "必须先调用 ValidateTranslationContext 获取当前 schema、结构一致性和 host Cargo probe 的完整反馈；"
        "只有该工具返回 pass 后才提交候选。\n"
        "\n[已验证的原 C project discovery 摘要]\n"
        + json.dumps(discovery_summary, ensure_ascii=False, indent=2)
        + "\n\n[稳定函数与调用图索引摘要]\n"
        + json.dumps(function_summary, ensure_ascii=False, indent=2)
        + "\n\n写入并返回严格符合以下 JSON Schema 的单个 JSON object。"
        "required 字段必须提供，additionalProperties=false 时禁止额外字段：\n"
        + render_translation_context_schema()
    )


def _bounded_prompt_value(
    value: Any,
    *,
    max_list_items: int = 100,
    max_string_chars: int = 4000,
    depth: int = 0,
) -> Any:
    if depth >= 8:
        return "<nested value omitted; read the full evidence file>"
    if isinstance(value, str):
        if len(value) <= max_string_chars:
            return value
        return value[:max_string_chars] + "\n<remainder omitted; read full evidence file>"
    if isinstance(value, Mapping):
        return {
            str(key): _bounded_prompt_value(
                item,
                max_list_items=max_list_items,
                max_string_chars=max_string_chars,
                depth=depth + 1,
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        bounded = [
            _bounded_prompt_value(
                item,
                max_list_items=max_list_items,
                max_string_chars=max_string_chars,
                depth=depth + 1,
            )
            for item in value[:max_list_items]
        ]
        if len(value) > max_list_items:
            bounded.append(
                {
                    "omitted_items": len(value) - max_list_items,
                    "instruction": "read the full evidence file",
                }
            )
        return bounded
    return copy.deepcopy(value)


def _workspace_bound_project_discovery(
    project_discovery: Mapping[str, Any],
    *,
    workspace: Path,
) -> dict[str, Any]:
    """Map target paths in agent evidence onto the copied C workspace."""
    bounded = copy.deepcopy(dict(project_discovery))
    manifest = bounded.get("target_manifest")
    if not isinstance(manifest, dict):
        return bounded

    source_text = str(manifest.get("source_root", "") or "")
    compile_database_text = str(
        manifest.get("compile_database_path", "") or ""
    )
    source = (
        Path(source_text).resolve(strict=False)
        if source_text and os.path.isabs(source_text)
        else None
    )
    compile_database = (
        Path(compile_database_text).resolve(strict=False)
        if compile_database_text and os.path.isabs(compile_database_text)
        else None
    )
    project = compile_database.parent if compile_database is not None else source
    if project is not None and source is not None:
        try:
            source.relative_to(project)
        except ValueError:
            project = source

    def remap(value: Any) -> str:
        text = str(value or "")
        if not text or not os.path.isabs(text):
            return text
        path = Path(text).resolve(strict=False)
        if project is not None:
            try:
                return str(workspace / path.relative_to(project))
            except ValueError:
                pass
        if source is not None:
            try:
                return str(workspace / path.relative_to(source))
            except ValueError:
                pass
        return text

    for key in ("artifact", "compile_database_path", "source_root"):
        manifest[key] = remap(manifest.get(key, ""))
    manifest["source_files"] = [
        remap(value) for value in manifest.get("source_files", [])
    ]
    return bounded


def validate_translation_context(
    candidate: Any,
    *,
    project_kind: str,
    source_functions: Mapping[str, set[str] | list[str] | tuple[str, ...]],
) -> list[str]:
    if not isinstance(candidate, dict):
        return ["$: translation context must be an object"]
    model_candidate = _normalize_project_owned_interfaces(
        _model_candidate(candidate),
        source_functions,
    )
    validator = Draft202012Validator(load_translation_context_schema())
    schema_errors = sorted(
        validator.iter_errors(model_candidate),
        key=lambda error: (
            tuple(str(part) for part in error.absolute_path),
            error.message,
        ),
    )
    errors = [
        f"{_json_path(error.absolute_path)}: {error.message}"
        for error in schema_errors
    ]
    if errors:
        return errors

    configured_kind = str(project_kind or "library").strip().lower()
    if str(model_candidate.get("project_kind", "") or "") != configured_kind:
        errors.append(
            "$.project_kind: project_kind must equal configured delivery kind "
            + configured_kind
        )

    available = {
        str(source): {str(name) for name in names}
        for source, names in (source_functions or {}).items()
    }
    seen_modules: set[str] = set()
    for index, module in enumerate(model_candidate.get("module_summaries") or []):
        source = str(module.get("source", "") or "")
        if source not in available:
            errors.append(
                f"$.module_summaries[{index}].source: unknown source: {source}"
            )
        if source in seen_modules:
            errors.append(
                f"$.module_summaries[{index}].source: duplicate module summary: {source}"
            )
        seen_modules.add(source)

    interface_ids: set[str] = set()
    for index, interface in enumerate(model_candidate.get("external_interfaces") or []):
        interface_id = str(interface.get("id", "") or "")
        if interface_id in interface_ids:
            errors.append(
                f"$.external_interfaces[{index}].id: duplicate external interface: {interface_id}"
            )
        interface_ids.add(interface_id)
        for source in interface.get("used_by_sources") or []:
            if str(source) not in available:
                errors.append(
                    f"$.external_interfaces[{index}].used_by_sources: unknown source: {source}"
                )

    seen_functions: set[tuple[str, str]] = set()
    for index, function in enumerate(model_candidate.get("key_functions") or []):
        source = str(function.get("source", "") or "")
        name = str(function.get("function", "") or "")
        if source not in available or name not in available.get(source, set()):
            errors.append(
                f"$.key_functions[{index}]: unknown function: {source}::{name}"
            )
        identity = (source, name)
        if identity in seen_functions:
            errors.append(
                f"$.key_functions[{index}]: duplicate key function: {source}::{name}"
            )
        seen_functions.add(identity)
        for interface_id in function.get("external_interface_ids") or []:
            if str(interface_id) not in interface_ids:
                errors.append(
                    f"$.key_functions[{index}].external_interface_ids: unknown interface: {interface_id}"
                )

    seen_decisions: set[str] = set()
    for index, decision in enumerate(model_candidate.get("dependency_decisions") or []):
        interface_id = str(decision.get("interface_id", "") or "")
        if interface_id not in interface_ids:
            errors.append(
                f"$.dependency_decisions[{index}].interface_id: unknown interface: {interface_id}"
            )
        if interface_id in seen_decisions:
            errors.append(
                f"$.dependency_decisions[{index}].interface_id: duplicate decision: {interface_id}"
            )
        seen_decisions.add(interface_id)
        strategy = str(decision.get("strategy", "") or "")
        approved = str(decision.get("status", "") or "") == "approved"
        cargo_dependencies = decision.get("cargo_dependencies") or {}
        if (
            approved
            and strategy in {
                "native_rust_crate",
                "safe_wrapper_crate",
                "rust_reimplementation",
            }
            and cargo_dependencies
            and not str(decision.get("api_probe", "") or "").strip()
        ):
            errors.append(
                f"$.dependency_decisions[{index}].api_probe: "
                "approved Cargo strategy requires api_probe"
            )
    missing_decisions = sorted(interface_ids - seen_decisions)
    if missing_decisions:
        errors.append(
            "$.dependency_decisions: missing decisions for interfaces: "
            + ", ".join(missing_decisions)
        )
    return errors


def materialize_translation_context(
    candidate: Any,
    *,
    project_kind: str,
    source_functions: Mapping[str, set[str] | list[str] | tuple[str, ...]],
    discovery_fingerprint: str,
    function_index_fingerprint: str,
    target_manifest_fingerprint: str,
) -> tuple[dict[str, Any] | None, list[str]]:
    normalized_candidate = _normalize_project_owned_interfaces(
        _model_candidate(candidate),
        source_functions,
    )
    errors = validate_translation_context(
        normalized_candidate,
        project_kind=project_kind,
        source_functions=source_functions,
    )
    if errors:
        return None, errors
    context = copy.deepcopy(normalized_candidate)
    for function in context.get("key_functions") or []:
        function["identity"] = make_function_ref(
            str(function.get("source", "") or ""),
            str(function.get("function", "") or ""),
        )
    context["discovery_fingerprint"] = str(discovery_fingerprint or "")
    context["function_index_fingerprint"] = str(function_index_fingerprint or "")
    context["target_manifest_fingerprint"] = str(target_manifest_fingerprint or "")
    context["pipeline_contract_version"] = TRANSLATION_CONTEXT_CONTRACT_VERSION
    context["analysis_policy_version"] = (
        TRANSLATION_CONTEXT_ANALYSIS_POLICY_VERSION
    )
    context["gate"] = translation_context_gate(context)
    return context, []


def _normalize_project_owned_interfaces(
    candidate: Mapping[str, Any],
    source_functions: Mapping[str, set[str] | list[str] | tuple[str, ...]],
) -> dict[str, Any]:
    """Remove project functions that the model mislabeled as dependencies."""
    normalized = copy.deepcopy(dict(candidate))
    owners_by_name: dict[str, set[str]] = {}
    for source, names in (source_functions or {}).items():
        for name in names:
            owners_by_name.setdefault(str(name), set()).add(str(source))

    internal_ids: set[str] = set()
    for interface in normalized.get("external_interfaces") or []:
        if not isinstance(interface, Mapping):
            continue
        interface_id = str(interface.get("id", "") or "")
        dependency = str(interface.get("c_dependency", "") or "")
        owners = owners_by_name.get(interface_id, set())
        if len(owners) == 1 and dependency in owners:
            internal_ids.add(interface_id)
    if not internal_ids:
        return normalized

    normalized["external_interfaces"] = [
        item
        for item in normalized.get("external_interfaces") or []
        if not isinstance(item, Mapping)
        or str(item.get("id", "") or "") not in internal_ids
    ]
    normalized["dependency_decisions"] = [
        item
        for item in normalized.get("dependency_decisions") or []
        if not isinstance(item, Mapping)
        or str(item.get("interface_id", "") or "") not in internal_ids
    ]
    for function in normalized.get("key_functions") or []:
        if not isinstance(function, dict):
            continue
        function["external_interface_ids"] = [
            str(interface_id)
            for interface_id in function.get("external_interface_ids") or []
            if str(interface_id) not in internal_ids
        ]
    if str(normalized.get("status", "") or "") == "blocked":
        probe = copy.deepcopy(normalized)
        probe["status"] = "complete"
        gate = translation_context_gate(probe)
        normalized["status"] = (
            "partial" if gate.get("status") == "partial" else "complete"
        )
    return normalized


def apply_delivery_contract(
    context: Mapping[str, Any] | None,
    function_inventory: Mapping[str, Any] | None,
    contract: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], list[str]]:
    """Bind an adapter-provided delivery contract to canonical function owners."""
    effective = copy.deepcopy(dict(context or {}))
    if not isinstance(contract, Mapping):
        return effective, ["delivery contract must be a JSON object"]
    artifact_kind = str(contract.get("artifact_kind", "") or "").strip()
    if artifact_kind != "cdylib":
        return effective, [f"unsupported delivery artifact_kind: {artifact_kind or '<empty>'}"]
    raw_exports = contract.get("required_exports")
    if not isinstance(raw_exports, list) or not raw_exports:
        return effective, ["delivery contract requires at least one required_export"]

    available: list[tuple[str, str]] = []
    for module in (function_inventory or {}).get("modules") or []:
        if not isinstance(module, Mapping):
            continue
        source = str(module.get("source", "") or "").strip()
        for value in module.get("functions") or []:
            name = function_ref_name(value)
            owner = function_ref_owner(value) or source
            if owner and name:
                available.append((owner, name))

    normalized_exports: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, raw_export in enumerate(raw_exports):
        if not isinstance(raw_export, Mapping):
            errors.append(f"required_exports[{index}] must be an object")
            continue
        function = str(raw_export.get("function", "") or "").strip()
        symbol = str(raw_export.get("symbol", "") or "").strip()
        source_hint = str(raw_export.get("source", "") or "").strip()
        abi = str(raw_export.get("abi", "") or "").strip()
        preserve_signature = raw_export.get("preserve_c_signature") is True
        if not function or not symbol or abi != "C" or not preserve_signature:
            errors.append(
                f"required_exports[{index}] requires function, symbol, abi=C, "
                "and preserve_c_signature=true"
            )
            continue
        matches = [
            (owner, name)
            for owner, name in available
            if name == function and (not source_hint or owner == source_hint)
        ]
        if len(matches) != 1:
            errors.append(
                f"required export {function} matches {len(matches)} functions; "
                "provide an unambiguous source owner"
            )
            continue
        owner, name = matches[0]
        normalized_exports.append(
            {
                "source": owner,
                "function": name,
                "symbol": symbol,
                "abi": "C",
                "preserve_c_signature": True,
            }
        )

    if errors:
        return effective, errors
    effective["delivery_contract"] = {
        "artifact_kind": artifact_kind,
        "required_exports": normalized_exports,
    }
    key_functions = effective.setdefault("key_functions", [])
    for export in normalized_exports:
        identity = (export["source"], export["function"])
        if any(
            isinstance(item, Mapping)
            and (str(item.get("source", "")), str(item.get("function", ""))) == identity
            for item in key_functions
        ):
            continue
        key_functions.append(
            {
                "source": export["source"],
                "function": export["function"],
                "identity": make_function_ref(*identity),
                "role": "Public function required by the external delivery boundary.",
                "side_effects": [],
                "invariants": [],
                "external_interface_ids": [],
                "evidence": ["adapter-provided external delivery contract"],
            }
        )
    return effective, []


def translation_context_gate(
    context: Mapping[str, Any] | None,
) -> dict[str, Any]:
    payload = context if isinstance(context, Mapping) else {}
    interfaces = {
        str(item.get("id", "") or ""): item
        for item in payload.get("external_interfaces") or []
        if isinstance(item, Mapping) and str(item.get("id", "") or "")
    }
    decisions = {
        str(item.get("interface_id", "") or ""): item
        for item in payload.get("dependency_decisions") or []
        if isinstance(item, Mapping) and str(item.get("interface_id", "") or "")
    }
    blocking: list[str] = []
    partial: list[str] = []
    recommendations: list[str] = []
    for interface_id, interface in interfaces.items():
        decision = decisions.get(interface_id)
        core = bool(interface.get("core", False))
        strategy = str((decision or {}).get("strategy", "") or "")
        status = str((decision or {}).get("status", "") or "")
        unresolved = decision is None or strategy == "unsupported"
        decision_blocked = status == "blocked"
        if unresolved or decision_blocked:
            target = blocking if core else partial
            target.append(interface_id)
            if unresolved:
                recommendations.append(
                    f"interface {interface_id} has no supported Rust migration strategy"
                )
            else:
                recommendations.append(
                    f"interface {interface_id} migration decision is blocked"
                )
        elif status == "proposed" and strategy != "ffi":
            partial.append(interface_id)
            recommendations.append(
                f"interface {interface_id} dependency strategy still requires bootstrap validation"
            )
    declared_status = str(payload.get("status", "") or "")
    if blocking or declared_status == "blocked":
        gate_status = "blocked"
    elif partial or declared_status == "partial":
        gate_status = "partial"
    else:
        gate_status = "pass"
    return {
        "status": gate_status,
        "blocking_interfaces": sorted(set(blocking)),
        "partial_interfaces": sorted(set(partial)),
        "recommendations": list(dict.fromkeys(recommendations)),
    }


def write_translation_context(path: os.PathLike[str] | str, context: Mapping[str, Any]) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=str(destination.parent),
        prefix=destination.name + ".",
        suffix=".tmp",
        delete=False,
    ) as handle:
        json.dump(context, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        temporary = Path(handle.name)
    os.replace(temporary, destination)


def load_cached_translation_context(
    path: os.PathLike[str] | str,
    *,
    project_kind: str,
    source_functions: Mapping[str, set[str] | list[str] | tuple[str, ...]],
    discovery_fingerprint: str,
    function_index_fingerprint: str,
    target_manifest_fingerprint: str,
) -> tuple[dict[str, Any] | None, str]:
    source = Path(path)
    try:
        candidate = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "cached translation context is missing"
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"cached translation context is unreadable: {exc}"
    expected = {
        "discovery_fingerprint": str(discovery_fingerprint or ""),
        "function_index_fingerprint": str(function_index_fingerprint or ""),
        "target_manifest_fingerprint": str(target_manifest_fingerprint or ""),
    }
    labels = {
        "discovery_fingerprint": "discovery fingerprint changed",
        "function_index_fingerprint": "function index fingerprint changed",
        "target_manifest_fingerprint": "target manifest fingerprint changed",
    }
    for key, value in expected.items():
        if str(candidate.get(key, "") or "") != value:
            return None, labels[key]
    stored_contract_version = int(
        candidate.get("pipeline_contract_version", 0) or 0
    )
    # Contract 1 used the same model schema and immutable evidence bindings.
    # Re-materializing below applies every current semantic and safety gate before
    # accepting it, so a known legacy context can be migrated without an LLM run.
    if stored_contract_version not in {
        1,
        TRANSLATION_CONTEXT_CONTRACT_VERSION,
    }:
        return None, "translation context pipeline contract is unsupported"
    stored_policy_version = int(
        candidate.get("analysis_policy_version", 0) or 0
    )
    if (
        stored_policy_version != TRANSLATION_CONTEXT_ANALYSIS_POLICY_VERSION
        and str((candidate.get("gate") or {}).get("status", "") or "") == "blocked"
    ):
        return None, "blocked translation context analysis policy changed"
    errors = validate_translation_context(
        candidate,
        project_kind=project_kind,
        source_functions=source_functions,
    )
    if errors:
        return None, "; ".join(errors)
    context, materialize_errors = materialize_translation_context(
        candidate,
        project_kind=project_kind,
        source_functions=source_functions,
        discovery_fingerprint=discovery_fingerprint,
        function_index_fingerprint=function_index_fingerprint,
        target_manifest_fingerprint=target_manifest_fingerprint,
    )
    if materialize_errors:
        return None, "; ".join(materialize_errors)
    if context != candidate:
        write_translation_context(source, context)
    return context, ""


class TranslationContextView:
    def __init__(self, context: Mapping[str, Any] | None) -> None:
        self.context = copy.deepcopy(context) if isinstance(context, Mapping) else {}
        self.modules = {
            str(item.get("source", "") or ""): item
            for item in self.context.get("module_summaries") or []
            if isinstance(item, dict)
        }
        self.functions = {
            (str(item.get("source", "") or ""), str(item.get("function", "") or "")): item
            for item in self.context.get("key_functions") or []
            if isinstance(item, dict)
        }
        self.interfaces = {
            str(item.get("id", "") or ""): item
            for item in self.context.get("external_interfaces") or []
            if isinstance(item, dict)
        }
        self.decisions = {
            str(item.get("interface_id", "") or ""): item
            for item in self.context.get("dependency_decisions") or []
            if isinstance(item, dict)
        }
        delivery_contract = self.context.get("delivery_contract") or {}
        self.required_exports = {
            (str(item.get("source", "") or ""), str(item.get("function", "") or "")): item
            for item in delivery_contract.get("required_exports") or []
            if isinstance(item, dict)
        }
        self.delivery_artifact_kind = str(
            delivery_contract.get("artifact_kind", "") or ""
        )

    def cargo_dependencies(self) -> dict[str, Any]:
        dependencies: dict[str, Any] = {}
        gate = self.context.get("gate") or {}
        unavailable_interfaces = {
            str(value)
            for value in (
                list(gate.get("blocking_interfaces") or [])
                + list(gate.get("partial_interfaces") or [])
            )
        }
        for interface_id, decision in self.decisions.items():
            approved = str(decision.get("status", "") or "") == "approved"
            accepted_ffi = (
                str(decision.get("strategy", "") or "") == "ffi"
                and interface_id not in unavailable_interfaces
            )
            if not approved and not accepted_ffi:
                continue
            for name, value in (decision.get("cargo_dependencies") or {}).items():
                dependencies[str(name)] = copy.deepcopy(value)
        return dependencies

    def render_for_function(self, source: str, function: str, *, max_chars: int = 6000) -> str:
        project_summary = str(self.context.get("project_summary", "") or "").strip()
        module = self.modules.get(str(source), {})
        key_function = self.functions.get((str(source), str(function)), {})
        interface_ids = list(key_function.get("external_interface_ids") or [])
        interface_scope = "function"
        if not interface_ids:
            interface_scope = "module"
            interface_ids = [
                interface_id
                for interface_id, interface in self.interfaces.items()
                if str(source) in (interface.get("used_by_sources") or [])
            ]
        lines = ["[项目级转译目标]", project_summary]

        def add_evidence(label: str, values: Any) -> None:
            evidence = [str(value).strip() for value in values or [] if str(value).strip()]
            for value in evidence[:6]:
                lines.append(f"- {label}: {value[:300]}")
            if len(evidence) > 6:
                lines.append(f"- {label}: <{len(evidence) - 6} more items in discovery evidence>")

        if module:
            lines.extend(["[当前模块职责]", str(module.get("role", "") or "")])
            for invariant in module.get("invariants") or []:
                lines.append(f"- 模块不变量: {invariant}")
            add_evidence("模块证据", module.get("evidence"))
        if key_function:
            lines.extend(["[当前关键函数语义]", str(key_function.get("role", "") or "")])
            for effect in key_function.get("side_effects") or []:
                lines.append(f"- 副作用: {effect}")
            for invariant in key_function.get("invariants") or []:
                lines.append(f"- 函数不变量: {invariant}")
            add_evidence("函数证据", key_function.get("evidence"))
        for interface_id in interface_ids:
            interface = self.interfaces.get(str(interface_id), {})
            decision = self.decisions.get(str(interface_id), {})
            if not interface:
                continue
            boundary_label = (
                "外部边界" if interface_scope == "function" else "模块外部边界"
            )
            lines.append(f"[{boundary_label} {interface_id}] {interface.get('role', '')}")
            add_evidence("外部接口证据", interface.get("evidence"))
            if decision:
                unavailable = {
                    str(value)
                    for value in (
                        list((self.context.get("gate") or {}).get("blocking_interfaces") or [])
                        + list((self.context.get("gate") or {}).get("partial_interfaces") or [])
                    )
                }
                approved = (
                    str(decision.get("status", "") or "") == "approved"
                    and interface_id not in unavailable
                ) or (
                    str(decision.get("strategy", "") or "") == "ffi"
                    and interface_id not in unavailable
                )
                label = "已批准迁移策略" if approved else "候选迁移策略（尚未验证）"
                lines.append(
                    f"- {label}: "
                    f"{decision.get('strategy', '')}; {decision.get('rationale', '')}"
                )
                dependencies = decision.get("cargo_dependencies") or {}
                if dependencies:
                    lines.append(
                        (
                            "- 可用 Cargo 依赖: "
                            if approved
                            else "- 建议 Cargo 依赖（需验证）: "
                        )
                        + json.dumps(dependencies, ensure_ascii=False, sort_keys=True)
                    )
                adapter = str(decision.get("adapter_module", "") or "")
                if adapter:
                    lines.append(f"- 共享 adapter: {adapter}")
                add_evidence("依赖决策证据", decision.get("evidence"))
                probe = str(decision.get("api_probe", "") or "").strip()
                if probe:
                    lines.append(f"- API probe: {probe[:500]}")
        mandatory_lines: list[str] = []
        required_export = self.required_exports.get((str(source), str(function)))
        if required_export:
            symbol = str(required_export.get("symbol", "") or "")
            mandatory_lines.extend(
                [
                    "[外部交付契约（必须满足）]",
                    f"- 产物会作为 {self.delivery_artifact_kind} 被外部调用方动态加载。",
                    f"- 必须导出不改名的符号 `{symbol}`，使用 `pub unsafe extern \"C\" fn`（以及当前 Rust edition 对应的 unmangled export 属性）。",
                    "- 必须保持原 C 函数的参数、返回值和调用约定；可以另加安全 Rust API，但不能替代这个 C ABI 边界。",
                    "- 原始指针和 unsafe 仅在该交付边界内是明确允许且必要的。",
                ]
            )
        rendered = "\n".join(line for line in lines if str(line).strip()).strip()
        mandatory = "\n".join(mandatory_lines).strip()
        limit = max(0, int(max_chars))
        if not mandatory:
            return rendered[:limit]
        if len(mandatory) >= limit:
            return mandatory[:limit]
        prefix_budget = max(0, limit - len(mandatory) - 1)
        prefix = rendered[:prefix_budget].rstrip()
        return (prefix + "\n" + mandatory).strip()


def validate_translation_dependencies(
    context: Mapping[str, Any] | None,
    *,
    verifier,
) -> dict[str, Any]:
    view = TranslationContextView(context)
    discovered = view.cargo_dependencies()
    before = copy.deepcopy(getattr(verifier, "manifest_sections", {}) or {})
    merged = copy.deepcopy(before)
    current_dependencies = merged.get("dependencies", {})
    if not isinstance(current_dependencies, dict):
        return {
            "ok": False,
            "message": "existing Cargo dependencies are not an object",
            "manifest_sections": before,
            "added_dependencies": [],
        }
    dependencies = copy.deepcopy(current_dependencies)
    added = []
    for name, value in discovered.items():
        if dependencies.get(name) != value:
            added.append(name)
        dependencies[name] = copy.deepcopy(value)
    if dependencies:
        merged["dependencies"] = dependencies
    verifier.manifest_sections = copy.deepcopy(merged)
    if added:
        try:
            result = verifier.verify_modules(
                {"translation_dependency_probe": ""},
                crate_name="translation_dependency_probe",
            )
        except Exception as exc:
            verifier.manifest_sections = before
            return {
                "ok": False,
                "message": f"Cargo dependency validation failed: {type(exc).__name__}: {exc}",
                "manifest_sections": before,
                "added_dependencies": sorted(added),
                "failed_interface_ids": [],
            }
        if not bool(getattr(result, "success", False)):
            verifier.manifest_sections = before
            return {
                "ok": False,
                "message": "Cargo dependency validation failed: "
                + _dependency_probe_failure_detail(result),
                "manifest_sections": before,
                "added_dependencies": sorted(added),
                "failed_interface_ids": [],
            }

    validated_interfaces: list[str] = []
    for decision in context.get("dependency_decisions") or []:
        if not isinstance(decision, Mapping):
            continue
        interface_id = str(decision.get("interface_id", "") or "")
        probe = str(decision.get("api_probe", "") or "").strip()
        if not probe:
            continue
        verifier.manifest_sections = copy.deepcopy(merged)
        safe_probe = "#![forbid(unsafe_code)]\n" + probe
        try:
            result = verifier.verify_modules(
                {"translation_dependency_api_probe": safe_probe},
                crate_name="translation_dependency_api_probe",
            )
        except Exception as exc:
            verifier.manifest_sections = before
            return {
                "ok": False,
                "message": (
                    f"Cargo API probe failed for {interface_id}: "
                    f"{type(exc).__name__}: {exc}"
                ),
                "manifest_sections": before,
                "added_dependencies": sorted(added),
                "failed_interface_ids": [interface_id],
            }
        if not bool(getattr(result, "success", False)):
            verifier.manifest_sections = before
            return {
                "ok": False,
                "message": f"Cargo API probe failed for {interface_id}: "
                + _dependency_probe_failure_detail(result),
                "manifest_sections": before,
                "added_dependencies": sorted(added),
                "failed_interface_ids": [interface_id],
            }
        validated_interfaces.append(interface_id)

    verifier.manifest_sections = copy.deepcopy(merged)
    message_parts = []
    if added:
        message_parts.append(
            "validated pre-translation Cargo dependencies: "
            + ", ".join(sorted(added))
        )
    else:
        message_parts.append("no new pre-translation Cargo dependencies")
    if validated_interfaces:
        message_parts.append(
            "validated Cargo APIs for interfaces: "
            + ", ".join(sorted(validated_interfaces))
        )
    return {
        "ok": True,
        "message": "; ".join(message_parts),
        "manifest_sections": merged,
        "added_dependencies": sorted(added),
        "failed_interface_ids": [],
    }


def _dependency_probe_failure_detail(result: Any) -> str:
    detail = ""
    summarizer = getattr(result, "summarize_for_llm", None)
    if callable(summarizer):
        try:
            detail = str(summarizer(max_items=20) or "")
        except TypeError:
            detail = str(summarizer() or "")
    detail = detail.strip()
    if detail.lower().rstrip(".") in {"", "no diagnostics"}:
        detail = str(getattr(result, "raw_output", "") or "").strip()
    returncode = getattr(result, "returncode", None)
    if returncode is not None:
        prefix = f"returncode={returncode}"
        detail = f"{prefix}; {detail}" if detail else prefix
    return detail or "Cargo failed without diagnostics or raw output"


def apply_dependency_validation_result(
    context: Mapping[str, Any] | None,
    validation: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Bind an actual Cargo probe result to dependency decisions and the gate."""

    updated = copy.deepcopy(dict(context or {}))
    result = copy.deepcopy(dict(validation or {}))
    updated["dependency_validation"] = result
    if result.get("ok") is not True:
        failed_interface_ids = {
            str(interface_id)
            for interface_id in result.get("failed_interface_ids") or []
            if str(interface_id)
        }
        affected_dependencies = {
            str(name)
            for name in result.get("added_dependencies") or []
            if str(name)
        }
        for decision in updated.get("dependency_decisions") or []:
            if not isinstance(decision, dict):
                continue
            dependencies = {
                str(name)
                for name in (decision.get("cargo_dependencies") or {}).keys()
            }
            interface_id = str(decision.get("interface_id", "") or "")
            if interface_id in failed_interface_ids or (
                not failed_interface_ids and affected_dependencies & dependencies
            ):
                decision["status"] = "blocked"
    updated["gate"] = translation_context_gate(updated)
    return updated


def _model_candidate(candidate: Mapping[str, Any]) -> dict[str, Any]:
    model = {
        key: copy.deepcopy(value)
        for key, value in candidate.items()
        if key not in _MATERIALIZED_FIELDS
    }
    for function in model.get("key_functions") or []:
        if isinstance(function, dict):
            function.pop("identity", None)
    return model


def _read_json_object(path: Path) -> tuple[dict[str, Any] | None, str]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, ""
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"cannot read {path}: {exc}"
    if not isinstance(value, dict):
        return None, f"{path} must contain one JSON object"
    return value, ""


def _translation_context_tool_candidates(result: Any) -> list[dict[str, Any]]:
    if not isinstance(result, Mapping):
        return []
    candidates: list[dict[str, Any]] = []
    for call in result.get("tool_calls") or []:
        if not isinstance(call, Mapping) or "result" not in call:
            continue
        if str(call.get("name", "") or "") not in {
            "ValidateTranslationContext",
            "SubmitTranslationContext",
        }:
            continue
        args = call.get("args")
        context = args.get("context") if isinstance(args, Mapping) else None
        if isinstance(context, Mapping):
            candidate = copy.deepcopy(dict(context))
            if candidate not in candidates:
                candidates.append(candidate)
    return candidates


def _extract_json_object(response: str) -> dict[str, Any] | None:
    text = str(response or "").strip()
    if not text:
        return None
    candidates = [text]
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, flags=re.DOTALL)
    if fenced:
        candidates.insert(0, fenced.group(1))
    sliced = _first_json_object_slice(text)
    if sliced:
        candidates.append(sliced)
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _first_json_object_slice(text: str) -> str:
    start = text.find("{")
    if start < 0:
        return ""
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return ""


def _json_path(parts) -> str:
    path = "$"
    for part in parts:
        if isinstance(part, int):
            path += f"[{part}]"
        else:
            path += "." + str(part)
    return path
