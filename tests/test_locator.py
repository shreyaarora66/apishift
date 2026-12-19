"""Tests for Step 2a: finding code affected by API changes."""
from pathlib import Path

from apishift.cli import main
from apishift.diff import diff_specs
from apishift.locator import locate, path_regex, targets_from_changes
from apishift.models import Change, Severity
from apishift.spec_loader import load_spec

ROOT = Path(__file__).parent.parent
SPECS = ROOT / "examples" / "specs"
SAMPLE_REPO = ROOT / "examples" / "sample_repo"


def customer_changes():
    return diff_specs(load_spec(SPECS / "customers_v2.3.0.yaml"),
                      load_spec(SPECS / "customers_v2.4.0.yaml"))


def found(result, target_index=0):
    return {(u.file, u.symbol, u.kind) for u in result.usages[target_index]}


def write(repo: Path, rel: str, code: str):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(code, encoding="utf-8")


# --- turning changes into search targets ------------------------------------

def test_response_field_change_becomes_a_field_search():
    targets = targets_from_changes(customer_changes())
    assert [t.field for t in targets] == ["user_id"]  # SAFE changes are not searched


def test_request_side_change_becomes_an_endpoint_search():
    change = Change("parameter_added_required", Severity.BREAKING, "GET /orders",
                    "query parameter `region`", "New required query parameter `region`.")
    [target] = targets_from_changes([change])
    assert target.field is None
    assert target.endpoint == "GET /orders"


def test_path_regex_matches_urls_in_code():
    rx = path_regex("/customers/{id}")
    assert rx.search("{}/customers/{}")                 # f"{BASE}/customers/{cid}"
    assert rx.search("https://api.x/v2/customers/cus_123")
    assert rx.search("/customers/{}?expand=all")
    assert not rx.search("{}/customers")                 # different endpoint
    assert not rx.search("{}/customers/{}/invoices")     # deeper endpoint


# --- the sample repo ---------------------------------------------------------

def test_sample_repo_finds_every_real_usage():
    result = locate(customer_changes(), SAMPLE_REPO)
    assert result.files_scanned == 6
    assert found(result) >= {
        ("src/handlers/customer.py", "get_customer", "subscript"),
        ("src/handlers/customer.py", "get_customer", "keyword_arg"),
        ("src/handlers/customer.py", "customer_ids", "dict_get"),
        ("src/models/customer.py", "Customer", "model_field"),
        ("src/models/customer.py", "Customer.display", "attribute"),
        ("src/reports/export.py", "<module>", "constant"),
        ("src/reports/export.py", "to_csv_row", "subscript"),   # via ID_FIELD
        ("tests/test_customer_api.py", "test_get_customer_shape", "dict_key"),
        ("tests/test_customer_api.py", "test_get_customer_shape", "subscript"),
    }


def test_sample_repo_false_alarms_are_reported_for_step_2b():
    # Static analysis can't tell our login Session.user_id apart from the API's
    # user_id. It reports them anyway (high recall); the LLM step filters them.
    result = locate(customer_changes(), SAMPLE_REPO)
    session = {u for u in found(result) if u[0] == "src/auth/session.py"}
    assert session == {("src/auth/session.py", "Session", "model_field"),
                       ("src/auth/session.py", "is_admin", "attribute")}


def test_usages_carry_line_and_source_code():
    result = locate(customer_changes(), SAMPLE_REPO)
    usage = next(u for u in result.usages[0] if u.kind == "dict_get")
    assert (usage.file, usage.line) == ("src/handlers/customer.py", 12)
    assert usage.code == 'return [c.get("user_id") for c in list_customers()]'
    assert usage.strength == "strong"


# --- edge cases --------------------------------------------------------------

def test_comments_and_lookalike_names_are_ignored(tmp_path):
    write(tmp_path, "a.py",
          "# user_id is deprecated\n"
          "user_id_cache = {}\n"
          "msg = 'the user_id field'\n")
    result = locate(customer_changes(), tmp_path)
    assert result.usages[0] == []


