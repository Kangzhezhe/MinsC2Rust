import configparser
import json
from pathlib import Path
import shlex

from src.benchmarking.tractor.corpus import discover_cases
from src.benchmarking.tractor.prepare import materialize_compile_variants, prepare_case


def test_repository_tractor_config_inherits_operational_model_config() -> None:
    tractor_config = Path(__file__).resolve().parents[3] / "configs" / "tractor.ini"
    config = configparser.ConfigParser()
    config.read(tractor_config, encoding="utf-8")

    assert config["Config"]["inherits"] == "config.ini"


def _write_base_config(path: Path) -> None:
    path.write_text(
        """
[Paths]
func_result_dir = /unused/func_result
src_dir = /unused/src
test_dir = /unused/tests
tmp_dir = /unused/tmp
output_dir = /unused/output
output_project_name = test_project
compile_commands_path = /unused/compile_commands.json

[Settings]
model = openai
enable_english_prompt = false
enable_multi_models = false

[LLM_API_Keys]
openai_url = env:OPENAI_API_BASE
openai_api_key = env:OPENAI_API_KEY
openai_model = env:OPENAI_MODEL_NAME

[Params]
max_retries = 1

[ExcludeFiles]
files =
""".strip()
        + "\n",
        encoding="utf-8",
    )


