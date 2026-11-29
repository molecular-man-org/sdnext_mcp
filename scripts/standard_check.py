#!/usr/bin/env python3
"""Score a repository against the project standard.

The rules are written down in standard/STANDARD.md of the template repository
(claude-repo-template). This file is the machine's reading of them: one entry
per rule in RULES, with the same ID, scope, level and kind of check.

Usage:
    standard_check.py [--repo PATH] [--format text|json|markdown]
                      [--baseline FILE] [--write-baseline] [--report-only]
    standard_check.py [--repo PATH] --lane-guard RANGE

Exit status: 0 when no "must" rule failed, 1 when one did (0 with
--report-only), 2 for a usage error.

Standard library only, Python 3.9 or newer, so it runs on any runner and can
be copied into a project unchanged.
"""

from __future__ import annotations

import argparse
import ast
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

STANDARD_VERSION = "3.9"
RECORD_NAME = "standard.json"
BASELINE_NAME = "standard-baseline.json"
MAX_READ_BYTES = 400_000
HISTORY_DEPTH = 200
TYPED_LANGUAGE_FILES = 5  # fewer files than this in a language do not call for a type checker
# The mypy the kit names for a project's Python (Issue #242). The pin lives here: the commented line in the template's
# scripts/check.sh, docs/ADOPTING.md and this repository's own check carry the same version, and a test holds them equal.
MYPY_VERSION = "2.4.0"
MYPY_STEP = f'need uvx && run "python types (mypy)" uvx --quiet "mypy@{MYPY_VERSION}"'
MYPY_HOW = f"add `{MYPY_STEP}` to scripts/check.sh (claude-repo-template docs/ADOPTING.md)"

DEFAULT_LANES: Dict[str, List[str]] = {
    "builder": [
        "src/routes/**",
        "src/components/**",
        "src/styles.css",
        "src/index.css",
        "public/**",
    ],
    "builder_tests": ["e2e/**", "tests/e2e/**"],
    "server": ["src/routes/api/**", "src/routes/**/*.ts"],
    "generated": [
        "src/routeTree.gen.ts",
        ".lovable/**",
        "bun.lock",
        "src/integrations/supabase/types.ts",
    ],
    "shared": ["e2e/kit/**"],
    # Claude's, but the owner may tell the UI builder to write here by typing
    # an override into the builder's own prompt. The guard reports a commit
    # here and does not fail on it: it cannot see what the owner typed.
    "override": ["src/lib/**", "src/hooks/**", "src/api/**", "package.json"],
}
DEFAULT_BUILDER_AUTHORS = ["gpt-engineer-app[bot]", "lovable-dev[bot]", "Lovable"]

# A tools repository (an MCP server, a prompt library, a personal tool) is asked only this: CI runs one check
# command on the owner's runners, a secret scan and a lockfile that CI installs from (the owner, 2026-10-30,
# standard 3.0; Dependabot was dropped from this list on 2026-11-16, standard 3.7). Nothing else applies to it, and
# it needs no record.
TOOLS_RULES = frozenset({"CI-1", "CI-2", "CI-7", "DEP-1", "DEP-2", "SEC-1"})
# The UI builder's notes for Claude: always its own, whatever the lanes say. Designers work in the builder's editor
# without Claude, and the builder cannot open issues, so it leaves the work for Claude here (LANE-9).
BUILDER_NOTES = "LOVABLE-NOTES.md"

SOURCE_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs")
# Files the template puts into a project. They are not the project's own code.
TEMPLATE_OWNED = ("scripts/standard_check.py", "scripts/ci-verdict.py", "scripts/pr_flow.py", "scripts/fix_workflows.py", "scripts/fix_standard.py",
                  "scripts/vuln-scan.py", "scripts/dep_merge.py", "scripts/work.py", "scripts/automerge.py",
                  "scripts/branch_cleanup.py", "scripts/tidy.py", "scripts/issue_count.py", "scripts/issue_hygiene.py", "scripts/copy_sync.py", "scripts/stale_checks.py", "scripts/daily_release.py", "scripts/migration-new.py", "scripts/ipad-smoke.py", "scripts/failure_issue.py",
                  "scripts/builder_refresh.py", "scripts/ran_tests.py", "scripts/flaky_summary.py")
# The owner's categories (2026-10-13). One per app; it sets the defaults for `exposure` and `accounts`, and the
# last two are out of scope for this standard.
CATEGORIES: Dict[str, Dict[str, object]] = {
    "public-business": {"exposure": "public", "accounts": True, "in_scope": True},
    "public-brochure": {"exposure": "public", "accounts": False, "in_scope": True},
    "private-lan": {"exposure": "lan", "accounts": True, "in_scope": True},
    "tools": {"exposure": "none", "accounts": False, "in_scope": True},
    "dataiku": {"exposure": "none", "accounts": False, "in_scope": False},
    "legacy": {"exposure": "none", "accounts": False, "in_scope": False},
}
CHECKER_NAME = "standard_check.py"  # never followed: its own patterns would satisfy every search
SCRIPT_SUFFIXES = (".sh", ".py", ".mjs", ".js", ".ts")
JS_LOCKFILES = {
    "bun.lock": "bun",
    "bun.lockb": "bun",
    "package-lock.json": "npm",
    "pnpm-lock.yaml": "pnpm",
    "yarn.lock": "yarn",
}
KIT_TEST_FOLDER = "e2e"  # the browser tests the kit ships: npm installs their tools in every web app
PY_LOCKFILES = ("uv.lock", "poetry.lock", "pdm.lock")
FROZEN_INSTALL = re.compile(
    r"--frozen-lockfile|\bnpm ci\b|\bbun ci\b|--locked\b|--frozen\b|--immutable\b|--require-hashes\b"
)
LINT_TOOLS = re.compile(r"\b(eslint|ruff|prettier|biome|shellcheck|flake8|pylint)\b|\blint\b")
SECRET_SCANNERS = re.compile(r"gitleaks|trufflehog|detect-secrets|secretlint", re.I)
REMOTE_ASSET = re.compile(
    r"fonts\.googleapis\.com|fonts\.gstatic\.com|cdn\.jsdelivr\.net|unpkg\.com"
    r"|cdnjs\.cloudflare\.com|cdn\.tailwindcss\.com|cdn\.gpteng\.co"
    r"|@import\s+(?:url\(\s*)?['\"]?https?:"
)
NETWORK_CALL = re.compile(
    r"\bfetch\s*\(|,\s*fetch\s*\)|\bXMLHttpRequest\b|\baxios\b"
    r"|\bnew\s+WebSocket\b|\bnew\s+EventSource\b|\bsendBeacon\b"
)
RAW_CONTROL = re.compile(r"<(?:motion\.)?(button|input|select|textarea)\b")
# A colour, not an issue number: it follows a quote, a bracket, a comma or a colon.
HEX_COLOUR = re.compile(
    r"(?:[\"'`\[,]|:\s*)#(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{3,4})(?![0-9a-zA-Z_-])"
)
# A picture with no `loading` attribute: it loads at once, wherever it is on the page (MOBILE-10). `=>` inside an
# attribute (an arrow function) does not end the tag.
EAGER_IMAGE = re.compile(r"<img\b(?!(?:=>|[^>])*\bloading=)(?:=>|[^>])*>")
VIEWPORT_HEIGHT = re.compile(r"(?<![a-zA-Z0-9.])\d+vh\b|(?<![a-zA-Z0-9-])(?:min-|max-)?h-screen\b")
# A number written where it is used, not named (CODE-1). A name is cheap and the reason lives in it: `retries = MAX_TRIES`,
# not `retries = 3`. A constant's own definition, 0, 1, 2, 10, 100, 1000 and 0.5 are not counted.
# How a counted rule counts, when that changed. A rule not named here is method 1. The baseline file records the method
# each of its counts was taken with ("methods"); `--extend-baseline` re-records, once, a count taken with an older one,
# so that a kit update which counts differently never turns a rule from pass to fail (Issue #229).
#   CODE-1 method 2: comments and strings are read in one pass; method 1 hid the numbers between a comment's apostrophe
#   and the next quote.
COUNT_METHODS = {"CODE-1": 2}
FIRST_METHOD = 1
# The standard version whose checker first counted by each later method. A baseline of that version or later was
# written by a checker that already counted so, whatever its "methods" says or omits; only an earlier one is method 1.
# CODE-1 method 2 since 3.9 holds because this ships in v3.9.0, the first tag with standard 3.9: no released checker
# wrote a 3.9 baseline counting the old way. Were a 3.9 kit tagged without it, the version here must be the next one.
METHOD_SINCE = {"CODE-1": {2: "3.9"}}
MAGIC_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
MAGIC_ALLOWED = {0.0, 1.0, 2.0, 10.0, 100.0, 1000.0, 0.5}
MAGIC_NUMBER = re.compile(r"(?<![\w.])(?:\d+\.\d+|\.\d+|\d+)(?![\w.])")
# One pass over a file (CODE-1): the leftmost of a comment or a string wins, so an apostrophe in a comment opens no
# string and a `//` or `#` inside a string opens no comment. A one-line string ends at the end of its line at the latest.
# Known blind spot: a regular-expression literal in a script file is not recognised. One that holds a quote (`/"/g`) is
# read as a string to the end of its line, one that holds a backtick opens a template literal, and the numbers in one
# (`\d{4}`) are counted.
MAGIC_ONE_LINE_STRING = r"\"(?:\\.|[^\"\\\n])*\"?|'(?:\\.|[^'\\\n])*'?"
MAGIC_PYTHON_TOKEN = re.compile(
    r"#[^\n]*|\"\"\"(?:\\.|[^\\])*?(?:\"\"\"|\Z)|'''(?:\\.|[^\\])*?(?:'''|\Z)|" + MAGIC_ONE_LINE_STRING, re.S)
MAGIC_SCRIPT_TOKEN = re.compile(r"//[^\n]*|/\*.*?(?:\*/|\Z)|`|" + MAGIC_ONE_LINE_STRING, re.S)
MAGIC_TEMPLATE_PART = re.compile(r"\\.|`|\$\{", re.S)  # inside a template literal: an escape, its end, or code
MAGIC_TEMPLATE_CODE = re.compile(MAGIC_SCRIPT_TOKEN.pattern + r"|[{}]", re.S)  # inside the ${...} of one
# Method 1 of CODE-1, as it counted before Issue #229. Kept for one use: --extend-baseline counts the old way once more,
# to carry what a project was over its figure across the change of method. Nothing else may call it.
MAGIC_METHOD_1_STRING = re.compile(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`")
MAGIC_METHOD_1_DOCSTRING = re.compile(r"(?s)(\"\"\"|''').*?\1")
MAGIC_METHOD_1_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)
MAGIC_CONSTANT = re.compile(r"^\s*(?:export\s+)?(?:const\s+|let\s+|var\s+)?[A-Z][A-Z0-9_]*\s*(?::[^=]+)?=(?!=)")
MAGIC_SKIP_FILE = re.compile(r"\.d\.ts\Z|\.config\.[a-z]+\Z|(^|/)(migrations|generated)/|(^|/)src/components/ui/")
TEST_NAME = re.compile(r"\.(test|spec)\.[a-z]+\Z|(^|/)test_[^/]+\.py\Z|_test\.(py|go)\Z")
TEST_FOLDER = re.compile(r"(^|/)(tests?|e2e|__tests__)/")
TEST_SUPPORT = re.compile(r"(^|/)(setup|conftest|__init__|fixtures?|helpers?)\.[a-z]+\Z")


# --------------------------------------------------------------------------
# Small helpers


def glob_to_regex(pattern: str) -> "re.Pattern[str]":
    """Translate a lane pattern: `**` crosses folders, `*` and `?` do not.

    A pattern with no wildcard names a file or a folder: `src/lib`, `src/lib/`
    and `/src/lib` all match the folder's whole content.
    """
    pattern = pattern.strip()
    if pattern.startswith("./"):
        pattern = pattern[2:]
    pattern = pattern.lstrip("/")
    if pattern.endswith("/"):
        pattern += "**"
    if not any(mark in pattern for mark in "*?"):
        return re.compile(re.escape(pattern) + r"(?:/.*)?\Z")
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def matches_any(path: str, patterns: Iterable[str]) -> bool:
    return any(glob_to_regex(p).match(path) for p in patterns)


def strip_comments(text: str) -> str:
    """Drop whole-line `#` comments so a word in a comment proves nothing."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def is_test_file(name: str) -> bool:
    if TEST_NAME.search(name):
        return True
    return bool(TEST_FOLDER.search(name)) and name.endswith(SOURCE_SUFFIXES) and not TEST_SUPPORT.search(name)


def git(root: Path, *args: str) -> Optional[str]:
    """Run git in `root`; None when git is missing or the command fails."""
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "-c", "core.quotepath=off", *args],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return done.stdout


# --------------------------------------------------------------------------
# A small reader for the parts of a workflow file the rules look at. The
# standard library has no YAML parser, so this reads only what is needed:
# block and flow mappings, block and flow lists, plain and quoted scalars.


def without_comment(line: str) -> str:
    return re.sub(r"(^|\s)#.*$", "", line).rstrip()


