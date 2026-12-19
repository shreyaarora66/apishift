"""Tests for Step 2b: the LLM judge.

No test here calls the real API. A FakeJudge plays the model, so the tests
are free, instant and give the same result every time. What we test is OUR
code: the prompt we build, and how we handle every kind of answer.
"""
from pathlib import Path
from types import SimpleNamespace

import pytest

from apishift.cli import main
from apishift.diff import diff_specs
from apishift.locator import locate
from apishift.spec_loader import load_spec
from apishift.verifier import (ClaudeJudge, FakeJudge, JudgeError, candidates_in_prompt,
                               group_candidates, verify)

ROOT = Path(__file__).parent.parent
SPECS = ROOT / "examples" / "specs"
SAMPLE_REPO = ROOT / "examples" / "sample_repo"


@pytest.fixture(scope="module")
def located():
    changes = diff_specs(load_spec(SPECS / "customers_v2.3.0.yaml"),
                         load_spec(SPECS / "customers_v2.4.0.yaml"))
    return locate(changes, SAMPLE_REPO)


def judge_by_file(unrelated_prefix="src/auth/"):
    """A fake model that answers 'unrelated' for files under one folder."""
    def answer(prompt):
        return {"verdicts": [
            {"id": cid, "affected": not f.startswith(unrelated_prefix),
             "confidence": "high", "reason": f"fake verdict for {f}:{line}"}
            for cid, f, line in candidates_in_prompt(prompt)]}
    return FakeJudge(answer)


# --- the prompt -------------------------------------------------------------

def test_same_line_matches_become_one_candidate(located):
    candidates = group_candidates(located.usages[0])
    assert len(located.usages[0]) == 11      # Step 2a matches
    assert len(candidates) == 10             # customer.py:8 matched twice -> one decision
    line8 = next(c for c in candidates if (c.file, c.line) == ("src/handlers/customer.py", 8))
    assert {u.kind for u in line8.usages} == {"keyword_arg", "subscript"}


def test_prompt_contains_change_evidence_and_code_context(located):
    fake = judge_by_file()
    verify(located, SAMPLE_REPO, fake)
    [prompt] = fake.prompts
    assert "Likely renamed to `[].customer_id`" in prompt
    assert "/components/schemas/Customer/properties/user_id" in prompt
    assert "import: from src.api_client import fetch_customer, list_customers" in prompt
    assert '>   8 |     return Customer(user_id=response["user_id"]' in prompt  # marked line
    assert '    7 |     response = fetch_customer(customer_id)' in prompt         # surrounding lines
    assert len(candidates_in_prompt(prompt)) == 10


def test_dry_run_builds_prompts_without_judging(located):
    result = verify(located, SAMPLE_REPO, judge=None)
    assert len(result.prompts) == 1
    assert all(v.affected and v.source == "fallback" for v in result.verdicts[0])


# --- handling the answer -----------------------------------------------------

def test_unrelated_candidates_are_filtered_out(located):
    result = verify(located, SAMPLE_REPO, judge_by_file("src/auth/"))
    kept = {(v.candidate.file, v.candidate.line) for v in result.verdicts[0] if v.affected}
    dropped = {(v.candidate.file, v.candidate.line) for v in result.verdicts[0] if not v.affected}
    assert dropped == {("src/auth/session.py", 7), ("src/auth/session.py", 12)}
    assert len(kept) == 8
    assert result.warnings == []


def test_missing_verdict_is_kept_to_be_safe(located):
    def answer(prompt):  # the model "forgets" C1
        return {"verdicts": [{"id": cid, "affected": False, "confidence": "high", "reason": "x"}
                             for cid, _, _ in candidates_in_prompt(prompt) if cid != "C1"]}
    result = verify(located, SAMPLE_REPO, FakeJudge(answer))
    c1 = next(v for v in result.verdicts[0] if v.candidate.id == "C1")
    assert (c1.affected, c1.source) == (True, "fallback")
    assert any("C1" in w for w in result.warnings)


