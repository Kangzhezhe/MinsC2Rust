from pathlib import Path

import toml

from src.benchmarking.tractor.artifact import materialize_artifact
from src.benchmarking.tractor.corpus import discover_cases


def _case(root: Path, relative: str) -> Path:
    case = root / relative
    (case / "test_case" / "src").mkdir(parents=True)
    (case / "test_vectors").mkdir()
    (case / "test_vectors" / "one.json").write_text("{}\n")
    return case


def _verify_project(root: Path, *, executable: bool) -> Path:
    project = root / "verify_project"
    (project / "src").mkdir(parents=True)
    (project / "src" / "lib.rs").write_text("pub fn translated() {}\n")
    cargo = {
        "package": {"name": "verify_project", "version": "0.1.0", "edition": "2021"},
        "lib": {"path": "src/lib.rs"},
    }
    if executable:
        (project / "src" / "bin").mkdir()
        (project / "src" / "bin" / "verify_project.rs").write_text("fn main() {}\n")
        cargo["bin"] = [{"name": "verify_project", "path": "src/bin/verify_project.rs"}]
    (project / "Cargo.toml").write_text(toml.dumps(cargo))
    return project


def test_materializes_executable_driver_without_mutating_verify_project(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    _case(corpus, "Public-Tests/B01_synthetic/001_hello")
    case = discover_cases(corpus, visibilities=("Public-Tests",))[0]
    original = _verify_project(tmp_path, executable=True)

    artifact = materialize_artifact(case, original, tmp_path / "overlay")

    cargo = toml.loads((artifact.translated_rust / "Cargo.toml").read_text())
    assert any(item["name"] == "driver" for item in cargo["bin"])
    assert (artifact.translated_rust / "src/bin/driver.rs").is_file()
    assert "driver" not in (original / "Cargo.toml").read_text()


def test_materializes_library_as_cdylib_and_preserves_runner(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    (corpus / "Cargo.toml").parent.mkdir(parents=True, exist_ok=True)
    (corpus / "Cargo.toml").write_text('[workspace]\nmembers = ["*-Tests/*/*_lib/runner"]\n')
    case_root = _case(corpus, "Public-Tests/B01_organic/digest_lib")
    (case_root / "runner" / "src").mkdir(parents=True)
    (case_root / "runner" / "Cargo.toml").write_text("[package]\nname='runner'\nversion='0.1.0'\n")
    (case_root / "runner" / "src/main.rs").write_text(
        'use cando2::*;\n'
        'harness! {\n'
        '    state: { value: u32 },\n'
        '    library: "native_digest",\n'
        '    symbol: "digest",\n'
        '    signature: unsafe extern "C" fn(u32),\n'
        '    fn run(&mut self) {}\n'
        '}\n'
    )
    case = discover_cases(corpus, visibilities=("Public-Tests",))[0]
    original = _verify_project(tmp_path, executable=False)

    artifact = materialize_artifact(case, original, tmp_path / "overlay")

    cargo = toml.loads((artifact.translated_rust / "Cargo.toml").read_text())
    assert cargo["lib"]["name"] == "native_digest"
    assert cargo["lib"]["crate-type"] == ["cdylib"]
    assert cargo["workspace"] == {}
    assert artifact.case_root.joinpath("runner").is_dir()
    assert artifact.case_root.joinpath("test_vectors/one.json").is_file()
    assert artifact.overlay_root.joinpath("Cargo.toml").is_file()
    overlay_cargo = toml.loads(artifact.overlay_root.joinpath("Cargo.toml").read_text())
    assert overlay_cargo["workspace"]["members"] == ["*-Tests/*/*_lib/runner"]
