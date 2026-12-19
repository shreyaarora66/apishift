"""Tests for Step 3b: validating a patch in a throwaway copy.

The re-scan tests use the sample repo with patches from a fake model.
The test-running tests use tiny repos made in tmp_path, so we control
whether their tests pass before and after.
"""
import sys
from pathlib import Path

import pytest

import apishift.cli as cli
from apishift.diff import diff_specs
from apishift.locator import locate
from apishift.patcher import FilePatch, PatchResult, generate_patch
from apishift.spec_loader import load_spec
from apishift.validator import is_test_file, run_tests, validate
from apishift.verifier import FakeJudge, VerifyResult, candidates_in_prompt, verify

from test_patcher import GOOD_PATCH, patcher

ROOT = Path(__file__).parent.parent
SPECS = ROOT / "examples" / "specs"
SAMPLE_REPO = ROOT / "examples" / "sample_repo"


def verdicts_answer(prompt):
    """Fake Step 2b: everything is affected except the login system."""
    return {"verdicts": [{"id": cid, "affected": not f.startswith("src/auth/"),
                          "confidence": "high", "reason": "fake"}
                         for cid, f, _ in candidates_in_prompt(prompt)]}


@pytest.fixture(scope="module")
def pipeline():
    changes = diff_specs(load_spec(SPECS / "customers_v2.3.0.yaml"),
                         load_spec(SPECS / "customers_v2.4.0.yaml"))
    verified = verify(locate(changes, SAMPLE_REPO), SAMPLE_REPO, FakeJudge(verdicts_answer))
    return changes, verified


# --- check 1: re-scan ---------------------------------------------------------

def test_good_patch_passes(pipeline):
    changes, verified = pipeline
    patch = generate_patch(verified, SAMPLE_REPO, patcher(GOOD_PATCH))
    result = validate(patch, changes, verified, SAMPLE_REPO)
    assert result.verdict == "pass", result.reasons
    assert result.leftovers == []
    assert result.tests_before.status == result.tests_after.status == "passed"


def test_internal_names_are_listed_but_do_not_fail(pipeline):
    changes, verified = pipeline
    patch = generate_patch(verified, SAMPLE_REPO, patcher(GOOD_PATCH))
    result = validate(patch, changes, verified, SAMPLE_REPO, test_cmd=None)
    kept = {(u.file, u.kind) for u in result.kept_names}
    assert ("src/models/customer.py", "model_field") in kept       # Customer.user_id kept on purpose
    assert ("src/handlers/customer.py", "keyword_arg") in kept     # Customer(user_id=...)
    assert not any(u.file.startswith("src/auth/") for u in result.kept_names)  # judged unrelated in 2b


def test_incomplete_patch_fails_with_the_lines_it_missed(pipeline):
    changes, verified = pipeline
    only_handler = {"src/handlers/customer.py": GOOD_PATCH["src/handlers/customer.py"]}
    patch = generate_patch(verified, SAMPLE_REPO, patcher(only_handler))
    result = validate(patch, changes, verified, SAMPLE_REPO, test_cmd=None)
    assert result.verdict == "fail"
    missed = {(u.file, u.kind) for u in result.leftovers}
    assert missed == {("src/reports/export.py", "constant"), ("src/reports/export.py", "subscript"),
                      ("tests/test_customer_api.py", "dict_key"), ("tests/test_customer_api.py", "subscript")}


def test_validation_never_touches_the_real_repo(pipeline):
    changes, verified = pipeline
    before = {p: p.read_bytes() for p in SAMPLE_REPO.rglob("*") if p.is_file()}
    validate(generate_patch(verified, SAMPLE_REPO, patcher(GOOD_PATCH)), changes, verified, SAMPLE_REPO)
    after = {p: p.read_bytes() for p in SAMPLE_REPO.rglob("*") if p.is_file()}
    assert after == before


# --- check 2: tests before and after -------------------------------------------

