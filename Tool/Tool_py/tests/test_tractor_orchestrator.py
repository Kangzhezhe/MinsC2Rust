from pathlib import Path
from types import SimpleNamespace

from src.benchmarking.tractor.corpus import discover_cases
from src.benchmarking.tractor.orchestrator import (
    _load_prepared_case,
    translate_case,
    translate_cases,
    write_run_manifest,
)
from src.benchmarking.tractor.prepare import (
    PREPARED_CASE_SCHEMA_VERSION,
    PreparedCase,
)


def test_load_prepared_case_rejects_an_old_adapter_manifest(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    case_root = corpus / "Public-Tests/B01_synthetic/001_hello"
    (case_root / "test_case").mkdir(parents=True)
    (case_root / "test_vectors").mkdir()
    case = discover_cases(corpus, visibilities=("Public-Tests",))[0]
    owned = tmp_path / "run" / "cases" / case.relative_name
    owned.mkdir(parents=True)
    (owned / "prepared_case.json").write_text(
        '{"schema_version": 1}\n',
        encoding="utf-8",
    )

    try:
        _load_prepared_case(case, tmp_path / "run")
    except RuntimeError as exc:
        assert "adapter schema" in str(exc)
        assert str(PREPARED_CASE_SCHEMA_VERSION) in str(exc)
    else:
        raise AssertionError("stale prepared case must be regenerated")


def test_single_case_manifest_update_preserves_existing_run_selection(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    for name in ("001_hello", "002_echo"):
        case_root = corpus / "Public-Tests/B01_synthetic" / name
        (case_root / "test_case").mkdir(parents=True)
        (case_root / "test_vectors").mkdir()
    cases = discover_cases(corpus, visibilities=("Public-Tests",))
    run_root = tmp_path / "run"
    config = tmp_path / "base.ini"
    config.write_text("[Params]\n", encoding="utf-8")

    write_run_manifest(run_root, corpus, cases, base_config=config)
    path = write_run_manifest(run_root, corpus, cases[:1], base_config=config)
    manifest = __import__("json").loads(path.read_text(encoding="utf-8"))

    assert manifest["case_count"] == 2
    assert [case["relative_name"] for case in manifest["cases"]] == [
        case.relative_name for case in cases
    ]


def test_translate_cases_prints_only_start_and_final_status(tmp_path: Path, monkeypatch) -> None:
    corpus = tmp_path / "corpus"
    case_root = corpus / "Public-Tests/B01_synthetic/001_hello"
    (case_root / "test_case").mkdir(parents=True)
    (case_root / "test_vectors").mkdir()
    case = discover_cases(corpus, visibilities=("Public-Tests",))[0]
    prepared = SimpleNamespace(
        case=case,
        case_run_root=tmp_path / "case",
        output_dir=tmp_path / "case" / "Output",
    )
    events = []

    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator._load_prepared_case",
        lambda *args, **kwargs: prepared,
    )
    def fake_translate(*args, **kwargs):
        kwargs["heartbeat_callback"](15.0)
        kwargs["heartbeat_callback"](30.0)
        return {"status": "pass", "case": case.relative_name, "elapsed_seconds": 31.0}

    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator.translate_case",
        fake_translate,
    )
    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator.aggregate_run_reports",
        lambda *args, **kwargs: {},
    )

    translate_cases(
        [case],
        run_root=tmp_path / "run",
        base_config=tmp_path / "base.ini",
        progress_callback=events.append,
    )

    assert [event["status"] for event in events] == ["start", "pass"]


def test_translate_cases_can_evaluate_each_passing_case_immediately(
    tmp_path: Path, monkeypatch
) -> None:
    corpus = tmp_path / "corpus"
    case_root = corpus / "Public-Tests/B01_synthetic/001_hello"
    (case_root / "test_case").mkdir(parents=True)
    (case_root / "test_vectors").mkdir()
    case = discover_cases(corpus, visibilities=("Public-Tests",))[0]
    prepared = SimpleNamespace(
        case=case,
        case_run_root=tmp_path / "case",
        output_dir=tmp_path / "case" / "Output",
    )
    evaluated = []

    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator._load_prepared_case",
        lambda *args, **kwargs: prepared,
    )
    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator.translate_case",
        lambda *args, **kwargs: {"status": "pass", "elapsed_seconds": 1.0},
    )
    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator.evaluate_case",
        lambda selected, **kwargs: evaluated.append(selected.relative_name)
        or {"status": "pass", "vectors": {"passed": 1, "tests": 1}},
    )
    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator.aggregate_run_reports",
        lambda *args, **kwargs: {},
    )

    translate_cases(
        [case],
        run_root=tmp_path / "run",
        base_config=tmp_path / "base.ini",
        evaluate_after_pass=True,
    )

    assert evaluated == [case.relative_name]


