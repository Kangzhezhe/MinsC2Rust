import json
from pathlib import Path

from run_tractor_bench import main


def _case(root: Path, relative: str) -> None:
    case = root / relative
    (case / "test_case" / "src").mkdir(parents=True)
    (case / "test_vectors").mkdir()
    (case / "test_case" / "src/main.c").write_text("int main(void) { return 0; }\n")
    (case / "test_vectors/one.json").write_text("{}\n")


def test_list_json_filters_suite_without_writing_corpus(tmp_path: Path, capsys) -> None:
    corpus = tmp_path / "corpus"
    _case(corpus, "Public-Tests/B01_synthetic/001_hello")
    _case(corpus, "Public-Tests/P00_project/001_project")

    result = main(
        [
            "list",
            "--corpus",
            str(corpus),
            "--suite",
            "P00_project",
            "--json",
        ]
    )

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["case_count"] == 1
    assert payload["cases"][0]["name"] == "001_project"
    assert not list(corpus.rglob("translated_rust"))


def test_mutating_commands_require_explicit_selection_or_all(tmp_path: Path, capsys) -> None:
    corpus = tmp_path / "corpus"
    _case(corpus, "Public-Tests/B01_synthetic/001_hello")

    result = main(
        [
            "prepare",
            "--corpus",
            str(corpus),
            "--run-root",
            str(tmp_path / "run"),
            "--base-config",
            str(tmp_path / "missing.ini"),
        ]
    )

    assert result == 2
    assert "--all" in capsys.readouterr().err
