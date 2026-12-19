"""Load an OpenAPI 3 spec and resolve its internal `$ref` pointers.

Why resolve refs? Specs avoid repetition by writing
    schema: {$ref: '#/components/schemas/Customer'}
instead of copying the Customer schema into every endpoint. To compare two
versions we need the real schema at each place it is used, so we inline every
ref. We also remember where each inlined piece came from (x-apishift-source)
so that evidence can point at the original definition.
"""
from __future__ import annotations

import json
from pathlib import Path

import yaml

SOURCE_KEY = "x-apishift-source"
CIRCULAR_KEY = "x-apishift-circular-ref"


class SpecError(Exception):
    """The file is not a usable OpenAPI document."""


def load_spec(path: str | Path) -> dict:
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    data = json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)
    if not isinstance(data, dict) or "openapi" not in data:
        raise SpecError(f"{path} is not an OpenAPI 3 document (missing 'openapi' key)")
    return resolve_refs(data)


def resolve_refs(root: dict) -> dict:
    """Return a copy of `root` with every local $ref replaced by its target."""

    def lookup(ref: str):
        if not ref.startswith("#/"):
            raise SpecError(f"Only local refs (starting with '#/') are supported: {ref}")
        node = root
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")  # JSON Pointer escaping
            try:
                node = node[part]
            except (KeyError, TypeError, IndexError):
                raise SpecError(f"Unresolvable $ref: {ref}") from None
        return node

    def walk(node, seen: frozenset):
        if isinstance(node, dict):
            if "$ref" in node:
                ref = node["$ref"]
                if ref in seen:
                    # A schema that contains itself (e.g. Category.parent: Category).
                    # Stop here instead of recursing forever.
                    return {CIRCULAR_KEY: ref}
                resolved = walk(lookup(ref), seen | {ref})
                if isinstance(resolved, dict):
                    resolved.setdefault(SOURCE_KEY, ref)
                return resolved
            # str(key): YAML turns an unquoted `200:` into the integer 200.
            # Normalising keys means status codes always compare as strings.
            return {str(k): walk(v, seen) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v, seen) for v in node]
        return node

    return walk(root, frozenset())
