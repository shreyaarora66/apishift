"""Tests for Step 3a: patch generation.

As in Step 2b, no test calls the real API. FakeJudges play the model: one
for Step 2b's verdicts, one for the patch. We test OUR code: the prompt, and
that every edit is checked before it is used.
"""
from pathlib import Path

import pytest

from apishift.cli import main
from apishift.diff import diff_specs
from apishift.locator import locate
from apishift.patcher import Edit, apply_edits, generate_patch
from apishift.spec_loader import load_spec
from apishift.verifier import FakeJudge, candidates_in_prompt, verify

ROOT = Path(__file__).parent.parent
SPECS = ROOT / "examples" / "specs"
SAMPLE_REPO = ROOT / "examples" / "sample_repo"


@pytest.fixture(scope="module")
def verified():
    """Step 2b result where the model correctly drops the login-session false alarm."""
    changes = diff_specs(load_spec(SPECS / "customers_v2.3.0.yaml"),
                         load_spec(SPECS / "customers_v2.4.0.yaml"))
    judge = FakeJudge(lambda prompt: {"verdicts": [
        {"id": cid, "affected": not f.startswith("src/auth/"), "confidence": "high", "reason": "fake"}
        for cid, f, _ in candidates_in_prompt(prompt)]})
    return verify(locate(changes, SAMPLE_REPO), SAMPLE_REPO, judge)


def patcher(files):
    """A fake model that returns the given {file: [(old, new), ...]} as its patch."""
    return FakeJudge(lambda prompt: {"files": [
        {"file": f, "summary": f"fake summary for {f}",
         "edits": [{"old": o, "new": n, "why": "rename user_id to customer_id"} for o, n in edits]}
        for f, edits in files.items()]})


GOOD_PATCH = {
    "src/handlers/customer.py": [
        ('Customer(user_id=response["user_id"]', 'Customer(user_id=response["customer_id"]'),
        ('c.get("user_id")', 'c.get("customer_id")'),
    ],
    "src/models/customer.py": [],   # model answers "no change needed": the fix is at the boundary
    "src/reports/export.py": [('ID_FIELD = "user_id"', 'ID_FIELD = "customer_id"')],
    "tests/test_customer_api.py": [('{"user_id": "cus_123"', '{"customer_id": "cus_123"'),
                                   ('body["user_id"]', 'body["customer_id"]')],
}


# --- the prompt -------------------------------------------------------------

def test_prompt_has_changes_whole_files_and_flagged_lines(verified):
    fake = patcher({})
    generate_patch(verified, SAMPLE_REPO, fake)
    [prompt] = fake.prompts
    assert "[T1] [BREAKING]" in prompt and "Likely renamed to `[].customer_id`" in prompt
    assert '<file path="src/models/customer.py">' in prompt
    assert 'return f"{self.user_id} <{self.email}>"' in prompt   # whole file, not just the flagged line
    assert "line 12 (T1): return [c.get(\"user_id\") for c in list_customers()]" in prompt
    assert "src/auth/session.py" not in prompt                   # filtered out in Step 2b


def test_dry_run_builds_prompt_without_asking(verified):
    result = generate_patch(verified, SAMPLE_REPO, judge=None)
    assert "<file path=" in result.prompt and result.files == []


# --- applying a good answer ---------------------------------------------------

def test_good_patch_becomes_a_unified_diff(verified):
    result = generate_patch(verified, SAMPLE_REPO, patcher(GOOD_PATCH))
    status = {f.file: f.status for f in result.files}
    assert status == {"src/handlers/customer.py": "patched", "src/models/customer.py": "unchanged",
                      "src/reports/export.py": "patched", "tests/test_customer_api.py": "patched"}
    diff = result.diff()
    assert "--- a/src/reports/export.py\n+++ b/src/reports/export.py" in diff
    assert '-ID_FIELD = "user_id"\n+ID_FIELD = "customer_id"' in diff
    assert result.rejected == [] and result.warnings == []


def test_repo_files_are_never_modified(verified):
    before = {p: p.read_bytes() for p in SAMPLE_REPO.rglob("*.py")}
    generate_patch(verified, SAMPLE_REPO, patcher(GOOD_PATCH))
    assert {p: p.read_bytes() for p in SAMPLE_REPO.rglob("*.py")} == before


def test_edits_apply_in_order():
    text, reason = apply_edits("a = 1\n", [Edit("a = 1", "a = 2", ""), Edit("a = 2", "a = 3", "")])
    assert (text, reason) == ("a = 3\n", "")


# --- not trusting a bad answer ------------------------------------------------

@pytest.mark.parametrize("old, new, expected", [
    ("user_id = 999", "x", "not found"),                       # invented code
    ("user_id", "customer_id", "appears 2 times"),             # ambiguous
    ("user_id: str", "user_id: str = (", "not valid Python"),  # breaks the syntax
])
def test_bad_edit_rejects_the_whole_file(verified, old, new, expected):
    result = generate_patch(verified, SAMPLE_REPO, patcher({
        "src/models/customer.py": [("email: str", "email: str  # ok"), (old, new)]}))
    model = next(f for f in result.files if f.file == "src/models/customer.py")
    assert model.status == "rejected" and expected in model.reason
    assert model.patched == model.original          # the good first edit was NOT applied either
    assert "src/models/customer.py" not in result.diff()


def test_edit_to_a_file_not_sent_is_ignored(verified):
    result = generate_patch(verified, SAMPLE_REPO, patcher({
        "src/auth/session.py": [("user_id: int", "customer_id: int")],
        "../outside.py": [("x", "y")]}))
    assert "src/auth/session.py" not in result.diff()
    assert any("'src/auth/session.py', which it was not given" in w for w in result.warnings)
    assert any("'../outside.py'" in w for w in result.warnings)


def test_judge_failure_gives_no_patch_and_a_warning(verified):
    def broken(prompt):
        raise TimeoutError("network down")
    result = generate_patch(verified, SAMPLE_REPO, FakeJudge(broken))
    assert result.diff() == "" and result.files == []
    assert any("network down" in w for w in result.warnings)


def test_file_the_model_skipped_is_flagged_for_review(verified):
    result = generate_patch(verified, SAMPLE_REPO, patcher(
        {"src/handlers/customer.py": GOOD_PATCH["src/handlers/customer.py"]}))
    assert any("no answer for src/reports/export.py" in w for w in result.warnings)


# --- command line ---------------------------------------------------------------

def test_patch_dry_run_command_prints_prompt_for_free(capsys):
    code = main(["patch", str(SPECS / "customers_v2.3.0.yaml"), str(SPECS / "customers_v2.4.0.yaml"),
                 "--repo", str(SAMPLE_REPO), "--dry-run"])
    out = capsys.readouterr().out
    assert code == 0
    assert "patch prompt (dry run" in out and '<file path="src/handlers/customer.py">' in out
