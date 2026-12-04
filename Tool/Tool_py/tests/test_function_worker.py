import inspect
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace


TOOL_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = TOOL_ROOT / "src"
sys.path.insert(0, str(TOOL_ROOT))
sys.path.insert(0, str(SRC_ROOT))

from pipeline.function_worker import (
    FunctionRunState,
    FunctionTranslationWorker,
    RoundtripRepairResult,
    RuntimeTestResult,
)
from pipeline.module_repair import ModuleRepairContext, ModuleRepairItem
from pipeline.structured_translation import (
    StructuredTranslationContext,
    StructuredTranslationProtocol,
    StructuredUnit,
)
from pipeline.stats import PipelineStats, apply_pipeline_stats, current_pipeline_stats
from pipeline.function_identity import make_function_ref
from pipeline.prompt_builder import PromptBuilder


class _NullLogger:
    def info(self, message):
        return None

    def warning(self, message):
        return None


class _RuntimeTestRunner:
    """Boundary fake for runtime cargo-test checks."""

    def __init__(self, result):
        self.result = result
        self.requests = []

    def run(self, request):
        self.requests.append(request)
        return self.result


class _FailureRecordBuilder:
    """Boundary fake for converting runtime failures into checkpoint records."""

    def build(self, **kwargs):
        return (
            "summary={summary}; detail={detail}; swe={swe}; template={template}"
        ).format(
            summary=kwargs["summary_feedback"],
            detail=kwargs["detailed_compile_feedback"],
            swe=kwargs.get("swe_feedback", ""),
            template=kwargs["template_code"],
        )


class _RoundtripRepairRunner:
    """Boundary fake for immediate round-trip backfill repair."""

    def __init__(self, results):
        self.results = list(results)
        self.requests = []

    def run(self, request):
        self.requests.append(request)
        if self.results:
            return self.results.pop(0)
        return RoundtripRepairResult(ok=False, archive=None, message="no more repairs")


class _VerifyResult:
    def __init__(self, success, message="roundtrip failed"):
        self.success = success
        self.message = message

    def summarize_for_llm(self, **kwargs):
        return self.message


def test_initial_structured_context_exposes_canonical_module_imports():
    worker = FunctionTranslationWorker(logger=_NullLogger())
    prompt_context = SimpleNamespace(
        structured_units=[],
        structured_instruction="translate",
    )

    context = worker._build_initial_structured_context(
        prompt_ctx=prompt_context,
        archive={"raytrace": {}, "3dsloader": {}},
        source_name="raytrace",
        func_name="main",
        include_files=["raytrace", "3dsloader"],
    )
    request = context.render_request()

    self_entry = next(
        entry for entry in context.module_names if entry.source == "3dsloader"
    )
    assert self_entry.rust_module == "m_3dsloader"
    assert 'source="3dsloader" rust="m_3dsloader" import="crate::m_3dsloader"' in request
    assert "owner 是 archive/source ID" in context.instruction


def test_shared_declaration_scope_includes_same_module_callers():
    worker = FunctionTranslationWorker(logger=_NullLogger())
    archive = {
        "avl-tree": {
            "extra": "pub struct AVLTree { pub root: usize }\n",
            "target": "pub fn target() {}\n",
            "caller": "pub fn caller(tree: &AVLTree) -> usize { tree.root }\n",
            "unrelated": "pub fn unrelated() -> usize { 1 }\n",
        }
    }

    refs = worker._collect_shared_declaration_function_refs(
        source_name="avl-tree",
        target_name="target",
        archive=archive,
        include_files=["avl-tree"],
    )

    assert refs == [make_function_ref("avl-tree", "caller")]


def test_shared_declaration_scope_follows_explicit_cross_module_imports():
    worker = FunctionTranslationWorker(logger=_NullLogger())
    archive = {
        "avl-tree": {
            "extra": "pub struct AVLTree { pub root: usize }\n",
            "target": "pub fn target() {}\n",
        },
        "test-avl-tree": {
            "extra": "use crate::avl_tree::AVLTree;\n",
            "validate": "pub fn validate(tree: &AVLTree) -> usize { tree.root }\n",
        },
        "unrelated": {
            "extra": "pub struct AVLTree;\n",
            "validate": "pub fn validate(_: &AVLTree) {}\n",
        },
    }

    refs = worker._collect_shared_declaration_function_refs(
        source_name="avl-tree",
        target_name="target",
        archive=archive,
        include_files=["avl-tree", "test-avl-tree", "unrelated"],
    )

    assert refs == [make_function_ref("test-avl-tree", "validate")]


def test_indirect_shared_function_is_summary_until_explicitly_expanded():
    worker = FunctionTranslationWorker(logger=_NullLogger())
    worker.params = {}
    worker.data_manager = SimpleNamespace(
        get_source_name_by_func_name=lambda name, **kwargs: (
            "shared" if "shared_fn" in str(name) else "api"
        )
    )
    archive = {
        "api": {
            "extra": "pub struct Request { pub value: usize }\n",
            "target": "pub fn target(request: &Request) -> usize { request.value }\n",
        },
        "shared": {
            "extra": "pub struct SharedState { pub value: usize }\n",
            "shared_fn": (
                "pub fn shared_fn(\n"
                "    state: &SharedState,\n"
                ") -> usize {\n"
                "    state.value + 777\n"
                "}\n"
            ),
        },
    }
    prompt_context = SimpleNamespace(
        structured_units=[
            StructuredUnit(
                unit_id="R1",
                owner="shared",
                kind="function",
                name="shared_fn",
                allow=("read",),
                code=archive["shared"]["shared_fn"],
            )
        ],
        structured_instruction="translate",
    )
    shared_ref = make_function_ref("shared", "shared_fn")

    initial = worker._build_initial_structured_context(
        prompt_ctx=prompt_context,
        archive=archive,
        source_name="api",
        func_name="target",
        include_files=["api", "shared"],
        editable_functions=[make_function_ref("api", "target")],
        expandable_functions=[shared_ref],
    )

    summary = next(unit for unit in initial.units if unit.kind == "function_summary")
    assert summary.unit_id == "X1"
    assert summary.owner == "shared"
    assert "pub fn shared_fn(" in summary.code
    assert "state: &SharedState" in summary.code
    assert "implementation: chars=" in summary.code
    assert "state.value + 777" not in summary.code
    assert "state.value + 777" not in initial.render_request()
    assert not any(
        unit.kind == "function" and unit.name == "shared_fn"
        for unit in initial.units
    )

    parsed = StructuredTranslationProtocol().parse_response(
        f'<response v="1" rev="{initial.revision}">'
        '<unit ref="X1" action="expand" />'
        "</response>",
        initial,
    )
    assert parsed.error == ""
    run_state = FunctionRunState(
        test_source_name="api",
        source_name="api",
        func_name="target",
        include_files=["api", "shared"],
        results=archive,
        all_error_funcs_content={},
        once_retry_count_dict={},
        working_archive=archive,
        editable_functions=[make_function_ref("api", "target")],
        loaded_function_refs=[make_function_ref("api", "target")],
        expandable_function_refs=[shared_ref],
        structured_context=initial,
    )
    promoted = worker._promote_scope_expansion_changes(
        run_state=run_state,
        context=initial,
        changes=parsed.changes,
    )
    assert promoted == [shared_ref]
    assert run_state.expandable_function_refs == []

    expanded = worker._build_initial_structured_context(
        prompt_ctx=prompt_context,
        archive=archive,
        source_name="api",
        func_name="target",
        include_files=["api", "shared"],
        editable_functions=run_state.editable_functions,
        expandable_functions=run_state.expandable_function_refs,
    )
    expanded_function = next(
        unit
        for unit in expanded.units
        if unit.kind == "function" and unit.name == "shared_fn"
    )
    assert "state.value + 777" in expanded_function.code
    assert not any(unit.kind == "function_summary" for unit in expanded.units)
    assert expanded.revision != initial.revision


def test_handoff_naming_expandable_dependency_is_converted_to_expand_response():
    context = StructuredTranslationContext(
        mode="repair",
        revision="R-expand",
        writable_sources=("qsort",),
        known_sources=("qsort",),
        units=(
            StructuredUnit(
                unit_id="X1",
                owner="qsort",
                kind="function_summary",
                name="cycle_shift",
                allow=("expand",),
                code="pub fn cycle_shift();",
            ),
            StructuredUnit(
                unit_id="X2",
                owner="qsort",
                kind="function_summary",
                name="other_helper",
                allow=("expand",),
                code="pub fn other_helper();",
            ),
        ),
    )

    response = FunctionTranslationWorker._handoff_scope_expansion_response(
        "Need X1 (cycle_shift) body before continuing.",
        context,
    )

    assert response == (
        '<response v="1" rev="R-expand">'
        '<unit ref="X1" action="expand" />'
        "</response>"
    )
    assert "X2" not in response


