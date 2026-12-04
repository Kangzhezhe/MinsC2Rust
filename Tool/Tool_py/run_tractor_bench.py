#!/usr/bin/env python3
"""Run MinsC2Rust against the DARPA TRACTOR corpus without changing core pipeline behavior."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

from src.benchmarking.tractor.corpus import VISIBILITY_ROOTS, discover_cases, select_cases
from src.benchmarking.tractor.orchestrator import (
    evaluate_cases,
    evaluate_project,
    prepare_cases,
    translate_cases,
)
from src.benchmarking.tractor.report import aggregate_run_reports


VISIBILITY_ALIASES = {
    "public": ("Public-Tests",),
    "hidden": ("Hidden-Tests",),
    "backup": ("Backup-Tests",),
    "all": VISIBILITY_ROOTS,
}


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _print_progress(event: dict) -> None:
    print(_format_progress(event), flush=True)


def _format_progress(event: dict) -> str:
    phase = str(event.get("phase", "run") or "run")
    status = str(event.get("status", "") or "")
    index = int(event.get("index", 0) or 0)
    total = int(event.get("total", 0) or 0)
    case = str(event.get("case", "") or "")
    elapsed = float(event.get("elapsed_seconds", 0) or 0)
    detail = str(event.get("detail", "") or "")
    suffix = f" elapsed={_format_elapsed(elapsed)}" if elapsed else ""
    if detail:
        suffix += f" | {detail}"
    return f"[{phase} {index}/{total}] {status} {case}{suffix}"


def _progress_callback(run_root: str | Path):
    path = Path(run_root).expanduser().resolve(strict=False) / "progress.log"
    path.parent.mkdir(parents=True, exist_ok=True)

    def emit(event: dict) -> None:
        line = _format_progress(event)
        print(line, flush=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    return emit


def _add_selection_arguments(parser: argparse.ArgumentParser, *, mutating: bool) -> None:
    parser.add_argument("--corpus", required=True, help="Path to PUBLIC-Test-Corpus")
    parser.add_argument(
        "--visibility",
        choices=sorted(VISIBILITY_ALIASES),
        default="public",
    )
    parser.add_argument("--suite", action="append", default=[], help="Exact suite name; repeatable")
    parser.add_argument(
        "--case",
        action="append",
        default=[],
        help="Exact case name or corpus-relative path; repeatable",
    )
    parser.add_argument("--limit", type=int, default=0, help="Limit selected cases after sorting")
    if mutating:
        parser.add_argument("--all", action="store_true", help="Explicitly allow all selected cases")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MinsC2Rust TRACTOR benchmark adapter")
    subparsers = parser.add_subparsers(dest="command", required=True)

    listing = subparsers.add_parser("list", help="List corpus cases without changing the corpus")
    _add_selection_arguments(listing, mutating=False)
    listing.add_argument("--json", action="store_true")

    for name in ("prepare", "translate", "full"):
        command = subparsers.add_parser(name)
        _add_selection_arguments(command, mutating=True)
        command.add_argument("--run-root", required=True)
        command.add_argument("--base-config", required=True)
        command.add_argument("--timeout", type=int, default=86400, help="Per-case translation timeout")
        command.add_argument("--no-resume", action="store_true")

    evaluation = subparsers.add_parser("evaluate")
    _add_selection_arguments(evaluation, mutating=True)
    evaluation.add_argument("--run-root", required=True)

    validation = subparsers.add_parser("validate-project")
    _add_selection_arguments(validation, mutating=False)
    validation.add_argument("--rust-project", required=True)
    validation.add_argument("--report-root", required=True)

    report = subparsers.add_parser("report")
    report.add_argument("--run-root", required=True)
    report.add_argument("--json", action="store_true")
    return parser


def _selected(args) -> list:
    cases = discover_cases(args.corpus, visibilities=VISIBILITY_ALIASES[args.visibility])
    cases = select_cases(cases, suites=args.suite, case_names=args.case)
    if args.limit > 0:
        cases = cases[: args.limit]
    return cases


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "report":
        report = aggregate_run_reports(args.run_root)
        print(json.dumps(report, indent=2, ensure_ascii=False) if args.json else args.run_root)
        return 0

    cases = _selected(args)
    if args.command == "list":
        if args.json:
            print(
                json.dumps(
                    {"case_count": len(cases), "cases": [case.to_manifest() for case in cases]},
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            for case in cases:
                print(f"{case.relative_name}\t{case.kind}\tvectors={case.vector_count}")
            print(f"cases={len(cases)}")
        return 0

    if not cases:
        print("No TRACTOR cases matched the selection", file=sys.stderr)
        return 2
    if args.command == "validate-project":
        if len(cases) != 1:
            print(
                f"validate-project requires exactly one case, found {len(cases)}",
                file=sys.stderr,
            )
            return 2
        try:
            validation_report = evaluate_project(
                cases[0],
                args.rust_project,
                report_root=args.report_root,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"TRACTOR validation error: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(validation_report, indent=2, ensure_ascii=False))
        return 0 if validation_report.get("status") == "pass" else 1
    if not args.all and not args.suite and not args.case and args.limit <= 0:
        print(
            "Refusing to process every selected case implicitly; pass --all, --suite, --case, or --limit",
            file=sys.stderr,
        )
        return 2

    print(
        f"[tractor] command={args.command} selected_cases={len(cases)} "
        f"run_root={getattr(args, 'run_root', '')}",
        flush=True,
    )
    progress_callback = _progress_callback(args.run_root)

    try:
        if args.command == "prepare":
            prepare_cases(
                cases,
                run_root=args.run_root,
                base_config=args.base_config,
                reset=True,
                progress_callback=progress_callback,
            )
        elif args.command == "translate":
            translate_cases(
                cases,
                run_root=args.run_root,
                base_config=args.base_config,
                timeout_seconds=args.timeout,
                resume=not args.no_resume,
                progress_callback=progress_callback,
            )
        elif args.command == "evaluate":
            evaluate_cases(
                cases,
                run_root=args.run_root,
                progress_callback=progress_callback,
            )
        elif args.command == "full":
            prepare_cases(
                cases,
                run_root=args.run_root,
                base_config=args.base_config,
                reset=True,
                progress_callback=progress_callback,
            )
            translate_cases(
                cases,
                run_root=args.run_root,
                base_config=args.base_config,
                timeout_seconds=args.timeout,
                resume=not args.no_resume,
                progress_callback=progress_callback,
                evaluate_after_pass=True,
            )
        else:
            parser.error(f"unsupported command: {args.command}")
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"TRACTOR adapter error: {exc}", file=sys.stderr)
        return 1
    report = aggregate_run_reports(args.run_root)
    translation = report.get("translation") or {}
    official = report.get("official_evaluation") or {}
    vectors = official.get("vectors") or {}
    print(
        "[tractor] complete "
        f"translation={translation.get('passed', 0)}/{translation.get('total', 0)} "
        f"official_cases={official.get('passed_cases', 0)}/"
        f"{int(official.get('passed_cases', 0) or 0) + int(official.get('failed_cases', 0) or 0)} "
        f"vectors={vectors.get('passed', 0)}/{vectors.get('tests', 0)}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
