#!/usr/bin/env python3
"""Fail when a test run tested nothing: read the run's report and count the tests that passed.

    python3 scripts/ran_tests.py --format vitest|jest|playwright|junit [--project NAME] REPORT

A test command that finds no tests, or skips them all, can still end 0, and a job that did no work must not report
success (the kit's CLAUDE.md, Issue #163). Call this after the test command, on the report it wrote:

    vitest, jest   their JSON reporter (`vitest run --reporter=default --reporter=json --outputFile=FILE`,
                   `jest --json --outputFile=FILE`)
    playwright     its JSON reporter (`PLAYWRIGHT_JSON_OUTPUT_NAME=FILE npx playwright test --reporter=list,json`);
                   with `--project NAME` that project alone must have a passed test
    junit          JUnit XML, which pytest writes itself (`pytest --junitxml=FILE`), as do most other runners. Read of
                   each `testcase`, at any depth: its children `failure` and `error` (it failed) and `skipped` (it
                   did not run), and its attribute `status` when that is `notrun` or `disabled` (GoogleTest's word
                   for a test it left out). Nothing else is read: not the suites' `tests=` totals, not `result=`.

Only a test that ran and passed counts: a skipped, pending or todo test does not, nor a failed one, nor (Playwright) a
test marked `test.fail()`. The tests are counted one by one; the report's own totals are not trusted (the first
hand-written guard counted skipped tests, Issue #239). It does not judge failures: a report with one passed test and
ten failed ends 0 here, because the test command's own exit code says that.

Exit 0 and one line with the count when a test passed. Exit 1 when none did, saying which case: no test at all, only
skipped tests, or only failures. Exit 2, and one line saying why, when the report is missing, is not a report of that
format (at the top or anywhere below it), or `--project` names a project the report does not have. Standard library
only; Python 3.9. Owned by the template: change it there, not in a project.
"""

from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ElementTree
from typing import Any, Dict, Iterator, List, Optional, Tuple

EXIT_OK = 0
EXIT_NOTHING_PASSED = 1
EXIT_NO_REPORT = 2
JSON_FORMATS = ("vitest", "jest", "playwright")
FORMATS = (*JSON_FORMATS, "junit")
# The statuses Vitest and Jest give one test ("assertion") in their JSON report.
JEST_FAILED = "failed"
JEST_PASSED = "passed"
# Playwright: the outcome of a test over all its tries, and the status of one try.
PW_RAN_AS_EXPECTED = ("expected", "flaky")
PW_FAILED = "unexpected"
PW_TRY_PASSED = "passed"
# JUnit XML: a test case with one of these children did not pass.
JUNIT_FAILED = ("failure", "error")
JUNIT_SKIPPED = "skipped"
# ...and so did one whose `status` attribute is one of these (GoogleTest writes a disabled test with no child at all).
JUNIT_NOT_RUN = ("notrun", "disabled")
JUNIT_ROOTS = ("testsuites", "testsuite")
MOST_NAMES = 12


class NotAReport(Exception):
    """The file is missing, unreadable, or not a report of the format asked for. The message says which."""


def _list(value: Any, what: str) -> List[Any]:
    """`value` when it is a list, nothing when the key is absent or null; anything else is not a report."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise NotAReport(f"{what} is not a list")
    return value


def _object(value: Any, what: str) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise NotAReport(f"{what} is not an object")
    return value


class Counts:
    """How many tests passed, failed and were skipped (skipped: everything that neither passed nor failed)."""

    def __init__(self, passed: int = 0, failed: int = 0, skipped: int = 0) -> None:
        self.passed, self.failed, self.skipped = passed, failed, skipped

    def add(self, passed: bool, failed: bool) -> None:
        if passed:
            self.passed += 1
        elif failed:
            self.failed += 1
        else:
            self.skipped += 1

    def __str__(self) -> str:
        return f"{self.passed} passed, {self.failed} failed, {self.skipped} skipped"


def count_jest(data: Any) -> Counts:
    """Vitest and Jest: one entry of `testResults` per file, one of its `assertionResults` per test."""
    files = data.get("testResults") if isinstance(data, dict) else None
    if not isinstance(files, list):
        raise NotAReport("it has no list `testResults`")
    counts = Counts()
    for entry in files:
        tests = entry.get("assertionResults") if isinstance(entry, dict) else None
        if not isinstance(tests, list):
            raise NotAReport("a file in `testResults` has no list `assertionResults`")
        for test in tests:
            status = test.get("status") if isinstance(test, dict) else None
            counts.add(status == JEST_PASSED, status == JEST_FAILED)
    return counts


def _playwright_tests(suite: Any) -> Iterator[Dict[str, Any]]:
    """Every test of this suite and the suites in it (a spec holds one test per project it ran in)."""
    suite = _object(suite, "a suite in it")
    for spec in _list(suite.get("specs"), "the `specs` of a suite"):
        for test in _list(_object(spec, "a spec in it").get("tests"), "the `tests` of a spec"):
            yield _object(test, "a test in it")
    for child in _list(suite.get("suites"), "the `suites` of a suite"):
        yield from _playwright_tests(child)


def _playwright_passed(test: Dict[str, Any]) -> bool:
    """The test ran as expected and its last try passed: a skipped test has no passed try, and `test.fail()` fails."""
    tries = [_object(t, "a try in the `results` of a test") for t in _list(test.get("results"), "the `results` of a test")]
    return test.get("status") in PW_RAN_AS_EXPECTED and bool(tries) and tries[-1].get("status") == PW_TRY_PASSED


def count_playwright(data: Any, project: Optional[str]) -> Counts:
    """Playwright: the tests of every project, or of the one named. A name the report does not have is an error."""
    suites = data.get("suites") if isinstance(data, dict) else None
    if not isinstance(suites, list):
        raise NotAReport("it has no list `suites`")
    tests = [test for suite in suites for test in _playwright_tests(suite)]
    if project is not None:
        config = _object(data.get("config") or {}, "its `config`")
        configured = [_object(p, "a project in its `config`") for p in _list(config.get("projects"), "the `projects` of its `config`")]
        names = {str(p.get("name")) for p in configured if p.get("name") is not None}
        names |= {str(test.get("projectName")) for test in tests if test.get("projectName") is not None}
        if project not in names:
            known = ", ".join(sorted(names)[:MOST_NAMES]) or "none"
            raise NotAReport(f"it has no project named {project!r} (its projects: {known})")
        tests = [test for test in tests if test.get("projectName") == project]
    counts = Counts()
    for test in tests:
        counts.add(_playwright_passed(test), test.get("status") == PW_FAILED)
    return counts


def _tag(element: ElementTree.Element) -> str:
    """The element's name without an XML namespace."""
    return str(element.tag).rpartition("}")[2]