class _Flow:
    """Reads one value written on a single line: `[a, b]`, `{a: [b]}` or a scalar."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.at = 0

    def _skip_spaces(self) -> None:
        while self.at < len(self.text) and self.text[self.at] in " \t":
            self.at += 1

    def _peek(self) -> str:
        self._skip_spaces()
        return self.text[self.at] if self.at < len(self.text) else ""

    def value(self, top: bool = False) -> Any:
        first = self._peek()
        if first == "[":
            self.at += 1
            items = []
            while self._peek() not in ("", "]"):
                items.append(self.value())
                if self._peek() == ",":
                    self.at += 1
            self.at += 1
            return items
        if first == "{":
            self.at += 1
            mapping: Dict[str, Any] = {}
            while self._peek() not in ("", "}"):
                key = self._scalar(":,}")
                if self._peek() == ":":
                    self.at += 1
                    mapping[key] = self.value()
                else:
                    mapping[key] = None
                if self._peek() == ",":
                    self.at += 1
            self.at += 1
            return mapping
        return self._scalar("" if top else ",]}")

    def _scalar(self, stop: str) -> str:
        first = self._peek()
        if first and first in "'\"":
            close = self.text.find(first, self.at + 1)
            close = len(self.text) if close == -1 else close
            word = self.text[self.at + 1 : close]
            self.at = close + 1
            return word
        begin = self.at
        while self.at < len(self.text) and self.text[self.at] not in stop:
            self.at += 1
        return self.text[begin : self.at].strip()


def parse_inline(text: str) -> Any:
    return _Flow(text).value(top=True) if text.strip() else None


def parse_block(lines: List[Tuple[int, str]]) -> Any:
    """Read indented lines, given as (indent, text) with comments and blanks removed."""
    if not lines:
        return None
    base = lines[0][0]
    if lines[0][1].startswith("-"):
        return [parse_inline(text[1:]) for indent, text in lines if indent == base and text.startswith("-")]
    mapping: Dict[str, Any] = {}
    index = 0
    while index < len(lines):
        indent, text = lines[index]
        index += 1
        if indent != base:
            continue
        key, _, rest = text.partition(":")
        children = []
        while index < len(lines) and (
            lines[index][0] > base or (not rest.strip() and lines[index][0] == base and lines[index][1].startswith("-"))
        ):
            children.append(lines[index])
            index += 1
        mapping[key.strip(" '\"")] = parse_inline(rest) if rest.strip() else parse_block(children)
    return mapping


def value_at(lines: List[str], index: int, inline: str) -> Any:
    """The value of the key on line `index`: what follows the colon, or the block beneath it."""
    inline = without_comment(inline).strip()
    if inline:
        return parse_inline(inline)
    key_indent = len(lines[index]) - len(lines[index].lstrip())
    block: List[Tuple[int, str]] = []
    for following in lines[index + 1 :]:
        text = without_comment(following)
        if not text.strip():
            continue
        indent = len(text) - len(text.lstrip())
        if indent < key_indent or (indent == key_indent and not text.lstrip().startswith("-")):
            break
        block.append((indent, text.strip()))
    return parse_block(block)


def _names(value: Any) -> List[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value if isinstance(item, (str, int, float))]
    return []


def workflow_triggers(text: str) -> Dict[str, bool]:
    """Return {event: restricted} for a workflow file.

    `restricted` matters for `push`: True when it runs only for named
    branches (no wildcard) or only for tags.
    """
    lines = text.splitlines()
    for index, line in enumerate(lines):
        found = re.match(r"""^(?:on|"on"|'on'|true)\s*:(.*)$""", line)
        if not found:
            continue
        value = value_at(lines, index, found.group(1))
        if isinstance(value, dict):
            return {str(name): _restricted(settings) for name, settings in value.items()}
        return {name: False for name in _names(value)}
    return {}


def _restricted(settings: Any) -> bool:
    if not isinstance(settings, dict):
        return False
    if "branches" in settings:
        branches = _names(settings["branches"])
        return bool(branches) and not any("*" in branch for branch in branches)
    if "branches-ignore" in settings:
        return False
    return "tags" in settings or "tags-ignore" in settings


def runner_label_sets(text: str) -> List[Optional[frozenset[str]]]:
    """Label set of every `runs-on:` in a workflow.

    None stands for a runner the reader cannot work out: an expression other
    than a plain `matrix` value, or a runner group with no labels.
    """
    found: List[Optional[frozenset[str]]] = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        hit = re.match(r"^\s*runs-on\s*:(.*)$", line)
        if hit:
            found.extend(_runner_labels(value_at(lines, index, hit.group(1)), lines))
    return found


def _runner_labels(value: Any, lines: List[str]) -> List[Optional[frozenset[str]]]:
    if isinstance(value, dict):
        labels = _names(value.get("labels"))
        return [frozenset(labels)] if labels else [None]
    if isinstance(value, list):
        names = _names(value)
        if not any("${{" in name for name in names):
            return [frozenset(names)]
        # A list with matrix values in it, such as [self-hosted, "${{ matrix.arch }}"]:
        # one label set for every value the matrix gives.
        sets: List[Optional[frozenset[str]]] = [frozenset(name for name in names if "${{" not in name)]
        for name in names:
            if "${{" not in name:
                continue
            choices = _matrix_choices(name, lines)
            if choices is None or any(not isinstance(choice, str) for choice in choices):
                return [None]
            sets = [None if labels is None else labels | {choice} for labels in sets for choice in choices]
        return sets
    if not isinstance(value, str) or not value:
        return [None]
    if "${{" not in value:
        return [frozenset([value])]
    choices = _matrix_choices(value, lines)
    if not choices:
        return [None]
    found: List[Optional[frozenset[str]]] = []
    for choice in choices:
        names = _names(choice)
        found.append(frozenset(names) if names and not any("${{" in name for name in names) else None)
    return found


def _matrix_choices(value: str, lines: List[str]) -> Optional[List[Any]]:
    """Every value a `${{ matrix.NAME }}` expression can take, or None when it is some other expression."""
    matrix = re.match(r"\$\{\{\s*matrix\.([\w-]+)\s*\}\}\Z", value)
    if not matrix:
        return None
    found: List[Any] = []
    for index, line in enumerate(lines):
        hit = re.match(r"^\s*(?:-\s*)?" + re.escape(matrix.group(1)) + r"\s*:(.*)$", line)
        if hit:
            choices = value_at(lines, index, hit.group(1))
            found.extend(choices if isinstance(choices, list) else [choices])
    return found or None


def jobs_without_timeout(text: str) -> int:
    """Count jobs that name a runner and set no `timeout-minutes` of their own."""
    lines = [without_comment(line) for line in text.splitlines()]
    missing = 0
    for index, line in enumerate(lines):
        if not re.match(r"^\s*runs-on\s*:", line):
            continue
        indent = len(line) - len(line.lstrip())
        job: List[str] = []
        for step in (-1, 1):
            cursor = index + step
            while 0 <= cursor < len(lines):
                other = lines[cursor]
                if other.strip():
                    if len(other) - len(other.lstrip()) < indent:
                        break
                    job.append(other)
                cursor += step
        if not any(re.match(r"^\s{%d}timeout-minutes\s*:" % indent, other) for other in job):
            missing += 1
    return missing


# --------------------------------------------------------------------------
# What the checker knows about one repository


class Repo:
    def __init__(self, root: Path, record_file: Optional[Path] = None) -> None:
        self.root = root
        self.files = self._list_files()
        self._file_set = set(self.files)
        self.record: Dict[str, Any] = {}
        # record_error is about the repository's own standard.json, even when
        # the facts are read from a record kept somewhere else.
        self.record_error: Optional[str] = None
        self._load_record()
        if record_file is not None:
            loaded = json.loads(record_file.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("the record is not a JSON object")
            self.record = loaded
        ignored = self.record.get("ignore")
        if isinstance(ignored, list) and ignored:
            # Files the project ships or vendors and does not itself run (a template's files, fixtures).
            patterns = [str(pattern) for pattern in ignored]
            self.files = [name for name in self.files if not matches_any(name, patterns)]
            self._file_set = set(self.files)
        self._text_cache: Dict[str, str] = {}
        self._check_text: Optional[str] = None

    def _list_files(self) -> List[str]:
        listed = git(self.root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        if listed is not None:
            return sorted(name for name in listed.split("\0") if name)
        skip = {".git", "node_modules", ".venv", "__pycache__"}
        names = []
        for path in self.root.rglob("*"):
            if path.is_file() and not skip.intersection(path.relative_to(self.root).parts):
                names.append(path.relative_to(self.root).as_posix())
        return sorted(names)

    def _load_record(self) -> None:
        if RECORD_NAME not in self._file_set and not (self.root / RECORD_NAME).is_file():
            self.record_error = f"{RECORD_NAME} is missing"
            return
        try:
            loaded = json.loads((self.root / RECORD_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            self.record_error = f"{RECORD_NAME} cannot be read: {error}"
            return
        if not isinstance(loaded, dict):
            self.record_error = f"{RECORD_NAME} is not an object"
            return
        self.record = loaded

    # files ---------------------------------------------------------------

    def has(self, path: str) -> bool:
        return path in self._file_set

    def first(self, *paths: str) -> Optional[str]:
        lowered = {name.lower(): name for name in self.files}
        for path in paths:
            if path.lower() in lowered:
                return lowered[path.lower()]
        return None

    def under(self, prefix: str) -> List[str]:
        return [name for name in self.files if name.startswith(prefix)]

    def read(self, path: str) -> str:
        if path not in self._text_cache:
            try:
                with open(self.root / path, "rb") as handle:
                    data = handle.read(MAX_READ_BYTES)
                self._text_cache[path] = data.decode("utf-8", errors="replace")
            except OSError:
                self._text_cache[path] = ""
        return self._text_cache[path]

    def workflows(self) -> Dict[str, str]:
        return {
            name: self.read(name)
            for name in self.files
            if re.match(r"\.github/workflows/[^/]+\.ya?ml\Z", name)
        }

    # the record, with defaults ---------------------------------------------

    @property
    def layers(self) -> List[str]:
        layers = self.record.get("layers")
        if isinstance(layers, list) and layers:
            return [str(layer) for layer in layers]
        return ["base", "web"] if self.looks_like_web() else ["base"]

    @property
    def is_web(self) -> bool:
        return "web" in self.layers

    def looks_like_web(self) -> bool:
        """True when the files say a front end exists, whatever the record says."""
        answered_yes = re.search(r"(?m)^has_front_end:\s*true\s*$", self.read(".copier-answers.yml"))
        return self.has(".lovable/project.json") or self.has("components.json") or bool(answered_yes)

    @property
    def back_end(self) -> str:
        value = self.record.get("back_end")
        if value in ("none", "service", "lovable-cloud"):
            return str(value)
        if not self.is_web:
            return "none"
        return "lovable-cloud" if self.under("supabase/") else "service"

    @property
    def deployed(self) -> bool:
        return self.record.get("deployed") is True

    @property
    def writers(self) -> str:
        """`two`: a designer works in the UI builder's editor, so the lanes, the guard and AGENTS.md apply. `one`:
        Claude writes the screens too and none of that applies. Unrecorded, a web project has two, as before 2.0;
        the owner's decision of 2026-10-30 is two writers only where a designer is in the editor now."""
        return "one" if self.record.get("writers") == "one" else "two"

    def flag(self, key: str, default: bool = False) -> bool:
        """A true-or-false fact from the record, else the category's default, else `default`."""
        value = self.record.get(key)
        if isinstance(value, bool):
            return value
        implied = self.category_defaults.get(key)
        return implied if isinstance(implied, bool) else default

    @property
    def category(self) -> Optional[str]:
        """The owner's category, from the record, else from the Copier answers (a tools repository has no record)."""
        value = self.record.get("category")
        if isinstance(value, str) and value in CATEGORIES:
            return value
        answered = re.search(r"(?m)^category:\s*(\S+)\s*$", self.read(".copier-answers.yml"))
        return answered.group(1) if answered and answered.group(1) in CATEGORIES else None

    @property
    def category_defaults(self) -> Dict[str, object]:
        return CATEGORIES.get(str(self.category), {})

    @property
    def exposure(self) -> Optional[str]:
        """`exposure` from the record, else from the category."""
        value = self.record.get("exposure", self.category_defaults.get("exposure"))
        return value if value in ("public", "lan", "none") else None

    @property
    def in_scope(self) -> bool:
        return self.category_defaults.get("in_scope", True) is not False

    @property
    def check_command(self) -> str:
        value = self.record.get("check_command")
        if isinstance(value, str) and value.strip():
            return value
        if not self.has("scripts/check.sh"):
            manager = "bun" if self.has("bun.lock") or self.has("bun.lockb") else "npm"
            for name in ("ci", "check"):
                if name in self.package_scripts():
                    return f"{manager} run {name}"
        return "scripts/check.sh"

    @property
    def ci_runners(self) -> List[frozenset[str]]:
        value = self.record.get("ci_runners")
        if not (isinstance(value, list) and value):
            value = ["self-hosted"]
        return [
            frozenset(part.strip(" '\"") for part in str(entry).strip("[]").split(",") if part.strip())
            for entry in value
        ]

    @property
    def lanes(self) -> Dict[str, List[str]]:
        lanes = {name: list(paths) for name, paths in DEFAULT_LANES.items()}
        recorded = self.record.get("lanes")
        if isinstance(recorded, dict):
            for name, paths in recorded.items():
                if isinstance(paths, list):
                    lanes[name] = [str(path) for path in paths]
        return lanes

    def lane_excuse_entries(self) -> Tuple[List[Dict[str, str]], int]:
        """The commits the owner excused from the lane guard (`lane_guard.allow_commits`), and how many entries do not
        count. An entry needs `commit` (7 or more hex characters), `reason`, `approved_by` and `date`."""
        guard = self.record.get("lane_guard")
        entries = guard.get("allow_commits") if isinstance(guard, dict) else None
        valid: List[Dict[str, str]] = []
        for entry in entries if isinstance(entries, list) else []:
            keys = ("commit", "reason", "approved_by", "date")
            if isinstance(entry, dict) and all(isinstance(entry.get(key), str) and entry[key].strip() for key in keys):
                found = {key: entry[key].strip() for key in keys}
                found["commit"] = found["commit"].lower()
                if len(found["commit"]) >= 7 and re.fullmatch(r"[0-9a-f]+", found["commit"]):
                    valid.append(found)
        return valid, (len(entries) if isinstance(entries, list) else 0) - len(valid)

    def lane_excuse(self, sha: str) -> Optional[Dict[str, str]]:
        """The owner's entry that excuses the commit with this (abbreviated) id, if any."""
        sha = sha.lower()
        return next((e for e in self.lane_excuse_entries()[0] if e["commit"].startswith(sha) or sha.startswith(e["commit"])), None)

    @property
    def builder_authors(self) -> List[str]:
        value = self.record.get("builder_authors")
        if isinstance(value, list) and value:
            return [str(name) for name in value]
        return DEFAULT_BUILDER_AUTHORS

    def path_setting(self, key: str) -> Optional[str]:
        paths = self.record.get("paths")
        if isinstance(paths, dict) and isinstance(paths.get(key), str) and paths[key]:
            return str(paths[key])
        return None

    # derived ---------------------------------------------------------------

    def builder_lane(self, path: str) -> str:
        """`own`: the UI builder's. `override`: only on the owner's word. `closed`: never."""
        if path == BUILDER_NOTES:
            return "own"
        lanes = self.lanes
        if matches_any(path, lanes.get("shared", [])):
            return "closed"
        if matches_any(path, lanes.get("server", [])):
            # a test the project lists under `builder_tests` is the builder's even where it sits among server code
            return "own" if is_test_file(path) and matches_any(path, lanes.get("builder_tests", [])) else "closed"
        if matches_any(path, lanes.get("builder", []) + lanes.get("builder_tests", []) + lanes.get("generated", [])):
            return "own"
        return "override" if matches_any(path, lanes.get("override", [])) else "closed"

    def builder_may_write(self, path: str) -> bool:
        return self.builder_lane(path) == "own"

    def screen_files(self, suffixes: Tuple[str, ...]) -> List[str]:
        """The UI builder's own source files: its lane, minus the library and tests."""
        lanes = self.lanes
        return [
            name
            for name in self.files
            if name.endswith(suffixes)
            and matches_any(name, lanes.get("builder", []))
            and not matches_any(name, lanes.get("shared", []) + lanes.get("server", []))
            and not name.startswith("src/components/ui/")
            and not name.startswith("public/")
            and not re.search(r"\.(test|spec)\.", name)
        ]

    def source_files(self) -> List[str]:
        """The project's own code: not its tests, and not what the template put there."""
        return [
            name
            for name in self.files
            if name.endswith(SOURCE_SUFFIXES)
            and name not in TEMPLATE_OWNED
            and not TEST_FOLDER.search(name)
            and not TEST_NAME.search(name)
            and not name.startswith(".")
            and "/." not in name
            and "node_modules/" not in name
        ]

    def check_command_text(self) -> str:
        """What the check command alone runs: the non-comment text of the command's file or package script and of the
        scripts those call, not the workflows around it (CI-15, TYPE-1)."""
        return self.check_text(workflows=False)

    def check_text(self, workflows: bool = True) -> str:
        """What CI runs: the non-comment text of every workflow and of the check
        command, following the scripts and package.json scripts they call."""
        if workflows and self._check_text is not None:
            return self._check_text
        scripts = self.package_scripts()
        seen = set()
        queue = [strip_comments(text) for text in self.workflows().values()] if workflows else []
        entry = self.check_command_file()
        if entry:
            seen.add(entry)
            queue.append(strip_comments(self.read(entry)))
        named = self.check_command_package_script()
        if named:
            queue.append(named)
        collected: List[str] = []
        for _ in range(4):  # workflow -> script -> script -> script is deep enough
            following: List[str] = []
            for text in queue:
                collected.append(text)
                for token in re.findall(r"[\w./-]+", text):
                    path = token[2:] if token.startswith("./") else token
                    if path.rpartition("/")[2] == CHECKER_NAME:
                        continue
                    if path.endswith(SCRIPT_SUFFIXES) and path in self._file_set and path not in seen:
                        seen.add(path)
                        following.append(strip_comments(self.read(path)))
                for name in re.findall(r"\b(?:bun|npm|pnpm|yarn)\s+(?:run(?:-script)?\s+)?([\w:.-]+)", text):
                    if name in scripts and f"script:{name}" not in seen:
                        seen.add(f"script:{name}")
                        following.append(scripts[name])
            queue = following
            if not queue:
                break
        text = "\n".join(collected)
        if workflows:
            self._check_text = text
        return text

    def check_command_file(self) -> Optional[str]:
        for token in self.check_command.split():
            path = token.strip("'\"")
            path = path[2:] if path.startswith("./") else path
            if self.has(path):
                return path
        return None

    def check_command_package_script(self) -> Optional[str]:
        tokens = self.check_command.split()
        if len(tokens) >= 3 and tokens[0] in ("bun", "npm", "pnpm", "yarn") and tokens[1] == "run":
            return self.package_scripts().get(tokens[2])
        return None

    def package_scripts(self) -> Dict[str, str]:
        if not self.has("package.json"):
            return {}
        try:
            package = json.loads(self.read("package.json"))
        except ValueError:
            return {}
        scripts = package.get("scripts") if isinstance(package, dict) else None
        return {str(k): str(v) for k, v in scripts.items()} if isinstance(scripts, dict) else {}


# --------------------------------------------------------------------------
# Results and rules


@dataclass
class Result:
    status: str  # pass, fail, na, manual, excepted
    detail: str = ""
    count: Optional[int] = None


def ok(detail: str = "") -> Result:
    return Result("pass", detail)


def bad(detail: str) -> Result:
    return Result("fail", detail)


def na(detail: str) -> Result:
    return Result("na", detail)


def counted(count: int, detail: str = "") -> Result:
    return Result("count", detail, count)


@dataclass(frozen=True)
class Rule:
    id: str
    applies: str  # see applies_to(): all, web, service, ... or several joined by +
    level: str  # must, should, or playbook (an item judged when its feature ships; outside the score)
    kind: str  # auto, ratchet, manual
    title: str
    check: Optional[Callable[[Repo], Result]] = None
    older: Optional[str] = None  # the level for a repository that predates the standard, when it differs
    blocks: bool = True  # False: a failure is counted and reported, and never fails the run ("What may block")
    trial: Optional[str] = None  # a `must` new in a release: "REPOSITORY YYYY-MM-DD", where it was tried for a week first


def applies_to(rule: Rule, repo: Repo) -> bool:
    """`applies` is one condition or several joined by `+`, all of which must hold."""
    conditions: Dict[str, Callable[[], bool]] = {
        "all": lambda: True,
        "web": lambda: repo.is_web,
        # Two writers: the UI builder writes the screens for a designer, Claude the rest (the lane rules).
        "builder": lambda: repo.is_web and repo.writers == "two",
        "service": lambda: repo.is_web and repo.back_end == "service",
        "cloud": lambda: repo.is_web and repo.back_end == "lovable-cloud",
        "deployed": lambda: repo.deployed,
        "no-web": lambda: not repo.is_web,
        "app": lambda: repo.is_web or repo.deployed,
        "split": lambda: bool(repo.record.get("app_repositories")),
        "public": lambda: repo.exposure == "public",
        # A commercial app: the owner's category 1, the one place Dependabot runs (DEP-5, standard 3.7).
        "commercial": lambda: repo.category == "public-business",
        # An internal web app: a front end on the owner's own network. It releases once a day by date (VER-7, VER-8).
        "internal": lambda: repo.category == "private-lan" and repo.is_web,
        "lan": lambda: repo.exposure == "lan",
        "accounts": lambda: repo.flag("accounts"),
        # Unstated, an app with accounts is taken to have passwords and to hold data.
        "passwords": lambda: repo.flag("passwords", repo.flag("accounts")),
        "data": lambda: repo.flag("stores_data", repo.flag("accounts")),
        "phone": lambda: repo.record.get("phone_apps") in ("planned", "shipping"),
        # Home apps: on the home network, or running nowhere (the owner's "home apps first", 2026-10-13).
        "home": lambda: repo.exposure in ("lan", "none"),
        "notifications": lambda: repo.flag("notifications"),
        "licensing": lambda: repo.flag("licensing"),
        "previews": lambda: repo.flag("previews"),
        # Help is owed by a public app and by a home app with more than one role.
        "help": lambda: repo.exposure == "public"
        or (isinstance(repo.record.get("roles"), dict) and len(repo.record["roles"]) > 1),
    }
    return all(conditions[part]() for part in rule.applies.split("+"))


# checks: repository ---------------------------------------------------------


def repo_1(repo: Repo) -> Result:
    readme = repo.first("README.md")
    if not readme:
        return bad("no README.md")
    if len(repo.read(readme).strip()) < 200:
        return bad("README.md is under 200 characters")
    return ok()


def repo_2(repo: Repo) -> Result:
    if not repo.has(".gitignore"):
        return bad("no .gitignore")
    if "settings.local.json" not in repo.read(".gitignore"):
        return bad(".gitignore does not ignore .claude/settings.local.json")
    return ok()


def repo_10(repo: Repo) -> Result:
    """REPO-10: agent worktrees are git-ignored, so a scratch checkout never reaches a commit, a linter or a formatter."""
    if not repo.has(".gitignore"):
        return bad("no .gitignore")
    if re.search(r"(?m)^/?(\.claude/)?worktrees/?\s*$", repo.read(".gitignore")):
        return ok()
    return bad(".gitignore does not ignore .claude/worktrees/ (or worktrees/)")


def repo_11(repo: Repo) -> Result:
    """REPO-11: the kit's `scripts/tidy.py` is in the repository and `CLAUDE.md` names it."""
    if not repo.has("scripts/tidy.py"):
        return bad("scripts/tidy.py is missing (a kit update brings it)")
    if "tidy.py" not in repo.read("CLAUDE.md"):
        return bad("CLAUDE.md does not name scripts/tidy.py")
    return ok()


def repo_12(repo: Repo) -> Result:
    """REPO-12: the kit's `scripts/issue_hygiene.py` is in the repository and `CLAUDE.md` names it."""
    if not repo.has("scripts/issue_hygiene.py"):
        return bad("scripts/issue_hygiene.py is missing (a kit update brings it)")
    if "issue_hygiene.py" not in repo.read("CLAUDE.md"):
        return bad("CLAUDE.md does not name scripts/issue_hygiene.py")
    return ok()


def repo_3(repo: Repo) -> Result:
    if re.search(r"end_of_line\s*=\s*lf", repo.read(".editorconfig")) and repo.has(".editorconfig"):
        return ok(".editorconfig")
    if repo.has(".gitattributes") and "eol=lf" in repo.read(".gitattributes"):
        return ok(".gitattributes")
    return bad("neither .editorconfig nor .gitattributes sets LF line endings")


def repo_5(repo: Repo) -> Result:
    template = repo.first(
        ".github/pull_request_template.md",
        "pull_request_template.md",
        "docs/pull_request_template.md",
    )
    return ok(template or "") if template else bad("no pull request template")


def repo_8(repo: Repo) -> Result:
    found = repo.first("LICENSE", "LICENSE.md", "LICENSE.txt", "COPYING")
    return ok(found or "") if found else bad("no LICENSE file")


# checks: agent instructions -------------------------------------------------


def agent_1(repo: Repo) -> Result:
    if not repo.has("CLAUDE.md"):
        return bad("no CLAUDE.md")
    command = repo.check_command
    if command not in repo.read("CLAUDE.md"):
        return bad(f"CLAUDE.md does not name the check command `{command}`")
    return ok()


def agent_2(repo: Repo) -> Result:
    path = ".claude/settings.json"
    if not repo.has(path):
        return bad(f"no {path}")
    try:
        settings = json.loads(repo.read(path))
    except ValueError as error:
        return bad(f"{path} is not valid JSON: {error}")
    permissions = settings.get("permissions") if isinstance(settings, dict) else None
    deny = permissions.get("deny") if isinstance(permissions, dict) else None
    if not any(".env" in str(entry) for entry in (deny if isinstance(deny, list) else [])):
        return bad(f"{path} does not deny reading .env files")
    return ok()


# checks: CI -----------------------------------------------------------------


def ci_1(repo: Repo) -> Result:
    command = repo.check_command
    tokens = command.split()
    if len(tokens) >= 3 and tokens[0] in ("bun", "npm", "pnpm", "yarn") and tokens[1] == "run":
        if tokens[2] in repo.package_scripts():
            return ok(f"package.json script `{tokens[2]}`")
        return bad(f"package.json has no script `{tokens[2]}`")
    if tokens and tokens[0] == "make":
        return ok("Makefile") if repo.first("Makefile") else bad("no Makefile")
    script = repo.check_command_file()
    return ok(script) if script else bad(f"`{command}` names no file in the repository")


def ci_2(repo: Repo) -> Result:
    workflows = repo.workflows()
    if not workflows:
        return bad("no workflow in .github/workflows")
    command = repo.check_command
    for name, text in workflows.items():
        if command in strip_comments(text):
            return ok(name)
    return bad(f"no workflow runs `{command}`")


def ci_3(repo: Repo) -> Result:
    workflows = repo.workflows()
    if not workflows:
        return bad("no workflow in .github/workflows")
    loose = [name for name, text in workflows.items() if workflow_triggers(text).get("push") is False]
    if loose:
        return bad("runs on every push: " + ", ".join(sorted(loose)))
    return ok()


def ci_4(repo: Repo) -> Result:
    workflows = repo.workflows()
    if not workflows:
        return bad("no workflow in .github/workflows")
    missing = [name for name, text in workflows.items() if not re.search(r"(?m)^\s*permissions\s*:", text)]
    return bad("no `permissions`: " + ", ".join(sorted(missing))) if missing else ok()


