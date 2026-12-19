"""Step 2a: find code that may be affected by API changes (static analysis).

Given the Changes from Step 1 and a Python repository, list every place in
the code that touches a changed field or calls a changed endpoint.

What we search for depends on the change:

  * Response changes (e.g. `user_id` removed from the response): client
    code that READS the field is affected, so we search for the field name
    used as data: data["user_id"], data.get("user_id"), customer.user_id ...

  * Request-side and endpoint changes (e.g. a new required parameter, an
    endpoint removed): the field doesn't exist in old code yet, so instead
    we search for the code that CALLS the endpoint: URLs like
    f"{BASE_URL}/customers/{id}".

How we search: we don't grep text. We parse each file into an AST
(Abstract Syntax Tree, Python's own structured view of the code) and look
at node types, so `data["user_id"]` (a Subscript node) is told apart from a
comment or an unrelated variable name.

Constants are followed, also across files (two passes over the repo):
    ID_FIELD = "user_id"                      data[ID_FIELD]
    from src.fields import STATUS             data[STATUS]
    from src import fields                    data[fields.STATUS]
    class Keys: ZIP = "zip"                   data[Keys.ZIP]

This stage aims for HIGH RECALL (miss nothing) and accepts false alarms.
Step 2b uses an LLM to judge each candidate and remove the false alarms.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path

from .models import Change, Severity, Usage
from .report import group_changes

SKIP_DIRS = {".git", ".venv", "venv", "env", "node_modules", "__pycache__",
             "site-packages", ".pytest_cache", ".mypy_cache", "build", "dist"}

# How strongly each kind of match suggests a real usage of the API field.
# "weak" kinds match common names that often belong to something else
# (e.g. `session.user_id` in a login system), so they need a closer look.
STRENGTH = {
    "subscript": "strong",       # data["user_id"]
    "dict_get": "strong",        # data.get("user_id")
    "dict_key": "strong",        # {"user_id": ...}
    "url": "strong",             # f"{BASE}/customers/{id}"
    "keyword_arg": "medium",     # Customer(user_id=...)
    "model_field": "medium",     # class Customer: user_id: str
    "constant": "medium",        # ID_FIELD = "user_id"
    "attribute": "weak",         # obj.user_id
    "string_literal": "weak",    # "user_id" anywhere else
}


# --------------------------------------------------------------------------
# Targets: what to search for, derived from Step 1's changes
# --------------------------------------------------------------------------

@dataclass
class Target:
    changes: list[Change]               # the Step 1 changes this target came from
    field: str | None = None            # search for a field name, e.g. "user_id"
    endpoint: str | None = None         # or for calls to an endpoint, e.g. "GET /customers/{id}"
    path_regex: re.Pattern | None = None

    @property
    def label(self) -> str:
        return f"field `{self.field}`" if self.field else f"calls to {self.endpoint}"


def path_regex(path: str) -> re.Pattern:
    """Turn "/customers/{id}" into a regex that matches URLs in code.

    A placeholder matches either "{}" (from an f-string like f".../{cid}")
    or a literal segment (e.g. "/customers/cus_123"). The URL must END
    there, so "/customers/{id}" does not match ".../customers/{id}/invoices".
    """
    parts = re.split(r"(\{[^}]+\})", path)
    body = "".join(r"(?:\{\}|[^/?#{}]+)" if p.startswith("{") else re.escape(p)
                   for p in parts if p)
    return re.compile(body + r"/?(?:[?#].*)?$")


def targets_from_changes(changes: list[Change]) -> list[Target]:
    targets = []
    # SAFE changes can't break existing code, so there's nothing to look for.
    risky = [c for c in changes if c.severity is not Severity.SAFE]
    for group in group_changes(risky):
        first = group[0]
        if first.location.startswith("response") and " -> " in first.location:
            # "response 200 body -> [].address.zip"  ->  "zip"
            field_path = first.location.split(" -> ", 1)[1]
            name = field_path.replace("[]", "").split(".")[-1]
            targets.append(Target(group, field=name))
        else:
            for endpoint in sorted({c.endpoint for c in group}):
                _, path = endpoint.split(" ", 1)
                targets.append(Target([c for c in group if c.endpoint == endpoint],
                                      endpoint=endpoint, path_regex=path_regex(path)))
    return targets


# --------------------------------------------------------------------------
# The AST visitor: walks one file's tree and records matches
# --------------------------------------------------------------------------

@dataclass
class _Names:
    """What a name in one file can stand for, so data[NAME] can be resolved."""
    constants: dict[str, str] = field(default_factory=dict)            # STATUS -> "status"
    classes: dict[str, dict[str, str]] = field(default_factory=dict)   # Keys -> {"ZIP": "zip"}
    modules: dict[str, "_Names"] = field(default_factory=dict)         # fields -> that module's names


class _Finder(ast.NodeVisitor):
    def __init__(self, targets: list[Target], file: str, lines: list[str], names: _Names):
        self.field_targets = [t for t in targets if t.field]
        self.url_targets = [t for t in targets if t.path_regex]
        self.file, self.lines, self.names = file, lines, names
        self.scope: list[tuple[str, str]] = []  # [("class", "Customer"), ("def", "display")]
        self.handled: set[int] = set()          # string nodes already reported as part of a bigger pattern
        self.found: list[tuple[Target, Usage]] = []

    # ---- helpers ----------------------------------------------------------

    def _string_of(self, node) -> str | None:
        """The string a node stands for: a literal "user_id", or a constant
        holding it: ID_FIELD, an imported STATUS, Keys.ZIP or fields.STATUS."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return self.names.constants.get(node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            owner = node.value.id
            if owner in self.names.classes:                 # Keys.ZIP
                return self.names.classes[owner].get(node.attr)
            if owner in self.names.modules:                 # fields.STATUS
                return self.names.modules[owner].constants.get(node.attr)
        return None

    def _add(self, node, kind: str, target: Target):
        line = node.lineno
        symbol = ".".join(name for _, name in self.scope) or "<module>"
        self.found.append((target, Usage(
            file=self.file, line=line, column=node.col_offset, kind=kind,
            strength=STRENGTH[kind], symbol=symbol,
            code=self.lines[line - 1].strip(), target=target.label)))

    def _match_field(self, node, value: str | None, kind: str):
        if value is None:
            return
        for t in self.field_targets:
            if value == t.field:
                self._add(node, kind, t)
                self.handled.add(id(node))

    def _in_class_body(self) -> bool:
        return bool(self.scope) and self.scope[-1][0] == "class"

    # ---- scopes (so we can say "in get_customer()") -------------------------

    def _visit_scope(self, node, kind):
        self.scope.append((kind, node.name))
        self.generic_visit(node)
        self.scope.pop()

    def visit_ClassDef(self, node):
        self._visit_scope(node, "class")

    def visit_FunctionDef(self, node):
        self._visit_scope(node, "def")

    visit_AsyncFunctionDef = visit_FunctionDef

    # ---- field patterns ---------------------------------------------------

    def visit_Subscript(self, node):                       # data["user_id"]
        self._match_field(node.slice, self._string_of(node.slice), "subscript")
        self.generic_visit(node)

    def visit_Call(self, node):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in ("get", "pop", "setdefault") and node.args:
            self._match_field(node.args[0], self._string_of(node.args[0]), "dict_get")  # data.get("user_id")
        for kw in node.keywords:                           # Customer(user_id=...)
            if kw.arg:
                for t in self.field_targets:
                    if kw.arg == t.field:
                        self._add(kw.value, "keyword_arg", t)
        self.generic_visit(node)

    def visit_Dict(self, node):                            # {"user_id": "cus_123"}
        for key in node.keys:
            if key is not None:
                self._match_field(key, self._string_of(key), "dict_key")
        self.generic_visit(node)

    def visit_Attribute(self, node):                       # customer.user_id
        for t in self.field_targets:
            if node.attr == t.field:
                self._add(node, "attribute", t)
        self.generic_visit(node)

    def visit_AnnAssign(self, node):                       # class Customer:  user_id: str
        if self._in_class_body() and isinstance(node.target, ast.Name):
            for t in self.field_targets:
                if node.target.id == t.field:
                    self._add(node, "model_field", t)
        self.generic_visit(node)

    def visit_Assign(self, node):                          # ID_FIELD = "user_id"
        if not self.scope or self._in_class_body():        # module level, or class Keys: ZIP = "zip"
            self._match_field(node.value, self._string_of(node.value), "constant")
        self.generic_visit(node)

    # ---- strings and URLs -------------------------------------------------

    def visit_JoinedStr(self, node):                       # f"{BASE_URL}/customers/{cid}"
        # Rebuild the f-string as a template: each {expression} becomes "{}".
        template = "".join(
            v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
        for t in self.url_targets:
            if t.path_regex.search(template):
                self._add(node, "url", t)
        for v in node.values:  # its text pieces are covered by the template above
            if isinstance(v, ast.Constant):
                self.handled.add(id(v))
        self.generic_visit(node)

    def visit_Constant(self, node):
        if not isinstance(node.value, str) or id(node) in self.handled:
            return
        self._match_field(node, node.value, "string_literal")
        for t in self.url_targets:
            if t.path_regex.search(node.value):
                self._add(node, "url", t)


def _string_assignments(body: list[ast.stmt]) -> dict[str, str]:
    """`NAME = "text"` statements directly in this body."""
    consts = {}
    for stmt in body:
        if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)):
            consts[stmt.targets[0].id] = stmt.value.value
    return consts


