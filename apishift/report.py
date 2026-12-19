"""Turn a list of Changes into a readable report.

One schema change often shows up on several endpoints (the Customer schema is
returned by GET /customers, GET /customers/{id} and POST /customers). The diff
keeps one Change per endpoint, because later stages search code per endpoint.
For humans we group them, so one root cause is shown once.
"""
from __future__ import annotations

from collections import Counter

from .models import Change, Severity

ORDER = (Severity.BREAKING, Severity.WARNING, Severity.SAFE)


def summarize(changes: list[Change]) -> dict:
    counts = Counter(c.severity for c in changes)
    return {s.value: counts.get(s, 0) for s in ORDER}


def group_changes(changes: list[Change]) -> list[list[Change]]:
    groups: dict[tuple, list[Change]] = {}
    for c in changes:
        key = (c.kind, c.old_pointer, c.new_pointer)
        groups.setdefault(key, []).append(c)
    return list(groups.values())


def format_text(changes: list[Change], old_version: str, new_version: str) -> str:
    groups = group_changes(changes)
    lines = [f"API diff: {old_version} -> {new_version}"]
    counts = Counter(g[0].severity for g in groups)
    lines.append("  " + "  ".join(f"{s.value}: {counts.get(s, 0)}" for s in ORDER))
    if not groups:
        lines.append("\nNo changes found.")
    for severity in ORDER:
        in_sev = [g for g in groups if g[0].severity is severity]
        if not in_sev:
            continue
        lines.append(f"\n{severity.value.upper()} ({len(in_sev)})")
        for group in in_sev:
            first = group[0]
            lines.append(f"  - {first.message}")
            endpoints = sorted({c.endpoint for c in group})
            if first.location != "endpoint":
                lines.append(f"      endpoints: {', '.join(endpoints)}")
            if first.old_pointer:
                lines.append(f"      old spec:  {first.old_pointer}")
            if first.new_pointer:
                lines.append(f"      new spec:  {first.new_pointer}")
    return "\n".join(lines)


def format_locate_text(result, old_version: str, new_version: str, repo: str) -> str:
    """Report for Step 2a: for each risky change, the code that may be affected."""
    lines = [f"Affected code: {old_version} -> {new_version}",
             f"  scanned {result.files_scanned} Python files in {repo}"]
    for item in result.skipped:
        lines.append(f"  skipped (could not parse): {item}")
    if not result.targets:
        lines.append("\nNo breaking or warning changes, so there is nothing to look for.")
    for i, target in enumerate(result.targets):
        first = target.changes[0]
        usages = result.usages[i]
        lines.append(f"\n[{first.severity.value.upper()}] {first.message}")
        lines.append(f"  searching for: {target.label}  ->  {len(usages)} candidate(s)")
        for u in usages:
            where = f"{u.file}:{u.line}"
            lines.append(f"    {where:<32} {u.symbol:<24} {u.kind:<15} {u.strength:<7} {u.code}")
    lines.append("\nCandidates are static matches; Step 2b will check which are real.")
    return "\n".join(lines)


def format_verify_text(result, old_version: str, new_version: str) -> str:
    """Report for Step 2b: the LLM's verdict on each candidate line."""
    lines = [f"Verified affected code: {old_version} -> {new_version}"]
    for i, target in enumerate(result.targets):
        verdicts = result.verdicts.get(i, [])
        first = target.changes[0]
        kept = [v for v in verdicts if v.affected]
        lines.append(f"\n[{first.severity.value.upper()}] {first.message}")
        lines.append(f"  {len(verdicts)} candidate line(s): {len(kept)} affected, "
                     f"{len(verdicts) - len(kept)} filtered out as unrelated")
        for v in sorted(verdicts, key=lambda v: (not v.affected, v.candidate.file, v.candidate.line)):
            c = v.candidate
            mark = "AFFECTED" if v.affected else "unrelated"
            where = f"{c.file}:{c.line}"
            symbol = c.usages[0].symbol
            tag = "" if v.source == "llm" else "  [fallback]"
            lines.append(f"    {mark:<9} {where:<32} {symbol:<24} ({v.confidence}){tag}")
            lines.append(f"              {v.reason}")
    for w in result.warnings:
        lines.append(f"\nwarning: {w}")
    return "\n".join(lines)


def format_patch_text(result, old_version: str, new_version: str) -> str:
    """Report for Step 3a: what the model changed in each file, and what we rejected."""
    lines = [f"Proposed patch: {old_version} -> {new_version}"]
    if not result.files and not result.warnings:
        lines.append("\nNo affected code, so there is nothing to patch.")
    for f in result.files:
        lines.append(f"\n{f.file}: {f.status.upper()}"
                     + (f" ({len(f.edits)} edit(s))" if f.status == "patched" else ""))
        if f.summary:
            lines.append(f"  model: {f.summary}")
        for e in f.edits if f.status == "patched" else []:
            lines.append(f"  - {e.why}")
        if f.status == "rejected":
            lines.append(f"  rejected: {f.reason}")
            lines.append("  -> none of this file's edits were applied; fix it by hand")
    for w in result.warnings:
        lines.append(f"\nwarning: {w}")
    return "\n".join(lines)