def test_rejected_target_draft_context_excludes_unrelated_invalid_drafts():
    context = StructuredTranslationContext(
        mode="repair",
        revision="R-draft",
        writable_sources=("qsort",),
        known_sources=("qsort",),
        units=(
            StructuredUnit(
                unit_id="D1",
                owner="qsort",
                kind="draft_module_items",
                name="new_module_items",
                allow=("read",),
                code="pub fn duplicate_cycle() {}",
            ),
            StructuredUnit(
                unit_id="D2",
                owner="qsort",
                kind="draft_function",
                name="qsort",
                allow=("read",),
                code="pub fn qsort() { todo!() }",
            ),
        ),
    )

    draft = FunctionTranslationWorker._rejected_target_draft_context(
        context,
        "qsort",
    )

    assert "pub fn qsort" in draft
    assert "duplicate_cycle" not in draft


def test_rejected_target_draft_context_recovers_malformed_response():
    context = StructuredTranslationContext(
        mode="repair",
        revision="R-draft",
        writable_sources=("test",),
        known_sources=("test",),
        units=(
            StructuredUnit(
                unit_id="F1",
                owner="test",
                kind="function",
                name="siphash_test",
                allow=("replace",),
                code="",
            ),
        ),
    )
    response = """<response v="1" rev="R-draft">
  <unit ref="F1" action="replace"><![CDATA[pub fn siphash_test() -> bool {
    false
  }</unit>
</response>"""

    draft = FunctionTranslationWorker._rejected_target_draft_context(
        context,
        "siphash_test",
        response=response,
    )

    assert "Rejected target draft test::siphash_test" in draft
    assert "pub fn siphash_test() -> bool" in draft


def test_initial_structured_context_exposes_all_cycle_component_functions():
    worker = FunctionTranslationWorker(logger=_NullLogger())
    worker.data_manager = SimpleNamespace(
        get_source_name_by_func_name=lambda name, **kwargs: "src_b"
    )
    prompt_context = SimpleNamespace(
        structured_units=[],
        structured_instruction="translate component",
    )

    context = worker._build_initial_structured_context(
        prompt_ctx=prompt_context,
        archive={
            "src_a": {},
            "src_b": {"peer": "pub fn peer() -> i32 { 1 }\n"},
        },
        source_name="src_a",
        func_name="root",
        include_files=["src_a", "src_b"],
        editable_functions=["root", "peer"],
    )

    functions = {unit.unit_id: (unit.owner, unit.name) for unit in context.units if unit.kind == "function"}
    assert functions["F1"] == ("src_a", "root")
    assert functions["F2"] == ("src_b", "peer")
    assert "src_b" in context.writable_sources


def test_initial_structured_context_exposes_cross_module_schema_for_safe_rewrite():
    worker = FunctionTranslationWorker(logger=_NullLogger())
    worker.params = {}
    worker.data_manager = SimpleNamespace(
        get_source_name_by_func_name=lambda name, **kwargs: "storage"
    )
    prompt_context = SimpleNamespace(
        structured_units=[
            StructuredUnit(
                unit_id="R1",
                owner="storage",
                kind="Type",
                name="OpaqueValue",
                allow=("read",),
                code="pub type OpaqueValue = *mut std::ffi::c_void;",
            )
        ],
        structured_instruction="translate safely",
    )
    archive = {
        "api": {},
        "storage": {
            "extra": "pub type OpaqueValue = *mut std::ffi::c_void;\n",
            "lookup": "pub fn lookup(_: OpaqueValue) -> bool { false }\n",
        },
    }

    context = worker._build_initial_structured_context(
        prompt_ctx=prompt_context,
        archive=archive,
        source_name="api",
        func_name="run",
        include_files=["api", "storage"],
        editable_functions=[make_function_ref("storage", "lookup")],
    )

    units = context.unit_map()
    assert units["F2"].owner == "storage"
    assert units["F2"].name == "lookup"
    assert units["M1"].owner == "storage"
    assert units["M1"].name == "OpaqueValue"
    assert units["M1"].allow == ("replace", "delete")
    assert not any(unit.unit_id == "R1" for unit in context.units)
    assert context.module_repair_context.items[0].handle == "M1"
    assert "C 声明以及 R*/X* 只读 Rust 项可能包含" in context.instruction
    assert "跨模块 F*/M*/A* 一次性重构" in context.instruction


def test_initial_structured_context_opens_related_non_function_owner_without_call_edge():
    worker = FunctionTranslationWorker(logger=_NullLogger())
    worker.params = {}
    prompt_context = SimpleNamespace(
        structured_units=[
            StructuredUnit(
                unit_id="R1",
                owner="shared-types",
                kind="Struct",
                name="Record",
                allow=("read",),
                code="pub struct Record { pub value: usize }",
            )
        ],
        structured_instruction="translate safely",
    )
    archive = {
        "api": {},
        "shared-types": {
            "extra": "pub struct Record { pub value: usize }\n",
        },
    }

    context = worker._build_initial_structured_context(
        prompt_ctx=prompt_context,
        archive=archive,
        source_name="api",
        func_name="run",
        include_files=["api", "shared-types"],
    )

    assert "shared-types" in context.writable_sources
    assert context.unit_map()["M1"].owner == "shared-types"
    assert context.unit_map()["A2"].owner == "shared-types"


def test_initial_structured_context_dedupes_qualified_target_identity():
    worker = FunctionTranslationWorker(logger=_NullLogger())
    prompt_context = SimpleNamespace(
        structured_units=[],
        structured_instruction="translate",
    )

    context = worker._build_initial_structured_context(
        prompt_ctx=prompt_context,
        archive={"test-avl-tree": {}},
        source_name="test-avl-tree",
        func_name="validate_tree",
        include_files=["test-avl-tree"],
        editable_functions=[make_function_ref("test-avl-tree", "validate_tree")],
    )

    functions = [unit for unit in context.units if unit.kind == "function"]
    assert [(unit.unit_id, unit.owner, unit.name) for unit in functions] == [
        ("F1", "test-avl-tree", "validate_tree")
    ]


def test_initial_structured_context_keeps_same_name_from_different_owners():
    worker = FunctionTranslationWorker(logger=_NullLogger())
    prompt_context = SimpleNamespace(
        structured_units=[],
        structured_instruction="translate",
    )
    archive = {
        "test-avl-tree": {},
        "test-rb-tree": {
            "validate_tree": "pub fn validate_tree() {}\n",
        },
    }

    context = worker._build_initial_structured_context(
        prompt_ctx=prompt_context,
        archive=archive,
        source_name="test-avl-tree",
        func_name="validate_tree",
        include_files=["test-avl-tree", "test-rb-tree"],
        editable_functions=[make_function_ref("test-rb-tree", "validate_tree")],
    )

    functions = [unit for unit in context.units if unit.kind == "function"]
    assert [(unit.unit_id, unit.owner, unit.name) for unit in functions] == [
        ("F1", "test-avl-tree", "validate_tree"),
        ("F2", "test-rb-tree", "validate_tree"),
    ]


def test_repair_editable_scope_accepts_cross_module_direct_dependency():
    worker = FunctionTranslationWorker(logger=_NullLogger())
    worker._collect_next_round_editable_candidates = (
        PromptBuilder._collect_next_round_editable_candidates.__get__(worker)
    )
    worker._reconcile_editable_functions = (
        PromptBuilder._reconcile_editable_functions.__get__(worker)
    )
    root_ref = make_function_ref("src-a", "root")
    dependency_ref = make_function_ref("src-b", "dependency")

    def get_owner(value, preferred_source="", **_kwargs):
        if value == root_ref or value == "root":
            return "src-a"
        if value == dependency_ref or value == "dependency":
            return "src-b"
        return preferred_source

    worker.data_manager = SimpleNamespace(
        get_source_name_by_func_name=get_owner,
        get_direct_child_functions=lambda value, graph: graph.get(value, []),
    )
    worker.funcs_childs = {
        "test-src": {
            root_ref: [dependency_ref],
        }
    }
    worker.fix_editable_function_limit = 8
    archive = {
        "src-a": {"root": "pub fn root() {}\n"},
        "src-b": {"dependency": "pub fn dependency() {}\n"},
    }

    direct = worker._collect_next_round_editable_candidates(
        "test-src",
        [root_ref],
        archive,
        ["src-a", "src-b"],
        preferred_source="src-a",
    )
    editable = worker._reconcile_editable_functions(
        [root_ref],
        required=[root_ref],
        add_names=direct,
        remove_names=[],
        archive=archive,
        include_files=["src-a", "src-b"],
        next_round_candidate_names=direct,
        preferred_source="src-a",
    )

    assert direct == [dependency_ref]
    assert editable == [root_ref, dependency_ref]


