"""Step 3b: check that Step 3a's patch actually works, in a throwaway copy.

"It parses" (Step 3a's check) is not "it works". Here we apply the patch to
a temporary COPY of the repo and gather two kinds of evidence:

  1. Re-scan: run Step 2a's locator again on the patched copy.
     If code still reads the removed field AS DATA (data["user_id"],
     data.get("user_id"), {"user_id": ...}, ID_FIELD = "user_id"), the patch
     missed something -> FAIL.
     Plain Python names (Customer.user_id, Customer(user_id=...)) may stay:
     fixing at the boundary keeps internal names. We list them for the
     reviewer but don't fail on them.

  2. Tests: run the repo's tests BEFORE and AFTER the patch, in the copy.
     The baseline matters: a test that already failed is not the patch's
     fault. What we look for is "passed before, fails after".

  3. Test files the patch edits: the LLM could "pass" the tests by changing
     them. Updating test DATA to the new API shape is normal, so every
     changed test file is listed for the reviewer. But if the patch REMOVES
     assertions or test functions, the verdict drops to "attention": a
     migration should change test data, not delete checks.

The user's repo is never touched; the copy is deleted afterwards.

Caution: running tests executes the repo's code. That's the point (it's
your own test suite), but only validate repos you trust.
"""
from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .locator import SKIP_DIRS, locate
from .models import Change, Usage
from .patcher import PatchResult
from .verifier import VerifyResult

# Match kinds where the code uses the field NAME AS DATA (a string key).
# After a correct migration, none of these may remain.
DATA_KINDS = {"subscript", "dict_get", "dict_key", "constant"}

DEFAULT_TEST_CMD = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
TEST_TIMEOUT = 300  # seconds per test run
OUTPUT_TAIL = 30    # lines of test output kept for the report


@dataclass
class TestRun:
    status: str        # "passed", "failed", "no_tests", "error"
    summary: str       # e.g. "3 passed in 0.12s"
    output: str = ""   # last lines of the output, for debugging


@dataclass
class TestFileChange:
    file: str
    asserts_before: int
    asserts_after: int
    tests_before: int     # number of test functions (def test_...)
    tests_after: int

    @property
    def weakened(self) -> bool:
        return self.asserts_after < self.asserts_before or self.tests_after < self.tests_before


@dataclass
class ValidationResult:
    leftovers: list[Usage] = field(default_factory=list)    # still reads the old field as data -> fail
    kept_names: list[Usage] = field(default_factory=list)   # names kept on purpose -> for review
    tests_before: TestRun | None = None                     # None = tests were not run
    tests_after: TestRun | None = None
    test_file_changes: list[TestFileChange] = field(default_factory=list)
    verdict: str = "pass"                                    # "pass", "attention" or "fail"
    reasons: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# The sandbox
# --------------------------------------------------------------------------

def copy_repo(repo: Path, dest: Path) -> Path:
    """Copy the repo, minus virtualenvs, caches and .git (big and not needed)."""
    target = dest / "repo"
    shutil.copytree(repo, target, ignore=shutil.ignore_patterns(*SKIP_DIRS))
    return target


def write_patch(copy: Path, patch: PatchResult) -> None:
    for f in patch.files:
        if f.status == "patched":
            (copy / f.file).write_text(f.patched, encoding="utf-8")


# --------------------------------------------------------------------------
# Check 1: re-scan
# --------------------------------------------------------------------------

def rescan(changes: list[Change], copy: Path, verified: VerifyResult) -> tuple[list[Usage], list[Usage]]:
    """Run the locator on the patched copy. Returns (leftovers, kept_names).

    Matches Step 2b judged unrelated (e.g. the login Session.user_id) are
    skipped. They are matched by (file, code) because line numbers can move
    after a patch."""
    unrelated = {(v.candidate.file, u.code)
                 for verdicts in verified.verdicts.values() for v in verdicts if not v.affected
                 for u in v.candidate.usages}
    leftovers, kept = [], []
    for usages in locate(changes, copy).usages.values():
        for u in usages:
            if (u.file, u.code) in unrelated:
                continue
            (leftovers if u.kind in DATA_KINDS else kept).append(u)
    return leftovers, kept


# --------------------------------------------------------------------------
# Check 2: tests
# --------------------------------------------------------------------------

SUMMARY_RE = re.compile(r"\b(passed|failed|error|errors|no tests ran)\b")


