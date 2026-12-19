"""Tests for Step 5: the one-call pipeline and the local web server.

The server tests start a REAL server on a free port and talk to it over
HTTP, like the browser does. The LLM is a fake, so it's free and instant.
"""
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from apishift.pipeline import analyze
from apishift.server import App, default_choices, make_server
from apishift.verifier import MissingCredentials

from test_validator import FakeClaude

ROOT = Path(__file__).parent.parent
SPECS = ROOT / "examples" / "specs"
SAMPLE_REPO = ROOT / "examples" / "sample_repo"
OLD, NEW = SPECS / "customers_v2.3.0.yaml", SPECS / "customers_v2.4.0.yaml"


# --- the pipeline ------------------------------------------------------------------

def test_static_only_run_keeps_everything_and_skips_the_llm_steps():
    r = analyze(OLD, NEW, SAMPLE_REPO, judge=None)
    assert (r["old_version"], r["new_version"]) == ("2.3.0", "2.4.0")
    assert r["summary"]["breaking"] == 1
    [target] = r["targets"]
    assert len(target["candidates"]) == 10 and all(c["affected"] for c in target["candidates"])
    assert r["judged"] is False and r["patch"] is None and r["validation"] is None
    assert [(t["stage"], t["state"]) for t in r["trace"]] == [
        ("diff", "done"), ("locate", "done"), ("verify", "skipped"), ("patch", "skipped"), ("validate", "skipped")]


def test_llm_run_goes_all_the_way_to_validation_and_reports_progress():
    events = []
    r = analyze(OLD, NEW, SAMPLE_REPO, judge=FakeClaude(), run_tests=True,
                progress=lambda stage, state, detail: events.append((stage, state)))
    dropped = [c for c in r["targets"][0]["candidates"] if not c["affected"]]
    assert {c["file"] for c in dropped} == {"src/auth/session.py"}
    assert '+ID_FIELD = "customer_id"' in r["patch"]["diff"]
    assert r["validation"]["verdict"] == "pass"
    assert r["validation"]["tests_after"]["status"] == "passed"
    assert events[:2] == [("diff", "running"), ("diff", "done")]
    assert ("validate", "done") in events
    json.dumps(r)                                     # everything is JSON-ready


def test_changes_are_grouped_and_breaking_first():
    r = analyze(OLD, NEW, SAMPLE_REPO, judge=None)
    assert r["changes"][0]["severity"] == "breaking"
    assert r["changes"][0]["endpoints"] == ["GET /customers", "GET /customers/{customer_id}", "POST /customers"]


# --- the server ----------------------------------------------------------------------

class NoKey:
    def __init__(self, *_):
        pass

    def ask(self, *_):
        raise MissingCredentials("GEMINI_API_KEY is not set")


@pytest.fixture
def server(tmp_path):
    (tmp_path / "run1.json").write_text(json.dumps({
        "model": "gemini/x", "totals": {"baseline": {"precision": 0.6}, "llm": {"precision": 1.0}},
        "cases": [{"name": "c1", "baseline": {}, "llm": {}}]}))
    factories = {"gemini": lambda model: FakeClaude(model=model or "fake-gemini"), "claude": NoKey}
    app = App(default_choices(ROOT), lambda provider, model: factories[provider](model), tmp_path)
    srv = make_server(app, port=0)                       # port 0 = any free port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def get(url):
    with urllib.request.urlopen(url, timeout=10) as res:
        return res.status, res.read()


def post(url, data):
    req = urllib.request.Request(url, data=json.dumps(data).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            return res.status, json.loads(res.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def wait_for(base, run_id, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        run = json.loads(get(f"{base}/api/runs/{run_id}")[1])
        if run["state"] != "running":
            return run
        time.sleep(0.1)
    raise AssertionError("run did not finish")


def test_server_serves_the_ui_page(server):
    status, body = get(server + "/")
    assert status == 200 and b"Review API migration" in body and b"function esc(" in body


def test_cases_list_the_sample_repo_and_every_benchmark_case(server):
    names = [c["name"] for c in json.loads(get(server + "/api/cases")[1])]
    assert names[0] == "sample_repo"
    assert {"customers_rename", "payments_status_rename", "invoices_endpoint_changes", "users_nested_zip"} <= set(names)


def test_static_run_over_http(server):
    status, started = post(server + "/api/runs", {"case": "payments_status_rename", "provider": "none"})
    assert status == 202
    run = wait_for(server, started["id"])
    assert run["state"] == "done"
    assert run["stages"]["locate"]["state"] == "done" and run["stages"]["verify"]["state"] == "skipped"
    assert len(run["result"]["targets"][0]["candidates"]) == 12   # includes reconcile.py:7 (imported constant)


def test_llm_run_over_http_reaches_a_validated_patch(server):
    status, started = post(server + "/api/runs", {"case": "sample_repo", "provider": "gemini", "run_tests": False})
    run = wait_for(server, started["id"])
    assert run["state"] == "done", run["error"]
    assert run["result"]["model"] == "fake-gemini"
    assert run["result"]["patch"]["files"]
    assert run["result"]["validation"]["verdict"] == "attention"      # tests switched off


def test_missing_api_key_is_shown_as_a_clear_error(server):
    _, started = post(server + "/api/runs", {"case": "sample_repo", "provider": "claude"})
    run = wait_for(server, started["id"])
    assert run["state"] == "error" and "No usable API key" in run["error"]


@pytest.mark.parametrize("body, message", [
    ({"case": "../../etc", "provider": "none"}, "unknown case"),    # only named cases, never paths
    ({"case": "sample_repo", "provider": "gpt"}, "unknown provider"),
])
def test_bad_requests_are_rejected(server, body, message):
    status, data = post(server + "/api/runs", body)
    assert status == 400 and message in data["error"]


def test_unknown_paths_and_runs_give_404(server):
    for path in ("/nope", "/api/runs/doesnotexist"):
        with pytest.raises(urllib.error.HTTPError) as exc:
            get(server + path)
        assert exc.value.code == 404


def test_saved_benchmark_results_are_listed(server):
    [run] = json.loads(get(server + "/api/results")[1])
    assert run["file"] == "run1.json" and run["totals"]["llm"]["precision"] == 1.0


def test_server_only_listens_on_localhost(server):
    assert server.startswith("http://127.0.0.1:")
