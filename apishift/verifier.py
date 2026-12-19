"""Step 2b: an LLM judges which Step 2a candidates are really affected.

Step 2a (static analysis) finds every line that MIGHT use a changed field.
It can't tell the API's `user_id` from an unrelated `user_id` in a login
system. Telling them apart needs judgement about what the code means, which
is what an LLM is good at.

Design:
  * One request per change, with all of its candidates together. That is
    cheaper than one call per line, and the model can connect the dots
    between candidates (e.g. handler builds Customer(...) -> the Customer
    model is the API's).
  * The model answers in strict JSON (structured outputs), so we never
    parse free text.
  * We never trust the answer blindly: every verdict is validated, and
    anything missing or failed is KEPT as affected (fail safe). Hiding a
    real breakage is worse than showing a false alarm.
  * The model sits behind a tiny `Judge` interface, so tests use a
    FakeJudge: free, instant and repeatable.
"""
from __future__ import annotations

import ast
import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from .locator import LocateResult, Target
from .models import Usage

DEFAULT_MODEL = "claude-opus-5-5"
CONTEXT_MAX_LINES = 40   # show a whole function/class if it's at most this long
WINDOW = 8               # otherwise show this many lines either side

# USD per 1M tokens (input, output), for the cost estimate printed after a run.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}

SYSTEM_PROMPT = """\
You are a senior engineer reviewing a Python codebase for an API migration.

A third-party API changed. A static analyser searched the codebase for code
that might be affected and found some candidate lines. Static analysis only
matches names, so some candidates are false alarms: code that uses the same
name for something unrelated (its own database, a different service, an
internal login system, etc.).

For each candidate, decide:
  affected = true  -> this code reads, writes, builds or tests data that
                      comes from (or goes to) THIS API, so it must change
  affected = false -> the name only coincidentally matches; this code has
                      nothing to do with this API

Rules:
- Judge only from the code shown. Candidates are shown together, so use
  connections between them (e.g. one function builds a model from the API
  response, which makes that model part of the API data flow).
- Code that mirrors the API's data shape counts as affected: models, test
  fixtures and assertions that use the API field.
- If you are unsure, answer affected = true with confidence "low". Missing a
  real breakage is worse than a false alarm.
- reason: one short sentence that points at the specific code that decided it.
- Return exactly one verdict per candidate id."""

VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "affected": {"type": "boolean"},
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                    "reason": {"type": "string"},
                },
                "required": ["id", "affected", "confidence", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["verdicts"],
    "additionalProperties": False,
}


# --------------------------------------------------------------------------
# Judges: who answers the question
# --------------------------------------------------------------------------

class JudgeError(Exception):
    """The judge could not give a usable answer."""


class MissingCredentials(JudgeError):
    """No API credentials. A setup problem, so we stop instead of falling back."""


class Judge(Protocol):
    def ask(self, system: str, prompt: str, schema: dict) -> dict: ...


class ClaudeJudge:
    """Asks Claude through the Anthropic API."""

    def __init__(self, model: str = DEFAULT_MODEL, effort: str = "medium", client=None):
        if client is None:
            import anthropic  # imported here so tests don't need credentials
            client = anthropic.Anthropic()  # reads `ant auth login` or ANTHROPIC_API_KEY
        self.client = client
        self.model = model
        self.effort = effort
        self.input_tokens = 0
        self.output_tokens = 0
        self._lock = threading.Lock()  # eval may call ask() from several threads

    def ask(self, system: str, prompt: str, schema: dict) -> dict:
        try:
            response = self._send(system, prompt, schema)
        except TypeError as exc:
            # The SDK raises TypeError("Could not resolve authentication method ...")
            # when no key or sign-in is found.
            if "authentication" in str(exc):
                raise MissingCredentials(str(exc)) from exc
            raise
        return self._read(response)

    def _send(self, system: str, prompt: str, schema: dict):
        return self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            # Structured outputs: the reply is guaranteed to be JSON matching the schema.
            output_config={"effort": self.effort,
                           "format": {"type": "json_schema", "schema": schema}},
            # If this model declines, the API retries on a suitable fallback model.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )

    def _read(self, response) -> dict:
        with self._lock:
            self.input_tokens += response.usage.input_tokens
            self.output_tokens += response.usage.output_tokens
        if response.stop_reason == "refusal":
            raise JudgeError("the model declined to answer")
        if response.stop_reason == "max_tokens":
            raise JudgeError("the answer was cut off (max_tokens)")
        text = next((b.text for b in response.content if b.type == "text"), None)
        if text is None:
            raise JudgeError("the reply contained no text")
        return json.loads(text)

    def estimated_cost(self) -> float | None:
        if self.model not in PRICES:
            return None
        price_in, price_out = PRICES[self.model]
        return (self.input_tokens * price_in + self.output_tokens * price_out) / 1_000_000