def make_repo(tmp_path, test_body):
    """A tiny repo: src/calc.py + one test. Returns (repo, patch that changes calc.py)."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "__init__.py").write_text("")
    original = "def total(a, b):\n    return a + b\n"
    (tmp_path / "src" / "calc.py").write_text(original)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_calc.py").write_text(f"from src.calc import total\n\n\ndef test_total():\n    {test_body}\n")
    broken = "def total(a, b):\n    return a - b\n"
    patch = PatchResult(files=[FilePatch("src/calc.py", original, broken, [], "", "patched")])
    return tmp_path, patch


def test_patch_that_breaks_a_passing_test_fails(tmp_path):
    repo, patch = make_repo(tmp_path, "assert total(2, 2) == 4")
    result = validate(patch, [], VerifyResult(targets=[]), repo)
    assert (result.tests_before.status, result.tests_after.status) == ("passed", "failed")
    assert result.verdict == "fail"
    assert "passed before the patch and failed after it" in result.reasons[0]


def test_test_that_already_failed_is_not_blamed_on_the_patch(tmp_path):
    repo, patch = make_repo(tmp_path, "assert total(2, 2) == 99")
    result = validate(patch, [], VerifyResult(targets=[]), repo)
    assert (result.tests_before.status, result.tests_after.status) == ("failed", "failed")
    assert result.verdict == "attention"
    assert "already failed before it" in result.reasons[0]


def test_repo_without_tests_needs_attention(tmp_path):
    repo, patch = make_repo(tmp_path, "pass")
    (repo / "tests" / "test_calc.py").unlink()
    result = validate(patch, [], VerifyResult(targets=[]), repo)
    assert result.tests_after.status == "no_tests"
    assert result.verdict == "attention"


def test_skipped_tests_need_attention(tmp_path):
    repo, patch = make_repo(tmp_path, "pass")
    result = validate(patch, [], VerifyResult(targets=[]), repo, test_cmd=None)
    assert result.tests_after is None and result.verdict == "attention"


def test_hanging_tests_time_out(tmp_path):
    run = run_tests([sys.executable, "-c", "import time; time.sleep(10)"], tmp_path, timeout=1)
    assert run.status == "error" and "timed out" in run.summary


# --- check 3: test files edited by the patch ----------------------------------------

@pytest.mark.parametrize("path, expected", [
    ("tests/test_customer_api.py", True), ("src/calc_test.py", True), ("conftest.py", True),
    ("tests/helpers.py", True), ("src/handlers/customer.py", False), ("src/testing_utils.py", False),
])
def test_test_files_are_recognised(path, expected):
    assert is_test_file(path) is expected


def test_updated_test_data_is_listed_but_does_not_fail(pipeline):
    changes, verified = pipeline
    patch = generate_patch(verified, SAMPLE_REPO, patcher(GOOD_PATCH))
    result = validate(patch, changes, verified, SAMPLE_REPO, test_cmd=[sys.executable, "-m", "pytest", "-q"])
    [change] = result.test_file_changes
    assert change.file == "tests/test_customer_api.py"
    assert (change.asserts_before, change.asserts_after) == (1, 1) and not change.weakened
    assert result.verdict == "pass"


def test_patch_that_deletes_an_assertion_needs_attention(pipeline):
    changes, verified = pipeline
    cheating = dict(GOOD_PATCH)
    cheating["tests/test_customer_api.py"] = [
        ('{"user_id": "cus_123"', '{"customer_id": "cus_123"'),
        ('    assert body["user_id"] == "cus_123"', '    pass')]   # "fixes" the test by deleting the check
    result = validate(generate_patch(verified, SAMPLE_REPO, patcher(cheating)), changes, verified,
                      SAMPLE_REPO, test_cmd=[sys.executable, "-m", "pytest", "-q"])
    assert result.tests_after.status == "passed"     # the tests pass... because the check is gone
    assert result.verdict == "attention"
    assert any("weakened tests/test_customer_api.py: assertions 1 -> 0" in r for r in result.reasons)


def test_patch_that_deletes_a_test_function_needs_attention(tmp_path):
    test_src = "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 2\n"
    (tmp_path / "test_x.py").write_text(test_src)
    shortened = "def test_a():\n    assert 1\n\n\ndef helper_b():\n    assert 2\n"
    patch = PatchResult(files=[FilePatch("test_x.py", test_src, shortened, [], "", "patched")])
    result = validate(patch, [], VerifyResult(targets=[]), tmp_path, test_cmd=None)
    [change] = result.test_file_changes
    assert (change.tests_before, change.tests_after) == (2, 1) and change.weakened
    assert any("test functions 2 -> 1" in r for r in result.reasons)


# --- the whole pipeline from the command line ------------------------------------

class FakeClaude:
    """Replaces ClaudeJudge in the CLI: answers Step 2b and Step 3a by looking at the schema."""
    def __init__(self, model="fake-model", **_):
        self.model, self.input_tokens, self.output_tokens = model, 0, 0

    def ask(self, system, prompt, schema):
        if "verdicts" in schema["properties"]:
            return verdicts_answer(prompt)
        return patcher(GOOD_PATCH).ask(system, prompt, schema)

    def estimated_cost(self):
        return None


def test_patch_command_runs_the_whole_pipeline(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "ClaudeJudge", FakeClaude)
    out_file = tmp_path / "fix.patch"
    code = cli.main(["patch", str(SPECS / "customers_v2.3.0.yaml"), str(SPECS / "customers_v2.4.0.yaml"),
                     "--repo", str(SAMPLE_REPO), "--out", str(out_file)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "Validation: READY FOR REVIEW" in out
    assert "before patch: passed" in out and "after patch:  passed" in out
    assert "ok       tests/test_customer_api.py  assertions 1 -> 1" in out
    assert '+ID_FIELD = "customer_id"' in out_file.read_text()


def test_verdict_says_when_the_patch_removed_every_test():
    from types import SimpleNamespace
    from apishift.validator import TestRun, ValidationResult, _verdict
    result = ValidationResult(tests_before=TestRun("failed", "1 failed"), tests_after=TestRun("no_tests", "no tests ran"))
    _verdict(result, SimpleNamespace(rejected=[], warnings=[]))
    assert any("no tests are left after the patch" in r for r in result.reasons)


def test_tests_run_without_writing_bytecode(tmp_path):
    # A stale .pyc from the "before" run could make the "after" run test the old code.
    import sys
    from apishift.validator import run_tests
    check = "import os, sys; sys.exit(0 if os.environ.get('PYTHONDONTWRITEBYTECODE') == '1' else 1)"
    assert run_tests([sys.executable, "-c", check], tmp_path).status == "passed"


def test_same_size_patch_in_the_same_second_is_still_caught(tmp_path):
    # Regression: a + b -> a - b keeps the file size; it must still fail after the patch.
    for i in range(3):
        (tmp_path / str(i)).mkdir()
        repo, patch = make_repo(tmp_path / str(i), "assert total(2, 2) == 4")
        result = validate(patch, [], VerifyResult(targets=[]), repo)
        assert result.tests_after.status == "failed"