def ci_5(repo: Repo) -> Result:
    unpinned = []
    for name, text in repo.workflows().items():
        for ref in re.findall(r"(?m)^\s*-?\s*uses\s*:\s*([^\s#]+)", strip_comments(text)):
            ref = ref.strip("'\"")
            if ref.startswith(("./", "docker://")):
                continue
            if not re.search(r"@[0-9a-f]{40}\Z", ref):
                unpinned.append(f"{name}: {ref}")
    return counted(len(unpinned), "; ".join(unpinned[:5]))


def ci_7(repo: Repo) -> Result:
    workflows = repo.workflows()
    if not workflows:
        return bad("no workflow in .github/workflows")
    allowed = repo.ci_runners
    wrong = []
    for name, text in workflows.items():
        for labels in runner_label_sets(text):
            if labels is None:
                wrong.append(f"{name}: a runner that cannot be read (write its labels out)")
            elif not any(entry <= labels for entry in allowed):
                wrong.append(f"{name}: {', '.join(sorted(labels))}")
    return bad("runner not in ci_runners: " + "; ".join(wrong[:5])) if wrong else ok()


# Ways a job stops a process it did not start, or tests against a server it did not start. On a host that runs
# several jobs at once, each of these takes down or borrows another job's server.
SHARED_HOST_HAZARDS = re.compile(
    r"\blsof\s+-t|\bfuser\s+-k|\bkill-port\b|\bpkill\b|\bkillall\b|reuseExistingServer\s*:\s*true\b"
)
CI_CODE = re.compile(r"(\A|/)(scripts|e2e|tests|bin)/|(\A|/)playwright[^/]*\.config\.[a-z]+\Z|\A\.github/workflows/")


def ci_10(repo: Repo) -> Result:
    hits: Dict[str, int] = {}
    for name in repo.files:
        if not CI_CODE.search(name) or name in TEMPLATE_OWNED or name.endswith(".md"):
            continue
        for line in repo.read(name).splitlines():
            if line.lstrip().startswith(("#", "//", "*")):
                continue
            if SHARED_HOST_HAZARDS.search(line):
                hits[name] = hits.get(name, 0) + 1
    top = sorted(hits.items(), key=lambda item: (-item[1], item[0]))[:3]
    return counted(sum(hits.values()), ", ".join(f"{name} {count}" for name, count in top))


XDIST_MANIFEST = re.compile(r"(?:^|/)(?:pyproject\.toml|requirements[^/]*\.txt|uv\.lock|poetry\.lock|Pipfile(?:\.lock)?|setup\.cfg|tox\.ini)\Z")
XDIST_CONFIG = re.compile(r"(?:^|/)(?:pyproject\.toml|pytest\.ini|tox\.ini|setup\.cfg)\Z")
XDIST_FIXED = re.compile(r"""(?<![\w-])(?:-n|--numprocesses)(?:\s*=\s*|\s+|(?=\d))['"]?([1-9]\d*)(?!\w)""")
XDIST_ADDOPTS_LIST = re.compile(r"""["']-n["']\s*,\s*["']?([1-9]\d*)""")
XDIST_ENV = "PYTEST_XDIST_AUTO_NUM_WORKERS"


def ci_14(repo: Repo) -> Result:
    """CI-14: pytest-xdist runs `-n auto`; the runner's environment says how many, no repository does."""
    if not any(XDIST_MANIFEST.search(n) and "pytest-xdist" in repo.read(n).lower() for n in repo.files):
        return na("pytest-xdist is not used")
    texts: Dict[str, str] = dict(repo.workflows())
    script = repo.check_command_file()
    if script:
        texts[script] = repo.read(script)
    texts["check_command"] = repo.check_command + "\n" + (repo.check_command_package_script() or "")
    hits: List[str] = []
    for name, text in sorted(texts.items()):
        for line in re.sub(r"\\\n", " ", text).splitlines():
            code = line.split("#")[0]
            fixed = XDIST_FIXED.search(code)
            if XDIST_ENV in code:
                hits.append(f"{name}: sets {XDIST_ENV}")
            elif "pytest" in code and fixed:
                hits.append(f"{name}: a fixed -n {fixed.group(1)}")
    for name in repo.files:
        if XDIST_CONFIG.search(name) and "addopts" in repo.read(name):
            text = re.sub(r"#.*", "", repo.read(name))
            found = XDIST_FIXED.search(text) or XDIST_ADDOPTS_LIST.search(text)
            if found:
                hits.append(f"{name}: addopts with a fixed -n {found.group(1)}")
    if hits:
        return bad("a worker count is written in the repository (the runner sets it): " + "; ".join(hits[:4]))
    return ok()


CHECKERS = ("ruff", "black", "isort", "flake8", "pylint", "mypy", "pyright", "eslint", "prettier", "biome", "tsc",
            "golangci-lint", "shellcheck")
CHECKER_WORD = {name: re.compile(rf"(?<![\w./-]){re.escape(name)}(?![\w-])") for name in CHECKERS}


def ci_15(repo: Repo) -> Result:
    """CI-15: every linter, formatter or type checker a workflow or `.pre-commit-config.yaml` runs, the check command runs
    too, so "it passed `scripts/check.sh`" means it passes CI (Issue #129)."""
    workflows = repo.workflows()
    if not workflows:
        return na("no workflow")
    entry = repo.check_command_file()
    in_check = repo.check_command_text()
    elsewhere = [strip_comments(text) for name, text in workflows.items() if name != entry]
    for name in repo.files:
        if name.endswith(".pre-commit-config.yaml") or name == ".pre-commit-config.yaml":
            elsewhere.append(strip_comments(repo.read(name)))
    elsewhere_text = "\n".join(elsewhere)
    # A workflow line that runs the check command itself is not "elsewhere": drop those lines.
    command = repo.check_command
    elsewhere_text = "\n".join(line for line in elsewhere_text.splitlines() if command not in line)
    missing = [tool for tool, word in CHECKER_WORD.items() if word.search(elsewhere_text) and not word.search(in_check)]
    if missing:
        return bad("CI runs but the check command does not: " + ", ".join(missing))
    return ok()


def ci_8(repo: Repo) -> Result:
    missing = [
        name
        for name, text in repo.workflows().items()
        if "pull_request" in workflow_triggers(text) and not re.search(r"(?m)^\s*concurrency\s*:", text)
    ]
    return bad("no `concurrency`: " + ", ".join(sorted(missing))) if missing else ok()


# checks: dependencies -------------------------------------------------------


def _manifest_dirs(repo: Repo) -> Dict[str, str]:
    """{folder: 'js' | 'py'} for every folder that declares dependencies."""
    found: Dict[str, str] = {}
    for name in repo.files:
        if "node_modules/" in name:
            continue
        folder, _, base = name.rpartition("/")
        if base == "package.json":
            found[folder] = "js"
        elif base == "pyproject.toml" and re.search(r"(?m)^\s*dependencies\s*=", repo.read(name)):
            found.setdefault(folder, "py")
        elif re.fullmatch(r"requirements[^/]*\.txt", base):
            found.setdefault(folder, "py")  # a project that keeps its dependencies in requirements files (realm-weaver)
    return found


REQUIREMENT_LINE = re.compile(r"^\s*(-r|-c|--|#|$)")


def pinned_requirements(repo: Repo, prefix: str) -> Tuple[List[str], List[str]]:
    """(requirements files whose every requirement is pinned `==`, the others) under `prefix`. A range is not a lock."""
    pinned: List[str] = []
    loose: List[str] = []
    for name in repo.files:
        if not re.match(re.escape(prefix) + r"requirements[^/]*\.txt\Z", name):
            continue
        lines = [l.split("#")[0].strip() for l in repo.read(name).splitlines()]
        lines = [l for l in lines if l and not REQUIREMENT_LINE.match(l)]
        (pinned if lines and all(re.search(r"==", l) for l in lines) else loose).append(name)
    return pinned, loose


def dep_1(repo: Repo) -> Result:
    manifests = _manifest_dirs(repo)
    if not manifests:
        return na("no dependency manifest")
    problems = []
    for folder, kind in sorted(manifests.items()):
        prefix = f"{folder}/" if folder else ""
        if kind == "js":
            managers = {JS_LOCKFILES[lock] for lock in JS_LOCKFILES if repo.has(prefix + lock)}
            if not managers:
                problems.append(f"{prefix}package.json has no lockfile")
            elif len(managers) > 1:
                problems.append(f"{prefix or './'} has lockfiles of {', '.join(sorted(managers))}")
        else:
            locks = [lock for lock in PY_LOCKFILES if repo.has(prefix + lock)]
            pinned, loose = pinned_requirements(repo, prefix)
            if not locks and not pinned:
                what = ", ".join(loose) + " pins no exact versions (ranges are not a lock)" if loose else f"{prefix}pyproject.toml has no lockfile"
                problems.append(what)
    return bad("; ".join(problems)) if problems else ok()


def dep_2(repo: Repo) -> Result:
    manifests = _manifest_dirs(repo)
    if not manifests:
        return na("no dependency manifest")
    text = repo.check_text()
    if FROZEN_INSTALL.search(text):
        return ok()
    # pip installs from a requirements file that pins every version: that file is the lockfile.
    pinned = [n for folder in manifests for n in pinned_requirements(repo, f"{folder}/" if folder else "")[0]]
    for name in pinned:
        base = name.rpartition("/")[2]
        if re.search(r"\bpip3? (?:install|sync)\b[^\n]*-r\s+\S*" + re.escape(base), text) or re.search(r"\buv pip sync\b[^\n]*" + re.escape(base), text):
            return ok(f"installs from {name}")
    return bad("CI does not install from the lockfile with a frozen or locked flag (or pip -r a fully pinned requirements file)")


def npmrc_settings(text: str) -> Dict[str, List[str]]:
    """The top-level settings of an `.npmrc`, each with every value it is given (`key[]=` is the key `key`).

    npm reads the file as ini: `;` and `#` open a comment line, a value may be quoted, the key is matched exactly,
    and a key under a `[section]` heading is not a setting at all (tried with npm 11.19.1, Issue #236).
    """
    found: Dict[str, List[str]] = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            break
        if not line or line[0] in ";#" or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        found.setdefault(key[:-2] if key.endswith("[]") else key, []).append(value)
    return found


NPM_AGE_SINCE = "npm obeys min-release-age from 11.10.0 (`npm --version`); an older npm ignores the line in silence"


def npm_release_age(repo: Repo, folder: str) -> Optional[str]:
    """What is wrong with the release-age setting of the npm project in `folder`, or None.

    npm 11.10 and later read `min-release-age` (a number of DAYS) from the `.npmrc` beside the `package.json` they
    work in; the file of a folder above is not read. `before` in the same file wins over it, and a
    `min-release-age-exclude` that names a pattern of wildcards alone exempts every package (npm splits each value
    on commas). A value is never repeated in the detail unless it is a plain number: a line joined to the next by
    mistake can carry a registry token, and the detail goes to the CI log and the scorecards.
    """
    name = (folder + "/" if folder else "") + ".npmrc"
    if not repo.has(name):
        return f"no {name} (min-release-age=1)"
    settings = npmrc_settings(repo.read(name))
    values = settings.get("min-release-age")
    if not values:
        return f"{name} sets no min-release-age"
    if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,9})?", values[-1]):
        return f"{name}: min-release-age is not a number of days"
    if float(values[-1]) < 1:
        return f"{name}: min-release-age is {values[-1]}, under 1 (the unit is days)"
    if "before" in settings:
        return f"{name} also sets `before`, which npm obeys in place of min-release-age"
    patterns = [part.strip() for value in settings.get("min-release-age-exclude", []) for part in value.split(",")]
    if any(part and not part.strip("*?/") for part in patterns):
        return f"{name}: min-release-age-exclude exempts every package"
    return None


def dep_3(repo: Repo) -> Result:
    if any(JS_LOCKFILES.get(name.rpartition("/")[2]) == "bun" for name in repo.files):
        found = re.search(r"(?m)^\s*minimumReleaseAge\s*=\s*(\d+)", repo.read("bunfig.toml"))
        if not found:
            return bad("bunfig.toml sets no minimumReleaseAge")
        if int(found.group(1)) < 86400:
            return bad(f"minimumReleaseAge is {found.group(1)}, under 86400")
        return ok()
    # A project npm installs (Issue #236): no bun lockfile anywhere, and a `package-lock.json` beside a `package.json`
    # somewhere other than the kit's `e2e/`. That folder alone decides nothing: every web app has it, a bun app
    # included, and a bun app is read as before. Each npm folder is then judged by its own `.npmrc`, `e2e/` too,
    # because that is the only one npm reads there.
    folders = sorted(
        name.rpartition("/")[0]
        for name in repo.files
        if name.rpartition("/")[2] == "package-lock.json" and "node_modules/" not in name and repo.has(name[: -len("package-lock.json")] + "package.json")
    )
    if not [folder for folder in folders if folder != KIT_TEST_FOLDER]:
        return na("not a bun or npm project")
    problems = [problem for problem in (npm_release_age(repo, folder) for folder in folders) if problem]
    return bad("; ".join(problems) + ". " + NPM_AGE_SINCE) if problems else ok()


def dep_5(repo: Repo) -> Result:
    config = repo.first(".github/dependabot.yml", ".github/dependabot.yaml")
    if not config:
        return bad("no .github/dependabot.yml")
    text = repo.read(config)
    listed = set(re.findall(r"package-ecosystem\s*:\s*[\"']?([a-z-]+)", text))
    wanted = []
    if repo.workflows():
        wanted.append(("github-actions", {"github-actions"}))
    kinds = set(_manifest_dirs(repo).values())
    if "js" in kinds:
        wanted.append(("npm or bun", {"npm", "bun"}))
    if "py" in kinds:
        wanted.append(("pip or uv", {"pip", "uv"}))
    missing = [label for label, names in wanted if not names & listed]
    return bad("dependabot does not cover: " + ", ".join(missing)) if missing else ok()


# checks: tests --------------------------------------------------------------

def test_1(repo: Repo) -> Result:
    if not repo.source_files():
        return na("no source files")
    tests = [name for name in repo.files if is_test_file(name)]
    return ok(f"{len(tests)} test files") if tests else bad("no test files")


def test_2(repo: Repo) -> Result:
    if not repo.source_files():
        return na("no source files")
    for name in repo.files:
        base = name.rpartition("/")[2]
        if re.search(r"coverage[-_]?(floor|baseline|ratchet)", base, re.I):
            return ok(name)
        if re.match(r"(vitest|vite|jest)\.config\.", base) and re.search(
            r"thresholds|coverageThreshold", repo.read(name)
        ):
            return ok(name)
        if re.match(r"\.(c8rc|nycrc)", base):
            return ok(name)
        if base in ("pyproject.toml", ".coveragerc", "setup.cfg") and "fail_under" in repo.read(name):
            return ok(name)
    if re.search(r"--(cov-)?fail-under", repo.check_text()):
        return ok("fail-under flag in the checks")
    return bad("no coverage floor is configured")


# Names of coverage tools. Only a use counts: an import, a require, a package dependency, a reporter entry in the
# Playwright configuration, or a call to Playwright's coverage API. The bare word does not (NYC and Istanbul are
# cities in test data).
COVERAGE_PACKAGE = r"(?:nyc|c8|istanbul[\w-]*|@istanbuljs/[\w-]+|monocart-[\w-]+|v8-to-istanbul|[\w-]*plugin-istanbul)"
COVERAGE_IMPORT = re.compile(r"""(?:\bfrom\s+|\brequire\(\s*|\bimport\(\s*|\bimport\s+)['"]""" + COVERAGE_PACKAGE + r"""(?:/[^'"]*)?['"]""")
COVERAGE_REPORTER = re.compile(r"""['"]""" + COVERAGE_PACKAGE + r"""(?:/[^'"]*)?['"]""")
COVERAGE_CALL = re.compile(r"\.(?:startJSCoverage|stopJSCoverage|startCSSCoverage|stopCSSCoverage)\b|\bpage\.coverage\b|\bcollectCoverage\b")
COVERAGE_CODE = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")


def test_7(repo: Repo) -> Result:
    """TEST-7: no coverage tool wraps the browser tests (the kit's own folder is the template's and is not read)."""
    folder = [n for n in repo.files if n.startswith("e2e/") and not n.startswith("e2e/kit/") and "node_modules/" not in n]
    if not folder:
        return na("no browser-test folder")
    found = []
    for name in folder:
        base = name.rpartition("/")[2]
        text = None
        if base == "package.json":
            try:
                data = json.loads(repo.read(name))
            except ValueError:
                continue
            packages = {k for key in ("dependencies", "devDependencies", "optionalDependencies") for k in (data.get(key) or {})}
            if any(re.fullmatch(COVERAGE_PACKAGE, k) for k in packages):
                found.append(name)
        elif name.endswith(COVERAGE_CODE):
            text = repo.read(name)
            is_config = re.match(r"playwright[^/]*\.config\.", base) is not None
            if COVERAGE_IMPORT.search(text) or COVERAGE_CALL.search(text) or (is_config and COVERAGE_REPORTER.search(text)):
                found.append(name)
    return bad("coverage tooling in " + ", ".join(sorted(found)[:5])) if found else ok()


def test_8(repo: Repo) -> Result:
    """TEST-8: `coverage_exclude` in the record is a list of patterns, each with a reason."""
    entries = repo.record.get("coverage_exclude")
    if entries is None:
        return ok("no exclusion list, so every file counts")
    if not isinstance(entries, list):
        return bad("coverage_exclude is not a list")
    missing = [
        str(e.get("pattern", e) if isinstance(e, dict) else e)
        for e in entries
        if not (isinstance(e, dict) and str(e.get("pattern", "")).strip() and str(e.get("reason", "")).strip())
    ]
    return bad("no pattern or no reason: " + ", ".join(missing[:5])) if missing else ok(f"{len(entries)} patterns, each with a reason")


def test_3(repo: Repo) -> Result:
    sources = repo.source_files()
    has_ts = sum(name.endswith((".ts", ".tsx")) for name in sources) >= TYPED_LANGUAGE_FILES
    has_py = sum(name.endswith(".py") for name in sources) >= TYPED_LANGUAGE_FILES
    if not has_ts and not has_py:
        return na("too little TypeScript or Python to judge")
    problems = []
    if has_ts:
        configs = [n for n in repo.files if re.match(r"(.*/)?tsconfig[^/]*\.json\Z", n) and "node_modules/" not in n]
        if not any(re.search(r'"strict"\s*:\s*true', repo.read(n)) for n in configs):
            problems.append("no tsconfig sets \"strict\": true")
    if has_py:
        typed = (
            any("[tool.mypy]" in repo.read(n) or "[tool.pyright]" in repo.read(n) for n in repo.files if n.endswith("pyproject.toml"))
            or repo.first("mypy.ini", "pyrightconfig.json") is not None
        )
        if not typed:
            problems.append(f"no mypy or pyright configuration: add a mypy.ini with `strict = True` and `files = ...`, and {MYPY_HOW}")
    return bad("; ".join(problems)) if problems else ok()


STRICT_TS = re.compile(r'"strict"\s*:\s*true')
STRICT_PY = re.compile(r"(?im)^\s*strict\s*=\s*true\b|typeCheckingMode\"?\s*[:=]\s*\"strict\"")
PY_TYPE_CONFIG = re.compile(r"\[tool\.(?:mypy|pyright)\]|(?m:^\[mypy)")


def type_1(repo: Repo) -> Result:
    """TYPE-1: the type checker TEST-3 asks for is strict AND the check command runs it (Issue #71). TEST-3 alone
    passes on a configuration file nothing runs."""
    sources = repo.source_files()
    has_ts = sum(name.endswith((".ts", ".tsx")) for name in sources) >= TYPED_LANGUAGE_FILES
    has_py = sum(name.endswith(".py") for name in sources) >= TYPED_LANGUAGE_FILES
    if not has_ts and not has_py:
        return na("too little TypeScript or Python to judge")
    text = repo.check_text()
    problems = []
    if has_ts:
        configs = [n for n in repo.files if re.match(r"(.*/)?tsconfig[^/]*\.json\Z", n) and "node_modules/" not in n]
        if any(STRICT_TS.search(repo.read(n)) for n in configs) and not re.search(r"\btsc\b|\btypecheck\b|\btype-check\b", text):
            problems.append("a strict tsconfig, but CI never runs tsc")
    if has_py:
        configured = [n for n in repo.files if n.endswith(("pyproject.toml", "mypy.ini", "setup.cfg"))
                      and PY_TYPE_CONFIG.search(repo.read(n))] + [n for n in repo.files if n.endswith("pyrightconfig.json")]
        if configured and not re.search(r"\b(mypy|pyright)\b", text):
            problems.append("a Python type configuration, but CI never runs mypy or pyright: run the one the project configured "
                            f"in scripts/check.sh. For mypy, with a mypy.ini at the root (`strict = True`, `files = ...`), {MYPY_HOW}")
        elif configured and not any(STRICT_PY.search(repo.read(n)) for n in configured):
            problems.append("the Python type checker is not set to strict")
    return bad("; ".join(problems)) if problems else ok()


