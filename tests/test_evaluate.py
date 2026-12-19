"""Tests for Step 4a: the evaluation harness.

These check that the SCORING is right: fake judges make known mistakes and
we check that each one is counted in the right place. (Whether the real
model is good is what `apishift eval` itself measures.)
"""
from pathlib import Path

import pytest

import apishift.cli as cli
from apishift.evaluate import CaseError, Scores, find_cases, load_case, run_eval
from apishift.verifier import FakeJudge, candidates_in_prompt

from test_validator import FakeClaude

ROOT = Path(__file__).parent.parent
CASES = ROOT / "benchmarks" / "cases"
CASE_FILE = CASES / "customers_rename" / "case.yaml"
SAMPLE_KEY = load_case(CASE_FILE)


def judge(wrong=(), case=SAMPLE_KEY):
    """Fake 2b judge that is right about everything except the lines in `wrong`."""
    def answer(prompt):
        verdicts = []
        for cid, f, line in candidates_in_prompt(prompt):
            truth = (f, line) in case.affected
            verdicts.append({"id": cid, "affected": (not truth) if (f, line) in wrong else truth,
                             "confidence": "high", "reason": "fake"})
        return {"verdicts": verdicts}
    return FakeJudge(answer)


def write_case(tmp_path, affected=None, unrelated=None):
    """A case file in tmp_path that points at the real sample repo, with our own answer key."""
    text = (f"name: custom\n"
            f"old_spec: {(ROOT / 'examples/specs/customers_v2.3.0.yaml').as_posix()}\n"
            f"new_spec: {(ROOT / 'examples/specs/customers_v2.4.0.yaml').as_posix()}\n"
            f"repo: {(ROOT / 'examples/sample_repo').as_posix()}\n"
            f"affected: {list(full_key()[0] if affected is None else affected)}\n"
            f"unrelated: {list(full_key()[1] if unrelated is None else unrelated)}\n")
    (tmp_path / "custom").mkdir(parents=True)
    (tmp_path / "custom" / "case.yaml").write_text(text)
    return tmp_path


def full_key():
    """customers_rename's answer key as 'file:line' strings."""
    return ([f"{f}:{n}" for f, n in sorted(SAMPLE_KEY.affected)],
            [f"{f}:{n}" for f, n in sorted(SAMPLE_KEY.unrelated)])


# --- loading cases ----------------------------------------------------------------

def test_case_file_is_loaded():
    case = load_case(CASE_FILE)
    assert case.name == "customers_rename"
    assert len(case.affected) == 8 and len(case.unrelated) == 2
    assert ("src/reports/export.py", 5) in case.affected
    assert case.repo.is_dir()


def test_a_line_cannot_be_both_affected_and_unrelated(tmp_path):
    write_case(tmp_path, ["src/a.py:1"], ["src/a.py:1"])
    with pytest.raises(CaseError, match="both affected and unrelated"):
        load_case(tmp_path / "custom" / "case.yaml")


def test_bad_line_format_and_missing_paths_are_rejected(tmp_path):
    write_case(tmp_path, ["src/a.py"], [])
    with pytest.raises(CaseError, match="expected 'file:line'"):
        load_case(tmp_path / "custom" / "case.yaml")
    (tmp_path / "custom" / "case.yaml").write_text("old_spec: nope.yaml\nnew_spec: nope.yaml\nrepo: .\n")
    with pytest.raises(CaseError, match="old_spec not found"):
        load_case(tmp_path / "custom" / "case.yaml")


def test_empty_benchmark_folder_is_an_error(tmp_path):
    with pytest.raises(CaseError, match="no benchmark cases"):
        find_cases(tmp_path)


# --- scoring --------------------------------------------------------------------

def test_baseline_keeps_every_candidate():
    run = run_eval([SAMPLE_KEY], judge=None)
    s = run.baseline
    assert (s.tp, s.fp, s.fn, s.tn) == (8, 2, 0, 0)
    assert s.precision == pytest.approx(0.8) and s.recall == 1.0
    assert s.false_alarms == [("src/auth/session.py", 7), ("src/auth/session.py", 12)]
    assert run.llm is None and run.model is None


def test_perfect_judge_scores_100_percent():
    run = run_eval([SAMPLE_KEY], judge(), model="fake")
    s = run.llm
    assert (s.tp, s.fp, s.fn, s.tn) == (8, 0, 0, 2)
    assert s.precision == s.recall == s.f1 == 1.0


def test_judge_that_filters_a_real_line_loses_recall():
    run = run_eval([SAMPLE_KEY], judge(wrong={("src/reports/export.py", 5)}), model="fake")
    s = run.llm
    assert s.wrongly_filtered == [("src/reports/export.py", 5)]
    assert s.missed_by_locator == []
    assert s.recall == pytest.approx(7 / 8) and s.precision == 1.0


def test_judge_that_keeps_a_false_alarm_loses_precision():
    run = run_eval([SAMPLE_KEY], judge(wrong={("src/auth/session.py", 7)}), model="fake")
    s = run.llm
    assert s.false_alarms == [("src/auth/session.py", 7)]
    assert (s.fp, s.tn) == (1, 1) and s.precision == pytest.approx(8 / 9)


def test_line_the_locator_never_found_is_blamed_on_the_locator(tmp_path):
    # api_client.py:8 isn't something Step 2a looks for; pretend the answer key says it's affected.
    write_case(tmp_path, affected=full_key()[0] + ["src/api_client.py:8"])
    run = run_eval(find_cases(tmp_path), judge=None)
    assert run.baseline.missed_by_locator == [("src/api_client.py", 8)]
    assert run.baseline.recall == pytest.approx(8 / 9)


