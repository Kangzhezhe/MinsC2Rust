from pathlib import Path

from src.benchmarking.tractor.corpus import discover_cases
from src.benchmarking.tractor.runner_contract import read_runner_contract


def _case(tmp_path: Path, runner_source: str) -> object:
    case_root = tmp_path / "Public-Tests/B01_synthetic/sample_lib"
    (case_root / "test_case").mkdir(parents=True)
    (case_root / "test_vectors").mkdir()
    (case_root / "runner/src").mkdir(parents=True)
    (case_root / "runner/src/main.rs").write_text(runner_source, encoding="utf-8")
    return discover_cases(tmp_path, visibilities=("Public-Tests",))[0]


def test_runner_contract_uses_cando_defaults(tmp_path: Path) -> None:
    case = _case(
        tmp_path,
        'use cando2::*;\nharness! {\n'
        'state: { value: u32 },\n'
        'signature: unsafe extern "C" fn(u32),\n'
        'fn run(&mut self) {}\n}\n',
    )

    contract = read_runner_contract(case)

    assert contract.library == "sample_lib"
    assert contract.symbol == "sample"
    assert not contract.explicit_library


def test_runner_contract_reads_top_level_explicit_names(tmp_path: Path) -> None:
    case = _case(
        tmp_path,
        'use cando2::*;\nharness! {\n'
        'state: { library: [u8; 4] },\n'
        'library: "native_name",\n'
        'symbol: "native_symbol",\n'
        'signature: unsafe extern "C" fn(),\n'
        'fn run(&mut self) {}\n}\n',
    )

    contract = read_runner_contract(case)

    assert contract.library == "native_name"
    assert contract.symbol == "native_symbol"
    assert contract.explicit_library
    assert contract.explicit_symbol