def test_4(repo: Repo) -> Result:
    if not repo.workflows():
        return bad("no workflow in .github/workflows")
    return ok() if LINT_TOOLS.search(repo.check_text()) else bad("CI runs no lint or format check")


def sec_1(repo: Repo) -> Result:
    if not repo.workflows():
        return bad("no workflow in .github/workflows")
    return ok() if SECRET_SCANNERS.search(repo.check_text()) else bad("CI runs no secret scan")


MIGRATION_FILE = re.compile(r"(?:^|/)supabase/migrations/(\d+)_[^/]+\.sql\Z")


def mig_1(repo: Repo) -> Result:
    """MIG-1: Supabase migration versions are unique and real UTC times (Issue #125). Sessions typed versions by hand
    and produced duplicates and hour 24; `scripts/migration-new.py` makes one from the clock."""
    import datetime

    versions: Dict[str, List[str]] = {}
    for name in repo.files:
        found = MIGRATION_FILE.search(name)
        if found:
            versions.setdefault(found.group(1), []).append(name)
    if not versions:
        return na("no Supabase migrations")
    problems = []
    for version, names in sorted(versions.items()):
        if len(names) > 1:
            problems.append(f"{version} is used by {len(names)} files")
        if len(version) == 14:
            try:
                datetime.datetime.strptime(version, "%Y%m%d%H%M%S")
            except ValueError:
                problems.append(f"{version} is not a real date and time")
    return bad("; ".join(problems[:4])) if problems else ok(f"{len(versions)} migrations")


# checks: work tracking ------------------------------------------------------


PROGRESS_FILE = re.compile(r"(?i)(\A|/)(roadmap|todo|to-do|backlog)(\.[a-z]+)?\Z")
CHECKLIST_ITEM = re.compile(r"(?m)^\s*(?:[-*+]|\d+[.)])\s*\[[ xX]\]")
POINTER_LINES = 12  # a pointer to the issues is a few lines; more than this is a list kept in a file


def work_4(repo: Repo) -> Result:
    kept = []
    for name in repo.files:
        if not PROGRESS_FILE.search(name):
            continue
        text = repo.read(name)
        lines = sum(1 for line in text.splitlines() if line.strip())
        if CHECKLIST_ITEM.search(text):
            kept.append(f"{name} (has checklist items)")
        elif lines > POINTER_LINES:
            kept.append(f"{name} ({lines} lines; a pointer is at most {POINTER_LINES})")
    return bad("progress kept in a file: " + "; ".join(sorted(kept)[:5])) if kept else ok()


# checks: logging -------------------------------------------------------------

# Outside services an app can send logs, errors or usage to, and how each shows up among the dependencies.
LOG_SERVICE_PACKAGES = {
    "sentry": r"@sentry/|sentry[-_]sdk",
    "posthog": r"posthog",
    "datadog": r"dd-trace|ddtrace|datadog",
    "logrocket": r"logrocket",
    "bugsnag": r"bugsnag",
    "rollbar": r"rollbar",
    "new relic": r"newrelic",
    "honeycomb": r"honeycombio|@honeycombio/",
    "mixpanel": r"mixpanel",
    "amplitude": r"@amplitude/|amplitude-analytics",
    "segment": r"@segment/|analytics-node|segment-analytics",
    "logtail": r"logtail|@logtail/",
}
# The same, for a service that is reached from the code with no package of its own.
LOG_SERVICE_CODE = {
    "sentry": r"\bsentry_sdk\b|from\s+[\"']@sentry/",
    "lovable": r"__lovableEvents|__lovableReportRuntimeError",
}
# Approved in general by the owner, and still needing his permission in each project that uses them.
PROVISIONAL_LOG_SERVICES = ("sentry",)


def _dependency_names(repo: Repo) -> List[str]:
    names: List[str] = []
    for name in repo.files:
        base = name.rpartition("/")[2]
        if "node_modules/" in name:
            continue
        if base == "package.json":
            try:
                data = json.loads(repo.read(name))
            except ValueError:
                continue
            if isinstance(data, dict):
                for table in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
                    if isinstance(data.get(table), dict):
                        names.extend(str(key) for key in data[table])
        elif base == "pyproject.toml" or re.match(r"requirements[^/]*\.txt\Z", base):
            names.extend(re.findall(r"(?m)^\s*[\"']?([A-Za-z0-9][A-Za-z0-9._-]*)", repo.read(name)))
    return names


def log_services_in_use(repo: Repo) -> List[str]:
    """The outside logging, error and usage services the project's dependencies or code reach."""
    found = set()
    names = "\n".join(_dependency_names(repo)).lower()
    for service, pattern in LOG_SERVICE_PACKAGES.items():
        if re.search(pattern, names):
            found.add(service)
    for name in repo.source_files():
        if name.endswith(CHECKER_NAME):
            continue  # the checker names these services in order to look for them
        text = repo.read(name)
        for service, pattern in LOG_SERVICE_CODE.items():
            if service not in found and re.search(pattern, text):
                found.add(service)
    return sorted(found)


def approved_log_services(repo: Repo) -> List[str]:
    """Services the record names with who approved them and when. An entry without both does not count."""
    entries = repo.record.get("log_services", [])
    approved = []
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and all(isinstance(entry.get(key), str) and entry[key].strip() for key in ("name", "approved_by", "date")):
            approved.append(entry["name"].strip().lower())
    return approved


def log_3(repo: Repo) -> Result:
    approved = approved_log_services(repo)
    unnamed = [service for service in log_services_in_use(repo) if service not in approved]
    notes = []
    for service in unnamed:
        if service in PROVISIONAL_LOG_SERVICES:
            notes.append(f"{service} (approved in general; still needs the owner's permission for this project)")
        else:
            notes.append(service)
    return counted(len(unnamed), "not in log_services: " + ", ".join(notes) if notes else "")


# checks: outbound traffic and temporary files ------------------------------

# Packages that reach an outside service while the app runs, beyond the logging services LOG-3 counts.
OUTBOUND_PACKAGES = {
    "segment": r"(?m)^(@segment/|analytics-node$|analytics-python$)",
    "mixpanel": r"(?m)^mixpanel",
    "amplitude": r"(?m)^(@amplitude/|amplitude)",
    "google-analytics": r"(?m)^(react-ga|react-ga4|@next/third-parties|vue-gtag|ga-4-react)",
    "datadog": r"(?m)^(@datadog/|dd-trace$|ddtrace$|datadog$)",
    "new-relic": r"(?m)^(newrelic$|@newrelic/)",
    "logrocket": r"(?m)^logrocket",
    "hotjar": r"(?m)^(@hotjar/|react-hotjar)",
    "bugsnag": r"(?m)^(@bugsnag/|bugsnag)",
    "rollbar": r"(?m)^rollbar",
    "openai": r"(?m)^(openai$|@openai/)",
    "anthropic": r"(?m)^(anthropic$|@anthropic-ai/sdk$)",
    "hugging-face-hub": r"(?m)^(huggingface[-_]hub$|@huggingface/)",
    "gradio": r"(?m)^gradio$",
    "streamlit": r"(?m)^streamlit$",
}
# An address in a string in the code. A comment's link is not a call, so commented lines are skipped.
URL_IN_STRING = re.compile(r"[\"'`](?:https?|wss?)://([A-Za-z0-9.-]+)")
COMMENT_LINE = re.compile(r"^\s*(#|//|\*|/\*|<!--)")
NOT_OUTBOUND = re.compile(
    r"(^|\.)(localhost|example\.(com|org|net)|[a-z0-9-]+\.(test|invalid|example|local|internal)|int\.butters\.me)$"  # site-literal-ok: the owner's LAN domain stays built in
    r"|^127\.|^10\.|^192\.168\.|^172\.(1[6-9]|2\d|3[01])\.|^0\.0\.0\.0$"
    r"|^(www\.w3\.org|json\.schemastore\.org)$"  # XML and JSON namespaces, never fetched by the app
)


LAN_DOMAIN = re.compile(r"\A[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+\Z")


def lan_domains(repo: Repo) -> List[str]:
    """The project's own home-network domains from `lan_domains` in the record; a malformed list counts as none."""
    value = repo.record.get("lan_domains", [])
    if not isinstance(value, list) or not all(isinstance(d, str) and LAN_DOMAIN.match(d) for d in value):
        return []
    return list(value)


def not_outbound(repo: Repo, host: str) -> bool:
    """True for a host that is not an outside service: the built-in list, or a listed `lan_domains` domain or subdomain."""
    host = host.lower().rstrip(".")
    return bool(NOT_OUTBOUND.search(host)) or any(host == d or host.endswith("." + d) for d in lan_domains(repo))


def approved_outbound(repo: Repo) -> Tuple[List[str], List[str]]:
    """(hosts, package names) the record approves under `outbound`: host, purpose, approved_by and date."""
    entries = repo.record.get("outbound", [])
    hosts: List[str] = []
    packages: List[str] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or not all(
            isinstance(entry.get(key), str) and entry[key].strip() for key in ("purpose", "approved_by", "date")
        ):
            continue
        if isinstance(entry.get("host"), str):
            hosts.append(entry["host"].strip().lower())
        if isinstance(entry.get("package"), str):
            packages.append(entry["package"].strip().lower())
    return hosts, packages + approved_log_services(repo)


def outbound_hosts_in_code(repo: Repo) -> Dict[str, List[str]]:
    """{host: [files]} for addresses outside the home network written in strings in the app's code."""
    found: Dict[str, List[str]] = {}
    for name in repo.source_files():
        if name.endswith(CHECKER_NAME) or name.startswith((".github/", "docs/")) or name.endswith(TEMPLATE_OWNED):
            continue
        for line in repo.read(name).splitlines():
            if COMMENT_LINE.match(line):
                continue
            for host in URL_IN_STRING.findall(line):
                host = host.lower().rstrip(".")
                if "." not in host:
                    continue  # a placeholder in an example (`http://name:port`), never an internet address
                if not not_outbound(repo, host) and name not in found.setdefault(host, []):
                    found[host].append(name)
    return found


def net_4(repo: Repo) -> Result:
    hosts, packages = approved_outbound(repo)
    names = "\n".join(_dependency_names(repo)).lower()
    unlisted = [
        f"package {service}" for service, pattern in OUTBOUND_PACKAGES.items()
        if re.search(pattern, names) and service not in packages
    ]
    for host, files in sorted(outbound_hosts_in_code(repo).items()):
        if host not in hosts and not any(host.endswith("." + h) for h in hosts):
            unlisted.append(f"`{host}` ({files[0]})")
    return counted(len(unlisted), "not in outbound: " + ", ".join(unlisted) if unlisted else "")


FIXED_TMP = re.compile(r"[\"'`](/tmp/[A-Za-z0-9_.-]+)")
# A path on another machine is not this program's temporary file: the line is an ssh, scp or rsync command.
REMOTE_COMMAND = re.compile(r"(^|[\s;&|(])(ssh|scp|rsync|sftp)\s")


def tmp_2(repo: Repo) -> Result:
    found: Dict[str, int] = {}
    for name in repo.files:
        if (
            not name.endswith(SCRIPT_SUFFIXES + (".tsx", ".jsx", ".yml", ".yaml"))
            or name.endswith(CHECKER_NAME)
            or "node_modules/" in name
        ):
            continue
        for line in repo.read(name).splitlines():
            if not COMMENT_LINE.match(line) and FIXED_TMP.search(line) and not REMOTE_COMMAND.search(line):
                found[name] = found.get(name, 0) + 1
    where = ", ".join(f"{n} {c}" for n, c in sorted(found.items())[:5])
    return counted(sum(found.values()), where)


def tmp_5(repo: Repo) -> Result:
    places = [repo.check_command_file() or "", *repo.workflows()]
    clean = r"git status --porcelain|git diff --exit-code"
    for name in places:
        if name and re.search(clean, repo.read(name)):
            return ok(name)
    if re.search(clean, repo.check_command_package_script() or ""):
        return ok("the package script")
    return bad("neither the check command nor CI checks that the checks left the checkout clean")


# checks: layout and record --------------------------------------------------


def layout_1(repo: Repo) -> Result:
    if repo.record_error:
        return bad(repo.record_error)
    record = repo.record
    problems = []
    if not isinstance(record.get("standard_version"), str):
        problems.append("standard_version")
    layers = record.get("layers")
    if not (isinstance(layers, list) and "base" in layers and all(layer in ("base", "web") for layer in layers)):
        problems.append("layers")
    elif "web" not in layers and repo.looks_like_web():
        # Copier never rewrites standard.json, so a front end added later
        # has to be recorded by hand. Without this the web rules would
        # silently not apply.
        problems.append("layers (the repository has a front end, the record says it has none)")
    if not (isinstance(record.get("check_command"), str) and record["check_command"].strip()):
        problems.append("check_command")
    runners = record.get("ci_runners")
    if not (isinstance(runners, list) and runners and all(isinstance(r, str) for r in runners)):
        problems.append("ci_runners")
    return bad("missing or wrong in standard.json: " + ", ".join(problems)) if problems else ok()


NEVER_EXCEPTED = ("LAYOUT-1", "LAYOUT-2")  # the record and its exceptions cannot waive themselves


def read_exceptions(repo: Repo) -> Tuple[Dict[str, str], List[str]]:
    """({rule: reason} for complete entries, [what is wrong with the others])."""
    exceptions = repo.record.get("exceptions", [])
    if not isinstance(exceptions, list):
        return {}, ["exceptions is not a list"]
    known = {rule.id for rule in RULES}
    valid: Dict[str, str] = {}
    problems: List[str] = []
    for index, entry in enumerate(exceptions):
        rule = entry.get("rule") if isinstance(entry, dict) else None
        if not isinstance(rule, str) or not re.fullmatch(r"[A-Z0-9]+-\d+", rule):
            problems.append(f"entry {index + 1}: no rule")
            continue
        if rule not in known:
            # A waiver of a rule an earlier version had (3.0 retired the manual rules): stale, not wrong.
            valid.setdefault("__stale__", "")
            valid["__stale__"] += ("" if not valid["__stale__"] else ", ") + rule
            continue
        wrong = [key for key in ("reason", "approved_by") if not (isinstance(entry.get(key), str) and entry[key].strip())]
        if not re.match(r"\d{4}-\d{2}-\d{2}\Z", str(entry.get("date", ""))):
            wrong.append("date")
        if rule in NEVER_EXCEPTED:
            problems.append(f"{rule}: cannot be excepted")
        elif wrong:
            problems.extend(f"{rule}: no {key}" for key in wrong)
        else:
            valid[rule] = entry["reason"].strip()
    return valid, problems


def layout_2(repo: Repo) -> Result:
    valid, problems = read_exceptions(repo)
    stale = valid.pop("__stale__", "")
    if problems:
        return bad("; ".join(problems))
    note = f"{len(valid)} recorded"
    if stale:
        note += f"; stale, for rules an earlier version had, ignored (delete when convenient): {stale}"
    return ok(note)


RESERVED_ROOT = ("package.json", "index.html", "tsconfig.json")


def layout_3(repo: Repo) -> Result:
    if repo.record.get("predates_standard") is True:
        return ok("not asked of a repository that predates the standard")
    taken = [name for name in RESERVED_ROOT if repo.has(name)]
    taken += [name for name in repo.files if re.match(r"vite\.config\.[a-z]+\Z", name)]
    taken += [folder for folder in ("src/", "public/") if repo.under(folder)]
    return bad("the root holds: " + ", ".join(sorted(taken))) if taken else ok()


def layout_4(repo: Repo) -> Result:
    if not repo.has(".copier-answers.yml"):
        return bad("no .copier-answers.yml")
    if not re.search(r"(?m)^_commit\s*:", repo.read(".copier-answers.yml")):
        return bad(".copier-answers.yml records no template version")
    return ok()


# checks: deployed projects --------------------------------------------------


def ops_1(repo: Repo) -> Result:
    endpoint = repo.path_setting("version_endpoint")
    if not endpoint:
        return bad("paths.version_endpoint is not set")
    needle = endpoint.strip("/")
    in_names = needle.replace(".", "[.]")
    for name in repo.source_files():
        if needle in name or in_names in name or endpoint in repo.read(name):
            return ok(name)
    return bad(f"nothing in the source mentions {endpoint}")


BUILDER_FILE_LIMIT = 10 * 1024 * 1024  # the UI builder's repository rejects a larger file, and has removed one


def lane_11(repo: Repo) -> Result:
    large = []
    for name in repo.files:
        try:
            size = (repo.root / name).stat().st_size
        except OSError:
            continue
        if size > BUILDER_FILE_LIMIT:
            large.append(f"{name} ({size // (1024 * 1024)} MB)")
    return bad("over 10 MB: " + ", ".join(sorted(large)[:5])) if large else ok()


def ops_6(repo: Repo) -> Result:
    if repo.record.get("back_end_in_repo") is True:
        return ok("not asked: the back end is in this repository, so the two halves are one commit")
    if not repo.has("api-requires.json"):
        return bad("no api-requires.json")
    try:
        value = json.loads(repo.read("api-requires.json")).get("min_api_revision")
    except (ValueError, AttributeError):
        return bad("api-requires.json is not a JSON object")
    if not isinstance(value, int) or isinstance(value, bool):
        return bad("min_api_revision is not a whole number")
    return ok(f"min_api_revision {value}")


# checks: lanes --------------------------------------------------------------


def lane_1(repo: Repo) -> Result:
    if not repo.has("AGENTS.md"):
        return bad("no AGENTS.md")
    if not re.search(r"(?im)^#{1,6}\s.*\b(lanes?|who owns|ownership)\b", repo.read("AGENTS.md")):
        return bad("AGENTS.md has no section on lanes (a heading with \"Lanes\" or \"Who owns what\")")
    return ok()


def lane_3(repo: Repo) -> Result:
    if repo.record_error:
        return bad(repo.record_error)
    problems = []
    lanes = repo.record.get("lanes")
    if not (isinstance(lanes, dict) and isinstance(lanes.get("builder"), list) and lanes["builder"]):
        problems.append("lanes.builder")
    if repo.record.get("back_end") not in ("service", "lovable-cloud"):
        problems.append("back_end")
    return bad("missing or wrong in standard.json: " + ", ".join(problems)) if problems else ok()


def builder_commits(repo: Repo, revision_args: List[str]) -> Optional[List[Tuple[str, List[str]]]]:
    """[(short sha, files)] for commits by the UI builder, newest first.

    --cc lists what a merge commit itself changed; --no-renames lists both
    ends of a move, so moving a file out of a protected folder is seen.
    """
    log = git(
        repo.root, "log", "--cc", "--no-renames", "--relative", "--name-only", "--format=%x00%h%x09%an", *revision_args
    )
    if log is None:
        return None
    authors = [name.strip().lower() for name in repo.builder_authors]
    commits = []
    for chunk in log.split("\0")[1:]:
        header, _, body = chunk.partition("\n")
        sha, _, author = header.partition("\t")
        if author.strip().lower() in authors:
            commits.append((sha, [line for line in body.splitlines() if line.strip()]))
    return commits


def out_of_lane(repo: Repo, commits: List[Tuple[str, List[str]]], lane: str = "closed") -> List[Tuple[str, str]]:
    """The UI builder's changes to paths that are closed to it, or to paths it may write only under an override."""
    return [(sha, path) for sha, files in commits if not repo.lane_excuse(sha) for path in files if repo.builder_lane(path) == lane]