def test_prepare_public_case_exposes_tests_without_adding_them_to_c_sources(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    case_root = corpus / "Public-Tests" / "B01_synthetic" / "001_hello"
    source = case_root / "test_case" / "src"
    runner = case_root / "runner" / "src"
    source.mkdir(parents=True)
    runner.mkdir(parents=True)
    (case_root / "test_vectors").mkdir()
    (case_root / "test_vectors" / "one.json").write_text("{}\n")
    (runner / "main.rs").write_text("fn main() {}\n")
    (source / "main.c").write_text("int main(void) { return 0; }\n")
    (case_root / "test_case" / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(driver C)\n"
        "add_executable(driver src/main.c)\n"
    )
    base_config = tmp_path / "base.ini"
    _write_base_config(base_config)
    case = discover_cases(corpus, visibilities=("Public-Tests",))[0]

    prepared = prepare_case(case, run_root=tmp_path / "run", base_config=base_config)

    assert prepared.compile_commands_path.is_file()
    assert (prepared.source_root / "src" / "main.c").is_file()
    public_root = prepared.workspace_root / "case"
    assert (public_root / "runner" / "src" / "main.rs").is_file()
    assert (public_root / "test_vectors" / "one.json").is_file()
    assert not (prepared.source_root / "runner").exists()
    assert not (prepared.source_root / "test_vectors").exists()

    config = configparser.ConfigParser()
    config.read(prepared.config_path)
    assert config["Project"]["kind"] == "executable"
    assert Path(config["Paths"]["project_root"]) == public_root
    assert Path(config["Paths"]["src_dir"]) == prepared.source_root
    assert config["Paths"]["test_dir"] == ""
    assert Path(config["Paths"]["compile_commands_path"]) == prepared.compile_commands_path
    assert Path(config["Paths"]["func_result_dir"]).is_dir()
    assert Path(config["Paths"]["tmp_dir"]).is_dir()
    assert Path(config["Paths"]["output_dir"]).is_dir()
    evidence_path = Path(config["Params"]["acceptance_evidence_path"])
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["source"] == "upstream_test_vectors"
    assert evidence["project_kind"] == "executable"
    assert evidence["cases"] == [
        {
            "id": "one",
            "disposition": "required",
            "evidence": ["test_vectors/one.json"],
            "input": {"argv": [], "stdin": ""},
            "expected": {
                "rc": 0,
                "stdout": {"pattern": "", "is_regex": False},
                "stderr": {"pattern": "", "is_regex": False},
            },
        }
    ]


def test_prepare_hidden_case_keeps_runner_and_vectors_out_of_translation_workspace(
    tmp_path: Path,
) -> None:
    corpus = tmp_path / "corpus"
    case_root = corpus / "Hidden-Tests" / "B01_synthetic" / "001_hidden"
    source = case_root / "test_case" / "src"
    runner = case_root / "runner" / "src"
    source.mkdir(parents=True)
    runner.mkdir(parents=True)
    (case_root / "test_vectors").mkdir()
    (case_root / "test_vectors" / "hidden.json").write_text("{}\n")
    (runner / "main.rs").write_text("fn main() {}\n")
    (source / "main.c").write_text("int main(void) { return 0; }\n")
    (case_root / "test_case" / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(driver C)\n"
        "add_executable(driver src/main.c)\n"
    )
    base_config = tmp_path / "base.ini"
    _write_base_config(base_config)
    case = discover_cases(corpus, visibilities=("Hidden-Tests",))[0]

    prepared = prepare_case(case, run_root=tmp_path / "run", base_config=base_config)

    isolated_root = prepared.workspace_root / "case"
    assert not (isolated_root / "runner").exists()
    assert not (isolated_root / "test_vectors").exists()
    config = configparser.ConfigParser()
    config.read(prepared.config_path)
    assert Path(config["Paths"]["project_root"]) == prepared.source_root
    assert not config["Params"].get("acceptance_evidence_path", "")


def test_prepare_library_exposes_only_public_delivery_contract(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    case_root = corpus / "Public-Tests" / "B01_synthetic" / "convert_lib"
    source = case_root / "test_case" / "src"
    include = case_root / "test_case" / "include"
    runner = case_root / "runner" / "src"
    source.mkdir(parents=True)
    include.mkdir(parents=True)
    runner.mkdir(parents=True)
    (case_root / "test_vectors").mkdir()
    (case_root / "test_vectors" / "secret.json").write_text('{"secret": 42}\n')
    (source / "lib.c").write_text("int convert(int value) { return value; }\n")
    (include / "lib.h").write_text("int convert(int value);\n")
    (case_root / "test_case" / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(convert C)\n"
        "add_library(convert SHARED src/lib.c)\n"
    )
    (runner / "main.rs").write_text(
        "use cando2::*;\n"
        "harness! {\n"
        "  signature: unsafe extern \"C\" fn(i32) -> i32,\n"
        "  fn run(&mut self) {}\n"
        "}\n"
    )
    base_config = tmp_path / "base.ini"
    _write_base_config(base_config)
    case = discover_cases(corpus, visibilities=("Public-Tests",))[0]

    prepared = prepare_case(case, run_root=tmp_path / "run", base_config=base_config)

    config = configparser.ConfigParser()
    config.read(prepared.config_path)
    contract_path = Path(config["Params"]["translation_contract_path"])
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    assert contract == {
        "artifact_kind": "cdylib",
        "required_exports": [
            {
                "function": "convert",
                "symbol": "convert",
                "abi": "C",
                "preserve_c_signature": True,
            }
        ],
    }
    assert "secret" not in contract_path.read_text(encoding="utf-8")
    evidence_path = Path(config["Params"]["acceptance_evidence_path"])
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["project_kind"] == "library"
    assert evidence["validation"]["argv"][-4:] == [
        "--rust-project",
        "{rust_project_root}",
        "--report-root",
        "{validation_root}",
    ]
    assert evidence["validation"]["cwd"].endswith("/Tool/Tool_py")
    assert evidence["cases"][0]["input"] == {"stdin": ""}
    assert evidence["cases"][0]["expected"] == {
        "stdout": {"pattern": "", "is_regex": False},
        "stderr": {"pattern": "", "is_regex": False},
    }


def test_prepare_public_case_marks_undefined_behavior_vectors_as_skipped(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    case_root = corpus / "Public-Tests" / "B01_synthetic" / "001_ub"
    source = case_root / "test_case" / "src"
    source.mkdir(parents=True)
    vectors = case_root / "test_vectors"
    vectors.mkdir()
    (vectors / "bad.json").write_text(
        json.dumps({"has_ub": "division by zero", "rc": -8}),
        encoding="utf-8",
    )
    (source / "main.c").write_text("int main(void) { return 0; }\n")
    (case_root / "test_case" / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(driver C)\n"
        "add_executable(driver src/main.c)\n"
    )
    base_config = tmp_path / "base.ini"
    _write_base_config(base_config)
    case = discover_cases(corpus, visibilities=("Public-Tests",))[0]

    prepared = prepare_case(case, run_root=tmp_path / "run", base_config=base_config)

    config = configparser.ConfigParser()
    config.read(prepared.config_path)
    evidence = json.loads(
        Path(config["Params"]["acceptance_evidence_path"]).read_text(encoding="utf-8")
    )
    assert evidence["cases"][0]["disposition"] == "skip"
    assert evidence["cases"][0]["skip_reason"] == "division by zero"


def test_compile_variants_are_materialized_without_changing_raw_database(tmp_path: Path) -> None:
    source_root = tmp_path / "src"
    include_root = source_root / "include"
    include_root.mkdir(parents=True)
    source = source_root / "shared.c"
    source.write_text('#include "value.h"\nint value(void) { return VALUE; }\n', encoding="utf-8")
    (include_root / "value.h").write_text("#define VALUE 1\n", encoding="utf-8")
    build_root = tmp_path / "build"
    build_root.mkdir()
    raw_database = build_root / "compile_commands.json"
    entries = [
        {
            "directory": str(build_root),
            "arguments": [
                "/usr/bin/clang",
                "-I",
                str(include_root),
                f"-DVARIANT={variant}",
                "-o",
                f"shared-{variant}.o",
                "-c",
                str(source),
            ],
            "file": str(source),
            "output": str(build_root / f"shared-{variant}.o"),
        }
        for variant in (1, 2)
    ]
    raw_database.write_text(json.dumps(entries, indent=2), encoding="utf-8")
    original_database = raw_database.read_text(encoding="utf-8")

    result = materialize_compile_variants(raw_database, source_root=source_root)

    assert raw_database.read_text(encoding="utf-8") == original_database
    adapted = json.loads(result.compile_commands_path.read_text(encoding="utf-8"))
    assert len(adapted) == 2
    adapted_sources = [Path(entry["file"]) for entry in adapted]
    assert len(set(adapted_sources)) == 2
    assert source in adapted_sources
    copied_source = next(path for path in adapted_sources if path != source)
    assert copied_source.parent == source.parent
    assert copied_source.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")
    assert copied_source.name.startswith("shared.__tractor_")

    for original, rewritten in zip(entries, adapted):
        arguments = rewritten["arguments"]
        assert f"-DVARIANT={1 if original is entries[0] else 2}" in arguments
        assert arguments[arguments.index("-I") + 1] == str(include_root)
        assert rewritten["output"] == original["output"]
        assert shlex.split(rewritten["command"]) == arguments
        assert str(Path(rewritten["file"])) in arguments

    manifest = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    assert manifest["variant_group_count"] == 1
    assert manifest["generated_source_count"] == 1