def _own_names(tree: ast.Module) -> _Names:
    """Constants a module DEFINES: top-level ones and those in top-level classes."""
    return _Names(constants=_string_assignments(tree.body),
                  classes={stmt.name: _string_assignments(stmt.body)
                           for stmt in tree.body if isinstance(stmt, ast.ClassDef)})


def _module_name(rel: str) -> str:
    """"src/payments/fields.py" -> "src.payments.fields"; "pkg/__init__.py" -> "pkg"."""
    parts = rel[:-3].split("/")
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _absolute_module(current: str, is_package: bool, module: str | None, level: int) -> str:
    """Resolve `from ..x import y` relative to the current module."""
    if level == 0:
        return module or ""
    parts = current.split(".")
    if not is_package:
        parts = parts[:-1]                       # the package this module lives in
    parts = parts[:len(parts) - (level - 1)]     # each extra dot goes one package up
    base = ".".join(parts)
    return f"{base}.{module}" if module else base


def _resolve_names(tree: ast.Module, rel: str, index: dict[str, _Names]) -> _Names:
    """This file's names: what it imports from other repo files, then its own
    definitions (which win, like in Python)."""
    current, is_package = _module_name(rel), rel.endswith("__init__.py")
    names = _Names()
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom):
            source = _absolute_module(current, is_package, stmt.module, stmt.level)
            info = index.get(source)
            for alias in stmt.names:
                local = alias.asname or alias.name
                if info and alias.name in info.constants:          # from x import STATUS
                    names.constants[local] = info.constants[alias.name]
                elif info and alias.name in info.classes:          # from x import Keys
                    names.classes[local] = info.classes[alias.name]
                elif f"{source}.{alias.name}" in index:            # from src.payments import fields
                    names.modules[local] = index[f"{source}.{alias.name}"]
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:                               # import src.payments.fields as f
                if alias.asname and alias.name in index:
                    names.modules[alias.asname] = index[alias.name]
    own = _own_names(tree)
    names.constants.update(own.constants)
    names.classes.update(own.classes)
    return names


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------