def lane_4(repo: Repo) -> Result:
    commits = builder_commits(repo, ["-n", str(HISTORY_DEPTH)])
    if commits is None:
        return na("no git history")
    strays = out_of_lane(repo, commits)
    areas: Dict[str, int] = {}
    for _, path in strays:
        area = "/".join(path.split("/")[:2]) if "/" in path else path
        areas[area] = areas.get(area, 0) + 1
    top = sorted(areas.items(), key=lambda item: (-item[1], item[0]))[:5]
    detail = f"{len(commits)} builder commits in the last {HISTORY_DEPTH} commits, merges included"
    if top:
        detail += "; outside its lanes: " + ", ".join(f"{area} {count}" for area, count in top)
    overridden = len(out_of_lane(repo, commits, "override"))
    if overridden:
        detail += f"; under the owner's override or by a slip, not counted: {overridden}"
    return counted(len(strays), detail)


def lane_5(repo: Repo) -> Result:
    if "--lane-guard" in repo.check_text():
        return ok()
    return bad("neither a workflow nor the check command runs --lane-guard")


# checks: data layer and interface -------------------------------------------


def _count_in(repo: Repo, files: List[str], pattern: "re.Pattern[str]", by_line: bool = False) -> Result:
    total = 0
    worst: List[Tuple[int, str]] = []
    for name in files:
        text = repo.read(name)
        hits = sum(1 for line in text.splitlines() if pattern.search(line)) if by_line else len(pattern.findall(text))
        if hits:
            total += hits
            worst.append((hits, name))
    worst.sort(key=lambda item: (-item[0], item[1]))
    return counted(total, ", ".join(f"{name} {hits}" for hits, name in worst[:3]))


def data_1(repo: Repo) -> Result:
    return _count_in(repo, repo.screen_files((".ts", ".tsx", ".js", ".jsx")), NETWORK_CALL)


def data_6(repo: Repo) -> Result:
    files = repo.screen_files((".ts", ".tsx", ".js", ".jsx", ".css"))
    files += [name for name in ("index.html", "src/styles.css", "src/index.css") if repo.has(name) and name not in files]
    return _count_in(repo, files, REMOTE_ASSET, by_line=True)


def data_7(repo: Repo) -> Result:
    found = repo.under("supabase/")
    return bad(f"supabase/ holds {len(found)} files") if found else ok()


def ui_1(repo: Repo) -> Result:
    return ok() if repo.has("components.json") else bad("no components.json")


def ui_2(repo: Repo) -> Result:
    return _count_in(repo, repo.screen_files((".tsx", ".jsx")), RAW_CONTROL)


def ui_3(repo: Repo) -> Result:
    return _count_in(repo, repo.screen_files((".tsx", ".jsx")), HEX_COLOUR)


def _template_end(text: str, start: int) -> int:
    """Where the template literal whose opening backtick is just before `start` ends. The code in a `${...}` is walked
    with its own strings, comments and nested templates, so a backtick in there does not end the outer literal.
    `braces` holds, for each `${` still open, how many `{` deep its code is: a list, not the call stack, so a file of
    a thousand nested templates is read like any other."""
    at = start
    braces: List[int] = []
    in_text = True  # in the text of a template; False: in the code of the innermost `${`
    while True:
        if in_text:
            part = MAGIC_TEMPLATE_PART.search(text, at)
            if part is None:
                return len(text)
            at = part.end()
            if part.group() == "`":
                if not braces:
                    return at
                in_text = False  # a template inside code ended: back to that code
            elif part.group() == "${":
                braces.append(1)
                in_text = False
        else:
            token = MAGIC_TEMPLATE_CODE.search(text, at)
            if token is None:
                return len(text)
            at = token.end()
            if token.group() == "`":
                in_text = True
            elif token.group() == "{":
                braces[-1] += 1
            elif token.group() == "}":
                braces[-1] -= 1
                if not braces[-1]:
                    braces.pop()
                    in_text = True


def magic_code(text: str, python: bool) -> str:
    """`text` with every comment removed and every string, docstring and template literal replaced by `""`."""
    if python:
        return MAGIC_PYTHON_TOKEN.sub(lambda token: "" if token.group().startswith("#") else '""', text)
    kept: List[str] = []
    at = 0
    while True:
        token = MAGIC_SCRIPT_TOKEN.search(text, at)
        if token is None:
            kept.append(text[at:])
            return "".join(kept)
        kept.append(text[at:token.start()])
        at = _template_end(text, token.end()) if token.group() == "`" else token.end()
        if not token.group().startswith(("//", "/*")):
            kept.append('""')


def magic_code_method_1(text: str, python: bool) -> str:
    """Method 1 (see MAGIC_METHOD_1_STRING): strings replaced first, then block comments removed, then each line's
    comment. An apostrophe in a comment pairs with the next quote; that fault is the method, and is kept."""
    if python:
        text = MAGIC_METHOD_1_DOCSTRING.sub("", text)
    text = MAGIC_METHOD_1_STRING.sub('""', text)
    text = MAGIC_METHOD_1_BLOCK_COMMENT.sub("", text)
    return "\n".join(re.sub(r"#.*" if python else r"//.*", "", line) for line in text.splitlines())


def magic_numbers(text: str, python: bool, clean: Callable[[str, bool], str] = magic_code) -> int:
    """Numbers in `text` that are neither named nor on the allowed list. Docstrings, strings and comments are
    removed first (by `clean`), so a sentence is never counted."""
    total = 0
    for line in clean(text, python).splitlines():
        if MAGIC_CONSTANT.match(line):
            continue
        total += sum(1 for number in MAGIC_NUMBER.findall(line) if float(number) not in MAGIC_ALLOWED)
    return total


def code_1(repo: Repo, clean: Callable[[str, bool], str] = magic_code) -> Result:
    total = 0
    worst: List[Tuple[int, str]] = []
    unread: List[str] = []
    for name in repo.source_files():
        if not name.endswith(MAGIC_SUFFIXES) or MAGIC_SKIP_FILE.search(name):
            continue
        try:
            hits = magic_numbers(repo.read(name), name.endswith(".py"), clean)
        except RecursionError:  # one file the counter cannot read costs that file's count, never the whole check
            unread.append(name)
            continue
        if hits:
            total += hits
            worst.append((hits, name))
    worst.sort(key=lambda item: (-item[0], item[1]))
    detail = ", ".join(f"{name} {hits}" for hits, name in worst[:3])
    if unread:
        detail += ("; " if detail else "") + f"not counted, too deeply nested to read: {', '.join(unread[:3])}"
    return counted(total, detail)


# checks: input limits -------------------------------------------------------

JS_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
JS_REGEX_BEFORE = "(,=:[!&|?{;"  # after one of these a `/` opens a regular expression, not a division
JS_CHAIN_STEP = re.compile(r"\s*\??\.\s*([A-Za-z_$][\w$]*)\s*\(")
ZOD_STRING = re.compile(r"\bz\s*\.\s*(?:coerce\s*\.\s*)?(?:string|email|url)\s*\(")
ZOD_TRIGGER = re.compile(r"\bz\s*\.")
# What bounds a Zod string's length. `.email()`, `.url()`, `.datetime()`, `.time()`, `.cuid()`, `.cuid2()`,
# `.base64()`, `.min()`, `.refine()` and `.transform()` do not: each accepts a text of any length.
ZOD_BOUNDS = frozenset({"max", "length", "uuid", "guid", "ulid", "nanoid", "date", "ip", "ipv4", "ipv6"})
SUPABASE_FROM = re.compile(r"\.\s*from\s*\(")
SUPABASE_STORAGE = re.compile(r"\bstorage\s*\??\s*\Z")  # `supabase.storage.from(bucket)` is a file store, not a table
SUPABASE_WRITES = frozenset({"insert", "update", "upsert", "delete"})
BROWSER_SOURCE = re.compile(r"\Asrc/")  # the front end of a web project is the root `src/`; `backend/src/` is not
SERVER_SOURCE = re.compile(r"\.(?:server|functions)\.[a-z]+\Z|(?:^|/)(?:server|functions)/")


def js_code(text: str) -> Tuple[str, Dict[int, str]]:
    """`text` with the inside of every string, template, comment and regular expression blanked (same length, same
    lines), and the regular expressions that were blanked, by where each began. What is left is code alone, so a
    bracket or a `.max(` inside a string or a comment is never read as one."""
    out = list(text)
    regexes: Dict[int, str] = {}
    size = len(text)
    i = 0
    last = ""  # the last character of code, to tell a regular expression from a division
    while i < size:
        char = text[i]
        if char in "\"'`":
            j = i + 1
            while j < size and text[j] != char and (char == "`" or text[j] != "\n"):
                j += 2 if text[j] == "\\" else 1
            for k in range(i + 1, min(j, size)):
                if out[k] != "\n":
                    out[k] = " "
            i, last = j + 1, char
        elif text.startswith("//", i):
            j = text.find("\n", i)
            j = size if j < 0 else j
            out[i:j] = " " * (j - i)
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = size if j < 0 else j + 2
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
        elif char == "/" and (last == "" or last in JS_REGEX_BEFORE):
            j, in_class = i + 1, False
            while j < size and text[j] != "\n" and (in_class or text[j] != "/"):
                if text[j] == "\\":
                    j += 1
                elif text[j] == "[":
                    in_class = True
                elif text[j] == "]":
                    in_class = False
                j += 1
            if j < size and text[j] == "/":
                regexes[i] = text[i + 1:j]
                out[i + 1:j] = " " * (j - i - 1)
                i, last = j + 1, "/"
            else:
                i, last = i + 1, char  # no closing slash on the line: a division after all
        else:
            if not char.isspace():
                last = char
            i += 1
    return "".join(out), regexes


def _js_close(code: str, start: int) -> int:
    """The index just after the bracket that closes the one at `start`, in text `js_code` has blanked."""
    depth = 0
    for i in range(start, len(code)):
        if code[i] in "([{":
            depth += 1
        elif code[i] in ")]}":
            depth -= 1
            if depth == 0:
                return i + 1
    return len(code)


def js_chain(code: str, start: int) -> List[Tuple[str, int]]:
    """The methods chained onto the call whose opening bracket is at `start`: `(name, where its arguments begin)`,
    in order, across lines. The chain ends at the first thing that is not `.name(`."""
    steps: List[Tuple[str, int]] = []
    i = _js_close(code, start)
    while True:
        step = JS_CHAIN_STEP.match(code, i)
        if not step:
            return steps
        steps.append((step.group(1), step.end()))
        i = _js_close(code, step.end() - 1)


def bounded_pattern(source: str) -> bool:
    """True when a regular expression can only match a text of limited length: anchored at both ends, no `*`, `+` or
    open-ended `{n,}`, and no alternative at the top level (`^a|b$` matches any text that begins with a)."""
    if not (source.startswith("^") and source.endswith("$") and not source.endswith("\\$")):
        return False
    plain = re.sub(r"\[(?:\\.|[^\]\\])*\]", "C", re.sub(r"\\.", "E", source))
    if re.search(r"[*+]|\{\d*,\}", plain):
        return False
    depth = 0
    for char in plain:
        depth += char == "("
        depth -= char == ")"
        if char == "|" and depth == 0:
            return False
    return True


def unbounded_zod_strings(text: str) -> int:
    """Zod string schemas in `text` (`z.string()`, `z.coerce.string()`, `z.email()`, `z.url()`) whose own chain holds
    no length bound: none of ZOD_BOUNDS and no `.regex()` with a bounded pattern."""
    if not ZOD_TRIGGER.search(text):
        return 0
    code, regexes = js_code(text)
    total = 0
    for found in ZOD_STRING.finditer(code):
        bounded = False
        for name, at in js_chain(code, found.end() - 1):
            if name in ZOD_BOUNDS:
                bounded = True
            elif name == "regex":
                begins = at + len(code[at:]) - len(code[at:].lstrip())
                bounded = bounded or bounded_pattern(regexes.get(begins, ""))
        total += not bounded
    return total


def _field_bound(call: Any) -> bool:
    return isinstance(call, ast.Call) and any(keyword.arg == "max_length" for keyword in call.keywords)


def _unbounded_str(annotation: Any) -> bool:
    """True when a Pydantic field's annotation holds a `str` that nothing in the annotation bounds."""
    if isinstance(annotation, ast.Name):
        return annotation.id == "str"
    if isinstance(annotation, ast.Call):  # constr(max_length=...)
        named = annotation.func.attr if isinstance(annotation.func, ast.Attribute) else getattr(annotation.func, "id", "")
        return named == "constr" and not _field_bound(annotation)
    if isinstance(annotation, ast.BinOp):  # str | None
        return _unbounded_str(annotation.left) or _unbounded_str(annotation.right)
    if isinstance(annotation, ast.Subscript):
        outer = annotation.value.attr if isinstance(annotation.value, ast.Attribute) else getattr(annotation.value, "id", "")
        inner = annotation.slice
        parts = list(inner.elts) if isinstance(inner, ast.Tuple) else [inner]
        if outer == "Literal":
            return False
        if outer == "Annotated":  # Annotated[str, Field(max_length=...)] or StringConstraints(max_length=...)
            return bool(parts) and _unbounded_str(parts[0]) and not any(_field_bound(part) for part in parts[1:])
        return any(_unbounded_str(part) for part in parts)
    return False


def unbounded_pydantic_strings(text: str) -> Optional[int]:
    """`str` fields with no `max_length` in the Pydantic models of a Python file: classes that derive from
    `BaseModel`, or from a model defined earlier in the same file. None when Python 3.9 cannot parse the file."""
    if "BaseModel" not in text:
        return 0
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    models = {"BaseModel"}
    total = 0
    for node in ast.walk(tree):  # breadth first, so a class is met after the ones above it at the same depth
        if not isinstance(node, ast.ClassDef):
            continue
        bases = {base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "") for base in node.bases}
        if not bases & models:
            continue
        models.add(node.name)
        for line in node.body:
            if isinstance(line, ast.AnnAssign) and _unbounded_str(line.annotation):
                value = line.value
                is_field = isinstance(value, ast.Call) and (
                    value.func.attr if isinstance(value.func, ast.Attribute) else getattr(value.func, "id", "")) == "Field"
                total += not (is_field and _field_bound(value))
    return total


def _counted_files(counts: List[Tuple[int, str]], note: str = "") -> Result:
    counts.sort(key=lambda item: (-item[0], item[1]))
    detail = ", ".join(f"{name} {hits}" for hits, name in counts[:3])
    return counted(sum(hits for hits, _ in counts), "; ".join(part for part in (detail, note) if part))


def sec_11(repo: Repo) -> Result:
    """SEC-11: input schemas bound their strings (Issue #230). Counted: Zod string schemas and Pydantic `str` fields
    with no length bound, outside tests and outside the screens (a screen is not a server entry point)."""
    screens = set(repo.screen_files(JS_SUFFIXES))
    counts: List[Tuple[int, str]] = []
    unread = 0
    for name in repo.source_files():
        if name.endswith(JS_SUFFIXES) and name not in screens:
            hits: Optional[int] = unbounded_zod_strings(repo.read(name))
        elif name.endswith(".py"):
            hits = unbounded_pydantic_strings(repo.read(name))
            unread += hits is None
        else:
            continue
        if hits:
            counts.append((hits, name))
    return _counted_files(counts, f"{unread} Python file(s) with models could not be parsed and are not counted" if unread else "")


def sec_12(repo: Repo) -> Result:
    """SEC-12: the browser's own writes to the database may not grow in number (Issue #230). Counted: `.from(...)`
    chains with `.insert(`, `.update(`, `.upsert(` or `.delete(` in the front end's code (the root `src/`), outside
    server code: a `.server.` or `.functions.` file, a `server/` or `functions/` folder, and the record's `server` lane."""
    server_lane = repo.lanes.get("server", [])
    counts: List[Tuple[int, str]] = []
    for name in repo.source_files():
        if not (name.endswith(JS_SUFFIXES) and BROWSER_SOURCE.search(name)):
            continue
        if SERVER_SOURCE.search(name) or matches_any(name, server_lane):
            continue
        text = repo.read(name)
        if not SUPABASE_FROM.search(text):
            continue
        code, _ = js_code(text)
        hits = sum(
            1 for found in SUPABASE_FROM.finditer(code)
            if not SUPABASE_STORAGE.search(code, max(0, found.start() - 40), found.start())
            and SUPABASE_WRITES.intersection(step for step, _ in js_chain(code, found.end() - 1))
        )
        if hits:
            counts.append((hits, name))
    return _counted_files(counts)


TEXT_CAP_TEST = "supabase/tests/kit_text_columns_capped.test.sql"
# SHA-256 of the kit's test with its two marked blocks emptied (`text_cap_parts`). A test in claude-repo-template
# keeps it equal to the file the template ships, so a project's copy that differs anywhere else is seen.
TEXT_CAP_BODY = "92d81e2b7fd3fc5e0bee2deee6cec0bbc04cabf8c2568a48f570d8a6772d6550"
TEXT_CAP_BLOCK = re.compile(r"(?ms)^([ \t]*-- (switch|exceptions):begin[^\n]*\n)(.*?)(^[ \t]*-- \2:end)")
TEXT_CAP_EXCEPTION = re.compile(r"\A,\s*'([^'\s]+\.[^'\s]+)'\Z")
SQL_TESTS_RUN = re.compile(r"\bsupabase\s+(?:db\s+test|test\s+db)\b|\bpg_prove\b")


def text_cap_parts(text: str) -> Optional[Tuple[str, str, List[str]]]:
    """The kit's column-cap test in three parts: the SHA-256 of everything outside its two marked blocks, what the
    `switch` block holds, and the lines of the `exceptions` block. Line endings, spaces at the end of a line and blank
    lines at the end of the file are not compared: an editor or a formatter changes them. None when a block's marks
    are missing (a block written twice leaves its extra marks in the hashed part, so it is seen there)."""
    text = "\n".join(line.rstrip() for line in text.split("\n")).rstrip("\n") + "\n"  # rstrip drops CRLF's \r too
    blocks = {found.group(2): found.group(3) for found in TEXT_CAP_BLOCK.finditer(text)}
    if sorted(blocks) != ["exceptions", "switch"]:
        return None
    body = TEXT_CAP_BLOCK.sub(lambda found: found.group(1) + found.group(4), text)
    lines = [line.strip() for line in blocks["exceptions"].split("\n") if line.strip()]
    return hashlib.sha256(body.encode("utf-8")).hexdigest(), blocks["switch"].strip(), lines


def uncapped_columns(repo: Repo) -> Tuple[List[str], int]:
    """The columns the owner excused from SEC-10 (`uncapped_columns` in the record), and how many entries do not
    count. An entry needs `column` (`table.column`), `reason`, `approved_by` and `date`."""
    entries = repo.record.get("uncapped_columns")
    entries = entries if isinstance(entries, list) else []
    keys = ("column", "reason", "approved_by", "date")
    valid = [
        entry["column"].strip() for entry in entries
        if isinstance(entry, dict) and all(isinstance(entry.get(key), str) and entry[key].strip() for key in keys)
        and re.fullmatch(r"[^'\s.]+\.[^'\s.]+", entry["column"].strip())
    ]
    return valid, len(entries) - len(valid)


def sec_10(repo: Repo) -> Result:
    """SEC-10: the database caps every text and JSON column a client can write (Issue #230). The kit's SQL test
    reads the database's catalog; the checker decides that the test is the kit's, switched on, holds exactly the
    owner's exceptions, and is run."""
    if not repo.under("supabase/"):
        return na("no supabase/ folder")
    if not repo.has(TEXT_CAP_TEST):
        return bad(f"{TEXT_CAP_TEST} is missing (a kit update brings it to a web project whose back end is Lovable Cloud)")
    parts = text_cap_parts(repo.read(TEXT_CAP_TEST))
    if parts is None or parts[0] != TEXT_CAP_BODY:
        return bad(f"{TEXT_CAP_TEST} differs from the kit's copy outside its two marked blocks (a kit update restores it)")
    _, switch, lines = parts
    problems = []
    if switch:
        problems.append("the test is switched off: delete the `todo` line between its switch marks, then cap or record each column it names")
    recorded, invalid = uncapped_columns(repo)
    if invalid:
        problems.append(f"{invalid} entr{'y' if invalid == 1 else 'ies'} of `uncapped_columns` lack `column` (table.column), `reason`, `approved_by` or `date`")
    listed = [found.group(1) for found in map(TEXT_CAP_EXCEPTION.match, lines) if found]
    if len(listed) != len(lines):
        problems.append("the test's exceptions block holds a line that is not `, 'table.column'`")
    if sorted(listed) != sorted(recorded):
        only_test = sorted(set(listed) - set(recorded))
        only_record = sorted(set(recorded) - set(listed))
        problems.append(
            "the test's exceptions and the record's `uncapped_columns` differ ("
            + "; ".join(part for part in (
                f"only in the test: {', '.join(only_test[:4])}" if only_test else "",
                f"only in the record: {', '.join(only_record[:4])}" if only_record else "",
                "an entry is repeated" if not (only_test or only_record) else "") if part)
            + "): the block holds one line `, 'table.column'` for each recorded entry")
    if not SQL_TESTS_RUN.search(repo.check_text()):
        problems.append("neither a workflow nor the check command runs the SQL tests (`supabase test db` or `pg_prove`)")
    return bad("; ".join(problems)) if problems else ok(f"{len(recorded)} recorded exception(s)")


