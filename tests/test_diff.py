"""Each test pins down one rule of the diff engine.

Tests build tiny specs inline so each one shows exactly the change it checks.
"""
from pathlib import Path

import pytest

from apishift.cli import main
from apishift.diff import diff_specs
from apishift.models import Severity
from apishift.spec_loader import SpecError, load_spec, resolve_refs

EXAMPLES = Path(__file__).parent.parent / "examples" / "specs"

def make_spec(paths, schemas=None):
    return resolve_refs({
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "paths": paths,
        "components": {"schemas": schemas or {}},
    })


def get_op(response_schema=None, params=None, body=None, status="200"):
    op = {"responses": {status: {"description": "ok"}}}
    if response_schema is not None:
        op["responses"][status]["content"] = {"application/json": {"schema": response_schema}}
    if params is not None:
        op["parameters"] = params
    if body is not None:
        op["requestBody"] = body
    return op


def obj(required=(), **props):
    return {"type": "object", "required": list(required), "properties": props}


def kinds(changes):
    return {(c.kind, c.severity) for c in changes}


# --- endpoints -------------------------------------------------------------

def test_endpoint_removed_is_breaking_and_added_is_safe():
    old = make_spec({"/a": {"get": get_op()}})
    new = make_spec({"/b": {"get": get_op()}})
    assert kinds(diff_specs(old, new)) == {
        ("endpoint_removed", Severity.BREAKING),
        ("endpoint_added", Severity.SAFE),
    }


def test_renaming_a_path_placeholder_is_not_a_change():
    p = {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}
    q = {**p, "name": "customer_id"}
    old = make_spec({"/c/{id}": {"get": get_op(params=[p])}})
    new = make_spec({"/c/{customer_id}": {"get": get_op(params=[q])}})
    assert diff_specs(old, new) == []


def test_identical_specs_have_no_changes():
    spec = make_spec({"/a": {"get": get_op(obj(x={"type": "string"}))}})
    assert diff_specs(spec, spec) == []


# --- responses: the client READS these --------------------------------------

def test_response_field_removed_is_breaking_and_added_is_safe():
    old = make_spec({"/a": {"get": get_op(obj(x={"type": "string"}, y={"type": "integer"}))}})
    new = make_spec({"/a": {"get": get_op(obj(x={"type": "string"}, z={"type": "boolean"}))}})
    assert kinds(diff_specs(old, new)) == {
        ("response_field_removed", Severity.BREAKING),
        ("response_field_added", Severity.SAFE),
    }


def test_rename_is_guessed_only_when_unambiguous():
    old = make_spec({"/a": {"get": get_op(obj(user_id={"type": "string"}))}})
    new = make_spec({"/a": {"get": get_op(obj(customer_id={"type": "string"}))}})
    removed = next(c for c in diff_specs(old, new) if c.kind == "response_field_removed")
    assert removed.details == {"possible_rename_to": "customer_id"}

    # Different types -> no guess.
    new2 = make_spec({"/a": {"get": get_op(obj(customer_id={"type": "integer"}))}})
    removed2 = next(c for c in diff_specs(old, new2) if c.kind == "response_field_removed")
    assert removed2.details == {}


def test_type_change_is_breaking():
    old = make_spec({"/a": {"get": get_op(obj(amount={"type": "integer"}))}})
    new = make_spec({"/a": {"get": get_op(obj(amount={"type": "string"}))}})
    [change] = diff_specs(old, new)
    assert (change.kind, change.severity) == ("type_changed", Severity.BREAKING)
    assert change.details == {"old_type": "integer", "new_type": "string"}


def test_response_field_becoming_optional_or_nullable_is_a_warning():
    old = make_spec({"/a": {"get": get_op(obj(["x"], x={"type": "string"}))}})
    new = make_spec({"/a": {"get": get_op(obj([], x={"type": "string", "nullable": True}))}})
    assert kinds(diff_specs(old, new)) == {
        ("response_field_became_optional", Severity.WARNING),
        ("became_nullable", Severity.WARNING),
    }


def test_openapi_31_nullable_style_is_not_a_type_change():
    old = make_spec({"/a": {"get": get_op(obj(x={"type": "string"}))}})
    new = make_spec({"/a": {"get": get_op(obj(x={"type": ["string", "null"]}))}})
    assert kinds(diff_specs(old, new)) == {("became_nullable", Severity.WARNING)}


def test_nested_fields_and_arrays_get_full_paths():
    old_schema = {"type": "array", "items": obj(address=obj(zip={"type": "string"}))}
    new_schema = {"type": "array", "items": obj(address=obj())}
    old = make_spec({"/a": {"get": get_op(old_schema)}})
    new = make_spec({"/a": {"get": get_op(new_schema)}})
    [change] = diff_specs(old, new)
    assert change.location == "response 200 body -> [].address.zip"