def test_editable_scope_closes_two_dependency_layers_and_keeps_missing_rust_function():
    worker = FunctionTranslationWorker(logger=_NullLogger())
    worker._collect_next_round_editable_candidates = (
        PromptBuilder._collect_next_round_editable_candidates.__get__(worker)
    )
    root_ref = make_function_ref("src-a", "root")
    shared_ref = make_function_ref("src-b", "shared")
    helper_ref = make_function_ref("src-c", "helper")

    owners = {
        root_ref: "src-a",
        shared_ref: "src-b",
        helper_ref: "src-c",
        "root": "src-a",
        "shared": "src-b",
        "helper": "src-c",
    }
    worker.data_manager = SimpleNamespace(
        get_source_name_by_func_name=lambda value, **_kwargs: owners.get(value, ""),
        get_direct_child_functions=lambda value, graph: graph.get(value, []),
    )
    worker.funcs_childs = {
        "test-src": {
            root_ref: [shared_ref],
            shared_ref: [helper_ref],
        }
    }
    worker.params = {"structured_editable_dependency_depth": 2}
    archive = {
        "src-a": {"root": "pub fn root() { shared(); }\n"},
        "src-b": {"shared": "pub fn shared() { helper(); }\n"},
        # The C graph knows this function, but no Rust body exists yet.
        "src-c": {},
    }

    dependencies = worker._collect_next_round_editable_candidates(
        "test-src",
        [root_ref],
        archive,
        ["src-a", "src-b", "src-c"],
        preferred_source="src-a",
    )

    assert dependencies == [shared_ref, helper_ref]
    direct_only = worker._collect_next_round_editable_candidates(
        "test-src",
        [root_ref],
        archive,
        ["src-a", "src-b", "src-c"],
        preferred_source="src-a",
        max_depth=1,
    )
    assert direct_only == [shared_ref]

    context = worker._build_initial_structured_context(
        prompt_ctx=SimpleNamespace(structured_units=[], structured_instruction="translate"),
        archive=archive,
        source_name="src-a",
        func_name="root",
        include_files=["src-a", "src-b", "src-c"],
        editable_functions=[root_ref] + dependencies,
    )
    helper_units = [
        unit
        for unit in context.units
        if unit.kind == "function" and unit.owner == "src-c" and unit.name == "helper"
    ]
    assert len(helper_units) == 1
    assert helper_units[0].allow == ("add", "retire")
    assert helper_units[0].code == ""


def test_editable_scope_includes_existing_rust_only_helpers():
    worker = FunctionTranslationWorker(logger=_NullLogger())
    worker._collect_next_round_editable_candidates = (
        PromptBuilder._collect_next_round_editable_candidates.__get__(worker)
    )
    root_ref = make_function_ref("src-a", "root")
    render_ref = make_function_ref("src-a", "render")
    random_ref = make_function_ref("src-a", "random_f64")
    worker.data_manager = SimpleNamespace(
        get_source_name_by_func_name=lambda value, **_kwargs: {
            "root": "src-a",
            "render": "src-a",
            "random_f64": "src-a",
        }.get(value, ""),
        get_direct_child_functions=lambda value, graph: graph.get(value, []),
    )
    worker.funcs_childs = {
        "test-src": {
            root_ref: [render_ref],
        }
    }
    worker.params = {"structured_editable_dependency_depth": 2}
    archive = {
        "src-a": {
            "root": "pub fn root() { render(); }\n",
            "render": "pub fn render() -> f64 { random_f64() }\n",
            "random_f64": "pub fn random_f64() -> f64 { 0.5 }\n",
        }
    }

    dependencies = worker._collect_next_round_editable_candidates(
        "test-src",
        [root_ref],
        archive,
        ["src-a"],
        preferred_source="src-a",
    )

    assert dependencies == [render_ref, random_ref]


class _ModuleCommitResult:
    def __init__(self, ok, message):
        self.ok = ok
        self.message = message


class _ProcessDataManager:
    include_files_indices = [0]
    all_include_files = ["src_a"]

    def get_content(self, func_name):
        return "int foo(void) { return 0; }", "", 0


def _make_state(
    results=None,
    errors=None,
    retry_counts=None,
    pending=None,
    runtime_status=None,
    source_runtime_status=None,
    repair_records=None,
):
    return FunctionRunState(
        test_source_name="tests/foo_test",
        source_name="src_a",
        func_name="foo",
        include_files=["src_a", "src_b"],
        results=results if results is not None else {},
        all_error_funcs_content=errors if errors is not None else {},
        once_retry_count_dict=retry_counts if retry_counts is not None else {},
        pending_accepted=pending if pending is not None else {},
        runtime_status=runtime_status if runtime_status is not None else {},
        source_runtime_status=source_runtime_status if source_runtime_status is not None else {},
        repair_records=repair_records if repair_records is not None else {},
        retry_count=4,
        verify_invocations=2,
        func_start_time=0.0,
        last_template="pub fn foo() { todo!() }\n",
        last_feedback="cannot find value `bar`",
        last_detailed_compile_feedback="error[E0425]: cannot find value `bar`",
        last_swe_feedback="cc-mini unavailable",
    )