def count_junit(root: ElementTree.Element) -> Counts:
    """JUnit XML: every `testcase` at any depth; one that failed, was skipped or was not run did not pass."""
    if _tag(root) not in JUNIT_ROOTS:
        raise NotAReport(f"its root is <{_tag(root)}>, not <testsuites> or <testsuite>")
    counts = Counts()
    for case in root.iter():
        if _tag(case) != "testcase":
            continue
        children = {_tag(child) for child in case}
        failed = bool(children & set(JUNIT_FAILED))
        not_run = JUNIT_SKIPPED in children or str(case.get("status", "")).strip().lower() in JUNIT_NOT_RUN
        counts.add(not failed and not not_run, failed)
    return counts


def read(path: str, kind: str, project: Optional[str]) -> Counts:
    """The counts of the report at `path`; NotAReport when it cannot be read as a report of `kind`."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError as error:
        raise NotAReport(f"it cannot be read ({error.__class__.__name__}: {error.strerror})")
    try:
        if kind == "junit":
            try:
                # From the bytes, so the encoding the file declares is the one it is read in.
                return count_junit(ElementTree.fromstring(raw))
            except (ElementTree.ParseError, LookupError, ValueError) as error:
                raise NotAReport(f"it is not XML ({error})")
        try:
            data = json.loads(raw.decode("utf-8"))
        except UnicodeDecodeError as error:
            raise NotAReport(f"it cannot be read (UnicodeDecodeError: {error})")
        except ValueError as error:
            raise NotAReport(f"it is not JSON ({error})")
        return count_playwright(data, project) if kind == "playwright" else count_jest(data)
    except RecursionError:
        raise NotAReport("it is nested too deep to read")


def verdict(counts: Counts, what: str) -> Tuple[int, str]:
    """The exit code and the one line: the count when a test passed, else which case of "nothing passed" it is."""
    if counts.passed:
        return EXIT_OK, f"ran_tests: {counts} in {what}."
    if counts.failed:
        case = "only failures"
    elif counts.skipped:
        case = "only skipped tests"
    else:
        case = "no test at all"
    return EXIT_NOTHING_PASSED, f"ran_tests: FAILED: no test passed in {what}: {case} ({counts}). A run that tested nothing is not a pass."


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("report", metavar="REPORT", help="the report file the test command wrote")
    parser.add_argument("--format", required=True, choices=FORMATS, help="what wrote the report; never guessed")
    parser.add_argument("--project", metavar="NAME", help="Playwright only: this project must have a passed test")
    args = parser.parse_args(argv)
    if args.project is not None and args.format != "playwright":
        parser.error("--project goes with --format playwright only")
    what = f"{args.report} ({args.format}" + (f", project {args.project})" if args.project is not None else ")")
    try:
        counts = read(args.report, args.format, args.project)
    except NotAReport as error:
        print(f"ran_tests: FAILED: {what} is not a report to count: {error}. Nothing was judged.", file=sys.stderr)
        return EXIT_NO_REPORT
    code, line = verdict(counts, what)
    print(line, file=sys.stdout if code == EXIT_OK else sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