def test_translate_cases_reuses_existing_official_evaluation(
    tmp_path: Path, monkeypatch
) -> None:
    corpus = tmp_path / "corpus"
    case_root = corpus / "Public-Tests/B01_synthetic/001_hello"
    (case_root / "test_case").mkdir(parents=True)
    (case_root / "test_vectors").mkdir()
    case = discover_cases(corpus, visibilities=("Public-Tests",))[0]
    owned = tmp_path / "run" / "cases" / case.relative_name
    report_path = owned / "evaluation/evaluation_report.json"
    report_path.parent.mkdir(parents=True)
    report_path.write_text(
        '{"status":"pass","vectors":{"passed":1,"tests":1}}',
        encoding="utf-8",
    )
    prepared = SimpleNamespace(
        case=case,
        case_run_root=owned,
        output_dir=owned / "Output",
    )

    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator._load_prepared_case",
        lambda *args, **kwargs: prepared,
    )
    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator._has_resumable_translation",
        lambda *args, **kwargs: True,
    )
    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator.translate_case",
        lambda *args, **kwargs: {"status": "pass", "elapsed_seconds": 1.0},
    )
    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator.evaluate_case",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not rerun")),
    )
    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator.aggregate_run_reports",
        lambda *args, **kwargs: {},
    )

    translate_cases(
        [case],
        run_root=tmp_path / "run",
        base_config=tmp_path / "base.ini",
        evaluate_after_pass=True,
    )


def test_translate_cases_retries_translation_after_official_failure(
    tmp_path: Path, monkeypatch
) -> None:
    corpus = tmp_path / "corpus"
    case_root = corpus / "Public-Tests/B01_synthetic/001_hello"
    (case_root / "test_case").mkdir(parents=True)
    (case_root / "test_vectors").mkdir()
    case = discover_cases(corpus, visibilities=("Public-Tests",))[0]
    owned = tmp_path / "run" / "cases" / case.relative_name
    report_path = owned / "evaluation/evaluation_report.json"
    report_path.parent.mkdir(parents=True)
    report_path.write_text(
        '{"status":"fail","vectors":{"failed":1,"tests":1}}',
        encoding="utf-8",
    )
    prepared = SimpleNamespace(
        case=case,
        case_run_root=owned,
        output_dir=owned / "Output",
    )
    resume_values = []
    evaluations = []

    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator._load_prepared_case",
        lambda *args, **kwargs: prepared,
    )
    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator._has_resumable_translation",
        lambda *args, **kwargs: True,
    )

    def fake_translate(*args, **kwargs):
        resume_values.append(kwargs["resume"])
        return {"status": "pass", "elapsed_seconds": 1.0}

    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator.translate_case",
        fake_translate,
    )
    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator.evaluate_case",
        lambda selected, **kwargs: evaluations.append(selected.relative_name)
        or {"status": "pass", "vectors": {"passed": 1, "tests": 1}},
    )
    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator.aggregate_run_reports",
        lambda *args, **kwargs: {},
    )

    translate_cases(
        [case],
        run_root=tmp_path / "run",
        base_config=tmp_path / "base.ini",
        evaluate_after_pass=True,
        resume=True,
    )

    assert resume_values == [False]
    assert evaluations == [case.relative_name]


def test_no_resume_clears_only_case_translation_products(tmp_path: Path, monkeypatch) -> None:
    corpus = tmp_path / "corpus"
    case_root = corpus / "Public-Tests/B01_synthetic/001_hello"
    (case_root / "test_case").mkdir(parents=True)
    (case_root / "test_vectors").mkdir()
    case = discover_cases(corpus, visibilities=("Public-Tests",))[0]
    run_root = tmp_path / "run"
    owned = run_root / "cases/Public-Tests/B01_synthetic/001_hello"
    output = owned / "Output"
    for name in ("func_result", "tmp", "Output"):
        directory = owned / name
        directory.mkdir(parents=True)
        (directory / "stale.txt").write_text("stale", encoding="utf-8")
    config = owned / "config.ini"
    config.write_text("[Paths]\n", encoding="utf-8")
    unrelated = run_root / "other.txt"
    unrelated.parent.mkdir(parents=True, exist_ok=True)
    unrelated.write_text("keep", encoding="utf-8")
    prepared = PreparedCase(
        case=case,
        case_run_root=owned,
        workspace_root=owned / "translation-input",
        source_root=case.test_case_dir,
        build_root=owned / "build",
        compile_commands_path=owned / "compile_commands.json",
        config_path=config,
        output_dir=output,
    )
    observed_heartbeats = []

    def fake_run(*args, **kwargs):
        kwargs["heartbeat_callback"](12.5)
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="",
            timed_out=False,
        )

    monkeypatch.setattr(
        "src.benchmarking.tractor.orchestrator.run_managed_argv",
        fake_run,
    )

    state = translate_case(
        prepared,
        resume=False,
        timeout_seconds=1,
        heartbeat_callback=observed_heartbeats.append,
        heartbeat_interval_seconds=3,
    )

    assert state["status"] == "fail"
    persisted = __import__("json").loads(
        (owned / "translation_state.json").read_text(encoding="utf-8")
    )
    assert persisted["owner_pid"] == __import__("os").getpid()
    assert persisted["last_heartbeat_unix"] >= persisted["started_at_unix"]
    assert observed_heartbeats == [12.5]
    assert unrelated.read_text(encoding="utf-8") == "keep"
    for name in ("func_result", "tmp", "Output"):
        assert not (owned / name / "stale.txt").exists()
