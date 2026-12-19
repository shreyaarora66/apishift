"""Step 3a: the LLM proposes a patch; our code checks every edit before using it.

Input:  Step 2b's verdicts (which lines are really affected).
Output: a unified diff (.patch) for a human to review. The user's repo is
        NEVER modified here: edits are applied to in-memory copies of files.

Design:
  * The model returns SEARCH/REPLACE edits ("replace this exact text with
    that"), not a unified diff. LLMs are bad at line numbers and hunk
    headers; exact text is something our code can check mechanically.
  * One request for the whole migration, with every affected file. The
    files must change consistently (if the model field is renamed, the code
    that builds the model must change too), so the model sees them together.
  * Trust nothing (same rule as Step 2b):
      - an edit to a file we did not send is ignored (no writing anywhere else)
      - `old` must appear EXACTLY once in the file, else the edit is rejected
        (zero = the model invented code, two+ = we'd be guessing which one)
      - the patched file must still parse as Python
    A file with any bad edit is rejected as a whole: half a patch is worse
    than none, because it looks finished.
  * The model is behind the same `Judge` interface as Step 2b, so tests use
    a FakeJudge (free, instant, repeatable).
"""
from __future__ import annotations

import ast
import difflib
from dataclasses import dataclass, field
from pathlib import Path

from .verifier import Judge, MissingCredentials, VerifyResult

MAX_PROMPT_CHARS = 200_000  # ~50k tokens: refuse rather than send a huge, costly prompt

SYSTEM_PROMPT = """\
You are a senior engineer migrating a Python codebase to a new version of a
third-party API.

You get: the API changes (with evidence from the API spec), every file that
contains affected code, and the exact lines that were confirmed as affected.

Write the edits that make the code work with the NEW API version.

Rules:
- Make the smallest correct change. Fix code where it reads, writes, builds
  or tests API data. Do not refactor, reformat or rename unrelated things.
- Keep the code consistent across files: if you rename a model field, also
  update every place shown that uses it.
- Each edit is a search/replace: `old` is text copied EXACTLY from the file
  (same spaces and quotes), long enough to appear only once in that file;
  `new` is what replaces it. Include whole lines.
- Only edit the files you were given.
- If a flagged line needs no change, leave it and say why in that file's
  `summary`.
- `why`: one short sentence linking the edit to the API change."""