def test_endpoint_calls_are_found_in_f_strings(tmp_path):
    write(tmp_path, "client.py",
          "BASE = 'https://api'\n"
          "def get_order(oid):\n"
          "    return http.get(f'{BASE}/orders/{oid}')\n"
          "def list_orders():\n"
          "    return http.get(f'{BASE}/orders')\n")
    change = Change("endpoint_removed", Severity.BREAKING, "GET /orders/{id}", "endpoint", "removed")
    result = locate([change], tmp_path)
    [usage] = result.usages[0]
    assert (usage.symbol, usage.kind, usage.line) == ("get_order", "url", 3)


# --- constants, also across files -------------------------------------------------

def lines_found(repo):
    return {(u.file, u.line, u.kind) for u in locate(customer_changes(), repo).usages[0]}


def test_constant_imported_from_another_file_is_followed(tmp_path):
    write(tmp_path, "src/fields.py", 'ID = "user_id"\n')
    write(tmp_path, "src/a.py", "from src.fields import ID\n\n\ndef f(d):\n    return d[ID]\n")
    write(tmp_path, "src/b.py", "from src.fields import ID as KEY\n\n\ndef g(d):\n    return d.get(KEY)\n")
    found_ = lines_found(tmp_path)
    assert ("src/a.py", 5, "subscript") in found_
    assert ("src/b.py", 5, "dict_get") in found_      # renamed on import


def test_relative_import_and_module_alias_are_followed(tmp_path):
    write(tmp_path, "pkg/__init__.py", "")
    write(tmp_path, "pkg/fields.py", 'ID = "user_id"\n')
    write(tmp_path, "pkg/rel.py", "from .fields import ID\n\n\ndef f(d):\n    return d[ID]\n")
    write(tmp_path, "pkg/mod.py", "from pkg import fields\n\n\ndef f(d):\n    return d[fields.ID]\n")
    write(tmp_path, "pkg/alias.py", "import pkg.fields as flds\n\n\ndef f(d):\n    return d[flds.ID]\n")
    found_ = lines_found(tmp_path)
    assert {("pkg/rel.py", 5, "subscript"), ("pkg/mod.py", 5, "subscript"),
            ("pkg/alias.py", 5, "subscript")} <= found_


def test_class_constant_is_followed_locally_and_when_imported(tmp_path):
    write(tmp_path, "src/keys.py", 'class Keys:\n    ID = "user_id"\n\n\ndef f(d):\n    return d[Keys.ID]\n')
    write(tmp_path, "src/use.py", "from src.keys import Keys\n\n\ndef g(d):\n    return d[Keys.ID]\n")
    found_ = lines_found(tmp_path)
    assert ("src/keys.py", 2, "constant") in found_   # the definition itself
    assert ("src/keys.py", 6, "subscript") in found_
    assert ("src/use.py", 5, "subscript") in found_


def test_same_constant_name_from_an_unrelated_module_is_not_confused(tmp_path):
    write(tmp_path, "src/fields.py", 'ID = "user_id"\n')
    write(tmp_path, "src/other.py", 'ID = "order_id"\n')
    write(tmp_path, "src/use.py", "from src.other import ID\n\n\ndef f(d):\n    return d[ID]\n")
    write(tmp_path, "src/local.py", "from src.fields import ID\nID = \"sku\"\n\n\ndef f(d):\n    return d[ID]\n")
    found_ = lines_found(tmp_path)
    assert not any(f == "src/use.py" for f, _, _ in found_)              # ID here is "order_id"
    assert not any(f == "src/local.py" and n == 6 for f, n, _ in found_)  # local ID shadows the import


def test_unparseable_files_are_skipped_not_fatal(tmp_path):
    write(tmp_path, "broken.py", "def oops(:\n")
    write(tmp_path, "ok.py", "x = data['user_id']\n")
    result = locate(customer_changes(), tmp_path)
    assert result.files_scanned == 1
    assert result.skipped == ["broken.py: SyntaxError"]
    assert len(result.usages[0]) == 1


def test_virtualenv_folders_are_not_scanned(tmp_path):
    write(tmp_path, ".venv/lib/x.py", "x = data['user_id']\n")
    result = locate(customer_changes(), tmp_path)
    assert result.files_scanned == 0


def test_locate_command_exit_code(capsys):
    args = ["locate", str(SPECS / "customers_v2.3.0.yaml"), str(SPECS / "customers_v2.4.0.yaml"),
            "--repo", str(SAMPLE_REPO)]
    assert main(args) == 1  # breaking change with affected code
    assert "11 candidate(s)" in capsys.readouterr().out
