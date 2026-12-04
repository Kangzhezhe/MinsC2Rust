import os
from pathlib import Path

from src.benchmarking.tractor.corpus import discover_cases


def _case(root: Path, relative: str, *, library: bool = False) -> Path:
    case = root / relative
    (case / "test_case" / "src").mkdir(parents=True)
    (case / "test_vectors").mkdir()
    source_name = "lib.c" if library else "main.c"
    (case / "test_case" / "src" / source_name).write_text("int main(void) { return 0; }\n")
    (case / "test_vectors" / "one.json").write_text("{}\n")
    return case


def test_discovers_visibility_suite_kind_and_vectors(tmp_path: Path) -> None:
    _case(tmp_path, "Public-Tests/B01_synthetic/001_hello")
    _case(tmp_path, "Public-Tests/B01_organic/digest_lib", library=True)
    _case(tmp_path, "Hidden-Tests/B01_synthetic/002_hidden")
    (tmp_path / "Public-Tests/not-a-suite/ignored/test_case").mkdir(parents=True)

    cases = discover_cases(tmp_path)

    assert [case.relative_name for case in cases] == [
        "Hidden-Tests/B01_synthetic/002_hidden",
        "Public-Tests/B01_organic/digest_lib",
        "Public-Tests/B01_synthetic/001_hello",
    ]
    assert cases[0].visibility == "Hidden-Tests"
    assert cases[1].kind == "library"
    assert cases[2].kind == "executable"
    assert cases[1].vector_count == 1


def test_visibility_filter_and_shared_symlink_identity(tmp_path: Path) -> None:
    first = _case(tmp_path, "Public-Tests/P01_shared/001_variant")
    second = tmp_path / "Public-Tests/P01_shared/002_variant"
    second.mkdir(parents=True)
    os.symlink(first / "test_case", second / "test_case")
    (second / "test_vectors").mkdir()
    (second / "test_vectors" / "two.json").write_text("{}\n")
    _case(tmp_path, "Hidden-Tests/B01_synthetic/003_hidden")

    cases = discover_cases(tmp_path, visibilities=("Public-Tests",))

    assert len(cases) == 2
    assert cases[0].source_identity == cases[1].source_identity
