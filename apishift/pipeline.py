"""Step 5: run the whole pipeline in one call and return plain JSON data.

The CLI prints each step's result as text. The web UI needs the same
results as DATA, plus progress while it runs (a Gemini run takes minutes).
So this module chains the steps:

    diff (1) -> locate (2a) -> verify (2b) -> patch (3a) -> validate (3b)

and calls `progress(stage, state, detail)` before and after each one, so
the server can show live progress. It reuses the step functions unchanged.

judge=None means "no LLM": static analysis only. Nothing is filtered and no
patch is generated, which is free and instant.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Callable

from .diff import diff_specs
from .locator import locate
from .models import Severity
from .patcher import generate_patch
from .report import group_changes
from .spec_loader import load_spec
from .validator import DEFAULT_TEST_CMD, validate
from .verifier import Judge, verify

STAGES = [  # (key, label shown in the UI)
    ("diff", "Compare the two API specs"),
    ("locate", "Find candidate code (static analysis)"),
    ("verify", "LLM judges each candidate"),
    ("patch", "LLM proposes a patch"),
    ("validate", "Validate the patch in a temp copy"),
]

Progress = Callable[[str, str, str], None]  # (stage, "running"/"done"/"skipped", detail)


def _root_causes(changes) -> dict:
    """Counts per severity, one per ROOT CAUSE: a schema change returned by 3
    endpoints is 3 Change records but 1 thing to fix (same grouping as the text report)."""
    counts = {"breaking": 0, "warning": 0, "safe": 0}
    for group in group_changes(changes):
        counts[group[0].severity.value] += 1
    return counts


def _version(spec: dict) -> str:
    return str((spec.get("info") or {}).get("version", "?"))


def analyze(old_spec: str | Path, new_spec: str | Path, repo: str | Path, judge: Judge | None = None,
            run_tests: bool = False, progress: Progress | None = None) -> dict:
    """Run every step and return the results as JSON-ready data."""
    progress = progress or (lambda stage, state, detail: None)
    repo = Path(repo)
    trace: list[dict] = []

    def step(stage: str, fn, describe):
        """Run one stage, timing it and reporting progress."""
        progress(stage, "running", "")
        start = time.perf_counter()
        value = fn()
        detail = describe(value)
        trace.append({"stage": stage, "label": dict(STAGES)[stage], "state": "done",
                      "seconds": round(time.perf_counter() - start, 2), "detail": detail})
        progress(stage, "done", detail)
        return value

    def skip(stage: str, why: str):
        trace.append({"stage": stage, "label": dict(STAGES)[stage], "state": "skipped",
                      "seconds": 0, "detail": why})
        progress(stage, "skipped", why)

    # Step 1: diff
    old, new = load_spec(old_spec), load_spec(new_spec)
    changes = step("diff", lambda: diff_specs(old, new),
                   lambda cs: "{breaking} breaking, {warning} warning, {safe} safe".format(**_root_causes(cs)))

    # Step 2a: locate
    located = step("locate", lambda: locate(changes, repo),
                   lambda r: f"{sum(len(u) for u in r.usages.values())} match(es) in {r.files_scanned} file(s)")

    # Step 2b: verify (judge=None -> nothing filtered)
    if judge is not None:
        verified = step("verify", lambda: verify(located, repo, judge),
                        lambda r: "{} affected, {} filtered out".format(
                            sum(v.affected for vs in r.verdicts.values() for v in vs),
                            sum(not v.affected for vs in r.verdicts.values() for v in vs)))
    else:
        verified = verify(located, repo, judge=None)
        skip("verify", "no LLM selected: every candidate is kept")

    # Step 3a + 3b: patch and validate (need an LLM)
    patch = validation = None
    if judge is not None and any(v.affected for vs in verified.verdicts.values() for v in vs):
        patch = step("patch", lambda: generate_patch(verified, repo, judge),
                     lambda p: f"{sum(f.status == 'patched' for f in p.files)} file(s) patched, "
                               f"{len(p.rejected)} rejected")
        if patch.files:
            validation = step("validate", lambda: validate(patch, changes, verified, repo,
                                                           DEFAULT_TEST_CMD if run_tests else None),
                              lambda v: v.verdict)
        else:
            skip("validate", "the model gave no usable patch")
    else:
        why = "no LLM selected" if judge is None else "nothing is affected"
        skip("patch", why)
        skip("validate", why)

    return {
        "old_version": _version(old), "new_version": _version(new),
        "summary": _root_causes(changes),
        "changes": _changes_data(changes),
        "files_scanned": located.files_scanned,
        "skipped_files": located.skipped,
        "targets": _targets_data(verified),
        "judged": judge is not None,
        "patch": _patch_data(patch),
        "validation": _validation_data(validation),
        "warnings": verified.warnings + (patch.warnings if patch else []),
        "tokens": judge and {"input": getattr(judge, "input_tokens", 0), "output": getattr(judge, "output_tokens", 0)},
        "trace": trace,
    }


# --------------------------------------------------------------------------
# Turning step results into JSON-ready data
# --------------------------------------------------------------------------

def _changes_data(changes) -> list[dict]:
    out = []
    for group in group_changes(changes):  # one root cause, shown once
        first = group[0]
        out.append({"severity": first.severity.value, "kind": first.kind, "message": first.message,
                    "endpoints": sorted({c.endpoint for c in group}),
                    "old_pointer": first.old_pointer, "new_pointer": first.new_pointer})
    order = {s.value: i for i, s in enumerate((Severity.BREAKING, Severity.WARNING, Severity.SAFE))}
    return sorted(out, key=lambda c: order[c["severity"]])


def _targets_data(verified) -> list[dict]:
    out = []
    for i, target in enumerate(verified.targets):
        first = target.changes[0]
        out.append({
            "label": target.label, "severity": first.severity.value, "message": first.message,
            "candidates": [{
                "file": v.candidate.file, "line": v.candidate.line,
                "symbol": v.candidate.usages[0].symbol,
                "kinds": sorted({u.kind for u in v.candidate.usages}),
                "strength": v.candidate.usages[0].strength,
                "code": v.candidate.usages[0].code,
                "affected": v.affected, "confidence": v.confidence,
                "reason": v.reason, "source": v.source,
            } for v in verified.verdicts.get(i, [])],
        })
    return out


def _patch_data(patch) -> dict | None:
    if patch is None:
        return None
    return {
        "diff": patch.diff(),
        "files": [{"file": f.file, "status": f.status, "summary": f.summary, "reason": f.reason,
                   "edits": [e.why for e in f.edits], "diff": f.diff()} for f in patch.files],
    }


def _validation_data(v) -> dict | None:
    if v is None:
        return None
    usage = lambda u: {"file": u.file, "line": u.line, "kind": u.kind, "code": u.code}
    run = lambda t: t and {"status": t.status, "summary": t.summary, "output": t.output}
    return {
        "verdict": v.verdict, "reasons": v.reasons,
        "leftovers": [usage(u) for u in v.leftovers],
        "kept_names": [usage(u) for u in v.kept_names],
        "tests_before": run(v.tests_before), "tests_after": run(v.tests_after),
        "test_file_changes": [{**vars(t), "weakened": t.weakened} for t in v.test_file_changes],
    }