PATCH_SCHEMA = {
    "type": "object",
    "properties": {
        "files": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "summary": {"type": "string"},
                    "edits": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "old": {"type": "string"},
                                "new": {"type": "string"},
                                "why": {"type": "string"},
                            },
                            "required": ["old", "new", "why"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["file", "summary", "edits"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["files"],
    "additionalProperties": False,
}


# --------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------

@dataclass
class Edit:
    old: str
    new: str
    why: str


@dataclass
class FilePatch:
    file: str
    original: str
    patched: str            # == original when rejected or unchanged
    edits: list[Edit]
    summary: str
    status: str             # "patched", "unchanged" or "rejected"
    reason: str = ""        # why it was rejected

    def diff(self) -> str:
        """Unified diff for this file ('' if nothing changed)."""
        if self.patched == self.original:
            return ""
        return "".join(difflib.unified_diff(
            self.original.splitlines(keepends=True), self.patched.splitlines(keepends=True),
            fromfile=f"a/{self.file}", tofile=f"b/{self.file}"))


@dataclass
class PatchResult:
    files: list[FilePatch] = field(default_factory=list)
    prompt: str = ""
    warnings: list[str] = field(default_factory=list)

    def diff(self) -> str:
        """The whole patch, ready for `git apply`."""
        return "".join(f.diff() for f in self.files)

    @property
    def rejected(self) -> list[FilePatch]:
        return [f for f in self.files if f.status == "rejected"]


# --------------------------------------------------------------------------
# Building the prompt
# --------------------------------------------------------------------------

def affected_lines(verified: VerifyResult) -> dict[str, dict[int, set[int]]]:
    """file -> {line -> indexes of the targets (changes) that hit it}, affected verdicts only."""
    out: dict[str, dict[int, set[int]]] = {}
    for i, verdicts in verified.verdicts.items():
        for v in verdicts:
            if v.affected:
                out.setdefault(v.candidate.file, {}).setdefault(v.candidate.line, set()).add(i)
    return out


def build_prompt(verified: VerifyResult, files: dict[str, str],
                 flagged: dict[str, dict[int, set[int]]]) -> str:
    used = sorted({i for lines in flagged.values() for hits in lines.values() for i in hits})
    parts = ["API changes to migrate to:"]
    for i in used:
        target = verified.targets[i]
        change = target.changes[0]
        endpoints = sorted({c.endpoint for c in target.changes})
        parts.append(f"  [T{i + 1}] [{change.severity.value.upper()}] {change.message}")
        parts.append(f"        endpoints: {', '.join(endpoints)}")
        parts.append(f"        spec evidence: {change.old_pointer or change.new_pointer}")
    parts += ["", f"{len(files)} file(s) contain confirmed affected code."]
    for path, text in files.items():
        lines = text.splitlines()
        parts.append("")
        parts.append(f'<file path="{path}">')
        parts.append(text.rstrip("\n"))
        parts.append("</file>")
        parts.append(f"Affected lines in {path}:")
        for n in sorted(flagged[path]):
            tags = ", ".join(f"T{i + 1}" for i in sorted(flagged[path][n]))
            parts.append(f"  line {n} ({tags}): {lines[n - 1].strip()}")
    return "\n".join(parts)


# --------------------------------------------------------------------------
# Checking and applying the answer
# --------------------------------------------------------------------------

def apply_edits(text: str, edits: list[Edit]) -> tuple[str | None, str]:
    """Apply edits in order. Returns (new_text, "") or (None, reason)."""
    for n, edit in enumerate(edits, start=1):
        if not edit.old:
            return None, f"edit {n}: empty `old` text"
        count = text.count(edit.old)
        if count == 0:
            return None, f"edit {n}: `old` text not found in the file"
        if count > 1:
            return None, f"edit {n}: `old` text appears {count} times, so it is ambiguous"
        text = text.replace(edit.old, edit.new, 1)
    try:
        ast.parse(text)
    except SyntaxError as exc:
        return None, f"patched file is not valid Python (line {exc.lineno}: {exc.msg})"
    return text, ""


def _read_answer(raw, files: dict[str, str], warnings: list[str]) -> dict[str, tuple[list[Edit], str]]:
    """The model's JSON -> {file: (edits, summary)}, keeping only files we sent."""
    out: dict[str, tuple[list[Edit], str]] = {}
    items = raw.get("files") if isinstance(raw, dict) else None
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        path = item.get("file")
        if path not in files:
            warnings.append(f"model tried to edit {path!r}, which it was not given; ignored")
            continue
        if path in out:
            warnings.append(f"model answered {path} twice; kept the first answer")
            continue
        edits = [Edit(e["old"], e["new"], str(e.get("why", "")).strip())
                 for e in item.get("edits") or []
                 if isinstance(e, dict) and isinstance(e.get("old"), str) and isinstance(e.get("new"), str)]
        out[path] = (edits, str(item.get("summary", "")).strip())
    return out


def generate_patch(verified: VerifyResult, repo: str | Path, judge: Judge | None) -> PatchResult:
    """Ask the model for a patch and check it. judge=None builds the prompt only (dry run)."""
    repo = Path(repo)
    result = PatchResult()
    flagged = affected_lines(verified)
    if not flagged:
        return result  # nothing affected, nothing to patch
    files = {path: (repo / path).read_text(encoding="utf-8") for path in sorted(flagged)}
    result.prompt = build_prompt(verified, files, flagged)
    if judge is None:
        return result
    if len(result.prompt) > MAX_PROMPT_CHARS:
        result.warnings.append(f"prompt is {len(result.prompt):,} characters (limit {MAX_PROMPT_CHARS:,}); "
                               "not sent. Patch these files by hand or split the migration.")
        return result

    try:
        raw = judge.ask(SYSTEM_PROMPT, result.prompt, PATCH_SCHEMA)
    except MissingCredentials:
        raise
    except Exception as exc:  # network, refusal, bad JSON: no patch, but say why
        result.warnings.append(f"patch generation failed: {exc}")
        return result

    answer = _read_answer(raw, files, result.warnings)
    for path, original in files.items():
        edits, summary = answer.get(path, ([], ""))
        if path not in answer:
            result.warnings.append(f"model gave no answer for {path}; left unchanged, review it by hand")
        if not edits:
            result.files.append(FilePatch(path, original, original, [], summary, "unchanged"))
            continue
        patched, reason = apply_edits(original, edits)
        if patched is None:
            result.files.append(FilePatch(path, original, original, edits, summary, "rejected", reason))
        else:
            status = "patched" if patched != original else "unchanged"
            result.files.append(FilePatch(path, original, patched, edits, summary, status))
    return result