def test_incomplete_answer_key_is_reported_not_scored(tmp_path):
    write_case(tmp_path, ["src/handlers/customer.py:8"], [])
    run = run_eval(find_cases(tmp_path), judge=None)
    r = run.results[0]
    assert len(r.baseline.unlabeled) == 9                     # 10 found - 1 labelled
    assert (r.baseline.tp, r.baseline.fp) == (1, 0)           # unlabelled lines aren't counted
    assert any("answer key is incomplete" in w for w in r.warnings)


def test_precision_is_undefined_when_nothing_is_flagged(tmp_path):
    write_case(tmp_path, [], ["src/auth/session.py:7"])
    everything_unrelated = FakeJudge(lambda p: {"verdicts": [
        {"id": cid, "affected": False, "confidence": "high", "reason": "x"}
        for cid, _, _ in candidates_in_prompt(p)]})
    s = run_eval(find_cases(tmp_path), everything_unrelated, model="fake").llm
    assert s.precision is None and s.recall is None and s.f1 is None


def test_with_patch_scores_the_validation_verdict():
    run = run_eval([SAMPLE_KEY], FakeClaude(), model="fake", with_patch=True, test_cmd=None)
    assert run.results[0].patch_verdict == "attention"   # tests skipped -> attention, not pass
    assert run.patch_pass_rate == (0, 1)


def test_lines_the_llm_never_judged_are_not_blamed_on_it():
    from apishift.report import format_eval_text

    def broken(prompt):
        raise TimeoutError("read timed out")
    run = run_eval([SAMPLE_KEY], FakeJudge(broken), model="fake")
    s = run.llm
    assert len(s.not_judged) == 10                       # every candidate fell back
    assert (s.tp, s.fp) == (8, 2)                        # still scored: that's what the system did
    text = format_eval_text(run)
    assert "INCOMPLETE: 10 line(s) were never judged" in text
    assert "kept by fail-safe (LLM call failed)  src/auth/session.py:7" in text
    assert "false alarm kept (LLM)" not in text          # the LLM isn't blamed


# --- the benchmark itself ------------------------------------------------------------
# These guard the benchmark: if the locator or an answer key changes, the
# baseline numbers change, and someone must look at why.

def test_every_answer_key_covers_everything_the_locator_finds():
    for result in run_eval(find_cases(CASES), judge=None).results:
        assert result.baseline.unlabeled == [], result.case.name


def test_benchmark_baseline_numbers():
    run = run_eval(find_cases(CASES), judge=None)
    assert [r.case.name for r in run.results] == [
        "customers_rename", "invoices_endpoint_changes", "payments_status_rename", "users_nested_zip"]
    s = run.baseline
    # Before the locator followed imported and class constants this was (21, 14, 2, 1):
    # it missed reconcile.py:7 (p[STATUS], imported) and shipping.py:11 (addr[Keys.ZIP]).
    assert (s.tp, s.fp, s.fn, s.tn) == (23, 14, 0, 1)
    assert s.missed_by_locator == []


def test_perfect_judge_on_every_case_scores_100_percent():
    """The ceiling for the LLM: it can only judge what the locator found. Now
    that the locator finds every affected line, a perfect judge gets 100%."""
    cases = find_cases(CASES)
    llm = sum((run_eval([c], judge(case=c), model="fake").llm for c in cases), Scores())
    assert (llm.tp, llm.fp, llm.fn, llm.tn) == (23, 0, 0, 15)
    assert llm.precision == llm.recall == 1.0


# --- command line -------------------------------------------------------------------

def test_eval_baseline_command_is_free_and_prints_scores(capsys, monkeypatch):
    monkeypatch.chdir(ROOT)
    code = cli.main(["eval", "--baseline-only"])
    out = capsys.readouterr().out
    assert code == 0
    assert "4 case(s)   baseline only" in out
    assert "static only (Step 2a)        62.2%   100.0%" in out
    assert "false alarm kept (static)      src/web/health.py:5" in out
    assert "MISSED" not in out


def test_eval_command_with_llm_saves_json(capsys, monkeypatch, tmp_path):
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(cli, "ClaudeJudge", FakeClaude)
    out_file = tmp_path / "results" / "run.json"
    code = cli.main(["eval", "--cases", str(write_case(tmp_path / "cases_dir")), "--out", str(out_file)])
    out = capsys.readouterr().out
    assert code == 0
    assert "static + LLM (2a + 2b)      100.0%   100.0%  100.0%" in out
    assert '"precision": 1.0' in out_file.read_text()


def test_eval_without_credentials_points_to_the_free_mode(capsys, monkeypatch):
    from apishift.verifier import MissingCredentials

    class NoCreds(FakeClaude):
        def ask(self, system, prompt, schema):   # like the real client: fails on the first request
            raise MissingCredentials("no key")
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(cli, "ClaudeJudge", NoCreds)
    assert cli.main(["eval"]) == 2
    assert "--baseline-only" in capsys.readouterr().err


def test_parallel_run_matches_sequential_and_reports_progress():
    # Same scores, same case order, whatever order the threads finish in.
    cases = find_cases(CASES)
    seen = []
    parallel = run_eval(cases, judge=None, workers=4, on_done=lambda r, done, total: seen.append((done, total)))
    sequential = run_eval(cases, judge=None)
    assert [r.case.name for r in parallel.results] == [c.name for c in cases]
    assert [r.baseline.to_dict() for r in parallel.results] == [r.baseline.to_dict() for r in sequential.results]
    assert seen == [(i, len(cases)) for i in range(1, len(cases) + 1)]
