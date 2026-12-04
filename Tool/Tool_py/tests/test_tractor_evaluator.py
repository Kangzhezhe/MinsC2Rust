from pathlib import Path

from src.benchmarking.tractor.evaluator import parse_junit_report


def test_parses_junit_case_and_vector_outcomes(tmp_path: Path) -> None:
    report = tmp_path / "result.xml"
    report.write_text(
        """<?xml version="1.0"?>
<testsuites tests="5" failures="1" errors="1" skipped="1">
  <testsuite name="Public-Tests/B01/x" tests="5" failures="1" errors="1" skipped="1">
    <testcase name="configure" classname="Public-Tests/B01/x"/>
    <testcase name="build" classname="Public-Tests/B01/x"/>
    <testcase name="pass" classname="Public-Tests/B01/x"/>
    <testcase name="fail" classname="Public-Tests/B01/x"><failure message="mismatch"/></testcase>
    <testcase name="skip" classname="Public-Tests/B01/x"><skipped message="UB"/></testcase>
    <testcase name="exec" classname="Public-Tests/B01/x"><error message="timeout"/></testcase>
  </testsuite>
</testsuites>
""",
        encoding="utf-8",
    )

    parsed = parse_junit_report(report)

    assert parsed["status"] == "fail"
    assert parsed["tests"] == 6
    assert parsed["passed"] == 3
    assert parsed["failed"] == 1
    assert parsed["errors"] == 1
    assert parsed["skipped"] == 1
    assert parsed["non_pass"][0]["name"] == "fail"
    assert parsed["vectors"] == {
        "tests": 4,
        "passed": 1,
        "failed": 1,
        "errors": 1,
        "skipped": 1,
    }
