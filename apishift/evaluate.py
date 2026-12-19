"""Step 4a: measure how well APIShift works, against an answer key.

The tests (Steps 1-3) prove OUR code works, using a fake model. They can't
tell us whether the REAL model gives good answers. This module can.

A benchmark CASE is: old spec + new spec + a repo + an ANSWER KEY that
says, for each line, whether it is really affected or unrelated (see
benchmarks/cases/*/case.yaml). We run the pipeline and compare.

Metrics (for "which lines are affected?"):
  TP  true positive   flagged, and really affected        (good)
  FP  false positive  flagged, but unrelated              (false alarm)
  FN  false negative  really affected, but not flagged    (missed: the dangerous one)
  TN  true negative   unrelated, and not flagged          (good)

  precision = TP / (TP + FP)   "of what we flagged, how much was right?"
  recall    = TP / (TP + FN)   "of what was really affected, how much did we find?"
  F1        = their harmonic mean (one number; low if EITHER is low)

We always score two systems on the same cases:
  * baseline: static analysis only (Step 2a, everything it finds is kept)
  * llm:      static analysis + the LLM filter (Steps 2a + 2b)
The difference between them is what the LLM is worth. A metric without a
baseline means little.

Each FN is also split by WHO missed it, because the fixes are different:
  missed_by_locator  Step 2a never found the line  -> improve the static search
  wrongly_filtered   found, but the LLM threw it out -> improve the prompt / model
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import yaml

from .diff import diff_specs
from .locator import locate
from .patcher import generate_patch
from .spec_loader import load_spec
from .validator import DEFAULT_TEST_CMD, validate
from .verifier import Judge, VerifyResult, verify

Line = tuple[str, int]  # (file, line)


class CaseError(Exception):
    """A benchmark case file is missing or malformed."""


# --------------------------------------------------------------------------
# Loading cases
# --------------------------------------------------------------------------

@dataclass
class Case:
    name: str
    description: str
    old_spec: Path
    new_spec: Path
    repo: Path
    affected: set[Line]
    unrelated: set[Line]


def _parse_lines(items, where: str) -> set[Line]:
    out = set()
    for item in items or []:
        file, sep, line = str(item).rpartition(":")
        if not sep or not line.isdigit():
            raise CaseError(f"{where}: expected 'file:line', got {item!r}")
        out.add((file, int(line)))
    return out


def load_case(case_file: str | Path) -> Case:
    case_file = Path(case_file)
    try:
        data = yaml.safe_load(case_file.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise CaseError(f"{case_file}: {exc}") from exc
    if not isinstance(data, dict):
        raise CaseError(f"{case_file}: not a YAML mapping")
    base = case_file.parent
    paths = {}
    for key in ("old_spec", "new_spec", "repo"):
        if key not in data:
            raise CaseError(f"{case_file}: missing '{key}'")
        paths[key] = (base / data[key]).resolve()
        if not paths[key].exists():
            raise CaseError(f"{case_file}: {key} not found: {paths[key]}")
    affected = _parse_lines(data.get("affected"), f"{case_file} affected")
    unrelated = _parse_lines(data.get("unrelated"), f"{case_file} unrelated")
    both = affected & unrelated
    if both:
        raise CaseError(f"{case_file}: lines are both affected and unrelated: {sorted(both)}")
    return Case(str(data.get("name", base.name)), str(data.get("description", "")).strip(),
                paths["old_spec"], paths["new_spec"], paths["repo"], affected, unrelated)


def find_cases(root: str | Path) -> list[Case]:
    """Every case.yaml one level below `root`, sorted by folder name."""
    root = Path(root)
    if not root.is_dir():
        raise CaseError(f"benchmark folder not found: {root}")
    cases = [load_case(f) for f in sorted(root.glob("*/case.yaml"))]
    if not cases:
        raise CaseError(f"no benchmark cases (*/case.yaml) in {root}")
    return cases


# --------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------

@dataclass
class Scores:
    tp: int = 0
    fp: int = 0
    fn: int = 0
    tn: int = 0
    false_alarms: list[Line] = field(default_factory=list)       # the FPs
    missed_by_locator: list[Line] = field(default_factory=list)  # FNs: Step 2a never found them
    wrongly_filtered: list[Line] = field(default_factory=list)   # FNs: the LLM threw them out
    unlabeled: list[Line] = field(default_factory=list)          # found, but not in the answer key
    not_judged: list[Line] = field(default_factory=list)         # LLM call failed -> kept by the fail-safe

    @property
    def precision(self) -> float | None:
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else None

    @property
    def recall(self) -> float | None:
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else None

    @property
    def f1(self) -> float | None:
        p, r = self.precision, self.recall
        if p is None or r is None or p + r == 0:
            return None
        return 2 * p * r / (p + r)

    def __add__(self, other: Scores) -> Scores:
        return Scores(self.tp + other.tp, self.fp + other.fp, self.fn + other.fn, self.tn + other.tn,
                      self.false_alarms + other.false_alarms,
                      self.missed_by_locator + other.missed_by_locator,
                      self.wrongly_filtered + other.wrongly_filtered,
                      self.unlabeled + other.unlabeled,
                      self.not_judged + other.not_judged)

    def to_dict(self) -> dict:
        return {"tp": self.tp, "fp": self.fp, "fn": self.fn, "tn": self.tn,
                "precision": self.precision, "recall": self.recall, "f1": self.f1,
                "false_alarms": [f"{f}:{n}" for f, n in self.false_alarms],
                "missed_by_locator": [f"{f}:{n}" for f, n in self.missed_by_locator],
                "wrongly_filtered": [f"{f}:{n}" for f, n in self.wrongly_filtered],
                "unlabeled": [f"{f}:{n}" for f, n in self.unlabeled],
                "not_judged": [f"{f}:{n}" for f, n in self.not_judged]}


def score(case: Case, verified: VerifyResult, judged: bool = False) -> Scores:
    """Compare the pipeline's verdicts with the answer key.

    judged=True (an LLM run): also record lines the LLM never judged because
    its call failed. The fail-safe kept them, so they still count in the
    scores (that's what the system really did), but the report must not
    blame the LLM for them."""
    found = {(v.candidate.file, v.candidate.line) for vs in verified.verdicts.values() for v in vs}
    flagged = {(v.candidate.file, v.candidate.line) for vs in verified.verdicts.values() for v in vs
               if v.affected}
    s = Scores()
    s.tp = len(flagged & case.affected)
    s.false_alarms = sorted(flagged & case.unrelated)
    s.fp = len(s.false_alarms)
    s.missed_by_locator = sorted(case.affected - found)
    s.wrongly_filtered = sorted((case.affected & found) - flagged)
    s.fn = len(s.missed_by_locator) + len(s.wrongly_filtered)
    s.tn = len(case.unrelated - flagged)
    s.unlabeled = sorted(found - case.affected - case.unrelated)
    if judged:
        s.not_judged = sorted({(v.candidate.file, v.candidate.line) for vs in verified.verdicts.values()
                               for v in vs if v.source == "fallback"})
    return s


# --------------------------------------------------------------------------
# Running
# --------------------------------------------------------------------------

@dataclass
class CaseResult:
    case: Case
    baseline: Scores
    llm: Scores | None = None          # None = baseline-only run
    patch_verdict: str | None = None   # Step 3b verdict, if --with-patch
    patch_reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    seconds: float = 0.0


@dataclass
class EvalRun:
    results: list[CaseResult]
    model: str | None = None           # None = baseline only

    @property
    def baseline(self) -> Scores:
        return sum((r.baseline for r in self.results), Scores())

    @property
    def llm(self) -> Scores | None:
        if self.model is None:
            return None
        return sum((r.llm for r in self.results if r.llm), Scores())

    @property
    def patch_pass_rate(self) -> tuple[int, int] | None:
        verdicts = [r.patch_verdict for r in self.results if r.patch_verdict is not None]
        return (verdicts.count("pass"), len(verdicts)) if verdicts else None


def evaluate_case(case: Case, judge: Judge | None, with_patch: bool = False,
                  test_cmd: list[str] | None = DEFAULT_TEST_CMD) -> CaseResult:
    start = time.perf_counter()
    changes = diff_specs(load_spec(case.old_spec), load_spec(case.new_spec))
    located = locate(changes, case.repo)
    result = CaseResult(case, baseline=score(case, verify(located, case.repo, judge=None)))
    if judge is not None:
        verified = verify(located, case.repo, judge)
        result.llm = score(case, verified, judged=True)
        result.warnings += verified.warnings
        if with_patch:
            patch = generate_patch(verified, case.repo, judge)
            result.warnings += patch.warnings
            if patch.files:
                v = validate(patch, changes, verified, case.repo, test_cmd)
                result.patch_verdict, result.patch_reasons = v.verdict, v.reasons
            else:
                result.patch_verdict, result.patch_reasons = "fail", ["no usable patch from the model"]
    if result.baseline.unlabeled:
        result.warnings.append(f"answer key is incomplete: {len(result.baseline.unlabeled)} found line(s) "
                               "are not labelled, so they are left out of the scores")
    result.seconds = time.perf_counter() - start
    return result


def run_eval(cases: list[Case], judge: Judge | None, model: str | None = None,
             with_patch: bool = False, test_cmd: list[str] | None = DEFAULT_TEST_CMD,
             workers: int = 1, on_done: Callable[[CaseResult, int, int], None] | None = None) -> EvalRun:
    """Score every case. workers > 1 runs cases at the same time (each LLM call mostly waits on
    the network, so threads help a lot). Results keep the cases' order; on_done(result, done,
    total) is called as each case finishes, so long runs show progress."""
    results: list[CaseResult | None] = [None] * len(cases)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(evaluate_case, c, judge, with_patch, test_cmd): i for i, c in enumerate(cases)}
        for done, future in enumerate(as_completed(futures), 1):
            results[futures[future]] = result = future.result()
            if on_done:
                on_done(result, done, len(cases))
    return EvalRun(results, model if judge is not None else None)
