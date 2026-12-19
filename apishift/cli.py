"""Command line.

  python -m apishift diff   OLD_SPEC NEW_SPEC [--json]               (Step 1)
  python -m apishift locate OLD_SPEC NEW_SPEC --repo PATH [--json]   (Step 2a)
  python -m apishift verify OLD_SPEC NEW_SPEC --repo PATH [--dry-run] [--model M] [--json]   (Step 2b)
  python -m apishift patch  OLD_SPEC NEW_SPEC --repo PATH [--dry-run] [--model M] [--out FILE] [--json]
                            [--no-tests] [--test-cmd CMD]   (Steps 3a + 3b)
  python -m apishift serve  [--port N] [--no-browser]   (Step 5: web UI at http://127.0.0.1:8765)
  python -m apishift eval   [--cases DIR] [--baseline-only] [--with-patch] [--model M] [--workers N] [--out FILE] [--json]   (Step 4)

Exit codes follow the linter convention so this can gate a CI pipeline:
  0 = nothing breaking, 1 = breaking changes (diff) / affected code (locate), 2 = error.
  eval: 0 = evaluation ran (the scores are the result), 2 = error.
  patch: 0 = patch validated (or nothing to patch), 1 = validation failed or needs attention, 2 = error.
"""
from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

import yaml

from .diff import diff_specs
from .evaluate import CaseError, find_cases, run_eval
from .locator import locate
from .models import Severity
from .patcher import generate_patch
from .report import (format_eval_text, format_locate_text, format_patch_text, format_text, format_validation_text,
                     format_verify_text, summarize)
from .spec_loader import SpecError, load_spec
from .validator import DEFAULT_TEST_CMD, validate
from .gemini import DEFAULT_GEMINI_MODEL, GeminiJudge
from .verifier import DEFAULT_MODEL, ClaudeJudge, MissingCredentials, verify

PROVIDERS = {"claude": DEFAULT_MODEL, "gemini": DEFAULT_GEMINI_MODEL}  # provider -> default model

CREDENTIALS_HELP = {
    "claude": """\
error: no Claude API credentials found.
  Sign in once:   ant auth login
  or set:         ANTHROPIC_API_KEY=<your key>   (from console.anthropic.com)""",
    "gemini": """\
error: no usable Gemini API key ({detail}).
  Get a free key (no credit card): https://aistudio.google.com -> Get API key
  then set it:    setx GEMINI_API_KEY "<your key>"   and open a new terminal""",
}


def _credentials_help(args, exc, free_hint: str) -> str:
    return CREDENTIALS_HELP[args.provider].format(detail=exc) + f"\n  Free preview:   {free_hint}"


def _make_judge(args):
    """The model client for --provider. Every provider has the same Judge interface."""
    model = args.model or PROVIDERS[args.provider]
    if args.provider == "gemini":
        return GeminiJudge(model=model)
    return ClaudeJudge(model=model)


