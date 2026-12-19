"""Step 5: a small local web server for the APIShift UI.

    python -m apishift serve        ->  http://127.0.0.1:8765

Only Python's standard library (http.server), so there is nothing to install.

Endpoints:
  GET  /                 the UI (apishift/ui/index.html)
  GET  /api/cases        the analyses you can run (sample repo + benchmark cases)
  POST /api/runs         start an analysis in the background -> {"id": ...}
  GET  /api/runs/<id>    its progress, then its result
  GET  /api/results      saved benchmark evaluations (benchmarks/results/*.json)

Why background runs? An LLM run takes 1-2 minutes. Instead of one long
request that looks frozen, POST starts the run in a thread and returns at
once; the page then asks for progress every second ("polling") and shows
each step as it finishes.

Safety:
  * Listens on 127.0.0.1 only: other computers can't reach it.
  * The API key stays on the server (environment variable); the browser
    never sees it.
  * The browser picks a case by NAME from a fixed list, so it can't make
    the server read arbitrary folders or run arbitrary code.
"""
from __future__ import annotations

import json
import threading
import traceback
import uuid
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

from .evaluate import CaseError, find_cases
from .pipeline import STAGES, analyze
from .verifier import MissingCredentials

UI_FILE = Path(__file__).parent / "ui" / "index.html"
PROJECT_ROOT = Path(__file__).parent.parent
MAX_BODY = 10_000  # bytes; our requests are tiny


@dataclass
class Choice:
    """One analysis the UI can run."""
    name: str
    description: str
    old_spec: Path
    new_spec: Path
    repo: Path


def default_choices(root: Path = PROJECT_ROOT) -> list[Choice]:
    choices = [Choice("sample_repo", "Acme Customers API 2.3.0 -> 2.4.0 on the example repo (user_id -> customer_id)",
                      root / "examples/specs/customers_v2.3.0.yaml", root / "examples/specs/customers_v2.4.0.yaml",
                      root / "examples/sample_repo")]
    try:
        choices += [Choice(c.name, c.description, c.old_spec, c.new_spec, c.repo)
                    for c in find_cases(root / "benchmarks" / "cases")]
    except CaseError:
        pass
    return choices


class App:
    """State shared by all requests: the choices, the runs and how to build a judge."""

    def __init__(self, choices: list[Choice], judge_factory: Callable[[str, str | None], object],
                 results_dir: Path):
        self.choices = {c.name: c for c in choices}
        self.judge_factory = judge_factory   # (provider, model) -> Judge
        self.results_dir = results_dir
        self.runs: dict[str, dict] = {}
        self.lock = threading.Lock()

    # ---- runs -------------------------------------------------------------

    def start(self, body: dict) -> dict:
        choice = self.choices.get(body.get("case"))
        if choice is None:
            raise ValueError(f"unknown case {body.get('case')!r}")
        provider = body.get("provider", "none")
        if provider not in ("none", "gemini", "claude"):
            raise ValueError(f"unknown provider {provider!r}")
        run_id = uuid.uuid4().hex[:12]
        run = {"id": run_id, "case": choice.name, "provider": provider, "state": "running",
               "stages": {key: {"label": label, "state": "waiting", "detail": ""} for key, label in STAGES},
               "result": None, "error": None}
        with self.lock:
            self.runs[run_id] = run
        thread = threading.Thread(target=self._work, daemon=True,
                                  args=(run, choice, provider, body.get("model") or None,
                                        bool(body.get("run_tests"))))
        thread.start()
        return {"id": run_id}

    def _work(self, run: dict, choice: Choice, provider: str, model: str | None, run_tests: bool):
        def progress(stage, state, detail):
            with self.lock:
                run["stages"][stage].update(state=state, detail=detail)
        try:
            judge = None if provider == "none" else self.judge_factory(provider, model)
            result = analyze(choice.old_spec, choice.new_spec, choice.repo, judge, run_tests, progress)
            result["provider"] = provider
            result["model"] = getattr(judge, "model", None)
            with self.lock:
                run.update(state="done", result=result)
        except MissingCredentials as exc:
            with self.lock:
                run.update(state="error", error=f"No usable API key for {provider}: {exc}. "
                                                "Set it as an environment variable and restart the server.")
        except Exception as exc:  # show the error in the UI instead of a silent hang
            traceback.print_exc()
            with self.lock:
                run.update(state="error", error=f"{exc.__class__.__name__}: {exc}")

    def get(self, run_id: str) -> dict | None:
        with self.lock:
            run = self.runs.get(run_id)
            return json.loads(json.dumps(run)) if run else None   # a copy, safe to send

    # ---- other data ---------------------------------------------------------

    def cases(self) -> list[dict]:
        return [{"name": c.name, "description": c.description} for c in self.choices.values()]

    def results(self) -> list[dict]:
        out = []
        for path in sorted(self.results_dir.glob("*.json"), reverse=True):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            out.append({"file": path.name, "model": data.get("model"), "totals": data.get("totals"),
                        "cases": [{"name": c["name"], "baseline": c["baseline"], "llm": c.get("llm"),
                                   "patch_verdict": c.get("patch_verdict")} for c in data.get("cases", [])]})
        return out


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # keep the terminal quiet; errors still print
            pass

        def _send(self, status: int, body: bytes, content_type: str):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data):
            self._send(status, json.dumps(data).encode("utf-8"), "application/json")

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(200, UI_FILE.read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/cases":
                self._json(200, app.cases())
            elif path == "/api/results":
                self._json(200, app.results())
            elif path.startswith("/api/runs/"):
                run = app.get(path.rsplit("/", 1)[1])
                self._json(200, run) if run else self._json(404, {"error": "no such run"})
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/api/runs":
                return self._json(404, {"error": "not found"})
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return self._json(413, {"error": "request too large"})
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
                self._json(202, app.start(body if isinstance(body, dict) else {}))
            except (ValueError, json.JSONDecodeError) as exc:
                self._json(400, {"error": str(exc)})

    return Handler


def make_server(app: App, port: int = 8765) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))


def serve(judge_factory, port: int = 8765, open_browser: bool = True) -> None:
    app = App(default_choices(), judge_factory, PROJECT_ROOT / "benchmarks" / "results")
    server = make_server(app, port)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    print(f"APIShift UI running at {url}  (Ctrl+C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()
