"""Data shapes shared across APIShift.

Every later stage (code search, the LLM agent, the UI) consumes `Change`
objects, so this is the contract between the deterministic diff engine and
the AI parts of the system.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum


class Severity(str, Enum):
    BREAKING = "breaking"  # existing client code will likely fail
    WARNING = "warning"    # might fail, depending on how the client uses it
    SAFE = "safe"          # additive; existing clients keep working


@dataclass
class Change:
    kind: str          # machine-readable type, e.g. "response_field_removed"
    severity: Severity
    endpoint: str      # e.g. "GET /customers/{id}"
    location: str      # human-readable place, e.g. "response 200 body -> user_id"
    message: str       # one-sentence explanation for a developer
    # Evidence: JSON Pointers (RFC 6901) into the old/new spec documents.
    # They point at where the thing is *defined* (e.g. inside
    # /components/schemas/Customer), so a reviewer can verify the claim.
    old_pointer: str | None = None
    new_pointer: str | None = None
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["severity"] = self.severity.value
        return data


@dataclass
class Usage:
    """One place in the codebase that *might* be affected by a change (Step 2).

    Found by static analysis, so it is a candidate: Step 2b (the LLM)
    decides whether it is really affected.
    """
    file: str      # path relative to the repo root, e.g. "src/handlers/customer.py"
    line: int      # 1-based line number
    column: int    # 0-based column
    kind: str      # HOW the code touches it, e.g. "subscript" for data["user_id"]
    strength: str  # "strong" / "medium" / "weak": how likely this is a real match
    symbol: str    # enclosing function/class, e.g. "get_customer" or "Customer"
    code: str      # the source line, shown to humans and later to the LLM
    target: str    # what matched, e.g. "field `user_id`"

    def to_dict(self) -> dict:
        return asdict(self)