def test_removed_success_status_is_breaking():
    old = make_spec({"/a": {"post": get_op(status="200")}})
    new = make_spec({"/a": {"post": get_op(status="201")}})
    assert kinds(diff_specs(old, new)) == {
        ("response_status_removed", Severity.BREAKING),
        ("response_status_added", Severity.SAFE),
    }


# --- requests: the client WRITES these --------------------------------------

def body(schema, required=True):
    return {"required": required, "content": {"application/json": {"schema": schema}}}


def test_new_required_request_field_is_breaking_but_optional_is_safe():
    old = make_spec({"/a": {"post": get_op(body=body(obj(email={"type": "string"})))}})
    new = make_spec({"/a": {"post": get_op(body=body(obj(
        ["email", "phone"], email={"type": "string"}, phone={"type": "string"},
        nickname={"type": "string"})))}})
    assert kinds(diff_specs(old, new)) == {
        ("request_field_added_required", Severity.BREAKING),
        ("request_field_added", Severity.SAFE),
        ("request_field_became_required", Severity.BREAKING),
    }


def test_request_field_removed_is_only_a_warning():
    old = make_spec({"/a": {"post": get_op(body=body(obj(x={"type": "string"}, y={"type": "integer"})))}})
    new = make_spec({"/a": {"post": get_op(body=body(obj(x={"type": "string"})))}})
    assert kinds(diff_specs(old, new)) == {("request_field_removed", Severity.WARNING)}


def test_parameter_rules():
    limit = {"name": "limit", "in": "query", "required": False, "schema": {"type": "integer"}}
    old = make_spec({"/a": {"get": get_op(params=[limit])}})
    new = make_spec({"/a": {"get": get_op(params=[
        {**limit, "required": True},
        {"name": "region", "in": "query", "required": True, "schema": {"type": "string"}},
    ])}})
    assert kinds(diff_specs(old, new)) == {
        ("parameter_became_required", Severity.BREAKING),
        ("parameter_added_required", Severity.BREAKING),
    }


# --- evidence & loading ------------------------------------------------------

def test_evidence_points_at_the_ref_definition():
    schemas_old = {"Customer": obj(user_id={"type": "string"})}
    schemas_new = {"Customer": obj(customer_id={"type": "string"})}
    ref = {"$ref": "#/components/schemas/Customer"}
    old = make_spec({"/c": {"get": get_op(ref)}}, schemas_old)
    new = make_spec({"/c": {"get": get_op(ref)}}, schemas_new)
    removed = next(c for c in diff_specs(old, new) if c.kind == "response_field_removed")
    assert removed.old_pointer == "/components/schemas/Customer/properties/user_id"
    assert removed.new_pointer == "/components/schemas/Customer/properties/customer_id"


def test_circular_refs_do_not_loop_forever():
    schemas = {"Node": obj(child={"$ref": "#/components/schemas/Node"})}
    spec = make_spec({"/n": {"get": get_op({"$ref": "#/components/schemas/Node"})}}, schemas)
    assert diff_specs(spec, spec) == []


def test_unquoted_yaml_status_codes_are_normalised(tmp_path):
    f = tmp_path / "s.yaml"
    f.write_text("openapi: 3.0.3\ninfo: {title: t, version: '1'}\n"
                 "paths:\n  /a:\n    get:\n      responses:\n        200: {description: ok}\n")
    assert "200" in load_spec(f)["paths"]["/a"]["get"]["responses"]


def test_non_openapi_file_is_rejected(tmp_path):
    f = tmp_path / "x.yaml"
    f.write_text("hello: world\n")
    with pytest.raises(SpecError):
        load_spec(f)


# --- end to end on the example specs ---------------------------------------

def test_example_specs_match_the_demo_story(capsys):
    old = load_spec(EXAMPLES / "customers_v2.3.0.yaml")
    new = load_spec(EXAMPLES / "customers_v2.4.0.yaml")
    changes = diff_specs(old, new)
    breaking = [c for c in changes if c.severity is Severity.BREAKING]
    assert {c.kind for c in breaking} == {"response_field_removed"}
    assert {c.endpoint for c in breaking} == {
        "GET /customers", "GET /customers/{customer_id}", "POST /customers"}
    assert all(c.details == {"possible_rename_to": "customer_id"} for c in breaking)

    exit_code = main(["diff", str(EXAMPLES / "customers_v2.3.0.yaml"),
                      str(EXAMPLES / "customers_v2.4.0.yaml")])
    assert exit_code == 1  # breaking changes found -> CI should fail
    assert "breaking: 1" in capsys.readouterr().out