class FakeJudge:
    """Stands in for the LLM in tests: scripted answers, no network, no cost.

    `answer` receives the prompt and returns the dict the model would return.
    Every prompt is recorded so tests can check what would have been sent.
    """

    def __init__(self, answer: Callable[[str], dict]):
        self.answer = answer
        self.prompts: list[str] = []

    def ask(self, system: str, prompt: str, schema: dict) -> dict:
        self.prompts.append(prompt)
        return self.answer(prompt)


# --------------------------------------------------------------------------
# Building the prompt
# --------------------------------------------------------------------------

@dataclass
class Candidate:
    id: str                 # "C1", "C2", ... used to match the model's verdicts
    file: str
    line: int
    usages: list[Usage]     # all Step 2a matches on this line


def group_candidates(usages: list[Usage]) -> list[Candidate]:
    """One candidate per (file, line): `Customer(user_id=response["user_id"])`
    matched twice, but it's one decision."""
    by_line: dict[tuple[str, int], list[Usage]] = {}
    for u in usages:
        by_line.setdefault((u.file, u.line), []).append(u)
    return [Candidate(f"C{i}", file, line, group)
            for i, ((file, line), group) in enumerate(by_line.items(), start=1)]


class _SourceCache:
    def __init__(self, repo: Path):
        self.repo = repo
        self._files: dict[str, tuple[list[str], ast.Module | None]] = {}

    def get(self, rel: str):
        if rel not in self._files:
            text = (self.repo / rel).read_text(encoding="utf-8")
            try:
                tree = ast.parse(text)
            except SyntaxError:
                tree = None
            self._files[rel] = (text.splitlines(), tree)
        return self._files[rel]


def _context(lines: list[str], tree: ast.Module | None, line: int) -> tuple[int, int]:
    """Which lines to show: the whole top-level function/class around `line`
    if it's short, otherwise a window around it."""
    if tree is not None:
        for node in tree.body:
            start = getattr(node, "lineno", None)
            if hasattr(node, "decorator_list") and node.decorator_list:
                start = node.decorator_list[0].lineno
            end = getattr(node, "end_lineno", None)
            if start and end and start <= line <= end and end - start < CONTEXT_MAX_LINES:
                return start, end
    return max(1, line - WINDOW), min(len(lines), line + WINDOW)


def _file_header(lines: list[str], tree: ast.Module | None) -> list[str]:
    """Module docstring (first line) and imports: strong hints about what a file is for."""
    if tree is None:
        return []
    header = []
    doc = ast.get_docstring(tree)
    if doc:
        header.append(f'docstring: "{doc.splitlines()[0]}"')
    imports = [lines[n.lineno - 1].strip() for n in tree.body
               if isinstance(n, (ast.Import, ast.ImportFrom))]
    header.extend(f"import: {i}" for i in imports)
    return header