SQL_TEST_FILE = re.compile(r"(?:^|/)tests?/(?:.*/)?[^/]+\.sql\Z")
SQL_DOLLAR_QUOTE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")


def sql_without_comments(text: str) -> str:
    """`text` with its `--` and `/* */` comments blanked, in one pass. A quoted string ('...') or dollar-quoted body
    ($$...$$) is kept whole, so `'uploads/*'` opens no comment. An unclosed `/*` or quote is read as plain text."""
    out: List[str] = []
    size = len(text)
    i = start = 0
    no_close = size + 1  # where the last failed search for "*/" began: none is after it, so later "/*" need no search
    while i < size:
        char = text[i]
        if char == "-" and text.startswith("--", i):
            end = text.find("\n", i)
            end = size if end < 0 else end
            out.append(text[start:i])
            start = i = end
        elif char == "/" and text.startswith("/*", i):
            end = -1 if i >= no_close else text.find("*/", i + 2)
            if end < 0:
                no_close = min(no_close, i)
                i += 2
                continue
            out.append(text[start:i] + " ")
            start = i = end + 2
        elif char == "'":
            end = i + 1
            while True:
                end = text.find("'", end)
                if end < 0 or not text.startswith("''", end):
                    break
                end += 2
            i = i + 1 if end < 0 else end + 1
        elif char == "$":
            tag = SQL_DOLLAR_QUOTE.match(text, i)
            end = text.find(tag.group(0), tag.end()) if tag else -1
            i = i + 1 if end < 0 else end + len(tag.group(0))  # type: ignore[union-attr]
        else:
            i += 1
    out.append(text[start:])
    return "".join(out)
# pgTAP's ways of running a statement to see whether the database accepts or refuses it.
SQL_GUARD_PROBE = re.compile(r"\b(?:throws_ok|throws_like|throws_ilike|throws_matching|throws_imatching|lives_ok)\s*\(", re.I)
# Naming the role the statements run as: SET [LOCAL|SESSION] ROLE x (not NONE or DEFAULT), SET SESSION AUTHORIZATION,
# set_config('role', ...), and the Supabase test helpers' authenticate_as.
SQL_ROLE_SET = re.compile(
    r"\bset\s+(?:local\s+|session\s+)?role\s*(?!(?:to\s+|=\s*)?(?:none|default)\b)(?:to\s+|=\s*)?['\"\w]"
    r"|\bset\s+(?:local\s+|session\s+)?session\s+authorization\s+(?!default\b)['\"\w]"
    r"|\bset_config\s*\(\s*'role'|\bauthenticate_as\w*\s*\(", re.I)


def test_14(repo: Repo) -> Result:
    """TEST-14: a test for a guard runs as the role that triggers it (Issue #230). Counted: SQL test files that run a
    statement to see whether the database refuses it and never set the role they run as, so they ran as the
    database's owner, for whom grants and row policies do not hold."""
    tests = [name for name in repo.files if SQL_TEST_FILE.search(name)]
    if not tests:
        return na("no SQL tests")
    flagged = []
    for name in tests:
        code = sql_without_comments(repo.read(name))
        if SQL_GUARD_PROBE.search(code) and not SQL_ROLE_SET.search(code):
            flagged.append(name)
    return counted(len(flagged), ", ".join(flagged[:3]))


def mobile_1(repo: Repo) -> Result:
    configs = [n for n in repo.files if re.search(r"(^|/)playwright[^/]*\.config\.[a-z]+\Z", n)]
    if not configs:
        return bad("no Playwright configuration")
    if not any(re.search(r"webkit|iPhone|Safari", repo.read(n)) for n in configs):
        return bad("no Playwright project uses WebKit")
    if not re.search(r"playwright", repo.check_text(), re.I):
        return bad("CI does not run Playwright")
    return ok(configs[0])


def mobile_3(repo: Repo) -> Result:
    return _count_in(repo, repo.screen_files((".tsx", ".jsx", ".css")), VIEWPORT_HEIGHT)


def mobile_10(repo: Repo) -> Result:
    return _count_in(repo, repo.screen_files((".tsx", ".jsx")), EAGER_IMAGE)


# A title ends at the quote that opened it, so an apostrophe inside double quotes does not cut it (#59).
JOURNEY = re.compile(r"(?m)^\s*test(?:\.only)?\(\s*([\"'`])((?:\\.|(?!\1).)*)\1")
FULL_SUITE = re.compile(r"test\.describe(?:\.\w+)?\(\s*([\"'`])(?:\\.|(?!\1).)*@full")
SMOKE_JOURNEYS = 5


def test_9(repo: Repo) -> Result:
    """TEST-9: on a pull request the browser tests are the kit's gates and at most five journeys of the project's own.

    A journey is a `test(` in the project's own `e2e/**/*.spec.ts` (not the kit's) whose title is not tagged `@full`;
    a file whose `describe` is tagged `@full` is nightly as a whole. CI runs the pull request stage with
    `--grep-invert @full`, so this is the count it runs."""
    journeys: Dict[str, int] = {}
    for name in repo.files:
        if not re.match(r"(e2e|tests/e2e)/.*\.spec\.ts$", name) or "/kit/" in name or "node_modules/" in name:
            continue
        text = repo.read(name)
        if FULL_SUITE.search(text):
            continue
        count = sum(1 for _, title in JOURNEY.findall(text) if "@full" not in title)
        if count:
            journeys[name] = count
    total = sum(journeys.values())
    if total <= SMOKE_JOURNEYS:
        return ok(f"{total} journeys on a pull request" if total else "no journeys of the project's own")
    where = ", ".join(f"{n} {c}" for n, c in sorted(journeys.items(), key=lambda item: -item[1])[:5])
    return bad(f"{total} journeys on a pull request, {SMOKE_JOURNEYS} at most: tag the rest @full ({where})")


def reading_grade(text: str) -> Tuple[float, int]:
    """(Flesch-Kincaid grade, words) of Markdown prose: code, headings, tables and link targets left out."""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    lines = [l for l in text.splitlines() if not l.lstrip().startswith(("#", "|", "<", "!["))]
    prose = " ".join(lines)
    prose = re.sub(r"`[^`]*`", " ", prose)
    prose = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", prose)
    words = re.findall(r"[A-Za-z][A-Za-z'-]*", prose)
    sentences = max(1, len([s for s in re.split(r"[.!?]+", prose) if s.strip()]))
    if not words:
        return 0.0, 0

    def syllables(word: str) -> int:
        groups = len(re.findall(r"[aeiouy]+", word.lower()))
        if word.lower().endswith("e") and groups > 1 and not word.lower().endswith(("le", "ee")):
            groups -= 1
        return max(1, groups)

    grade = 0.39 * len(words) / sentences + 11.8 * sum(syllables(w) for w in words) / len(words) - 15.59
    return round(grade, 1), len(words)


READING_GRADE = 11
MIN_WORDS_TO_MEASURE = 30


def a11y_7(repo: Repo) -> Result:
    """A11Y-7: help written for the people who use the app reads at the owner's grade (11) or lower."""
    found = []
    for name in repo.files:
        parts = name.split("/")
        if "help" not in parts[:-1] or not name.endswith(".md") or "node_modules/" in name:
            continue
        grade, words = reading_grade(repo.read(name))
        if words >= MIN_WORDS_TO_MEASURE and grade > READING_GRADE:
            found.append(f"{name} grade {grade}")
    if found:
        return bad(f"above grade {READING_GRADE}: " + ", ".join(found[:5]))
    return ok("no help files to measure" if not any("help" in n.split("/")[:-1] and n.endswith(".md") for n in repo.files) else f"grade {READING_GRADE} or lower")


def a11y_2(repo: Repo) -> Result:
    baseline = repo.path_setting("a11y_baseline")
    if baseline and not repo.has(baseline):
        return bad(f"{baseline} does not exist")
    if not baseline:
        guesses = [n for n in repo.files if re.search(r"a11y-baseline[^/]*\.json\Z", n)]
        if not guesses:
            return bad("no accessibility baseline file")
        baseline = guesses[0]
    packages = [n for n in repo.files if n.rpartition("/")[2] == "package.json" and "node_modules/" not in n]
    if not any("axe-core" in repo.read(n) for n in packages):
        return bad("axe-core is in no package.json")
    return ok(baseline)


def a11y_3(repo: Repo) -> Result:
    registry = repo.path_setting("control_registry")
    if registry:
        return ok(registry) if repo.has(registry) else bad(f"{registry} does not exist")
    if repo.has("e2e/registry.ts"):
        return ok("e2e/registry.ts (not yet named in standard.json)")
    return bad("paths.control_registry is not set")


def i18n_1(repo: Repo) -> Result:
    candidates = [n for n in repo.files if n.endswith((".html", ".tsx", ".jsx")) and "node_modules/" not in n]
    for name in candidates:
        text = repo.read(name)
        if "<html" in text:
            if re.search(r"<html[^>]*\blang=", text):
                return ok(name)
            return bad(f"{name}: <html> has no lang")
    return bad("no <html> element found")


# checks: added in version 0.2 -------------------------------------------------

# A same-day fix of an internal app adds `+N` (npm) or `.postN` (Python), as scripts/daily_release.py writes it (VER-7).
VERSION_FORMAT = re.compile(r"\A20\d\d\.(?:[1-9]|1[0-2])\.(?:0|[1-9]\d*)(?:\+\d+|\.post\d+)?\Z")
RECORD_FACTS = {"exposure": ("public", "lan", "none"), "phone_apps": ("none", "planned", "shipping"), "writers": ("one", "two")}


def layout_5(repo: Repo) -> Result:
    record = repo.record
    problems = []
    if repo.exposure is None:
        problems.append("exposure (or a category)")
    if not isinstance(record.get("accounts", repo.category_defaults.get("accounts")), bool):
        problems.append("accounts (or a category)")
    if repo.is_web and record.get("phone_apps") not in RECORD_FACTS["phone_apps"]:
        problems.append("phone_apps")
    if "writers" in record and record["writers"] not in RECORD_FACTS["writers"]:
        problems.append("writers (one or two)")
    if "lan_domains" in record and not (
        isinstance(record["lan_domains"], list)
        and all(isinstance(d, str) and LAN_DOMAIN.match(d) for d in record["lan_domains"])
    ):
        problems.append("lan_domains (a list of lowercase domain names such as home.example.lan)")
    return bad("missing or wrong in standard.json: " + ", ".join(problems)) if problems else ok()


def ver_1(repo: Repo) -> Result:
    if repo.has("package.json"):
        try:
            version = json.loads(repo.read("package.json")).get("version")
        except (ValueError, AttributeError):
            return bad("package.json is not valid JSON")
        source = "package.json"
    elif repo.has("pyproject.toml"):
        found = re.search(r'(?m)^version\s*=\s*"([^"]*)"', repo.read("pyproject.toml"))
        version, source = (found.group(1) if found else None), "pyproject.toml"
    else:
        return bad("no package.json or pyproject.toml holds the version")
    if not isinstance(version, str):
        return bad(f"{source} has no version")
    if not VERSION_FORMAT.match(version):
        return bad(f"{source}: {version} is not YYYY.M.N")
    return ok(f"{source}: {version}")


DATED_HEADING = re.compile(r"(?m)^##\s+\[?v?(\d{4})\.(\d{2})\.(\d{2})(?:-(\d+))?\]?\s*$")
CHANGELOG_HEADING = re.compile(r"(?m)^##\s+(?!\[?unreleased)(.+?)\s*$", re.I)


def release_package_version(year: str, month: str, day: str, suffix: Optional[str], python: bool) -> str:
    """The version a package file holds for the release `YYYY.MM.DD[-N]`: no leading zeros (npm's semver refuses them,
    PEP 440 rewrites them); a same-day fix is `+N` for npm and `.postN` for Python. scripts/daily_release.py agrees."""
    base = f"{int(year)}.{int(month)}.{int(day)}"
    if not suffix:
        return base
    return f"{base}.post{suffix}" if python else f"{base}+{suffix}"


def ver_5(repo: Repo) -> Result:
    """VER-7: an internal web app's version is the date. The newest changelog section is headed `YYYY.MM.DD` (a same-day
    fix `YYYY.MM.DD-N`) and the package file holds the same date without leading zeros (Issue #154)."""
    if not repo.has("CHANGELOG.md"):
        return na("no CHANGELOG.md: no release yet")
    heading = CHANGELOG_HEADING.search(repo.read("CHANGELOG.md"))
    if not heading:
        return na("no release section in CHANGELOG.md yet")
    dated = DATED_HEADING.match(heading.group(0))
    if not dated:
        return bad(f"the newest CHANGELOG.md heading is '{heading.group(1)}', not a date YYYY.MM.DD")
    year, month, day, suffix = dated.groups()
    try:
        datetime.date(int(year), int(month), int(day))
    except ValueError:
        return bad(f"CHANGELOG.md: {year}.{month}.{day} is not a real date")
    version, source, python = None, "", False
    if repo.has("package.json"):
        try:
            version, source = json.loads(repo.read("package.json")).get("version"), "package.json"
        except (ValueError, AttributeError):
            return bad("package.json is not valid JSON")
    elif repo.has("pyproject.toml"):
        found = re.search(r'(?m)^version\s*=\s*"([^"]*)"', repo.read("pyproject.toml"))
        version, source, python = (found.group(1) if found else None), "pyproject.toml", True
    if source and version is not None:
        expected = release_package_version(year, month, day, suffix, python)
        if version != expected:
            return bad(f"{source} holds {version}, the newest release {year}.{month}.{day}{'-' + suffix if suffix else ''} is {expected} there")
    return ok(f"{year}.{month}.{day}{'-' + suffix if suffix else ''}")


def ver_6(repo: Repo) -> Result:
    """VER-8: an internal web app releases itself once a day, early in the morning Eastern (Issue #154)."""
    name = ".github/workflows/daily-release.yml"
    text = repo.workflows().get(name)
    if text is None:
        return bad(f"no {name}: an internal web app releases once a day (scripts/daily_release.py)")
    if "daily_release.py" not in text:
        return bad(f"{name} does not run scripts/daily_release.py")
    hours = []
    for cron in re.findall(r'(?m)^\s*-\s*cron:\s*["\']([^"\']+)["\']', text):
        fields = cron.split()
        if len(fields) == 5 and fields[1].isdigit() and fields[2] == "*" and fields[4] == "*":
            hours.append(int(fields[1]))
    if not hours:
        return bad(f"{name} has no daily schedule (a cron entry with a fixed hour, every day)")
    if not any(9 <= hour <= 12 for hour in hours):
        return bad(f"{name} runs at {hours[0]}:00 UTC; early morning Eastern is 9 to 12 UTC")
    return ok()


def pub_1(repo: Repo) -> Result:
    if not repo.has("public/robots.txt"):
        return bad("no public/robots.txt")
    if repo.record.get("exposure") == "lan":
        lines = [line.split("#")[0].strip().lower() for line in repo.read("public/robots.txt").splitlines()]
        blocks_all = "user-agent: *" in lines and "disallow: /" in lines
        if not blocks_all:
            return bad("a home app's robots.txt must say User-agent: * and Disallow: /")
    return ok()


def mobile_5(repo: Repo) -> Result:
    pages = [n for n in repo.files if n.endswith((".html", ".tsx", ".jsx")) and "node_modules/" not in n]
    found = next((n for n in pages if "viewport-fit=cover" in repo.read(n).replace(" ", "")), None)
    return ok(found) if found else bad("no viewport meta with viewport-fit=cover")


def ui_file_has(repo: Repo, name: str, needle: str, what: str) -> Result:
    path = f"src/components/ui/{name}"
    if not repo.has(path):
        return bad(f"no {path}")
    return ok(path) if needle in repo.read(path) else bad(f"{path} has no {what}")


def mobile_6(repo: Repo) -> Result:
    return ui_file_has(repo, "input.tsx", "text-base", "text-base (16 px) for phones")


def mobile_7(repo: Repo) -> Result:
    return ui_file_has(repo, "dialog.tsx", "max-h-", "height limit (max-h-)")


def layout_7(repo: Repo) -> Result:
    """LAYOUT-7: an app is one repository; its back end is backend/ of this one, not a repository of its own."""
    if repo.record.get("back_end_in_repo") is True:
        if repo.under("backend/"):
            return ok("the back end is backend/ of this repository")
        return bad("the record says back_end_in_repo, but there is no backend/ folder")
    others = [name for name in repo.record.get("app_repositories", []) if isinstance(name, str)]
    where = f" ({', '.join(others)})" if others else ""
    return bad(f"the back end is a separate repository{where}; join it as backend/ and record back_end_in_repo")


def layout_6(repo: Repo) -> Result:
    category = repo.record.get("category")
    if category is None:
        return na("no category recorded")
    if category not in CATEGORIES:
        return bad(f"unknown category {category!r}; one of: " + ", ".join(CATEGORIES))
    exposure, accounts = repo.record.get("exposure"), repo.record.get("accounts")
    problems = []
    if category.startswith("public-") and exposure not in (None, "public", "none"):
        problems.append(f"a {category} app is public, the record says exposure {exposure}")
    if category == "private-lan" and exposure not in (None, "lan", "none"):
        problems.append(f"a private-lan app is on the home network, the record says exposure {exposure}")
    if category == "tools" and exposure == "public":
        problems.append("a tool is not public; a public one has become a web app")
    if category == "public-brochure" and accounts is True:
        problems.append("a brochure app has no sign-in; one with accounts is public-business")
    if category == "public-business" and accounts is False:
        problems.append("a public-business app has accounts; one without is public-brochure")
    if category == "tools" and repo.is_web:
        problems.append("a tool has no front end; one with a front end is a web app")
    return bad("; ".join(problems)) if problems else ok(category)


PHONE_DECISIONS = "docs/phone-app-decisions.md"


def app_1(repo: Repo) -> Result:
    if not repo.has(PHONE_DECISIONS):
        return bad(f"no {PHONE_DECISIONS}")
    open_items = len(re.findall(r"\bTBD\b", repo.read(PHONE_DECISIONS)))
    return bad(f"{open_items} questions still TBD in {PHONE_DECISIONS}") if open_items else ok()


