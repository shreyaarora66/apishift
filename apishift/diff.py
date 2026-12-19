"""Compare two OpenAPI specs and classify every change by risk.

THE CORE IDEA: the same change can be safe or breaking depending on direction.

  * Responses (server -> client): the client *reads* these.
      - removing a field is BREAKING (client code reading it gets nothing)
      - adding a field is SAFE        (client code ignores what it doesn't know)
  * Requests (client -> server): the client *writes* these.
      - adding a REQUIRED field is BREAKING (old clients don't send it)
      - removing a field is only a WARNING  (the server ignores what you send)

So every comparison below carries a `direction` of "request" or "response".

This module is deterministic: the same two specs always give the same
changes. There is no LLM here: comparing two structured documents has one
correct answer, and code finds it reliably, instantly, and for free.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .models import Change, Severity
from .spec_loader import SOURCE_KEY

HTTP_METHODS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def _esc(part: str) -> str:
    """Escape one JSON Pointer segment (RFC 6901): '~' -> '~0', '/' -> '~1'."""
    return str(part).replace("~", "~0").replace("/", "~1")


def _ptr(*parts) -> str:
    return "".join("/" + _esc(p) for p in parts)


def _source_pointer(schema, fallback: str) -> str:
    """If this schema was inlined from a $ref, point at the original definition."""
    if isinstance(schema, dict) and schema.get(SOURCE_KEY):
        return schema[SOURCE_KEY][1:]  # "#/components/..." -> "/components/..."
    return fallback


def _join(field: str, name: str) -> str:
    # "[]" marks "each item of an array": a list of customers gives "[].user_id".
    return f"{field}.{name}" if field else name


def _type_of(schema) -> tuple[str | None, bool]:
    """Return (type, nullable), handling both OpenAPI 3.0 and 3.1 styles."""
    if not isinstance(schema, dict):
        return None, False
    t = schema.get("type")
    nullable = bool(schema.get("nullable"))  # 3.0: nullable: true
    if isinstance(t, list):                   # 3.1: type: [string, "null"]
        nullable = nullable or "null" in t
        rest = sorted(x for x in t if x != "null")
        t = rest[0] if len(rest) == 1 else ("|".join(rest) or None)
    if t is None and ("properties" in schema or "allOf" in schema):
        t = "object"
    return t, nullable


# --------------------------------------------------------------------------
# Operations (one HTTP method on one path)
# --------------------------------------------------------------------------

@dataclass
class _Operation:
    label: str     # "GET /customers/{id}"
    pointer: str   # "/paths/~1customers~1{id}/get"
    spec: dict     # the raw operation object
    params: dict   # (in, name) -> (parameter object, pointer)


def _normalize_path(path: str) -> str:
    # /customers/{id} and /customers/{customer_id} are the same URL to a client,
    # so we match endpoints with placeholder names erased.
    return re.sub(r"\{[^}]+\}", "{}", path)


def _collect_operations(spec: dict) -> dict:
    ops = {}
    for path, path_item in (spec.get("paths") or {}).items():
        if not isinstance(path_item, dict):
            continue
        path_ptr = _ptr("paths", path)
        for method in HTTP_METHODS:
            op = path_item.get(method)
            if not isinstance(op, dict):
                continue
            op_ptr = f"{path_ptr}/{method}"
            params = {}
            # Path-level parameters apply to every method; operation-level ones override.
            for base, plist in ((path_ptr, path_item.get("parameters")), (op_ptr, op.get("parameters"))):
                for i, p in enumerate(plist or []):
                    if isinstance(p, dict) and "name" in p and "in" in p:
                        params[(p["in"], p["name"])] = (p, f"{base}/parameters/{i}")
            key = (method.upper(), _normalize_path(path))
            ops[key] = _Operation(f"{method.upper()} {path}", op_ptr, op, params)
    return ops


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------

def diff_specs(old: dict, new: dict) -> list[Change]:
    old_ops = _collect_operations(old)
    new_ops = _collect_operations(new)
    changes: list[Change] = []

    for key in sorted(old_ops.keys() - new_ops.keys()):
        op = old_ops[key]
        changes.append(Change(
            "endpoint_removed", Severity.BREAKING, op.label, "endpoint",
            f"{op.label} was removed; any client calling it will fail.",
            old_pointer=op.pointer))

    for key in sorted(new_ops.keys() - old_ops.keys()):
        op = new_ops[key]
        changes.append(Change(
            "endpoint_added", Severity.SAFE, op.label, "endpoint",
            f"{op.label} was added.", new_pointer=op.pointer))

    for key in sorted(old_ops.keys() & new_ops.keys()):
        old_op, new_op = old_ops[key], new_ops[key]
        changes += _diff_parameters(old_op, new_op)
        changes += _diff_request_body(old_op, new_op)
        changes += _diff_responses(old_op, new_op)

    return changes


# --------------------------------------------------------------------------
# Parameters, request bodies, responses
# --------------------------------------------------------------------------

@dataclass
class _Ctx:
    endpoint: str
    where: str      # "response 200 body", "request body", "query parameter `limit`"
    direction: str  # "request" or "response"

    def location(self, field: str) -> str:
        return f"{self.where} -> {field}" if field else self.where


def _diff_parameters(old: _Operation, new: _Operation) -> list[Change]:
    changes = []
    for key in sorted(old.params.keys() | new.params.keys()):
        where, name = key
        label = f"{where} parameter `{name}`"
        o, n = old.params.get(key), new.params.get(key)
        if o and not n:
            if where == "path":  # renamed placeholders are not a client-visible change
                continue
            changes.append(Change(
                "parameter_removed", Severity.WARNING, new.label, label,
                f"The {label} is no longer documented; values you send may be ignored or rejected.",
                old_pointer=o[1]))
        elif n and not o:
            if where == "path":
                continue
            required = bool(n[0].get("required"))
            changes.append(Change(
                "parameter_added_required" if required else "parameter_added",
                Severity.BREAKING if required else Severity.SAFE, new.label, label,
                f"New {'required' if required else 'optional'} {label}."
                + (" Existing calls don't send it and will be rejected." if required else ""),
                new_pointer=n[1]))
        else:
            (op_, optr), (np_, nptr) = o, n
            if np_.get("required") and not op_.get("required"):
                changes.append(Change(
                    "parameter_became_required", Severity.BREAKING, new.label, label,
                    f"The {label} is now required; calls that omit it will be rejected.",
                    old_pointer=optr, new_pointer=nptr))
            ctx = _Ctx(new.label, label, "request")
            changes += _diff_schema(op_.get("schema") or {}, np_.get("schema") or {}, ctx, "",
                                    f"{optr}/schema", f"{nptr}/schema")
    return changes


def _json_schema(container: dict, base_ptr: str):
    """Find the JSON schema inside a requestBody/response `content` map."""
    content = (container or {}).get("content") or {}
    media = "application/json" if "application/json" in content else next(
        (m for m in content if "json" in m), None)
    if media is None:
        return None, None
    return content[media].get("schema"), f"{base_ptr}/content/{_esc(media)}/schema"


def _diff_request_body(old: _Operation, new: _Operation) -> list[Change]:
    ob, nb = old.spec.get("requestBody"), new.spec.get("requestBody")
    if not ob and not nb:
        return []
    if ob and not nb:
        return [Change("request_body_removed", Severity.WARNING, new.label, "request body",
                       "The request body is no longer accepted.",
                       old_pointer=f"{old.pointer}/requestBody")]
    if nb and not ob:
        required = bool(nb.get("required"))
        return [Change("request_body_added", Severity.BREAKING if required else Severity.SAFE,
                       new.label, "request body",
                       "A request body was added" + (" and is required." if required else "."),
                       new_pointer=f"{new.pointer}/requestBody")]

    changes = []
    if nb.get("required") and not ob.get("required"):
        changes.append(Change("request_body_became_required", Severity.BREAKING, new.label,
                              "request body", "The request body is now required.",
                              old_pointer=f"{old.pointer}/requestBody",
                              new_pointer=f"{new.pointer}/requestBody"))
    os_, optr = _json_schema(ob, f"{old.pointer}/requestBody")
    ns_, nptr = _json_schema(nb, f"{new.pointer}/requestBody")
    if os_ is not None and ns_ is not None:
        changes += _diff_schema(os_, ns_, _Ctx(new.label, "request body", "request"), "", optr, nptr)
    return changes


def _diff_responses(old: _Operation, new: _Operation) -> list[Change]:
    o_resp = old.spec.get("responses") or {}
    n_resp = new.spec.get("responses") or {}
    changes = []
    # Only success (2xx) responses for now: that's what client code parses.
    for status in sorted(s for s in o_resp.keys() | n_resp.keys() if s.startswith("2")):
        if status in o_resp and status not in n_resp:
            changes.append(Change(
                "response_status_removed", Severity.BREAKING, new.label, f"response {status}",
                f"The API no longer returns {status}; code checking for it will take the wrong branch.",
                old_pointer=f"{old.pointer}/responses/{status}"))
        elif status in n_resp and status not in o_resp:
            changes.append(Change(
                "response_status_added", Severity.SAFE, new.label, f"response {status}",
                f"The API may now return {status}.",
                new_pointer=f"{new.pointer}/responses/{status}"))
        else:
            os_, optr = _json_schema(o_resp[status], f"{old.pointer}/responses/{status}")
            ns_, nptr = _json_schema(n_resp[status], f"{new.pointer}/responses/{status}")
            if os_ is not None and ns_ is not None:
                ctx = _Ctx(new.label, f"response {status} body", "response")
                changes += _diff_schema(os_, ns_, ctx, "", optr, nptr)
    return changes


# --------------------------------------------------------------------------
# Schemas (recursive)
# --------------------------------------------------------------------------

def _properties(schema: dict, ptr: str):
    """Collect properties and required names, including those merged in via allOf."""
    props, required = {}, set()
    parts = [(schema, ptr)] + [
        (p, _source_pointer(p, f"{ptr}/allOf/{i}"))
        for i, p in enumerate(schema.get("allOf") or []) if isinstance(p, dict)]
    for part, part_ptr in parts:
        for name, sub in (part.get("properties") or {}).items():
            props[name] = (sub, f"{part_ptr}/properties/{_esc(name)}")
        required.update(part.get("required") or [])
    return props, required


def _guess_rename(removed, added, oprops, nprops) -> dict:
    """Heuristic: if exactly one field disappeared and one appeared at the same
    level, with the same type, it is probably a rename.

    Deliberately conservative: a wrong guess is worse than no guess. Fuzzier
    cases (several fields renamed at once) are a job for the LLM stage.
    """
    if len(removed) == 1 and len(added) == 1:
        o_type, _ = _type_of(oprops[removed[0]][0])
        n_type, _ = _type_of(nprops[added[0]][0])
        if o_type and o_type == n_type:
            return {removed[0]: added[0]}
    return {}


def _diff_schema(old, new, ctx: _Ctx, field: str, optr: str, nptr: str) -> list[Change]:
    if not isinstance(old, dict) or not isinstance(new, dict):
        return []
    changes = []
    o_type, o_null = _type_of(old)
    n_type, n_null = _type_of(new)
    loc = ctx.location(field)
    name = f"`{field}`" if field else "the value"

    if o_type and n_type and o_type != n_type:
        # Stop here: comparing the children of a string with those of an object is meaningless.
        return [Change("type_changed", Severity.BREAKING, ctx.endpoint, loc,
                       f"In the {ctx.where}, {name} changed type from {o_type} to {n_type}.",
                       old_pointer=optr, new_pointer=nptr,
                       details={"old_type": o_type, "new_type": n_type})]

    if o_null != n_null:
        if ctx.direction == "response" and n_null:
            changes.append(Change("became_nullable", Severity.WARNING, ctx.endpoint, loc,
                                  f"In the {ctx.where}, {name} can now be null.",
                                  old_pointer=optr, new_pointer=nptr))
        elif ctx.direction == "request" and o_null:
            changes.append(Change("no_longer_nullable", Severity.WARNING, ctx.endpoint, loc,
                                  f"In the {ctx.where}, {name} no longer accepts null.",
                                  old_pointer=optr, new_pointer=nptr))

    # From here on, evidence for children points at the original definitions.
    optr, nptr = _source_pointer(old, optr), _source_pointer(new, nptr)

    if (o_type or n_type) == "object":
        changes += _diff_object(old, new, ctx, field, optr, nptr)
    elif (o_type or n_type) == "array":
        changes += _diff_schema(old.get("items") or {}, new.get("items") or {}, ctx,
                                f"{field}[]", f"{optr}/items", f"{nptr}/items")
    return changes


def _diff_object(old, new, ctx: _Ctx, field: str, optr: str, nptr: str) -> list[Change]:
    oprops, oreq = _properties(old, optr)
    nprops, nreq = _properties(new, nptr)
    removed = sorted(oprops.keys() - nprops.keys())
    added = sorted(nprops.keys() - oprops.keys())
    renames = _guess_rename(removed, added, oprops, nprops)
    renamed_from = {v: k for k, v in renames.items()}
    is_response = ctx.direction == "response"
    changes = []

    for prop in removed:
        f = _join(field, prop)
        if is_response:
            kind, sev = "response_field_removed", Severity.BREAKING
            msg = f"`{f}` was removed from the {ctx.where}; code reading it will get nothing."
        else:
            kind, sev = "request_field_removed", Severity.WARNING
            msg = f"`{f}` was removed from the {ctx.where}; values you send are ignored."
        details, new_ptr = {}, None
        if prop in renames:
            target = renames[prop]
            msg += f" Likely renamed to `{_join(field, target)}`."
            details = {"possible_rename_to": target}
            new_ptr = nprops[target][1]
        changes.append(Change(kind, sev, ctx.endpoint, ctx.location(f), msg,
                              old_pointer=oprops[prop][1], new_pointer=new_ptr, details=details))

    for prop in added:
        f = _join(field, prop)
        required = prop in nreq
        if not is_response and required:
            kind, sev = "request_field_added_required", Severity.BREAKING
            msg = f"`{f}` is a new required field in the {ctx.where}; existing calls don't send it."
        else:
            kind = "response_field_added" if is_response else "request_field_added"
            sev = Severity.SAFE
            msg = f"`{f}` was added to the {ctx.where}."
        details = {"possible_rename_from": renamed_from[prop]} if prop in renamed_from else {}
        changes.append(Change(kind, sev, ctx.endpoint, ctx.location(f), msg,
                              new_pointer=nprops[prop][1], details=details))

    for prop in sorted(oprops.keys() & nprops.keys()):
        f = _join(field, prop)
        (osub, op_ptr), (nsub, np_ptr) = oprops[prop], nprops[prop]
        was_req, now_req = prop in oreq, prop in nreq
        if is_response and was_req and not now_req:
            changes.append(Change("response_field_became_optional", Severity.WARNING, ctx.endpoint,
                                  ctx.location(f),
                                  f"`{f}` is no longer guaranteed in the {ctx.where}; it may be missing.",
                                  old_pointer=op_ptr, new_pointer=np_ptr))
        if not is_response and now_req and not was_req:
            changes.append(Change("request_field_became_required", Severity.BREAKING, ctx.endpoint,
                                  ctx.location(f),
                                  f"`{f}` is now required in the {ctx.where}; calls that omit it will be rejected.",
                                  old_pointer=op_ptr, new_pointer=np_ptr))
        changes += _diff_schema(osub, nsub, ctx, f, op_ptr, np_ptr)

    return changes