def build_prompt(target: Target, candidates: list[Candidate], repo: Path) -> str:
    change = target.changes[0]
    endpoints = sorted({c.endpoint for c in target.changes})
    parts = [
        "API change:",
        f"  [{change.severity.value.upper()}] {change.message}",
        f"  endpoints: {', '.join(endpoints)}",
        f"  spec evidence: {change.old_pointer or change.new_pointer}",
        "",
        f"The static analyser searched for: {target.label}",
        f"It found {len(candidates)} candidate line(s). Judge each one.",
    ]
    cache = _SourceCache(repo)
    for cand in candidates:
        lines, tree = cache.get(cand.file)
        start, end = _context(lines, tree, cand.line)
        kinds = ", ".join(sorted({u.kind for u in cand.usages}))
        parts.append("")
        parts.append(f'<candidate id="{cand.id}" file="{cand.file}" line="{cand.line}" match="{kinds}">')
        for h in _file_header(lines, tree):
            parts.append(h)
        parts.append("code:")
        for n in range(start, end + 1):
            marker = ">" if n == cand.line else " "
            parts.append(f"{marker}{n:>4} | {lines[n - 1]}")
        parts.append("</candidate>")
    return "\n".join(parts)


# --------------------------------------------------------------------------
# Asking, and checking the answer
# --------------------------------------------------------------------------

@dataclass
class Verdict:
    candidate: Candidate
    affected: bool
    confidence: str
    reason: str
    source: str  # "llm" = the model decided; "fallback" = kept to be safe


@dataclass
class VerifyResult:
    targets: list[Target]
    verdicts: dict[int, list[Verdict]] = field(default_factory=dict)  # target index -> verdicts
    prompts: dict[int, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _validate(raw, candidates: list[Candidate], warnings: list[str]) -> list[Verdict]:
    """Turn the model's JSON into Verdicts, trusting nothing."""
    by_id = {c.id: c for c in candidates}
    answered: dict[str, Verdict] = {}
    items = raw.get("verdicts") if isinstance(raw, dict) else None
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        cid = item.get("id")
        if cid not in by_id:
            warnings.append(f"model answered unknown candidate id {cid!r}; ignored")
            continue
        if cid in answered:
            continue  # keep the first answer for an id
        if not isinstance(item.get("affected"), bool):
            continue  # unusable -> falls through to the fail-safe below
        confidence = item.get("confidence")
        answered[cid] = Verdict(by_id[cid], item["affected"],
                                confidence if confidence in ("high", "medium", "low") else "low",
                                str(item.get("reason", "")).strip(), "llm")
    verdicts = []
    for cand in candidates:
        if cand.id in answered:
            verdicts.append(answered[cand.id])
        else:
            warnings.append(f"no usable verdict for {cand.id} ({cand.file}:{cand.line}); kept to be safe")
            verdicts.append(Verdict(cand, True, "low", "No verdict from the model; kept to be safe.", "fallback"))
    return verdicts


def verify(located: LocateResult, repo: str | Path, judge: Judge | None) -> VerifyResult:
    """Ask the judge about every target's candidates. judge=None builds the
    prompts only (dry run): nothing is sent and nothing is filtered."""
    repo = Path(repo)
    result = VerifyResult(located.targets)
    for i, target in enumerate(located.targets):
        candidates = group_candidates(located.usages.get(i, []))
        if not candidates:
            result.verdicts[i] = []
            continue
        prompt = build_prompt(target, candidates, repo)
        result.prompts[i] = prompt
        if judge is None:
            result.verdicts[i] = [Verdict(c, True, "low", "Dry run: not judged.", "fallback")
                                  for c in candidates]
            continue
        try:
            raw = judge.ask(SYSTEM_PROMPT, prompt, VERDICT_SCHEMA)
        except MissingCredentials:
            raise  # setup problem: tell the user instead of quietly keeping everything
        except Exception as exc:  # network, refusal, bad JSON: fail safe
            result.warnings.append(f"judge failed for {target.label}: {exc}; all candidates kept")
            result.verdicts[i] = [Verdict(c, True, "low", f"Judge failed ({exc.__class__.__name__}); kept to be safe.",
                                          "fallback") for c in candidates]
            continue
        result.verdicts[i] = _validate(raw, candidates, result.warnings)
    return result


CANDIDATE_RE = re.compile(r'<candidate id="(C\d+)" file="([^"]+)" line="(\d+)"')


def candidates_in_prompt(prompt: str) -> list[tuple[str, str, int]]:
    """(id, file, line) for each candidate in a prompt. Handy for FakeJudges."""
    return [(cid, f, int(n)) for cid, f, n in CANDIDATE_RE.findall(prompt)]