def test_unknown_ids_and_bad_values_are_not_trusted(located):
    def answer(prompt):
        return {"verdicts": [
            {"id": "C99", "affected": False, "confidence": "high", "reason": "made up"},
            {"id": "C2", "affected": "no", "confidence": "high", "reason": "not a bool"},
            {"id": "C3", "affected": False, "confidence": "very sure", "reason": "odd confidence"},
        ]}
    result = verify(located, SAMPLE_REPO, FakeJudge(answer))
    by_id = {v.candidate.id: v for v in result.verdicts[0]}
    assert any("C99" in w for w in result.warnings)
    assert (by_id["C2"].affected, by_id["C2"].source) == (True, "fallback")
    assert (by_id["C3"].affected, by_id["C3"].confidence) == (False, "low")


def test_judge_failure_keeps_every_candidate(located):
    def answer(prompt):
        raise ConnectionError("network down")
    result = verify(located, SAMPLE_REPO, FakeJudge(answer))
    assert all(v.affected and v.source == "fallback" for v in result.verdicts[0])
    assert "network down" in result.warnings[0]


# --- the real Claude judge, with a stub client (no network) -------------------

class StubClient:
    """Mimics the shape of anthropic.Anthropic() for the one call we make."""

    def __init__(self, stop_reason="end_turn", text='{"verdicts": []}'):
        self.calls = []
        self.response = SimpleNamespace(
            stop_reason=stop_reason,
            content=[SimpleNamespace(type="text", text=text)],
            usage=SimpleNamespace(input_tokens=1200, output_tokens=300))
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


def test_claude_judge_sends_structured_output_request_and_counts_tokens():
    stub = StubClient(text='{"verdicts": [{"id": "C1", "affected": true, "confidence": "high", "reason": "r"}]}')
    judge = ClaudeJudge(client=stub)
    answer = judge.ask("system", "prompt", {"type": "object"})
    assert answer["verdicts"][0]["id"] == "C1"
    [call] = stub.calls
    assert call["model"] == "claude-opus-5-5"
    assert call["output_config"]["format"] == {"type": "json_schema", "schema": {"type": "object"}}
    assert call["fallbacks"] == "default"
    assert (judge.input_tokens, judge.output_tokens) == (1200, 300)
    assert judge.estimated_cost() == pytest.approx((1200 * 4 + 300 * 20) / 1_000_000)


@pytest.mark.parametrize("stop_reason", ["refusal", "max_tokens"])
def test_claude_judge_rejects_unusable_answers(stop_reason):
    with pytest.raises(JudgeError):
        ClaudeJudge(client=StubClient(stop_reason=stop_reason)).ask("s", "p", {})


# --- command line -------------------------------------------------------------

def test_verify_dry_run_command_prints_prompt_for_free(capsys):
    args = ["verify", str(SPECS / "customers_v2.3.0.yaml"), str(SPECS / "customers_v2.4.0.yaml"),
            "--repo", str(SAMPLE_REPO), "--dry-run"]
    assert main(args) == 0
    out = capsys.readouterr().out
    assert '<candidate id="C1" file="src/auth/session.py" line="7"' in out


def test_missing_credentials_stops_instead_of_falling_back(located, capsys, monkeypatch):
    class NoCredsClient(StubClient):
        def _create(self, **kwargs):
            raise TypeError('"Could not resolve authentication method. Expected one of api_key ..."')

    import apishift.cli as cli
    monkeypatch.setattr(cli, "ClaudeJudge", lambda model: ClaudeJudge(model=model, client=NoCredsClient()))
    args = ["verify", str(SPECS / "customers_v2.3.0.yaml"), str(SPECS / "customers_v2.4.0.yaml"),
            "--repo", str(SAMPLE_REPO)]
    assert main(args) == 2
    assert "ant auth login" in capsys.readouterr().err