def run_tests(cmd: list[str], cwd: Path, timeout: int = TEST_TIMEOUT) -> TestRun:
    """Run the test command. pytest exit codes: 0 ok, 1 failures, 5 no tests.

    PYTHONDONTWRITEBYTECODE: the "before" run must not leave .pyc files behind. Python
    decides a .pyc is stale by source mtime (whole seconds) and size, so a patch that keeps
    the size (a + b -> a - b) written in the same second would make the "after" run test
    the OLD code and pass a broken patch. (CI caught this.)"""
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return TestRun("error", f"timed out after {timeout}s")
    except OSError as exc:
        return TestRun("error", f"could not start the tests: {exc}")
    lines = (proc.stdout + proc.stderr).strip().splitlines()
    summary = next((l.strip(" =") for l in reversed(lines) if SUMMARY_RE.search(l)),
                   lines[-1] if lines else "")
    tail = "\n".join(lines[-OUTPUT_TAIL:])
    status = {0: "passed", 1: "failed", 5: "no_tests"}.get(proc.returncode, "error")
    if status == "error":
        summary = f"exit code {proc.returncode}: {summary}"
    return TestRun(status, summary, tail)


# --------------------------------------------------------------------------
# Check 3: did the patch edit (or weaken) the tests?
# --------------------------------------------------------------------------

def is_test_file(path: str) -> bool:
    """pytest's conventions: test_*.py, *_test.py, conftest.py, or inside a tests/ folder."""
    parts = path.replace("\\", "/").split("/")
    name = parts[-1]
    return (name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"
            or any(p in ("test", "tests") for p in parts[:-1]))


def _count_checks(source: str) -> tuple[int, int]:
    """(assert statements, test functions) in a file. pytest.raises counts as a check too."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return 0, 0
    asserts = tests = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            asserts += 1
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr == "raises"):
            asserts += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            tests += 1
    return asserts, tests


def changed_test_files(patch: PatchResult) -> list[TestFileChange]:
    out = []
    for f in patch.files:
        if f.status == "patched" and is_test_file(f.file):
            a_before, t_before = _count_checks(f.original)
            a_after, t_after = _count_checks(f.patched)
            out.append(TestFileChange(f.file, a_before, a_after, t_before, t_after))
    return out


# --------------------------------------------------------------------------
# Putting it together
# --------------------------------------------------------------------------

def _verdict(result: ValidationResult, patch: PatchResult) -> None:
    fail, attention = [], []
    if result.leftovers:
        fail.append(f"{len(result.leftovers)} place(s) still read the old field as data")
    before, after = result.tests_before, result.tests_after
    if after is None:
        attention.append("tests were not run")
    elif after.status == "no_tests":
        if before is not None and before.status != "no_tests":
            attention.append("no tests are left after the patch, so only the re-scan checked it")
        else:
            attention.append("the repo has no tests, so only the re-scan checked the patch")
    elif before and before.status == "passed" and after.status != "passed":
        fail.append(f"tests passed before the patch and {after.status} after it")
    elif after.status != "passed":
        attention.append(f"tests {after.status} after the patch, but they were already "
                         f"{before.status if before else 'unknown'} before it")
    for t in result.test_file_changes:
        if t.weakened:
            attention.append(f"the patch weakened {t.file}: assertions {t.asserts_before} -> {t.asserts_after}, "
                             f"test functions {t.tests_before} -> {t.tests_after}")
    if patch.rejected:
        attention.append(f"{len(patch.rejected)} file(s) were rejected in Step 3a and need manual fixes")
    if patch.warnings:
        attention.append("Step 3a reported warnings")
    result.verdict = "fail" if fail else "attention" if attention else "pass"
    result.reasons = fail + attention


def validate(patch: PatchResult, changes: list[Change], verified: VerifyResult, repo: str | Path,
             test_cmd: list[str] | None = DEFAULT_TEST_CMD, timeout: int = TEST_TIMEOUT) -> ValidationResult:
    """Apply the patch to a temp copy, re-scan it and run the tests before and after.
    test_cmd=None skips the tests."""
    repo = Path(repo)
    result = ValidationResult(test_file_changes=changed_test_files(patch))
    with tempfile.TemporaryDirectory(prefix="apishift-", ignore_cleanup_errors=True) as tmp:
        copy = copy_repo(repo, Path(tmp))
        if test_cmd:
            result.tests_before = run_tests(test_cmd, copy, timeout)
        write_patch(copy, patch)
        result.leftovers, result.kept_names = rescan(changes, copy, verified)
        if test_cmd:
            result.tests_after = run_tests(test_cmd, copy, timeout)
    _verdict(result, patch)
    return result