def format_validation_text(v) -> str:
    """Report for Step 3b: re-scan + tests, then one overall verdict."""
    label = {"pass": "READY FOR REVIEW", "attention": "NEEDS ATTENTION", "fail": "FAILED"}[v.verdict]
    lines = [f"Validation: {label}"]
    for r in v.reasons:
        lines.append(f"  - {r}")
    lines.append("\nRe-scan of the patched code:")
    if not v.leftovers:
        lines.append("  ok: no code reads the old field as data any more")
    for u in v.leftovers:
        lines.append(f"  STILL USES OLD FIELD  {u.file + ':' + str(u.line):<32} {u.kind:<12} {u.code}")
    if v.kept_names:
        lines.append("  names kept (fine if internal, e.g. a model field; check them):")
        for u in v.kept_names:
            lines.append(f"    {u.file + ':' + str(u.line):<32} {u.kind:<12} {u.code}")
    if v.test_file_changes:
        lines.append("\nTest files changed by the patch (review these carefully: a patch could pass by editing tests):")
        for t in v.test_file_changes:
            flag = "WEAKENED" if t.weakened else "ok"
            lines.append(f"  {flag:<8} {t.file}  assertions {t.asserts_before} -> {t.asserts_after}, "
                         f"test functions {t.tests_before} -> {t.tests_after}")
    lines.append("\nTests (run in a temporary copy):")
    if v.tests_after is None:
        lines.append("  not run")
    else:
        lines.append(f"  before patch: {v.tests_before.status:<9} {v.tests_before.summary}")
        lines.append(f"  after patch:  {v.tests_after.status:<9} {v.tests_after.summary}")
        if v.tests_after.status != "passed" and v.tests_after.output:
            lines.append("  last lines of output:")
            lines.extend("    " + l for l in v.tests_after.output.splitlines())
    return "\n".join(lines)

def _pct(x) -> str:
    return "n/a" if x is None else f"{x * 100:.1f}%"


def format_eval_text(run) -> str:
    """Report for Step 4: scores against the answer keys, baseline vs LLM."""
    n_aff = sum(len(r.case.affected) for r in run.results)
    n_unrel = sum(len(r.case.unrelated) for r in run.results)
    mode = f"model: {run.model}" if run.model else "baseline only (no LLM, free)"
    lines = [f"APIShift evaluation: {len(run.results)} case(s)   {mode}",
             f"answer keys: {n_aff} affected line(s), {n_unrel} unrelated line(s)"]
    if run.llm is not None and run.llm.not_judged:
        lines.append(f"\n!! INCOMPLETE: {len(run.llm.not_judged)} line(s) were never judged because the LLM call "
                     "failed;\n!! the fail-safe kept them, so the LLM row is pessimistic. Rerun for clean numbers.")
    lines += ["",
             "Finding affected code       precision   recall      F1    TP  FP  FN  TN"]
    rows = [("static only (Step 2a)", run.baseline)]
    if run.llm is not None:
        rows.append(("static + LLM (2a + 2b)", run.llm))
    for label, s in rows:
        lines.append(f"  {label:<24} {_pct(s.precision):>9} {_pct(s.recall):>8} {_pct(s.f1):>7}"
                     f"  {s.tp:>4}{s.fp:>4}{s.fn:>4}{s.tn:>4}")
    rate = run.patch_pass_rate
    if rate:
        lines.append(f"\nPatches passing validation (Step 3b): {rate[0]}/{rate[1]}")

    lines.append("\nPer case:")
    for r in run.results:
        cols = [f"static P {_pct(r.baseline.precision)} R {_pct(r.baseline.recall)}"]
        if r.llm:
            cols.append(f"LLM P {_pct(r.llm.precision)} R {_pct(r.llm.recall)}")
        if r.patch_verdict:
            cols.append(f"patch: {r.patch_verdict}")
        cols.append(f"{r.seconds:.1f}s")
        lines.append(f"  {r.case.name:<27} " + "  |  ".join(cols))

    mistakes = []
    for r in run.results:
        s = r.llm or r.baseline
        who = "LLM" if r.llm else "static"
        failsafe = set(s.not_judged)
        mistakes += [f"  {r.case.name}: false alarm kept ({who})      {f}:{n}" for f, n in s.false_alarms
                     if (f, n) not in failsafe]
        mistakes += [f"  {r.case.name}: kept by fail-safe (LLM call failed)  {f}:{n}" for f, n in s.false_alarms
                     if (f, n) in failsafe]
        mistakes += [f"  {r.case.name}: MISSED, never found (2a)  {f}:{n}" for f, n in s.missed_by_locator]
        mistakes += [f"  {r.case.name}: MISSED, filtered by LLM   {f}:{n}" for f, n in s.wrongly_filtered]
        mistakes += [f"  {r.case.name}: patch {r.patch_verdict}: {reason}" for reason in r.patch_reasons]
    lines.append("\nMistakes:" if mistakes else "\nMistakes: none")
    lines += mistakes
    for r in run.results:
        lines += [f"\nwarning ({r.case.name}): {w}" for w in r.warnings]
    return "\n".join(lines)