RULES: List[Rule] = [
    Rule("REPO-1", "all", "must", "auto", "README says what the project is", repo_1),
    Rule("REPO-2", "all", "should", "auto", ".gitignore covers personal agent files", repo_2),
    Rule("REPO-3", "all", "should", "auto", "LF line endings", repo_3),
    Rule("REPO-5", "all", "should", "auto", "Pull request template", repo_5),
    Rule("REPO-8", "all", "must", "auto", "LICENSE file", repo_8, older="should"),
    Rule("REPO-10", "all", "should", "auto", "Agent worktrees are git-ignored", repo_10),
    Rule("AGENT-1", "all", "must", "auto", "CLAUDE.md names the check command", agent_1),
    Rule("AGENT-2", "all", "must", "auto", ".claude/settings.json denies reading secrets", agent_2),
    Rule("CI-1", "all", "must", "auto", "One command runs every check", ci_1),
    Rule("CI-2", "all", "must", "auto", "CI runs that command", ci_2),
    Rule("CI-3", "all", "must", "auto", "Push runs are for main only", ci_3),
    Rule("CI-4", "all", "must", "auto", "Every workflow declares permissions", ci_4),
    Rule("CI-5", "all", "must", "ratchet", "Actions pinned to a commit SHA", ci_5, older="should"),
    Rule("CI-7", "all", "must", "auto", "Jobs name a runner from ci_runners", ci_7),
    Rule("CI-8", "all", "should", "auto", "Newer commit cancels the older run", ci_8),
    Rule("CI-10", "all", "must", "ratchet", "No job stops or borrows a process it did not start", ci_10),
    Rule("CI-14", "all", "should", "auto", "pytest-xdist runs -n auto; the runner sets the cap", ci_14),
    Rule("CI-15", "all", "should", "auto", "the check command runs every lint, format and type check CI runs", ci_15),
    Rule("REPO-11", "all", "should", "auto", "The kit's tidy.py is present and CLAUDE.md names it", repo_11),
    Rule("REPO-12", "all", "should", "auto", "The kit's issue_hygiene.py is present and CLAUDE.md names it", repo_12),
    Rule("MIG-1", "all", "should", "auto", "Supabase migration versions are unique, real times", mig_1),
    Rule("DEP-1", "all", "must", "auto", "One package manager, lockfile committed", dep_1),
    Rule("DEP-2", "all", "must", "auto", "CI installs from the lockfile", dep_2),
    Rule("DEP-3", "all", "must", "auto", "Packages under 24 hours old are not installed", dep_3),
    Rule("DEP-5", "commercial", "must", "auto", "Automated dependency updates", dep_5, older="should"),
    Rule("TEST-1", "all", "must", "auto", "Tests exist", test_1),
    Rule("TEST-2", "all", "must", "auto", "A coverage floor is configured", test_2),
    Rule("TEST-3", "all", "must", "auto", "Static types are strict", test_3, older="should"),
    Rule("TEST-4", "all", "must", "auto", "Lint and format checks run in CI", test_4, older="should"),
    Rule("TYPE-1", "all", "should", "auto", "The strict type checker is run by CI, not only configured", type_1),
    Rule("TEST-7", "web", "must", "auto", "No coverage tool wraps the browser tests", test_7, older="should"),
    Rule("TEST-8", "all", "must", "auto", "Coverage exclusions are a closed list, each with a reason", test_8, older="should"),
    Rule("TEST-9", "web", "should", "auto", "At most five browser journeys run on a pull request", test_9),
    Rule("SEC-1", "all", "must", "auto", "Secret scan in CI", sec_1),
    Rule("WORK-4", "all", "must", "auto", "No roadmap, to-do or backlog kept in a file", work_4),
    Rule("LOG-3", "all", "must", "ratchet", "Outside logging services are named and approved per project", log_3),
    Rule("LAYOUT-1", "all", "must", "auto", "standard.json exists and is valid", layout_1),
    Rule("LAYOUT-2", "all", "must", "auto", "Exceptions are recorded in full", layout_2),
    Rule("LAYOUT-3", "no-web", "must", "auto", "Root left free for a future front end (new projects)", layout_3),
    Rule("LAYOUT-4", "all", "should", "auto", "Template version recorded", layout_4),
    Rule("OPS-1", "deployed", "must", "auto", "An address reports the running commit", ops_1),
    Rule("OPS-6", "service", "must", "auto", "api-requires.json states the needed revision", ops_6),
    Rule("LANE-1", "builder", "must", "auto", "AGENTS.md has a section on lanes", lane_1),
    Rule("LANE-3", "builder", "must", "auto", "Lanes and back-end shape are declared", lane_3),
    Rule("LANE-4", "builder", "should", "ratchet", "The UI builder stays in its lanes", lane_4),
    Rule("LANE-5", "builder", "must", "auto", "CI runs the lane guard", lane_5),
    Rule("LANE-11", "builder", "must", "auto", "No file over 10 MB", lane_11),
    Rule("DATA-1", "web", "must", "ratchet", "No network call in the UI builder's files", data_1),
    Rule("DATA-6", "web", "must", "ratchet", "No fonts, scripts or styles from another origin", data_6),
    Rule("DATA-7", "service", "must", "auto", "Lovable Cloud is off", data_7),
    Rule("UI-1", "web", "must", "auto", "One component library (shadcn/ui)", ui_1),
    Rule("UI-2", "web", "must", "ratchet", "No raw controls outside the library", ui_2),
    Rule("UI-3", "web", "should", "ratchet", "No hex colours in screens", ui_3),
    Rule("MOBILE-1", "web", "must", "auto", "Phone-size browser tests on Chromium and WebKit in CI", mobile_1),
    Rule("MOBILE-3", "web", "must", "ratchet", "Heights use dvh, never vh or h-screen", mobile_3),
    Rule("A11Y-2", "web", "must", "auto", "Accessibility is measured against a baseline", a11y_2),
    Rule("A11Y-3", "web", "must", "auto", "A control list names the test for every control", a11y_3),
    Rule("A11Y-7", "web", "should", "auto", "Help for users reads at grade 11 or lower", a11y_7),
    Rule("I18N-1", "web", "must", "auto", "The page declares its language", i18n_1),
    Rule("VER-1", "app", "must", "auto", "The version is YYYY.M.N, in one file", ver_1, older="should"),
    Rule("VER-7", "internal", "should", "auto", "An internal web app's version is the date: the changelog and the package agree", ver_5),
    Rule("VER-8", "internal", "should", "auto", "An internal web app releases itself once a day, early morning Eastern", ver_6),
    Rule("MOBILE-5", "web", "must", "auto", "The page fills the screen around the notch", mobile_5, older="should", blocks=False),
    Rule("MOBILE-6", "web", "must", "auto", "Text fields are 16 px on a phone", mobile_6, older="should", blocks=False),
    Rule("MOBILE-7", "web", "must", "auto", "Dialogs have a height limit and scroll inside it", mobile_7, older="should", blocks=False),
    Rule("APP-1", "phone", "must", "auto", "The phone-app decisions are answered", app_1, older="should", blocks=False),
    Rule("PUB-1", "web", "must", "auto", "robots.txt exists and fits the exposure", pub_1, older="should", blocks=False),
    Rule("NET-4", "home", "must", "ratchet", "No unlisted outside destination in the code", net_4),
    Rule("MOBILE-10", "web", "should", "ratchet", "Pictures load lazily", mobile_10, blocks=False),
    Rule("TMP-2", "all", "must", "ratchet", "No fixed paths in /tmp", tmp_2),
    Rule("TMP-5", "all", "must", "auto", "The checks leave the checkout clean", tmp_5, older="should"),
    Rule("LAYOUT-6", "all", "should", "auto", "The category agrees with the record's facts", layout_6),
    Rule("LAYOUT-7", "service", "should", "auto", "An app is one repository: the back end in backend/", layout_7),
    Rule("CODE-1", "all", "should", "ratchet", "No number written where it is used", code_1, blocks=False),
    Rule("LAYOUT-5", "all", "must", "auto", "The record states exposure, accounts and phone plans", layout_5, older="should"),
    Rule("TEST-14", "all", "should", "ratchet", "A test of a guard names the role it runs as", test_14),
    Rule("SEC-10", "web", "should", "auto", "The database caps every text and JSON column a client can write", sec_10,
         trial="bmodbridge-mobile-dev 2026-11-28"),
    Rule("SEC-11", "app", "should", "ratchet", "Input schemas bound every string", sec_11),
    Rule("SEC-12", "web", "should", "ratchet", "The browser's direct writes to the database do not grow", sec_12),
]

# The version of the standard that added each rule, for `--to-judge --since` (what a steward judges after an
# update). A test keeps it complete: a new rule goes under the version that adds it.
RULE_SINCE: Dict[str, str] = {
    "0.1": (
        "REPO-1 REPO-2 REPO-3 REPO-5 REPO-8 AGENT-1 AGENT-2 CI-1 "
        "CI-2 CI-3 CI-4 CI-5 CI-7 CI-8 CI-10 DEP-1 DEP-2 DEP-3 DEP-5 TEST-1 TEST-2 "
        "TEST-3 TEST-4 SEC-1 WORK-4 "
        "LOG-3 LAYOUT-1 LAYOUT-2 LAYOUT-3 LAYOUT-4 OPS-1 OPS-6 LANE-1 "
        "LANE-3 LANE-4 LANE-5 LANE-11 DATA-1 "
        "DATA-6 DATA-7 UI-1 UI-2 UI-3 MOBILE-1 MOBILE-3 "
        "A11Y-2 A11Y-3 I18N-1"
    ),
    "0.2": (
        "VER-1 "
        ""
        ""
        ""
        "MOBILE-5 MOBILE-6 MOBILE-7 APP-1 "
        "PUB-1 "
        ""
        ""
        "LAYOUT-5"
    ),
    "0.3": (
        ""
        ""
        ""
        ""
    ),
    "0.4": (
        ""
    ),
    "0.5": (
        "LAYOUT-6"
    ),
    "0.6": (
        "NET-4 TMP-2 TMP-5"
    ),
    "0.7": (
        "MOBILE-10"
    ),
    "1.0": (
        ""
    ),
    "1.1": (
        "TEST-7 TEST-8"
    ),
    "3.1": (
        "REPO-10 TEST-9 A11Y-7"
    ),
    "3.2": (
        "LAYOUT-7"
    ),
    "3.3": (
        "CI-14"
    ),
    "3.4": (
        "REPO-11"
    ),
    "3.5": (
        "CI-15 TYPE-1 MIG-1"
    ),
    "3.6": (
        "CODE-1"
    ),
    "3.8": (
        "VER-7 VER-8 REPO-12"
    ),
    "3.9": (
        "SEC-10 SEC-11 SEC-12 TEST-14"
    ),
}



# --------------------------------------------------------------------------
# Running the rules


@dataclass
class Finding:
    rule: Rule
    status: str
    detail: str
    count: Optional[int] = None
    allowed: Optional[int] = None


def load_baseline(path: Path) -> Dict[str, int]:
    if not path.is_file():
        return {}
    try:
        counts = json.loads(path.read_text(encoding="utf-8")).get("counts", {})
    except (OSError, ValueError, AttributeError):
        return {}
    if not isinstance(counts, dict):
        return {}
    return {str(k): v for k, v in counts.items() if isinstance(v, int) and not isinstance(v, bool)}


def count_by_method(repo: Repo, rule: str, method: int) -> Optional[int]:
    """What `rule` counted in `repo` by an older method, or None when the checker no longer holds that method. Used by
    --extend-baseline only, at a change of method."""
    if (rule, method) == ("CODE-1", 1):
        return code_1(repo, magic_code_method_1).count
    return None


def count_method(rule: str) -> int:
    """The way the checker counts `rule` today (COUNT_METHODS)."""
    return COUNT_METHODS.get(rule, FIRST_METHOD)


def version_key(version: Any) -> Tuple[int, ...]:
    """'3.10' -> (3, 10), so that versions order as numbers do; nothing readable -> (), before every version."""
    return tuple(int(part) for part in re.findall(r"\d+", version)) if isinstance(version, str) else ()


def stored_methods(stored: Any) -> Tuple[Dict[str, int], List[str]]:
    """The method each rule of COUNT_METHODS was counted with in a baseline, and what is wrong with its "methods".

    Without an entry the baseline's own `standard_version` says it (METHOD_SINCE): the checker of that version wrote the
    figure, so deleting an entry forgives nothing. An entry is believed only if the checker could have written it: a
    whole number, of a rule that has more than one method, and not below what the version already implies. Anything
    else is a corrupt baseline, and --extend-baseline then changes nothing."""
    raw = stored.get("methods", {}) if isinstance(stored, dict) else {}
    version = stored.get("standard_version") if isinstance(stored, dict) else None
    methods = {
        rule: max([FIRST_METHOD] + [m for m, since in METHOD_SINCE.get(rule, {}).items() if version_key(since) <= version_key(version)])
        for rule in COUNT_METHODS
    }
    if not isinstance(raw, dict):
        return methods, ['"methods" is not an object']
    problems = []
    for rule, method in raw.items():
        if rule not in COUNT_METHODS:
            problems.append(f'"methods" names {rule}, which has only ever been counted one way')
        elif not isinstance(method, int) or isinstance(method, bool) or method < FIRST_METHOD:
            problems.append(f'"methods" gives {rule} the method {json.dumps(method)}, which is not a whole number of {FIRST_METHOD} or more')
        elif method < methods[rule]:
            problems.append(f'"methods" gives {rule} the method {method}, but a baseline of standard {version} is method {methods[rule]}')
        else:
            methods[rule] = method
    return methods, problems


def load_methods(path: Path) -> Optional[Dict[str, int]]:
    """The methods of a baseline file's counts, for evaluate()'s hint; None when the file or its "methods" cannot be
    believed (no hint is given then)."""
    try:
        methods, problems = stored_methods(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None
    return None if problems else methods


def methods_of(counts: Dict[str, Any]) -> Dict[str, int]:
    """What a baseline holding `counts`, all taken today, records under "methods": only what is not method 1."""
    return {rule: count_method(rule) for rule in sorted(counts) if count_method(rule) != FIRST_METHOD}


def load_held(path: Path) -> List[str]:
    """Rules that already failed when the project adopted the kit: reported, never blocking ("What may block")."""
    try:
        held = json.loads(path.read_text(encoding="utf-8")).get("held", []) if path.is_file() else []
    except (OSError, ValueError, AttributeError):
        return []
    return [str(rule) for rule in held] if isinstance(held, list) else []


def evaluate(repo: Repo, baseline: Dict[str, int], methods: Optional[Dict[str, int]] = None) -> List[Finding]:
    """`methods`, when given, is what the baseline file records under "methods": a count that fails against a figure
    taken with an older method says so, because the cure is to re-record it, not to change the code."""
    excepted, _ = read_exceptions(repo)
    excepted.pop("__stale__", None)

    findings = []
    if not repo.in_scope:
        category = repo.record.get("category")
        return [Finding(rule, "na", f"out of scope: category {category}") for rule in RULES]
    for rule in RULES:
        if rule.older and repo.record.get("predates_standard") is True:
            rule = replace(rule, level=rule.older)
        if not rule.blocks and repo.writers == "one":
            rule = replace(rule, blocks=True)  # the file is Claude's here, so whoever sees the failure can fix it
        if not applies_to(rule, repo):
            findings.append(Finding(rule, "na", "does not apply"))
            continue
        if repo.category == "tools" and rule.id not in TOOLS_RULES:
            findings.append(Finding(rule, "na", "a tools repository: not asked"))
            continue
        assert rule.check is not None  # every rule is the checker's since standard 3.0
        result = rule.check(repo)
        if result.status == "count":
            allowed = baseline.get(rule.id, 0)
            count = result.count or 0
            status = "pass" if count <= allowed else "fail"
            note = f"count {count}, allowed {allowed}"
            if result.detail:
                note += f" ({result.detail})"
            if (status == "fail" and methods is not None and rule.id in baseline and rule.id in COUNT_METHODS
                    and methods.get(rule.id, count_method(rule.id)) < count_method(rule.id)):
                note += ("; the way this is counted changed and the baseline holds the old figure: run "
                         f"`python3 scripts/{CHECKER_NAME} --extend-baseline` once to re-record it")
            finding = Finding(rule, status, note, count, allowed)
        else:
            finding = Finding(rule, result.status, result.detail)
        if finding.status == "fail" and rule.id in excepted:
            finding = Finding(rule, "excepted", excepted[rule.id], finding.count, finding.allowed)
        findings.append(finding)
    return findings


def summarise(findings: List[Finding]) -> Dict[str, Any]:
    musts = [f for f in findings if f.rule.level == "must" and f.status != "na"]
    passed = sum(1 for f in musts if f.status == "pass")
    failed = sum(1 for f in musts if f.status == "fail")
    scored = passed + failed
    return {
        "must_pass": passed,
        "must_fail": failed,
        "must_excepted": sum(1 for f in musts if f.status == "excepted"),
        "must_applying": len(musts),
        "should_fail": sum(1 for f in findings if f.rule.level == "should" and f.status == "fail"),
        "score": round(100 * passed / scored) if scored else None,
    }


# --------------------------------------------------------------------------
# Output

MARK = {"pass": "pass", "fail": "FAIL", "excepted": "excepted", "na": "n/a"}


def as_json(repo: Repo, findings: List[Finding]) -> str:
    return json.dumps(
        {
            "standard_version": STANDARD_VERSION,
            "layers": repo.layers,
            "back_end": repo.back_end,
            "recorded": repo.record_error is None,
            "summary": summarise(findings),
            "rules": [
                {
                    "id": f.rule.id,
                    "level": f.rule.level,
                    "kind": f.rule.kind,
                    "title": f.rule.title,
                    "status": f.status,
                    "detail": f.detail,
                    "count": f.count,
                    "allowed": f.allowed,
                }
                for f in findings
            ],
        },
        indent=2,
    )


def as_text(repo: Repo, findings: List[Finding]) -> str:
    lines = [f"Standard {STANDARD_VERSION}: layers {', '.join(repo.layers)}; back end {repo.back_end}"]
    for status, heading in (("fail", "Failed"), ("excepted", "Excepted")):
        chosen = [f for f in findings if f.status == status]
        if not chosen:
            continue
        lines.append(f"\n{heading}:")
        for f in chosen:
            lines.append(f"  {f.rule.id:<9} {f.rule.level:<6} {f.rule.title}: {f.detail}")
    summary = summarise(findings)
    score = "no scored rules" if summary["score"] is None else f"{summary['score']}%"
    lines.append(
        f"\nMust rules: {summary['must_pass']} passed, {summary['must_fail']} failed, "
        f"{summary['must_excepted']} excepted, of {summary['must_applying']} that apply. "
        f"Should rules failed: {summary['should_fail']}. Score: {score}."
    )
    return "\n".join(lines)


def as_markdown(repo: Repo, findings: List[Finding]) -> str:
    summary = summarise(findings)
    score = "none" if summary["score"] is None else f"{summary['score']}%"
    lines = [
        f"Layers: {', '.join(repo.layers)}. Back end: {repo.back_end}. "
        f"Record: {'present' if repo.record_error is None else 'none, defaults used'}.",
        "",
        f"**Score: {score}** ({summary['must_pass']} of {(summary['must_pass'] or 0) + (summary['must_fail'] or 0)} "
        f"scored must rules pass, {summary['must_excepted']} excepted, of {summary['must_applying']} that apply; "
        f"{summary['should_fail']} should rules failed).",
        "",
        "| ID | Level | Check | Result | Detail |",
        "| --- | --- | --- | --- | --- |",
    ]
    for f in findings:
        if f.status == "na":
            continue
        detail = f.detail.replace("|", "\\|")
        lines.append(f"| {f.rule.id} | {f.rule.level} | {f.rule.kind} | {MARK[f.status]} | {detail} |")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# The lane guard: one question about one range of commits


def lane_guard(repo: Repo, revision: str) -> int:
    if not (repo.is_web and repo.writers == "two"):
        print("lane guard: one writer here (the record's `writers`), so there is no lane to guard")
        return 0
    commits = builder_commits(repo, [revision])
    if commits is None:
        print(
            f"lane guard: cannot read the commits `{revision}` (not a git repository, an unknown range, "
            "or a shallow clone). Nothing was checked.",
            file=sys.stderr,
        )
        return 2
    strays = out_of_lane(repo, commits)
    overridden = out_of_lane(repo, commits, "override")
    for sha, files in commits:
        excuse = repo.lane_excuse(sha)
        if excuse and any(repo.builder_lane(path) in ("closed", "override") for path in files):
            print(f"lane guard: skipped {sha}: excused by {excuse['approved_by']} on {excuse['date']}: {excuse['reason']}")
    ignored = repo.lane_excuse_entries()[1]
    if ignored:
        print(f"lane guard: {ignored} entries of lane_guard.allow_commits do not count: each needs commit (7 or more "
              "hex characters), reason, approved_by and date")
    if overridden:
        print("lane guard: the UI builder changed files it may change only on the owner's override:")
        for sha, path in overridden:
            print(f"  {sha}  {path}")
        print("Not held: the guard cannot see what the owner typed. Review these if no override was given.")
    if not strays:
        print(f"lane guard: {len(commits)} commits by the UI builder, none in a path closed to it")
        return 0
    print("lane guard: the UI builder changed files that are closed to it:")
    for sha, path in strays:
        print(f"  {sha}  {path}")
    print("No override opens these paths. Hold the deploy and review the change.")
    return 1


# browser tests in report mode ------------------------------------------------

BROWSER_KEY = "browser_failures"


def _failed_specs(suite: Any, found: List[str]) -> None:
    if not isinstance(suite, dict):
        return
    for spec in suite.get("specs", []) or []:
        if isinstance(spec, dict) and spec.get("ok") is False:
            found.append(f"{spec.get('file', '?')}: {spec.get('title', '?')}")
    for inner in suite.get("suites", []) or []:
        _failed_specs(inner, found)


def _version_key(version: str) -> Tuple[int, ...]:
    return tuple(int(part) for part in version.split(".") if part.isdigit())


def rule_since(rule_id: str) -> Optional[str]:
    """The version of the standard that added a rule, or None for an unknown rule."""
    for version, ids in RULE_SINCE.items():
        if rule_id in ids.split():
            return version
    return None


def _json_span(text: str, start: int) -> int:
    """The index just past the JSON object or array that opens at `start`, skipping strings."""
    depth = 0
    i = start
    in_string = False
    while i < len(text):
        char = text[i]
        if in_string:
            if char == "\\":
                i += 1
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise ValueError("unbalanced JSON")


def _record_entry(record_path: Path, field: str, rule_id: str, entry: Dict[str, str]) -> int:
    """Put `entry` in the list `field` of standard.json, replacing that rule's entry; only that text changes."""
    text = record_path.read_text(encoding="utf-8")
    data = json.loads(text)
    if not isinstance(data, dict):
        print(f"{record_path} is not a JSON object", file=sys.stderr)
        return 2
    key = re.search(r'"' + field + r'"\s*:\s*\[', text)
    if key:
        open_at = key.end() - 1
        close_at = _json_span(text, open_at) - 1
        body = text[open_at + 1:close_at]
        indent = re.search(r"\n([ \t]*)\{", body)
        pad = indent.group(1) if indent else re.match(r"[ \t]*", text[text.rfind("\n", 0, key.start()) + 1:]).group(0) + "  "  # type: ignore[union-attr]
        rendered = json.dumps(entry, indent=2, ensure_ascii=False).replace("\n", "\n" + pad)
        objects = []
        i = 0
        while True:
            found = body.find("{", i)
            if found < 0:
                break
            stop = _json_span(body, found)
            objects.append((found, stop))
            i = stop
        old = next((span for span in objects if json.loads(body[span[0]:span[1]]).get("rule") == rule_id), None)
        if old:
            body = body[:old[0]] + rendered + body[old[1]:]
        elif objects:
            last = objects[-1][1]
            body = body[:last] + ",\n" + pad + rendered + body[last:]
        else:
            outer = pad[:-2] if len(pad) >= 2 else ""
            body = "\n" + pad + rendered + "\n" + outer
        new_text = text[:open_at + 1] + body + text[close_at:]
    else:
        last_brace = text.rstrip().rfind("}")
        before = text[:last_brace].rstrip()
        rendered = json.dumps(entry, indent=2, ensure_ascii=False).replace("\n", "\n    ")
        new_text = before + ',\n  "' + field + '": [\n    ' + rendered + "\n  ]\n" + text[last_brace:]
    check = json.loads(new_text)
    held = [e for e in check.get(field, []) if isinstance(e, dict) and e.get("rule") == rule_id]
    if held != [entry] or {k: v for k, v in check.items() if k != field} != {k: v for k, v in data.items() if k != field}:
        print("the edit did not come out as intended; nothing was written", file=sys.stderr)
        return 2
    record_path.write_text(new_text, encoding="utf-8")
    return 0




def waive(record_path: Path, rule_id: str, reason: str, approved_by: str, date: str) -> int:
    """Record the owner's waiver of a rule under `exceptions` in standard.json, changing nothing else.

    A waiver is the owner's decision: `approved_by` names him and `date` is the day he decided, never the day it is
    written down. It covers a rule while that rule fails (a manual rule: once its fail is recorded with --attest).
    """
    if rule_id not in {rule.id for rule in RULES}:
        print(f"unknown rule: {rule_id}", file=sys.stderr)
        return 2
    if rule_id in NEVER_EXCEPTED:
        print(f"{rule_id} cannot be excepted", file=sys.stderr)
        return 2
    if not reason.strip() or not approved_by.strip() or not re.match(r"\d{4}-\d{2}-\d{2}\Z", date):
        print("a reason, --approved-by and --date YYYY-MM-DD (the day the owner decided) are required", file=sys.stderr)
        return 2
    entry = {"rule": rule_id, "reason": reason, "approved_by": approved_by, "date": date}
    if _record_entry(record_path, "exceptions", rule_id, entry):
        return 2
    print(f"recorded the waiver of {rule_id} by {approved_by} ({date}) in {record_path.name}")
    return 0


def weight_report(report: Path, top: int = 10) -> int:
    """Print the heaviest screens the browser tests loaded, by bytes downloaded (MOBILE-12).

    It reports and never fails the run: the owner chose to start with reporting and set a ceiling later (2026-10-13).
    """
    try:
        lines = report.read_text(encoding="utf-8").splitlines() if report.is_file() else []
    except OSError as error:
        print(f"cannot read {report}: {error}")
        return 0
    heaviest: Dict[Tuple[str, str], Tuple[int, int]] = {}
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get("bytes"), int) or isinstance(entry.get("bytes"), bool):
            continue
        key = (str(entry.get("test", "")), str(entry.get("project", "")))
        size = int(entry["bytes"])
        requests = entry.get("requests")
        if size > heaviest.get(key, (-1, 0))[0]:
            heaviest[key] = (size, requests if isinstance(requests, int) else 0)
    if not heaviest:
        print("Page weight (MOBILE-12): no measurements (no browser tests ran, or the kit's fixture is missing).")
        return 0
    ranked = sorted(heaviest.items(), key=lambda item: -item[1][0])
    total = sum(size for size, _ in heaviest.values())
    print(f"Page weight (MOBILE-12): {len(heaviest)} tests, {total / 1_000_000:.1f} MB in all. The heaviest:")
    for (test, project), (size, requests) in ranked[:top]:
        where = f" [{project}]" if project else ""
        print(f"  {size / 1_000_000:7.2f} MB  {requests:4d} requests  {test}{where}")
    print("Reported only: this does not fail the run.")
    return 0