@dataclass
class LocateResult:
    targets: list[Target]
    usages: dict[int, list[Usage]] = field(default_factory=dict)  # index in targets -> usages
    files_scanned: int = 0
    skipped: list[str] = field(default_factory=list)              # files we couldn't parse


def python_files(repo: Path):
    for path in sorted(repo.rglob("*.py")):
        if not any(part in SKIP_DIRS for part in path.relative_to(repo).parts):
            yield path


def locate(changes: list[Change], repo: str | Path) -> LocateResult:
    repo = Path(repo)
    targets = targets_from_changes(changes)
    result = LocateResult(targets, {i: [] for i in range(len(targets))})
    index = {id(t): i for i, t in enumerate(targets)}
    if not targets:
        return result

    # Pass 1: parse every file and record the constants it defines, so that
    # pass 2 can resolve constants imported from other files.
    parsed: list[tuple[str, str, ast.Module]] = []
    modules: dict[str, _Names] = {}   # module name -> constants it defines
    for path in python_files(repo):
        rel = path.relative_to(repo).as_posix()
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)
        except (SyntaxError, UnicodeDecodeError, ValueError) as exc:
            result.skipped.append(f"{rel}: {exc.__class__.__name__}")
            continue
        parsed.append((rel, source, tree))
        module = _module_name(rel)
        modules[module] = _own_names(tree)
        if module.startswith("src."):            # "src layout": code may import it without "src."
            modules.setdefault(module[4:], modules[module])

    # Pass 2: search each file, with its imports resolved.
    for rel, source, tree in parsed:
        result.files_scanned += 1
        finder = _Finder(targets, rel, source.splitlines(), _resolve_names(tree, rel, modules))
        finder.visit(tree)
        for target, usage in finder.found:
            result.usages[index[id(target)]].append(usage)

    for usages in result.usages.values():
        usages.sort(key=lambda u: (u.file, u.line, u.column))
    return result