def _version(spec: dict, fallback: str) -> str:
    return str((spec.get("info") or {}).get("version", fallback))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="apishift", description="AI-powered API migration assistant")
    sub = parser.add_subparsers(dest="command", required=True)

    diff_cmd = sub.add_parser("diff", help="compare two OpenAPI specs")
    locate_cmd = sub.add_parser("locate", help="find code affected by the changes between two specs")
    verify_cmd = sub.add_parser("verify", help="locate affected code, then let an LLM filter false alarms")
    patch_cmd = sub.add_parser("patch", help="verify, then let an LLM propose a patch (your repo is not modified)")
    for cmd in (diff_cmd, locate_cmd, verify_cmd, patch_cmd):
        cmd.add_argument("old", help="path to the old spec (YAML or JSON)")
        cmd.add_argument("new", help="path to the new spec (YAML or JSON)")
        cmd.add_argument("--json", action="store_true", help="print machine-readable JSON")
    for cmd in (locate_cmd, verify_cmd, patch_cmd):
        cmd.add_argument("--repo", required=True, help="path to the Python codebase to scan")
    for cmd in (verify_cmd, patch_cmd):
        cmd.add_argument("--dry-run", action="store_true",
                         help="print the prompt that would be sent; no API call, no cost")
        cmd.add_argument("--provider", choices=sorted(PROVIDERS), default="claude",
                         help="which LLM to use (gemini has a free tier)")
        cmd.add_argument("--model", help=f"model name (default: {DEFAULT_MODEL} for claude, "
                                         f"{DEFAULT_GEMINI_MODEL} for gemini)")
    patch_cmd.add_argument("--out", help="also write the patch to this file (apply with `git apply FILE`)")
    patch_cmd.add_argument("--no-tests", action="store_true",
                           help="skip running the repo's tests during validation (re-scan still runs)")
    patch_cmd.add_argument("--test-cmd", help='test command to run in the copy (default: "python -m pytest -q")')

    eval_cmd = sub.add_parser("eval", help="score the pipeline against benchmark answer keys")
    eval_cmd.add_argument("--cases", default="benchmarks/cases", help="folder of benchmark cases (default benchmarks/cases)")
    eval_cmd.add_argument("--baseline-only", action="store_true", help="static analysis only: no LLM, no cost")
    eval_cmd.add_argument("--with-patch", action="store_true", help="also generate and validate a patch per case (costs more)")
    eval_cmd.add_argument("--no-tests", action="store_true", help="with --with-patch: skip running each repo's tests")
    eval_cmd.add_argument("--provider", choices=sorted(PROVIDERS), default="claude",
                          help="which LLM to use (gemini has a free tier)")
    eval_cmd.add_argument("--model", help=f"model name (default: {DEFAULT_MODEL} for claude, "
                                          f"{DEFAULT_GEMINI_MODEL} for gemini)")
    eval_cmd.add_argument("--out", help="also save the full results as JSON to this file")
    eval_cmd.add_argument("--json", action="store_true", help="print machine-readable JSON")
    eval_cmd.add_argument("--workers", type=int, default=4,
                          help="cases to run at the same time (default 4; use 1 for strict free-tier rate limits)")
    serve_cmd = sub.add_parser("serve", help="open the web UI (local only)")
    serve_cmd.add_argument("--port", type=int, default=8765, help="port (default 8765)")
    serve_cmd.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    args = parser.parse_args(argv)

    if args.command == "serve":
        from .server import serve  # imported here: the other commands don't need the web server
        serve(lambda provider, model: _make_judge(argparse.Namespace(provider=provider, model=model)),
              args.port, open_browser=not args.no_browser)
        return 0
    if args.command == "eval":  # reads its specs from the benchmark cases
        return _run_eval(args)

    try:
        old, new = load_spec(args.old), load_spec(args.new)
    except (OSError, SpecError, yaml.YAMLError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    changes = diff_specs(old, new)
    old_v, new_v = _version(old, args.old), _version(new, args.new)

    if args.command == "diff":
        if args.json:
            print(json.dumps({
                "old_version": old_v, "new_version": new_v,
                "summary": summarize(changes),
                "changes": [c.to_dict() for c in changes],
            }, indent=2))
        else:
            print(format_text(changes, old_v, new_v))
        return 1 if any(c.severity is Severity.BREAKING for c in changes) else 0

    if not Path(args.repo).is_dir():
        print(f"error: repo folder not found: {args.repo}", file=sys.stderr)
        return 2
    result = locate(changes, args.repo)

    if args.command == "verify":
        return _run_verify(args, result, old_v, new_v)
    if args.command == "patch":
        return _run_patch(args, changes, result, old_v, new_v)

    # locate
    if args.json:
        print(json.dumps({
            "old_version": old_v, "new_version": new_v,
            "files_scanned": result.files_scanned,
            "skipped": result.skipped,
            "targets": [{
                "searching_for": t.label,
                "severity": t.changes[0].severity.value,
                "changes": [c.to_dict() for c in t.changes],
                "usages": [u.to_dict() for u in result.usages[i]],
            } for i, t in enumerate(result.targets)],
        }, indent=2))
    else:
        print(format_locate_text(result, old_v, new_v, args.repo))
    breaking_hit = any(result.usages[i] and t.changes[0].severity is Severity.BREAKING
                       for i, t in enumerate(result.targets))
    return 1 if breaking_hit else 0


def _run_verify(args, located, old_v: str, new_v: str) -> int:
    if args.dry_run:
        result = verify(located, args.repo, judge=None)
        if not result.prompts:
            print("Nothing to verify: no candidates were found.")
        for i, prompt in result.prompts.items():
            print(f"===== prompt {i + 1} of {len(result.prompts)}: {result.targets[i].label} =====")
            print("(system prompt omitted; see SYSTEM_PROMPT in apishift/verifier.py)\n")
            print(prompt)
            print()
        return 0

    judge = _make_judge(args)
    try:
        result = verify(located, args.repo, judge)
    except MissingCredentials as exc:
        print(_credentials_help(args, exc, "add --dry-run to see the exact prompt without calling the API"),
              file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({
            "old_version": old_v, "new_version": new_v, "model": judge.model,
            "tokens": {"input": judge.input_tokens, "output": judge.output_tokens},
            "estimated_cost_usd": judge.estimated_cost(),
            "warnings": result.warnings,
            "targets": [{
                "searching_for": t.label,
                "severity": t.changes[0].severity.value,
                "verdicts": [{
                    "file": v.candidate.file, "line": v.candidate.line,
                    "affected": v.affected, "confidence": v.confidence,
                    "reason": v.reason, "source": v.source,
                    "usages": [u.to_dict() for u in v.candidate.usages],
                } for v in result.verdicts.get(i, [])],
            } for i, t in enumerate(result.targets)],
        }, indent=2))
    else:
        print(format_verify_text(result, old_v, new_v))
        cost = judge.estimated_cost()
        print(f"\nmodel: {judge.model}  tokens in/out: {judge.input_tokens}/{judge.output_tokens}"
              + (f"  estimated cost: ${cost:.4f}" if cost is not None else ""))
    breaking_hit = any(v.affected for i, t in enumerate(result.targets)
                       if t.changes[0].severity is Severity.BREAKING
                       for v in result.verdicts.get(i, []))
    return 1 if breaking_hit else 0


def _run_patch(args, changes, located, old_v: str, new_v: str) -> int:
    if args.dry_run:
        # Without the model nothing is filtered, so false alarms are included too.
        patch = generate_patch(verify(located, args.repo, judge=None), args.repo, judge=None)
        if not patch.prompt:
            print("Nothing to patch: no affected code was found.")
            return 0
        print("===== patch prompt (dry run: Step 2b was skipped, so every candidate counts as affected) =====")
        print("(system prompt omitted; see SYSTEM_PROMPT in apishift/patcher.py)\n")
        print(patch.prompt)
        return 0

    judge = _make_judge(args)  # one client for both calls, so the cost is the total
    try:
        verified = verify(located, args.repo, judge)
        patch = generate_patch(verified, args.repo, judge)
    except MissingCredentials as exc:
        print(_credentials_help(args, exc, "add --dry-run to see the exact prompt without calling the API"),
              file=sys.stderr)
        return 2
    diff_text = patch.diff()
    validation = None
    if patch.files:  # Step 3b: only when the model actually answered
        test_cmd = None if args.no_tests else (shlex.split(args.test_cmd) if args.test_cmd else DEFAULT_TEST_CMD)
        validation = validate(patch, changes, verified, args.repo, test_cmd)
    if args.out and diff_text:
        Path(args.out).write_text(diff_text, encoding="utf-8")
    if args.json:
        print(json.dumps({
            "old_version": old_v, "new_version": new_v, "model": judge.model,
            "tokens": {"input": judge.input_tokens, "output": judge.output_tokens},
            "estimated_cost_usd": judge.estimated_cost(),
            "warnings": verified.warnings + patch.warnings,
            "files": [{
                "file": f.file, "status": f.status, "summary": f.summary, "reason": f.reason,
                "edits": [{"old": e.old, "new": e.new, "why": e.why} for e in f.edits],
            } for f in patch.files],
            "diff": diff_text,
            "validation": None if validation is None else {
                "verdict": validation.verdict, "reasons": validation.reasons,
                "leftovers": [u.to_dict() for u in validation.leftovers],
                "kept_names": [u.to_dict() for u in validation.kept_names],
                "tests_before": validation.tests_before and vars(validation.tests_before),
                "tests_after": validation.tests_after and vars(validation.tests_after),
                "test_files_changed": [{**vars(t), "weakened": t.weakened}
                                       for t in validation.test_file_changes],
            },
        }, indent=2))
    else:
        print(format_patch_text(patch, old_v, new_v))
        if diff_text:
            print("\n" + diff_text)
            print(f"patch written to {args.out}  (review it, then: git apply {args.out})" if args.out
                  else "add --out FILE to save this patch, then review and `git apply FILE`")
        for w in verified.warnings:
            print(f"warning (verify): {w}")
        if validation is not None:
            print("\n" + format_validation_text(validation))
        cost = judge.estimated_cost()
        print(f"\nmodel: {judge.model}  tokens in/out: {judge.input_tokens}/{judge.output_tokens}"
              + (f"  estimated cost: ${cost:.4f}" if cost is not None else ""))
    if validation is None:  # the model gave no usable patch
        return 1 if (patch.warnings or verified.warnings) else 0
    return 0 if validation.verdict == "pass" and not verified.warnings else 1


def _eval_json(run, judge) -> dict:
    return {
        "model": run.model,
        "tokens": judge and {"input": judge.input_tokens, "output": judge.output_tokens},
        "estimated_cost_usd": judge and judge.estimated_cost(),
        "totals": {"baseline": run.baseline.to_dict(), "llm": run.llm and run.llm.to_dict(),
                   "patch_pass_rate": run.patch_pass_rate},
        "cases": [{
            "name": r.case.name, "seconds": round(r.seconds, 2),
            "baseline": r.baseline.to_dict(), "llm": r.llm and r.llm.to_dict(),
            "patch_verdict": r.patch_verdict, "patch_reasons": r.patch_reasons, "warnings": r.warnings,
        } for r in run.results],
    }


def _print_progress(result, done: int, total: int) -> None:
    """One line per finished case, on stderr, so a long run never looks frozen."""
    extra = f"  patch: {result.patch_verdict}" if result.patch_verdict else ""
    print(f"[{done}/{total}] {result.case.name}  {result.seconds:.1f}s{extra}", file=sys.stderr, flush=True)


def _run_eval(args) -> int:
    try:
        cases = find_cases(args.cases)
    except CaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    judge = None if args.baseline_only else _make_judge(args)
    try:
        run = run_eval(cases, judge, judge and f"{args.provider}/{judge.model}", args.with_patch,
                       None if args.no_tests else DEFAULT_TEST_CMD, workers=args.workers,
                       on_done=_print_progress)
    except MissingCredentials as exc:
        print(_credentials_help(args, exc, "add --baseline-only to score static analysis alone"),
              file=sys.stderr)
        return 2
    data = _eval_json(run, judge)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(data, indent=2), encoding="utf-8")
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(format_eval_text(run))
        if judge is not None:
            cost = judge.estimated_cost()
            print(f"\nmodel: {judge.model}  tokens in/out: {judge.input_tokens}/{judge.output_tokens}"
                  + (f"  estimated cost: ${cost:.4f}" if cost is not None else ""))
        if args.out:
            print(f"results saved to {args.out}")
    return 0