def outbound_report(repo: Repo, report: Path) -> int:
    """Print the outside hosts the browser tests saw the app contact that `outbound` does not list (NET-5).

    It reports and never fails the run: the owner chose to start with reporting (2026-10-13).
    """
    hosts, _ = approved_outbound(repo)
    seen: Dict[str, str] = {}
    try:
        lines = report.read_text(encoding="utf-8").splitlines() if report.is_file() else []
    except OSError as error:
        print(f"cannot read {report}: {error}")
        return 0
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        host = str(entry.get("host", "")).lower() if isinstance(entry, dict) else ""
        if host and not not_outbound(repo, host) and host not in seen:
            seen[host] = str(entry.get("test", ""))
    unlisted = {h: t for h, t in seen.items() if h not in hosts and not any(h.endswith("." + a) for a in hosts)}
    if not unlisted:
        print(f"Outbound (NET-5): the browser tests contacted no unlisted host ({len(seen)} listed or none).")
        return 0
    print("Outbound (NET-5): the browser tests saw the app contact hosts that `outbound` does not list:")
    for host, test in sorted(unlisted.items()):
        print(f"  {host}  (first in: {test})")
    print("Reported only: this does not fail the run.")
    return 0


def browser_report(repo: Repo, report: Path, baseline_path: Path, write: bool) -> int:
    """Judge a Playwright JSON report by the project's mode.

    `enforce` (the default): any failing test fails the run. `report`: failing
    tests are counted, and the run fails only when the count is above the
    ceiling recorded in the baseline file.
    """
    try:
        data = json.loads(report.read_text(encoding="utf-8"))
        failing = data["stats"]["unexpected"]
        if not isinstance(failing, int) or isinstance(failing, bool):
            raise ValueError("stats.unexpected is not a number")
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"browser tests: cannot read the report {report}: {error}. Nothing was judged.", file=sys.stderr)
        return 2
    stats = data["stats"]
    load_errors = [e for e in data.get("errors", []) or [] if isinstance(e, dict)]
    if not write and (load_errors or (isinstance(stats.get("expected"), int) and failing == 0
                                      and stats["expected"] + int(stats.get("flaky") or 0) == 0)):
        # A syntax error in a test file loads no tests; Playwright then reports 0 failing and the run was green (Issue #94).
        reason = (f"Playwright reported a load error: {str(load_errors[0].get('message', ''))[:200]}" if load_errors
                  else "no test passed (none ran)")
        print(f"browser tests: {reason}. A run that tested nothing is not a pass.", file=sys.stderr)
        return 2
    names: List[str] = []
    for suite in data.get("suites", []) or []:
        _failed_specs(suite, names)

    try:
        stored = json.loads(baseline_path.read_text(encoding="utf-8")) if baseline_path.is_file() else {}
    except (OSError, ValueError):
        stored = {}
    if not isinstance(stored, dict):
        stored = {}
    if write:
        stored.setdefault("standard_version", STANDARD_VERSION)
        stored.setdefault("counts", {})
        stored[BROWSER_KEY] = failing
        try:
            baseline_path.write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")
        except OSError as error:
            print(f"cannot write {baseline_path}: {error}", file=sys.stderr)
            return 2
        print(f"wrote {baseline_path}: the ceiling for failing browser tests is {failing}")
        return 0

    mode = repo.record.get("browser_tests", "enforce")
    ceiling = stored.get(BROWSER_KEY, 0)
    if not isinstance(ceiling, int) or isinstance(ceiling, bool):
        ceiling = 0
    lines = [f"Browser tests: {failing} failing."]
    if mode != "report":
        code = 1 if failing else 0
    else:
        lines[0] = f"Browser tests (report mode): {failing} failing, ceiling {ceiling}."
        code = 1 if failing > ceiling else 0
        if code:
            lines.append("More tests fail than the ceiling allows: a change broke something new.")
        elif failing < ceiling:
            lines.append(f"Fewer fail than the ceiling. Lower it to {failing}: rerun with --write-baseline and commit the file.")
    lines += [f"- {name}" for name in names[:50]]
    text = "\n".join(lines)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as handle:
                handle.write(text + "\n")
        except OSError:
            pass
    return code


# --------------------------------------------------------------------------


def main(argv: Optional[List[str]] = None) -> int:
    try:
        return run(argv)
    except Exception as error:  # a crash must not look like a result
        import traceback

        traceback.print_exc()
        print(f"standard_check.py failed: {error}", file=sys.stderr)
        return 2


def run(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Score a repository against the project standard.")
    parser.add_argument("--repo", default=".", help="repository to check (default: the current folder)")
    parser.add_argument("--format", choices=("text", "json", "markdown"), default="text")
    parser.add_argument("--baseline", help=f"baseline file (default: {BASELINE_NAME} in the repository)")
    parser.add_argument("--write-baseline", action="store_true", help="record today's ratchet counts and exit")
    parser.add_argument(
        "--extend-baseline",
        action="store_true",
        help="record today's count for counted rules the baseline does not hold yet (a rule that a newer version of "
        "the standard added), and re-record, once, a count taken before the checker changed the way it counts that "
        "rule; other counts already recorded are left as they are",
    )
    parser.add_argument("--report-only", action="store_true", help="always exit 0")
    parser.add_argument("--record", help="read the project's facts from this file instead of its standard.json")
    parser.add_argument("--lane-guard", metavar="RANGE", help="check only the UI builder's commits in a git range")
    parser.add_argument("--browser-report", metavar="FILE", help="judge a Playwright JSON report by the project's mode")
    parser.add_argument("--outbound-report", metavar="FILE", help="list unlisted hosts the browser tests contacted (NET-5)")
    parser.add_argument("--weight-report", metavar="FILE", help="list the heaviest screens the browser tests loaded (MOBILE-12)")
    parser.add_argument(
        "--waive", nargs=2, metavar=("RULE", "REASON"),
        help="record the owner's waiver of a rule under exceptions in standard.json, changing nothing else",
    )
    parser.add_argument("--approved-by", help="with --waive: who waived it (the owner)")
    parser.add_argument("--date", help="with --waive: the day the owner decided, YYYY-MM-DD")
    parser.add_argument(
        "--files",
        choices=("builder", "other"),
        help="list the files the UI builder writes (its screens and their tests), or every other file, one per line",
    )
    args = parser.parse_args(argv)

    root = Path(args.repo).resolve()
    if not root.is_dir():
        print(f"not a folder: {root}", file=sys.stderr)
        return 2
    try:
        repo = Repo(root, Path(args.record) if args.record else None)
    except (OSError, ValueError) as error:
        print(f"cannot read the record {args.record}: {error}", file=sys.stderr)
        return 2

    if args.waive:
        rule_id, reason = args.waive
        return waive(Path(args.record) if args.record else root / "standard.json", rule_id, reason,
                     args.approved_by or "", args.date or "")
    if args.lane_guard:
        return lane_guard(repo, args.lane_guard)
    if args.files:
        lanes = repo.lanes
        screens = lanes.get("builder", []) + lanes.get("builder_tests", [])
        closed = lanes.get("shared", []) + lanes.get("server", [])
        for name in repo.files:
            builders = repo.is_web and repo.writers == "two" and matches_any(name, screens) and not matches_any(name, closed)
            if builders == (args.files == "builder"):
                print(name)
        return 0

    baseline_path = Path(args.baseline) if args.baseline else root / BASELINE_NAME
    if args.outbound_report:
        return outbound_report(repo, Path(args.outbound_report))
    if args.weight_report:
        return weight_report(Path(args.weight_report))
    if args.browser_report:
        return browser_report(repo, Path(args.browser_report), baseline_path, args.write_baseline)
    if args.extend_baseline:
        if not baseline_path.is_file():
            # Without a baseline every count is allowed 0, so on a project whose checks passed before the update,
            # a count that blocks can only come from a rule new in this version: hold those at today's figure.
            # A should never blocks; it stays a reported failure rather than being hidden in a new baseline.
            found = {
                f.rule.id: f.count
                for f in evaluate(repo, {})
                if f.rule.kind == "ratchet" and f.count and f.status == "fail" and f.rule.level == "must" and f.rule.blocks
            }
            if found:
                started = {"standard_version": STANDARD_VERSION, "counts": found}
                baseline_path.write_text(json.dumps(started, indent=2) + "\n", encoding="utf-8")
            print("started the baseline with: " + (", ".join(f"{rule} {count}" for rule, count in sorted(found.items())) or "nothing"))
            return 0
        try:
            stored = json.loads(baseline_path.read_text(encoding="utf-8"))
            held = stored["counts"]
            if not isinstance(held, dict):
                raise ValueError("counts is not an object")
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"cannot read {baseline_path}: {error}", file=sys.stderr)
            return 2
        methods, problems = stored_methods(stored)
        if problems:
            for problem in problems:
                print(f"cannot extend {baseline_path}: {problem}. Nothing was changed: put the file right first.", file=sys.stderr)
            return 2
        findings_now = evaluate(repo, {})
        added = {
            f.rule.id: f.count
            for f in findings_now
            if f.rule.kind == "ratchet" and f.count is not None and f.rule.id not in held
        }
        # A count the baseline holds that was taken with an older method is re-recorded once: the kit changed how it
        # counts, the project changed nothing. Only a rule of COUNT_METHODS can be, and only from a lower method the
        # baseline can truly have had (stored_methods) to the checker's. What the project was over its old figure,
        # counted the old way, it is over the new one (the ratchet's debt stays); what it was under is not kept, so it
        # starts level. A count that merely rose, with the method unchanged, is never touched.
        recounted: Dict[str, int] = {}
        settled: Dict[str, int] = {}
        entries = stored.get("methods", {})
        for f in findings_now:
            rule = f.rule.id
            if rule not in COUNT_METHODS or f.rule.kind != "ratchet" or f.count is None or rule not in held:
                continue
            old_method = methods[rule]
            if old_method >= count_method(rule):
                if rule not in entries:
                    settled[rule] = old_method
                    print(f"not re-recorded: {rule} (a baseline of standard {stored.get('standard_version')} already holds "
                          "the figure as it is counted now)")
                continue
            old_count = count_by_method(repo, rule, old_method)
            if old_count is None:
                print(f"not re-recorded: {rule} (its figure was taken with method {old_method}, which this checker can no "
                      "longer count, so what was over it cannot be carried: the figure is left as it is)")
                continue
            before = held[rule] if isinstance(held[rule], int) and not isinstance(held[rule], bool) else 0
            over, under = max(0, old_count - before), max(0, before - old_count)
            recounted[rule] = max(0, f.count - over)
            over_now = f.count - recounted[rule]
            if over and over_now == over:
                carried = f", {over} over as before"
            elif over:
                carried = f", {over_now} over where it was {over} (a figure cannot go below 0)"
            else:
                carried = f", the {under} it was under are not kept" if under else ""
            print(f"re-recorded: {rule} {held[rule]} -> {recounted[rule]}{carried} "
                  "(the way it is counted changed in this kit version)")
        held.update(recounted)
        if added:
            held.update(added)
        fresh = {**methods_of({**added, **recounted}), **settled}
        if fresh:
            stored["methods"] = dict(sorted({**entries, **fresh}.items()))
        # A rule the checker decides that fails today and was not held: a newer checker judges something it did not
        # before (requirements files, 3.1.1). The change under test did not cause it, so it is held, as on adoption.
        already = stored.get("held", []) if isinstance(stored.get("held"), list) else []
        newly = sorted(
            f.rule.id for f in evaluate(repo, dict(held))
            if f.rule.kind == "auto" and f.rule.level == "must" and f.status == "fail" and f.rule.blocks and f.rule.id not in already
        )
        if newly:
            stored["held"] = sorted(set(already) | set(newly))
        # A figure still at an older method that this run could not re-record (the rule gave no count: not asked, or
        # it does not apply today; or the checker no longer holds that method) keeps the file at its version: the
        # version is what says such a figure is an old one, so raising it would have a later run take the figure for a
        # new one and never carry what was over it.
        waiting = sorted(rule for rule in COUNT_METHODS if rule in held and rule not in recounted and methods[rule] < count_method(rule))
        if waiting and stored.get("standard_version") != STANDARD_VERSION:
            print(f"standard_version stays {stored.get('standard_version')}: {', '.join(waiting)} could not be re-recorded in this "
                  "run and is still to be")
        stamp = not waiting and stored.get("standard_version") != STANDARD_VERSION
        if added or recounted or settled or newly or stamp:
            if not waiting:
                stored["standard_version"] = STANDARD_VERSION  # the baseline now holds this version's counts
            baseline_path.write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")
        print("added to the baseline: " + (", ".join(f"{rule} {count}" for rule, count in sorted(added.items())) or "nothing")
              + ("; held (reported, not blocking): " + ", ".join(newly) if newly else ""))
        return 0
    if args.write_baseline:
        counts = {
            f.rule.id: f.count
            for f in evaluate(repo, {})
            if f.rule.kind == "ratchet" and f.count is not None
        }
        content: Dict[str, Any] = {"standard_version": STANDARD_VERSION, "counts": counts}
        if methods_of(counts):
            content["methods"] = methods_of(counts)
        # A rule the checker decides that fails today is held too: on adoption it was already failing, so it is
        # reported and does not block until it is put right ("What may block").
        failing = sorted(
            f.rule.id for f in evaluate(repo, counts)
            if f.rule.kind == "auto" and f.rule.level == "must" and f.status == "fail" and f.rule.blocks
        )
        if failing:
            content["held"] = failing
        try:
            kept = json.loads(baseline_path.read_text(encoding="utf-8")).get(BROWSER_KEY)
            if isinstance(kept, int) and not isinstance(kept, bool):
                content[BROWSER_KEY] = kept  # the ceiling for browser tests is recorded separately
        except (OSError, ValueError, AttributeError):
            pass
        try:
            baseline_path.write_text(json.dumps(content, indent=2) + "\n", encoding="utf-8")
        except OSError as error:
            print(f"cannot write {baseline_path}: {error}", file=sys.stderr)
            return 2
        print(f"wrote {baseline_path} with {len(counts)} counts")
        return 0

    findings = evaluate(repo, load_baseline(baseline_path), load_methods(baseline_path))
    print({"text": as_text, "json": as_json, "markdown": as_markdown}[args.format](repo, findings))
    if args.report_only:
        return 0
    # Only what a machine found fails the run. A manual rule that a person recorded as not met lowers the score and
    # is listed, and does not fail the run: otherwise an honest "not met" would turn CI red and hold a deploy, and
    # nobody would record one.
    held = load_held(baseline_path)
    blocking = [
        f for f in findings
        if f.rule.level == "must" and f.status == "fail" and f.rule.kind != "manual" and f.rule.blocks
        and f.rule.id not in held
    ]
    if held and args.format == "text":
        still = sorted(f.rule.id for f in findings if f.rule.id in held and f.status == "fail")
        print(f"Held since adoption (reported, not blocking): {', '.join(still) or 'none, all put right'}.")
    return 1 if blocking else 0


if __name__ == "__main__":
    sys.exit(main())