class FunctionTranslationWorkerTest(unittest.TestCase):
    def test_cc_mini_c_context_expands_callgraph_neighborhood(self):
        worker = FunctionTranslationWorker(logger=_NullLogger())
        worker.data_manager = SimpleNamespace(
            data=[
                {
                    "alloc_free": "void alloc_free(void *p) {}",
                    "alloc_header": "Header *alloc_header(void *p) {}",
                    "alloc_realloc": "void *alloc_realloc(void *p) { alloc_free(p); return alloc_malloc(); }",
                    "alloc_malloc": "void *alloc_malloc(void) {}",
                    "unrelated": "int unrelated(void) { return 0; }",
                    "extra": "typedef struct Header Header;",
                }
            ]
        )
        graph = {
            make_function_ref("alloc", "alloc_free"): [
                make_function_ref("alloc", "alloc_header")
            ],
            make_function_ref("alloc", "alloc_realloc"): [
                make_function_ref("alloc", "alloc_free"),
                make_function_ref("alloc", "alloc_malloc"),
            ],
        }

        context = worker._build_cc_mini_related_c_context(
            source_name="alloc",
            func_name="alloc_free",
            source_index=0,
            funcs_child=graph,
        )

        self.assertIn("alloc::alloc_free", context)
        self.assertIn("alloc::alloc_header", context)
        self.assertIn("alloc::alloc_realloc", context)
        self.assertIn("alloc::alloc_malloc", context)
        self.assertNotIn("unrelated", context)
        self.assertIn("typedef struct Header", context)

    def setUp(self):
        apply_pipeline_stats(PipelineStats())

    def tearDown(self):
        apply_pipeline_stats(PipelineStats())

    def test_initial_structured_context_is_flat_and_limits_writes_to_target_module(self):
        worker = FunctionTranslationWorker(logger=_NullLogger())
        archive = {
            "raytrace": {"extra": "", "raytrace": ""},
            "vectors": {"extra": "pub struct Vector { pub x: f64 }"},
        }
        prompt_context = SimpleNamespace(
            structured_instruction="Translate the target.",
            structured_units=[
                StructuredUnit(
                    unit_id="F1",
                    owner="raytrace",
                    kind="function",
                    name="raytrace",
                    allow=("add",),
                    code="",
                ),
                StructuredUnit(
                    unit_id="C1",
                    owner="raytrace",
                    kind="c_function",
                    name="raytrace",
                    allow=("read",),
                    code="Colour raytrace(Ray *ray);",
                    language="c",
                ),
                StructuredUnit(
                    unit_id="R1",
                    owner="vectors",
                    kind="Struct",
                    name="Vector",
                    allow=("read",),
                    code="pub struct Vector { pub x: f64 }",
                ),
            ],
        )

        context = worker._build_initial_structured_context(
            prompt_ctx=prompt_context,
            archive=archive,
            source_name="raytrace",
            func_name="raytrace",
            include_files=["raytrace", "vectors"],
            instruction_notes=["Preserve the existing public signature."],
        )

        self.assertEqual(context.mode, "gen")
        self.assertEqual(
            context.writable_sources,
            ("raytrace", "vectors", "Cargo.toml"),
        )
        self.assertEqual(context.known_sources, ("raytrace", "vectors", "Cargo.toml"))
        self.assertEqual(context.target_unit_id, "F1")
        self.assertFalse(context.allow_legacy_response)
        self.assertTrue(context.require_referenced_changes)
        self.assertEqual(context.unit_map()["A1"].owner, "raytrace")
        self.assertEqual(context.unit_map()["A1"].allow, ("add",))
        self.assertTrue(context.unit_map()["F2"].repeatable)
        self.assertEqual(context.unit_map()["F2"].owner, "raytrace")
        self.assertTrue(context.unit_map()["F3"].repeatable)
        self.assertEqual(context.unit_map()["F3"].owner, "vectors")
        self.assertEqual(context.unit_map()["M1"].owner, "vectors")
        self.assertEqual(context.unit_map()["M1"].allow, ("replace", "delete"))
        self.assertEqual(context.unit_map()["A2"].owner, "vectors")
        self.assertEqual(context.unit_map()["P1"].owner, "Cargo.toml")
        self.assertEqual(context.unit_map()["P1"].kind, "cargo_dependencies")
        self.assertEqual(context.unit_map()["P1"].allow, ("add",))
        self.assertEqual(context.unit_map()["P1"].language, "toml")
        self.assertIn("Preserve the existing public signature", context.instruction)
        self.assertIn('F1 must use action="add"', context.instruction)
        self.assertNotIn("]]>", context.instruction)
        self.assertIn("请求字段含义", context.instruction)
        self.assertIn("回答必须以 `<response` 开头", context.instruction)
        self.assertIn('<unit ref="F1" action="ALLOWED_ACTION">', context.instruction)
        self.assertIn('<unit ref="A1" action="add">', context.instruction)
        self.assertIn("A* 仍禁止 extern 块", context.instruction)
        self.assertIn("A* 可以一次加入多个相互依赖的新辅助函数", context.instruction)
        self.assertIn("生成阶段必须先完成目标函数的声明闭包", context.instruction)
        self.assertIn("F* 或 retire 的 signature 不能先引用尚未存在的类型", context.instruction)
        self.assertIn("raw pointer", context.instruction)
        self.assertIn("必须使用 safe Rust", context.instruction)
        self.assertIn("必须返回 handoff", context.instruction)
        self.assertIn("C 指针只表示源语义", context.instruction)
        self.assertIn(
            "Writable refs this request: F1=add/retire, F2=add(repeatable), "
            "F3=add(repeatable), M1=replace/delete, A1=add, A2=add, P1=add",
            context.instruction,
        )
        self.assertIn("P1 是 Cargo.toml", context.instruction)
        self.assertIn("[dependencies]", context.render_request())
        self.assertIn("不要返回未列出的 ref", context.instruction)
        self.assertIn("Exact function names: F1=raytrace", context.instruction)
        self.assertIn("禁止只返回 `v=", context.instruction)
        self.assertNotIn('<unit id="R1" owner="vectors"', context.render_request())
        self.assertIn(
            '<unit id="M1" owner="vectors" kind="Struct" name="Vector"',
            context.render_request(),
        )
        self.assertIn(
            '<unit id="F2" owner="raytrace" kind="function_add" '
            'name="new_helper" label="raytrace::new_helper" allow="add" '
            'repeatable="true">',
            context.render_request(),
        )

    def test_entrypoint_main_function_unit_does_not_allow_retirement(self):
        worker = FunctionTranslationWorker(logger=_NullLogger())
        context = worker._build_initial_structured_context(
            prompt_ctx=SimpleNamespace(
                structured_instruction="Translate the target.",
                structured_units=[],
            ),
            archive={"raytrace": {"extra": ""}},
            source_name="raytrace",
            func_name="main",
            include_files=["raytrace"],
        )

        self.assertEqual(context.unit_map()["F1"].allow, ("add",))
        self.assertIn("program entrypoint and cannot be retired", context.instruction)

    def test_repair_structured_context_opens_only_editable_and_diagnostic_owners(self):
        worker = FunctionTranslationWorker(logger=_NullLogger())
        archive = {
            "raytrace": {
                "extra": "use crate::sphere::Ray;",
                "raytrace": "pub fn raytrace(_: &Ray) {}",
            },
            "sphere": {
                "extra": "pub struct Ray { pub distance: f64 }",
                "collide": "pub fn collide(_: &Ray) {}",
            },
            "vectors": {
                "extra": "pub struct Vector { pub x: f64 }",
            },
        }
        repair_context = ModuleRepairContext(
            items=[
                ModuleRepairItem(
                    handle="M1",
                    source_name="sphere",
                    item_type="Struct",
                    name="Ray",
                    cfg_key="",
                    canonical_hash="hash",
                    code="pub struct Ray { pub distance: f64 }",
                    occurrence=0,
                )
            ],
            default_source_name="raytrace",
        )
        diagnostics = [
            SimpleNamespace(
                code="E0308",
                module="raytrace",
                line=3,
                message="expected sphere::Ray, found triangle::Ray",
                rendered="expected sphere::Ray, found triangle::Ray",
                related_spans=[],
            )
        ]
        prompt_context = SimpleNamespace(
            structured_units=[
                StructuredUnit(
                    unit_id="C1",
                    owner="raytrace",
                    kind="c_function",
                    name="raytrace",
                    allow=("read",),
                    code="void raytrace(void);",
                    language="c",
                )
            ],
            dependency_rust_sources=["vectors"],
        )
        previous_context = StructuredTranslationContext(
            mode="gen",
            revision="R0",
            writable_sources=("raytrace",),
            known_sources=("raytrace", "sphere", "vectors"),
            units=(
                StructuredUnit(
                    unit_id="F1", owner="raytrace", kind="function",
                    name="raytrace", allow=("replace",),
                    code=archive["raytrace"]["raytrace"],
                ),
                StructuredUnit(
                    unit_id="A1", owner="raytrace", kind="module_items",
                    name="new_non_function_items", allow=("add",), code="",
                ),
            ),
        )
        previous_response = """<response v="1" rev="R0">
  <unit ref="F1" action="replace"><![CDATA[pub fn raytrace(_: &DraftRay) {}]]></unit>
  <unit ref="A1" action="add"><![CDATA[pub struct DraftRay { pub ptr: *const i32 }]]></unit>
</response>"""

        context = worker._build_repair_structured_context(
            prompt_ctx=prompt_context,
            archive=archive,
            source_name="raytrace",
            func_name="raytrace",
            include_files=["raytrace", "sphere", "vectors"],
            editable_functions=["raytrace"],
            repair_context=repair_context,
            diagnostics=diagnostics,
            module_to_source={"raytrace": "raytrace"},
            compile_feedback="mismatched Ray types",
            trajectory_context="do not redefine Ray",
            previous_response=previous_response,
            previous_context=previous_context,
        )

        self.assertEqual(context.mode, "repair")
        self.assertEqual(context.writable_sources, ("raytrace", "sphere", "Cargo.toml"))
        self.assertEqual(context.known_sources, ("raytrace", "sphere", "vectors", "Cargo.toml"))
        self.assertEqual(context.target_unit_id, "F1")
        self.assertFalse(context.allow_legacy_response)
        self.assertTrue(context.require_referenced_changes)
        units = context.unit_map()
        self.assertEqual(units["F1"].code, archive["raytrace"]["raytrace"])
        self.assertEqual(units["M1"].owner, "sphere")
        self.assertEqual(units["M1"].allow, ("replace", "delete"))
        self.assertEqual(units["A1"].owner, "raytrace")
        self.assertEqual(units["A2"].owner, "sphere")
        self.assertEqual(units["P1"].owner, "Cargo.toml")
        self.assertEqual(units["P1"].kind, "cargo_dependencies")
        self.assertEqual(units["A1"].allow, ("add",))
        self.assertEqual(units["A2"].allow, ("add",))
        self.assertEqual(units["D1"].kind, "draft_function")
        self.assertIn("DraftRay", units["D1"].code)
        self.assertEqual(units["D2"].kind, "draft_module_items")
        self.assertIn("*const i32", units["D2"].code)
        self.assertEqual(units["D1"].allow, ("read",))
        self.assertIn("M1=replace/delete", context.instruction)
        self.assertIn("A2=add", context.instruction)
        self.assertIn("pub struct Vector", context.render_request())
        self.assertIn('label="sphere::Ray"', context.render_request())

    def test_structured_rejection_log_tags_distinguish_policy_protocol_and_noop(self):
        self.assertEqual(
            FunctionTranslationWorker._structured_rejection_log_tag(
                "LLM 输出违反 safe Rust 约束，包含禁止项: unsafe"
            ),
            "POLICY-REJECT",
        )
        self.assertEqual(
            FunctionTranslationWorker._structured_rejection_log_tag(
                "repair 响应未改变任何函数或模块项"
            ),
            "REPAIR-NOOP",
        )
        self.assertEqual(
            FunctionTranslationWorker._structured_rejection_log_tag(
                "unknown unit ref: M9"
            ),
            "PROTOCOL-REJECT",
        )
        self.assertEqual(
            FunctionTranslationWorker._structured_rejection_log_tag(
                "handoff_to_swe: cross-module contract is unavailable"
            ),
            "LLM-HANDOFF",
        )

    def test_generation_safety_rejection_only_regenerates_generation_stages(self):
        self.assertTrue(
            FunctionTranslationWorker._generation_response_requires_regen(
                "initial",
                "POLICY-REJECT",
            )
        )
        self.assertTrue(
            FunctionTranslationWorker._generation_response_requires_regen(
                "regen",
                "POLICY-REJECT",
            )
        )
        self.assertFalse(
            FunctionTranslationWorker._generation_response_requires_regen(
                "fix",
                "POLICY-REJECT",
            )
        )
        self.assertFalse(
            FunctionTranslationWorker._generation_response_requires_regen(
                "fix",
                "LLM-HANDOFF",
            )
        )

    def test_generation_safety_rejection_is_never_reapplied_without_policy(self):
        source = inspect.getsource(FunctionTranslationWorker.process_func)

        self.assertNotIn("GEN-SAFETY-BYPASS", source)
        self.assertNotIn("enforce_forbidden_tokens=False", source)
        self.assertFalse(
            FunctionTranslationWorker._generation_response_requires_regen(
                "initial",
                "LLM-HANDOFF",
            )
        )

    def test_trajectory_uses_structured_rust_code_without_xml_wrapper(self):
        worker = FunctionTranslationWorker(logger=_NullLogger())
        context = worker._build_initial_structured_context(
            prompt_ctx=SimpleNamespace(
                structured_instruction="Translate.",
                structured_units=[],
            ),
            archive={"calculator": {"extra": ""}},
            source_name="calculator",
            func_name="calculate",
            include_files=["calculator"],
        )
        response = f'''<response v="1" rev="{context.revision}">
<unit ref="F1" action="add"><![CDATA[pub fn calculate() -> i32 {{ 42 }}]]></unit>
</response>'''

        code = worker._structured_code_for_trajectory(response, context)

        self.assertEqual(code, "pub fn calculate() -> i32 { 42 }")
        self.assertNotIn("<unit", code)

    def test_structured_context_uses_raw_identifier_for_keyword_function(self):
        worker = FunctionTranslationWorker(logger=_NullLogger())
        context = worker._build_initial_structured_context(
            prompt_ctx=SimpleNamespace(
                structured_instruction="Translate.",
                structured_units=[],
            ),
            archive={"hashmap": {"extra": ""}},
            source_name="hashmap",
            func_name="match",
            include_files=["hashmap"],
        )

        target = context.unit_map()["F1"]
        self.assertEqual(target.name, "r#match")
        self.assertEqual(target.storage_key, "match")
        self.assertIn("r#match", context.instruction)

    def test_protocol_rejection_requests_cc_mini_without_verify_result(self):
        state = _make_state()
        state.last_verify_result = None
        state.protocol_rejection_retries = 2

        should_fallback = FunctionTranslationWorker._should_request_protocol_fallback(
            enabled=True,
            rejection_tag="PROTOCOL-REJECT",
            rejection_retries=state.protocol_rejection_retries,
            retry_limit=2,
        )

        self.assertTrue(should_fallback)
        self.assertFalse(
            FunctionTranslationWorker._should_request_protocol_fallback(
                enabled=True,
                rejection_tag="POLICY-REJECT",
                rejection_retries=2,
                retry_limit=2,
            )
        )

    def test_failed_destructive_ast_change_rolls_back_to_attempt_base(self):
        state = _make_state()
        attempt_base = {
            "sphere": {
                "extra": "pub struct Ray;",
                "collide": "pub fn collide(_: &Ray) {}",
            }
        }
        first_candidate = {
            "sphere": {
                "extra": "pub struct Ray;\npub trait Hit { fn distance(&self); }",
                "collide": "pub fn collide(_: &Ray) {}",
            }
        }
        regressed_candidate = {
            "sphere": {
                "extra": "",
                "collide": "pub fn collide(_: &Ray) {}",
            }
        }

        first_rolled_back = state.record_failed_candidate(
            first_candidate,
            error_count=4,
            has_new_destructive_ast_operation=False,
            attempt_base_archive=attempt_base,
        )
        regressed_rolled_back = state.record_failed_candidate(
            regressed_candidate,
            error_count=3,
            has_new_destructive_ast_operation=True,
            attempt_base_archive=first_candidate,
        )

        self.assertFalse(first_rolled_back)
        self.assertTrue(regressed_rolled_back)
        self.assertEqual(state.best_error_count, 3)
        self.assertEqual(state.working_archive, first_candidate)

    def test_unique_checkpoint_function_alias_is_migrated_to_scheduler_key(self):
        bucket = {
            "extra": "pub struct Object;",
            "load3ds": "pub fn load3ds() -> bool { true }",
        }

        migrated_from = FunctionTranslationWorker._migrate_unique_checkpoint_alias(
            bucket,
            "Load3DS",
        )

        self.assertEqual(migrated_from, "load3ds")
        self.assertNotIn("load3ds", bucket)
        self.assertEqual(bucket["Load3DS"], "pub fn load3ds() -> bool { true }")

    def test_checkpoint_alias_preserves_distinct_trailing_underscore_symbol(self):
        bucket = {
            "lfs_file_tell_": (
                "pub fn lfs_file_tell_(_lfs: &Lfs, file: &LfsFile) -> i32 {\n"
                "    file.pos\n"
                "}\n"
            ),
        }

        migrated_from = FunctionTranslationWorker._migrate_unique_checkpoint_alias(
            bucket,
            "lfs_file_tell",
            known_function_names={"lfs_file_tell", "lfs_file_tell_"},
        )

        self.assertEqual(migrated_from, "")
        self.assertNotIn("lfs_file_tell", bucket)
        self.assertIn("lfs_file_tell_", bucket)

    def test_checkpoint_alias_does_not_remove_internal_underscores(self):
        bucket = {
            "foobar": "pub fn foobar() -> bool { true }",
        }

        migrated_from = FunctionTranslationWorker._migrate_unique_checkpoint_alias(
            bucket,
            "foo_bar",
        )

        self.assertEqual(migrated_from, "")
        self.assertEqual(set(bucket), {"foobar"})

    def test_alias_guard_uses_complete_source_symbol_table(self):
        worker = FunctionTranslationWorker(logger=_NullLogger())
        worker.data_manager = SimpleNamespace(
            source_names=["lfs"],
            data=[
                {
                    "extra": "",
                    "lfs_file_tell": "public C body",
                    "lfs_file_tell_": "internal C body",
                }
            ],
        )
        worker.funcs_childs = {
            "test-lfs": {
                make_function_ref("lfs", "lfs_file_tell"): [],
            }
        }

        names = worker._scheduled_source_function_names("test-lfs", "lfs")

        self.assertEqual(
            names,
            {"lfs_file_tell", "lfs_file_tell_"},
        )

    def test_commit_accepted_translation_persists_included_runtime_repairs(self):
        runtime_runner = _RuntimeTestRunner(
            RuntimeTestResult(
                ok=True,
                message="runtime ok",
                archive={
                    "src_a": {"foo": "pub fn foo() { runtime_fix(); }\n"},
                    "src_b": {"bar": "pub fn bar() {}\n"},
                    "src_c": {"baz": "pub fn baz() {}\n"},
                },
            )
        )
        failure_builder = _FailureRecordBuilder()
        worker = FunctionTranslationWorker(
            runtime_test_runner=runtime_runner,
            failure_record_builder=failure_builder,
            logger=_NullLogger(),
        )
        results = {"src_a": {"foo": "old"}}
        errors = {
            "src_a": {"foo": "previous failure"},
            "src_b": {
                "bar": "stale runtime failure repaired by the runtime archive",
                "other": "keep me",
            },
        }
        retry_counts = {}
        state = _make_state(results=results, errors=errors, retry_counts=retry_counts)

        ok = worker.commit_accepted_translation(
            state=state,
            accepted_archive={
                "src_a": {"foo": "pub fn foo() {}\n"},
                "src_b": {"bar": "pub fn bar() {}\n"},
                "src_c": {"baz": "pub fn baz() {}\n"},
            },
            success_log_label="PASS-LABEL",
            runtime_failure_log_label="FAIL-LABEL",
        )

        self.assertTrue(ok)
        self.assertEqual(results["src_a"]["foo"], "pub fn foo() { runtime_fix(); }\n")
        self.assertEqual(results["src_b"]["bar"], "pub fn bar() {}\n")
        self.assertNotIn("src_c", results)
        self.assertEqual(errors, {"src_b": {"other": "keep me"}})
        self.assertEqual(retry_counts, {"src_a": {"foo": 4}})
        self.assertEqual(current_pipeline_stats().total_error_count, 0)

    def test_commit_rejects_compile_clean_archive_missing_scheduled_function(self):
        runtime_runner = _RuntimeTestRunner(
            RuntimeTestResult(ok=True, message="runtime ok", archive=None)
        )
        worker = FunctionTranslationWorker(
            runtime_test_runner=runtime_runner,
            failure_record_builder=_FailureRecordBuilder(),
            logger=_NullLogger(),
        )
        results = {"src_a": {"old": "pub fn old() {}\n"}}
        errors = {"src_a": {"foo": "previous failure"}}
        runtime_status = {}
        state = _make_state(
            results=results,
            errors=errors,
            runtime_status=runtime_status,
        )

        ok = worker.commit_accepted_translation(
            state=state,
            accepted_archive={"src_a": {"other": "pub fn other() {}\n"}},
            success_log_label="PASS-LABEL",
            runtime_failure_log_label="FAIL-LABEL",
        )

        self.assertFalse(ok)
        self.assertEqual(runtime_runner.requests, [])
        self.assertEqual(results, {"src_a": {"old": "pub fn old() {}\n"}})
        self.assertIn("缺少本轮目标函数", errors["src_a"]["foo"])
        self.assertEqual(
            runtime_status["src_a"]["foo"]["status"],
            "acceptance_contract_failed",
        )

    def test_commit_rejects_runtime_repair_that_deletes_scheduled_function(self):
        runtime_runner = _RuntimeTestRunner(
            RuntimeTestResult(
                ok=True,
                message="runtime ok",
                archive={"src_a": {"other": "pub fn other() {}\n"}},
            )
        )
        worker = FunctionTranslationWorker(
            runtime_test_runner=runtime_runner,
            failure_record_builder=_FailureRecordBuilder(),
            logger=_NullLogger(),
        )
        results = {"src_a": {"old": "pub fn old() {}\n"}}
        errors = {}
        state = _make_state(results=results, errors=errors)

        ok = worker.commit_accepted_translation(
            state=state,
            accepted_archive={"src_a": {"foo": "pub fn foo() {}\n"}},
            success_log_label="PASS-LABEL",
            runtime_failure_log_label="FAIL-LABEL",
        )

        self.assertFalse(ok)
        self.assertEqual(results, {"src_a": {"old": "pub fn old() {}\n"}})
        self.assertIn("runtime archive", errors["src_a"]["foo"])

    def test_archive_target_invariant_supports_rust_raw_identifiers(self):
        self.assertTrue(
            FunctionTranslationWorker._archive_defines_scheduled_function(
                {"hashmap": {"match": "pub fn r#match() {}\n"}},
                "hashmap",
                "match",
            )
        )
        self.assertFalse(
            FunctionTranslationWorker._archive_defines_scheduled_function(
                {"parse": {"new_initializer": "pub fn other() {}\n"}},
                "parse",
                "new_initializer",
            )
        )

    def test_process_func_clears_stale_error_when_valid_checkpoint_exists(self):
        worker = FunctionTranslationWorker(
            runtime_test_runner=_RuntimeTestRunner(RuntimeTestResult(ok=True, message="unused")),
            failure_record_builder=_FailureRecordBuilder(),
            logger=_NullLogger(),
        )
        worker.funcs_childs = {"tests/foo_test": {"foo": []}}
        worker.data_manager = _ProcessDataManager()
        worker.source_names = ["src_a"]
        worker.excluded_function_names = set()
        worker.excluded_sources = set()
        worker.skip_failed_functions = False
        worker.hard_reject_c_pointers = False
        worker._is_test_source = lambda source_name: str(source_name).startswith("tests/")
        worker._is_excluded_source_name = lambda source_name: False
        worker._is_cycle_placeholder_function = lambda code: False
        worker._find_forbidden_c_pointer_tokens = lambda code: []
        worker._collect_unfinished_direct_callees = lambda **kwargs: []
        worker._build_initial_prompt_context = lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("valid checkpoint should skip prompt build")
        )
        results = {"src_a": {"foo": "pub fn foo() -> i32 { 0 }\n"}}
        errors = {"src_a": {"foo": "stale failure"}}

        worker.process_func(
            test_source_name="tests/foo_test",
            func_name="foo",
            depth=0,
            results=results,
            all_error_funcs_content=errors,
            once_retry_count_dict={},
        )

        self.assertEqual(errors, {})

    def test_process_func_does_not_skip_distinct_trailing_underscore_symbol(self):
        worker = FunctionTranslationWorker(
            runtime_test_runner=_RuntimeTestRunner(RuntimeTestResult(ok=True, message="unused")),
            failure_record_builder=_FailureRecordBuilder(),
            logger=_NullLogger(),
        )
        public_ref = make_function_ref("src_a", "lfs_file_tell")
        internal_ref = make_function_ref("src_a", "lfs_file_tell_")
        worker.funcs_childs = {
            "tests/foo_test": {
                public_ref: [],
                internal_ref: [],
            }
        }
        worker.data_manager = _ProcessDataManager()
        worker.source_names = ["src_a"]
        worker.excluded_function_names = set()
        worker.excluded_sources = set()
        worker.skip_failed_functions = False
        worker.hard_reject_c_pointers = False
        worker._is_test_source = lambda source_name: str(source_name).startswith("tests/")
        worker._is_excluded_source_name = lambda source_name: False
        worker._is_cycle_placeholder_function = lambda code: False
        worker._find_forbidden_c_pointer_tokens = lambda code: []
        worker._collect_unfinished_direct_callees = lambda **kwargs: []
        worker._build_initial_prompt_context = lambda *args, **kwargs: None
        results = {
            "src_a": {
                "lfs_file_tell_": "pub fn lfs_file_tell_() -> i32 { 0 }\n",
            }
        }
        errors = {}

        worker.process_func(
            test_source_name="tests/foo_test",
            func_name=public_ref,
            depth=0,
            results=results,
            all_error_funcs_content=errors,
            once_retry_count_dict={},
        )

        self.assertEqual(
            set(results["src_a"]),
            {"lfs_file_tell_"},
        )
        self.assertIn("lfs_file_tell", errors["src_a"])

    def test_commit_accepted_translation_quarantines_runtime_failure_without_polluting_results(self):
        runtime_runner = _RuntimeTestRunner(RuntimeTestResult(ok=False, message="cargo test failed", archive=None))
        failure_builder = _FailureRecordBuilder()
        worker = FunctionTranslationWorker(
            runtime_test_runner=runtime_runner,
            failure_record_builder=failure_builder,
            logger=_NullLogger(),
        )
        results = {"src_a": {"old": "pub fn old() {}\n"}}
        errors = {}
        retry_counts = {}
        pending = {}
        runtime_status = {}
        state = _make_state(
            results=results,
            errors=errors,
            retry_counts=retry_counts,
            pending=pending,
            runtime_status=runtime_status,
        )

        ok = worker.commit_accepted_translation(
            state=state,
            accepted_archive={"src_a": {"foo": "pub fn foo() {}\n"}},
            success_log_label="PASS-LABEL",
            runtime_failure_log_label="FAIL-LABEL",
            swe_feedback="fallback note",
        )

        self.assertFalse(ok)
        self.assertEqual(results, {"src_a": {"old": "pub fn old() {}\n"}})
        self.assertEqual(runtime_runner.requests[0].archive["src_a"]["foo"], "pub fn foo() {}\n")
        self.assertEqual(pending, {"src_a": {"foo": "pub fn foo() {}\n"}})
        self.assertEqual(
            runtime_status,
            {
                "src_a": {
                    "foo": {
                        "status": "runtime_failed",
                        "test_source": "tests/foo_test",
                        "message": "cargo test failed",
                    }
                }
            },
        )
        self.assertEqual(retry_counts, {"src_a": {"foo": 4}})
        self.assertEqual(current_pipeline_stats().total_error_count, 1)
        self.assertEqual(
            errors,
            {
                "src_a": {
                    "foo": (
                        "summary=cargo check 通过，但 cargo test 未通过; "
                        "detail=cargo test failed; swe=fallback note; "
                        "template=pub fn foo() {}\n"
                    )
                }
            },
        )

    def test_commit_accepted_translation_rejects_roundtrip_compile_failure(self):
        runtime_runner = _RuntimeTestRunner(RuntimeTestResult(ok=True, message="runtime ok", archive=None))
        worker = FunctionTranslationWorker(
            runtime_test_runner=runtime_runner,
            failure_record_builder=_FailureRecordBuilder(),
            logger=_NullLogger(),
        )
        verify_calls = []

        def fake_verify(**kwargs):
            verify_calls.append(kwargs)
            return _VerifyResult(False, "missing import after rebuild"), 1, "primary", kwargs["include_files"]

        worker._verify_archive_with_strategy = fake_verify
        results = {"src_a": {"old": "pub fn old() {}\n"}}
        errors = {}
        pending = {}
        runtime_status = {}
        state = _make_state(
            results=results,
            errors=errors,
            pending=pending,
            runtime_status=runtime_status,
        )

        ok = worker.commit_accepted_translation(
            state=state,
            accepted_archive={"src_a": {"foo": "pub fn foo() {}\n"}},
            success_log_label="PASS-LABEL",
            runtime_failure_log_label="FAIL-LABEL",
        )

        self.assertFalse(ok)
        self.assertEqual(len(verify_calls), 1)
        self.assertEqual(results, {"src_a": {"old": "pub fn old() {}\n"}})
        self.assertEqual(pending, {"src_a": {"foo": "pub fn foo() {}\n"}})
        self.assertEqual(runtime_status["src_a"]["foo"]["status"], "roundtrip_compile_failed")
        self.assertIn("round-trip cargo check failed", errors["src_a"]["foo"])
        stats = current_pipeline_stats()
        self.assertEqual(stats.roundtrip_verify_failure_count, 1)
        self.assertEqual(stats.total_error_count, 1)

    def test_roundtrip_verifies_and_commits_the_same_candidate_manifest(self):
        runtime_runner = _RuntimeTestRunner(
            RuntimeTestResult(ok=True, message="runtime ok", archive=None)
        )
        candidate_manifest = {"dependencies": {"fastrand": "2"}}
        verify_manifests = []
        commit_manifests = []

        def resolve_manifest(archive):
            return candidate_manifest

        def commit_module_revision(
            archive,
            *,
            include_files,
            origin,
            manifest_sections,
            allowed_function_replacements,
        ):
            commit_manifests.append(manifest_sections)
            return _ModuleCommitResult(True, "committed")

        worker = FunctionTranslationWorker(
            runtime_test_runner=runtime_runner,
            failure_record_builder=_FailureRecordBuilder(),
            module_revision_committer=commit_module_revision,
            manifest_sections_resolver=resolve_manifest,
            logger=_NullLogger(),
        )

        def fake_verify(**kwargs):
            verify_manifests.append(kwargs.get("manifest_sections"))
            return _VerifyResult(True, "ok"), 1, "primary", kwargs["include_files"]

        worker._verify_archive_with_strategy = fake_verify
        results = {}
        state = _make_state(results=results)

        ok = worker.commit_accepted_translation(
            state=state,
            accepted_archive={"src_a": {"foo": "pub fn foo() {}\n"}},
            success_log_label="PASS-LABEL",
            runtime_failure_log_label="FAIL-LABEL",
        )

        self.assertTrue(ok)
        self.assertEqual(verify_manifests, [candidate_manifest])
        self.assertEqual(commit_manifests, [candidate_manifest])
        self.assertEqual(results["src_a"]["foo"], "pub fn foo() {}\n")

    def test_roundtrip_repair_verifies_and_commits_repaired_manifest(self):
        initial_manifest = {"dev-dependencies": {}}
        repaired_manifest = {"dev-dependencies": {"serial_test": "2.0"}}
        runtime_runner = _RuntimeTestRunner(
            RuntimeTestResult(ok=True, message="runtime ok", archive=None)
        )
        repaired_archive = {"src_a": {"foo": "pub fn foo() {}\n"}}
        repair_runner = _RoundtripRepairRunner(
            [
                RoundtripRepairResult(
                    ok=True,
                    archive=repaired_archive,
                    manifest_sections=repaired_manifest,
                    message="manifest fixed",
                )
            ]
        )
        verify_manifests = []
        commit_manifests = []

        def commit_module_revision(archive, **kwargs):
            commit_manifests.append(kwargs.get("manifest_sections"))
            return _ModuleCommitResult(True, "committed")

        worker = FunctionTranslationWorker(
            runtime_test_runner=runtime_runner,
            roundtrip_repair_runner=repair_runner,
            failure_record_builder=_FailureRecordBuilder(),
            module_revision_committer=commit_module_revision,
            manifest_sections_resolver=lambda archive: initial_manifest,
            logger=_NullLogger(),
        )

        def fake_verify(**kwargs):
            verify_manifests.append(kwargs.get("manifest_sections"))
            success = kwargs.get("manifest_sections") == repaired_manifest
            return _VerifyResult(success, "missing serial_test"), 1, "primary", kwargs["include_files"]

        worker._verify_archive_with_strategy = fake_verify
        state = _make_state(results={})

        ok = worker.commit_accepted_translation(
            state=state,
            accepted_archive={"src_a": {"foo": "pub fn foo() {}\n"}},
            success_log_label="PASS-LABEL",
            runtime_failure_log_label="FAIL-LABEL",
        )

        self.assertTrue(ok)
        self.assertEqual(verify_manifests, [initial_manifest, repaired_manifest])
        self.assertEqual(repair_runner.requests[0].manifest_sections, initial_manifest)
        self.assertEqual(commit_manifests, [repaired_manifest])

    def test_runtime_repair_manifest_flows_to_roundtrip_and_commit(self):
        initial_manifest = {"dependencies": {}}
        runtime_manifest = {"dev-dependencies": {"serial_test": "2.0"}}
        runtime_archive = {"src_a": {"foo": "pub fn foo() { runtime_fixed(); }\n"}}
        runtime_runner = _RuntimeTestRunner(
            RuntimeTestResult(
                ok=True,
                message="runtime repaired",
                archive=runtime_archive,
                manifest_sections=runtime_manifest,
            )
        )
        verify_manifests = []
        commit_manifests = []

        def commit_module_revision(archive, **kwargs):
            commit_manifests.append(kwargs.get("manifest_sections"))
            return _ModuleCommitResult(True, "committed")

        worker = FunctionTranslationWorker(
            runtime_test_runner=runtime_runner,
            failure_record_builder=_FailureRecordBuilder(),
            module_revision_committer=commit_module_revision,
            manifest_sections_resolver=lambda archive: initial_manifest,
            logger=_NullLogger(),
        )

        def fake_verify(**kwargs):
            verify_manifests.append(kwargs.get("manifest_sections"))
            return _VerifyResult(True, "ok"), 1, "primary", kwargs["include_files"]

        worker._verify_archive_with_strategy = fake_verify
        state = _make_state(results={})

        ok = worker.commit_accepted_translation(
            state=state,
            accepted_archive={"src_a": {"foo": "pub fn foo() {}\n"}},
            success_log_label="PASS-LABEL",
            runtime_failure_log_label="FAIL-LABEL",
        )

        self.assertTrue(ok)
        self.assertEqual(verify_manifests, [runtime_manifest])
        self.assertEqual(commit_manifests, [runtime_manifest])
        self.assertEqual(state.results["src_a"]["foo"], runtime_archive["src_a"]["foo"])

    def test_manifest_only_candidate_is_revision_progress(self):
        archive = {"src_a": {"foo": "pub fn foo() {}\n"}}

        changed = FunctionTranslationWorker._candidate_revision_changed(
            before_archive=archive,
            after_archive=archive,
            before_manifest={"dev-dependencies": {}},
            after_manifest={"dev-dependencies": {"serial_test": "2.0"}},
        )

        self.assertTrue(changed)

    def test_commit_accepted_translation_is_atomic_with_module_revision(self):
        runtime_runner = _RuntimeTestRunner(RuntimeTestResult(ok=True, message="runtime ok", archive=None))
        commit_calls = []
        discarded_manifests = []
        discarded_modules = []

        def reject_module_revision(
            archive,
            *,
            include_files,
            origin,
            allowed_function_replacements,
        ):
            commit_calls.append(
                (archive, include_files, origin, allowed_function_replacements)
            )
            return _ModuleCommitResult(False, "accepted AST differs after backfill: src_a")

        worker = FunctionTranslationWorker(
            runtime_test_runner=runtime_runner,
            failure_record_builder=_FailureRecordBuilder(),
            module_revision_committer=reject_module_revision,
            logger=_NullLogger(),
        )
        worker._discard_candidate_manifest_sections = discarded_manifests.append
        worker._discard_candidate_module_sources = discarded_modules.append
        worker._verify_archive_with_strategy = lambda **kwargs: (
            _VerifyResult(True, "ok"),
            1,
            "primary",
            kwargs["include_files"],
        )
        results = {"src_a": {"old": "pub fn old() {}\n"}}
        errors = {}
        runtime_status = {}
        pending = {}
        state = _make_state(
            results=results,
            errors=errors,
            runtime_status=runtime_status,
            pending=pending,
        )
        accepted_archive = {"src_a": {"foo": "pub fn foo() {}\n"}}

        ok = worker.commit_accepted_translation(
            state=state,
            accepted_archive=accepted_archive,
            success_log_label="PASS-LABEL",
            runtime_failure_log_label="FAIL-LABEL",
        )

        self.assertFalse(ok)
        self.assertEqual(results, {"src_a": {"old": "pub fn old() {}\n"}})
        self.assertEqual(pending, {})
        self.assertIn(accepted_archive, discarded_manifests)
        self.assertIn(accepted_archive, discarded_modules)
        self.assertEqual(len(commit_calls), 1)
        self.assertEqual(commit_calls[0][3], {"src_a": 1})
        self.assertEqual(runtime_status["src_a"]["foo"]["status"], "module_commit_failed")
        self.assertIn("accepted AST differs", errors["src_a"]["foo"])

    def test_commit_accepted_translation_repairs_roundtrip_backfill_immediately(self):
        runtime_runner = _RuntimeTestRunner(RuntimeTestResult(ok=True, message="runtime ok", archive=None))
        repaired_archive = {
            "src_a": {"foo": "pub fn foo() { repaired(); }\n"},
            "src_b": {"bar": "pub fn bar() {}\n"},
        }
        repair_runner = _RoundtripRepairRunner(
            [
                RoundtripRepairResult(
                    ok=True,
                    archive=repaired_archive,
                    message="backfill fixed",
                )
            ]
        )
        worker = FunctionTranslationWorker(
            runtime_test_runner=runtime_runner,
            failure_record_builder=_FailureRecordBuilder(),
            roundtrip_repair_runner=repair_runner,
            logger=_NullLogger(),
        )
        verify_calls = []

        def fake_verify(**kwargs):
            verify_calls.append(kwargs)
            if len(verify_calls) == 1:
                return _VerifyResult(False, "missing import after rebuild"), 1, "primary", kwargs["include_files"]
            return _VerifyResult(True, "ok"), 1, "primary", kwargs["include_files"]

        worker._verify_archive_with_strategy = fake_verify
        results = {"src_a": {"old": "pub fn old() {}\n"}}
        errors = {"src_a": {"foo": "stale failure"}}
        repair_records = {}
        state = _make_state(
            results=results,
            errors=errors,
            repair_records=repair_records,
        )

        ok = worker.commit_accepted_translation(
            state=state,
            accepted_archive={
                "src_a": {"foo": "pub fn foo() {}\n"},
                "src_b": {"bar": "pub fn bar() {}\n"},
            },
            success_log_label="PASS-LABEL",
            runtime_failure_log_label="FAIL-LABEL",
        )

        self.assertTrue(ok)
        self.assertEqual(len(verify_calls), 2)
        self.assertEqual(len(repair_runner.requests), 1)
        self.assertEqual(repair_runner.requests[0].message, "round-trip cargo check failed: missing import after rebuild")
        self.assertEqual(repair_runner.requests[0].attempt, 1)
        self.assertEqual(results["src_a"]["foo"], "pub fn foo() { repaired(); }\n")
        self.assertEqual(results["src_b"]["bar"], "pub fn bar() {}\n")
        self.assertEqual(errors, {})
        self.assertEqual(
            repair_records["src_a"][0]["trigger"],
            "roundtrip_backfill_repair",
        )
        stats = current_pipeline_stats()
        self.assertEqual(stats.roundtrip_verify_failure_count, 1)
        self.assertEqual(stats.roundtrip_verify_success_count, 1)
        self.assertEqual(stats.total_error_count, 0)

    def test_commit_accepted_translation_limits_roundtrip_backfill_repair_to_two_attempts(self):
        runtime_runner = _RuntimeTestRunner(RuntimeTestResult(ok=True, message="runtime ok", archive=None))
        repair_runner = _RoundtripRepairRunner(
            [
                RoundtripRepairResult(
                    ok=True,
                    archive={"src_a": {"foo": "pub fn foo() { repair_one(); }\n"}},
                    message="repair one",
                ),
                RoundtripRepairResult(
                    ok=True,
                    archive={"src_a": {"foo": "pub fn foo() { repair_two(); }\n"}},
                    message="repair two",
                ),
                RoundtripRepairResult(
                    ok=True,
                    archive={"src_a": {"foo": "pub fn foo() { repair_three(); }\n"}},
                    message="repair three",
                ),
            ]
        )
        worker = FunctionTranslationWorker(
            runtime_test_runner=runtime_runner,
            failure_record_builder=_FailureRecordBuilder(),
            roundtrip_repair_runner=repair_runner,
            logger=_NullLogger(),
        )
        verify_calls = []

        def fake_verify(**kwargs):
            verify_calls.append(kwargs)
            return _VerifyResult(False, f"still broken {len(verify_calls)}"), 1, "primary", kwargs["include_files"]

        worker._verify_archive_with_strategy = fake_verify
        results = {"src_a": {"old": "pub fn old() {}\n"}}
        errors = {}
        runtime_status = {}
        state = _make_state(
            results=results,
            errors=errors,
            runtime_status=runtime_status,
        )

        ok = worker.commit_accepted_translation(
            state=state,
            accepted_archive={"src_a": {"foo": "pub fn foo() {}\n"}},
            success_log_label="PASS-LABEL",
            runtime_failure_log_label="FAIL-LABEL",
        )

        self.assertFalse(ok)
        self.assertEqual(len(repair_runner.requests), 2)
        self.assertEqual([req.attempt for req in repair_runner.requests], [1, 2])
        self.assertEqual(len(verify_calls), 3)
        self.assertEqual(results, {"src_a": {"old": "pub fn old() {}\n"}})
        self.assertEqual(runtime_status["src_a"]["foo"]["status"], "roundtrip_compile_failed")
        self.assertIn("still broken 3", errors["src_a"]["foo"])
        stats = current_pipeline_stats()
        self.assertEqual(stats.roundtrip_verify_failure_count, 3)
        self.assertEqual(stats.total_error_count, 1)

    def test_commit_accepted_translation_records_source_complete_runtime_deferred(self):
        runtime_runner = _RuntimeTestRunner(
            RuntimeTestResult(
                ok=True,
                message="runtime test check deferred to source completion",
                archive=None,
            )
        )
        worker = FunctionTranslationWorker(
            runtime_test_runner=runtime_runner,
            failure_record_builder=_FailureRecordBuilder(),
            logger=_NullLogger(),
        )
        results = {}
        errors = {}
        pending = {}
        runtime_status = {}
        source_runtime_status = {}
        state = _make_state(
            results=results,
            errors=errors,
            pending=pending,
            runtime_status=runtime_status,
            source_runtime_status=source_runtime_status,
        )

        ok = worker.commit_accepted_translation(
            state=state,
            accepted_archive={"src_a": {"foo": "pub fn foo() {}\n"}},
            success_log_label="PASS-LABEL",
            runtime_failure_log_label="FAIL-LABEL",
        )

        self.assertTrue(ok)
        self.assertEqual(results, {"src_a": {"foo": "pub fn foo() {}\n"}})
        self.assertEqual(pending, {})
        self.assertEqual(
            runtime_status["src_a"]["foo"]["status"],
            "runtime_deferred_source_complete",
        )
        self.assertEqual(
            source_runtime_status["src_a"]["status"],
            "runtime_deferred_source_complete",
        )

    def test_record_final_failure_writes_checkpoint_error_from_run_state(self):
        worker = FunctionTranslationWorker(
            runtime_test_runner=_RuntimeTestRunner(RuntimeTestResult(ok=True, message="unused")),
            failure_record_builder=_FailureRecordBuilder(),
            logger=_NullLogger(),
        )
        errors = {}
        state = _make_state(results={}, errors=errors, retry_counts={})

        worker.record_final_failure(state)

        self.assertEqual(current_pipeline_stats().total_error_count, 1)
        self.assertEqual(
            errors,
            {
                "src_a": {
                    "foo": (
                        "summary=cannot find value `bar`; "
                        "detail=error[E0425]: cannot find value `bar`; "
                        "swe=cc-mini unavailable; "
                        "template=pub fn foo() { todo!() }\n"
                    )
                }
            },
        )

    def test_context_limit_error_comment_uses_prompt_length_and_configured_limit(self):
        worker = FunctionTranslationWorker(logger=_NullLogger())
        worker.max_prompt_chars = 12

        comment = worker._context_limit_error_comment(
            stage="fix",
            prompt="x" * 15,
        )

        self.assertIn("// 上下文长度超过限制", comment)
        self.assertIn("stage=fix", comment)
        self.assertIn("prompt_chars=15", comment)
        self.assertIn("max_prompt_chars=12", comment)
        self.assertIn("over_by_chars=3", comment)
        self.assertIn("[Params] max_prompt_chars", comment)

    def test_function_run_state_tracks_verify_feedback_and_stop_reason(self):
        state = _make_state()

        state.add_verify_invocations(2)
        state.record_verify_feedback(
            summary_feedback="cannot find value",
            detailed_feedback="error[E0425]",
            diagnostic_codes={"E0425"},
            verify_result=object(),
            verify_scope=["src_a"],
        )
        state.request_stop("early_fallback", feedback="handoff to cc-mini")
        state.record_swe_note("first", max_notes=2)
        state.record_swe_note("second", max_notes=2)
        state.record_swe_note("third", max_notes=2)

        self.assertEqual(state.verify_invocations, 4)
        self.assertEqual(state.last_feedback, "handoff to cc-mini")
        self.assertEqual(state.last_detailed_compile_feedback, "error[E0425]")
        self.assertEqual(state.last_diagnostic_codes, {"E0425"})
        self.assertEqual(state.last_verify_scope, ["src_a"])
        self.assertTrue(state.forced_stop)
        self.assertEqual(state.forced_stop_reason, "early_fallback")
        self.assertEqual(state.swe_regen_notes, ["second", "third"])

    def test_final_commit_failure_is_prepared_for_regeneration(self):
        worker = FunctionTranslationWorker(logger=_NullLogger())
        worker.swe_regen_assist_max_notes = 2
        state = _make_state(
            runtime_status={
                "src_a": {
                    "foo": {
                        "status": "module_commit_failed",
                        "message": "implicit AST function deletion: src_a::helper_",
                    }
                }
            }
        )
        state.last_verify_result = object()

        feedback = worker._prepare_commit_failure_for_regeneration(
            state,
            fallback_message="CC-MINI cargo check passed",
        )

        self.assertIn("implicit AST function deletion", feedback)
        self.assertEqual(state.last_feedback, feedback)
        self.assertEqual(
            state.last_detailed_compile_feedback,
            "implicit AST function deletion: src_a::helper_",
        )
        self.assertEqual(state.last_diagnostic_codes, {"FINAL_COMMIT"})
        self.assertIsNone(state.last_verify_result)
        self.assertIn("CC-MINI cargo check passed", state.last_swe_feedback)
        self.assertTrue(
            any(feedback in note for note in state.swe_regen_notes),
            state.swe_regen_notes,
        )


if __name__ == "__main__":
    unittest.main()
