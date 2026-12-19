# APIShift

[![tests](https://github.com/shreyaarora66/apishift/actions/workflows/tests.yml/badge.svg)](https://github.com/shreyaarora66/apishift/actions/workflows/tests.yml)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

**AI-powered API migration assistant.** When an API you depend on ships a new version, APIShift finds every breaking change, pinpoints the exact lines of your Python code that break, writes a patch, and checks the patch by running your tests in a sandbox.

![APIShift UI: pipeline progress, root cause and impact map](docs/images/ui-overview.png)

## Highlights

- **Hybrid static + LLM design.** AST analysis finds every candidate line (100% recall). An LLM then filters false alarms, which lifts precision from **62% to 100%**.
- **The LLM is never trusted blindly.** Every edit must match exactly once and parse as valid Python. Patches are re-scanned and tested in a temp copy, and a patch that **weakens tests** is flagged.
- **Measured, not guessed.** A labelled benchmark (4 cases, 38 lines, built around traps) with precision, recall, F1, and attribution of each mistake to the static step or the LLM.
- **Fail-safe.** If the model times out or is unsure, the line is kept, never silently dropped. Incomplete runs are labelled as such.
- **Provider-agnostic.** Gemini (free tier) and Claude behind one `ask()` interface, with structured JSON outputs, retries and rate-limit handling.
- **Local web UI** with live pipeline progress, an impact map, the patch diff and the validation report. Standard library only: no web framework.
- **132 tests**, CI on Linux and Windows.

## How it works

```
old spec + new spec ──► 1. Diff      deterministic OpenAPI diff, each change labelled BREAKING / risky / safe
                        2. Locate    AST static analysis finds candidate lines (high recall)
                        3. Verify    an LLM judges each candidate with evidence (high precision)
                        4. Patch     the LLM proposes search/replace edits; each must match exactly once and parse as valid Python
                        5. Validate  apply the patch to a sandbox copy, re-scan for leftovers, run tests before and after,
                                     and flag test files the patch weakened
```

## Results (benchmark: 4 cases, 38 hand-labelled lines)

| Approach | Precision | Recall | F1 |
|---|---|---|---|
| Static locator only | 62.2% | 100% | 76.7% |
| Static + LLM verifier (Gemini 3.5 Flash and 3.5 Flash-Lite) | **100%** | **100%** | **100%** |

| End to end (Gemini 3.5 Flash-Lite, free tier) | |
|---|---|
| Patches passing validation | **3 / 4** |
| Time for all 4 cases (run in parallel) | **~15 s** |
| Tokens | ~9.6k in / ~4.4k out, $0 |

The 4th patch deleted the only test for an endpoint the new API removes. The validator flagged it for human review ("patch weakened tests: assertions 1 -> 0") instead of passing it.

Results repeat exactly across runs. The benchmark's traps include same-named fields from other APIs, HTTP `resp.status`, Python's built-in `zip()`, nested keys, constants imported across modules, and class constants. Raw results are in `benchmarks/results/`.

![Patch view: per-file diffs with status](docs/images/ui-patch.png)

## Quick start

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows  (macOS/Linux: source .venv/bin/activate)
pip install -e ".[dev]"
pytest                            # 132 tests, no API key needed

# Web UI at http://127.0.0.1:8765
apishift serve

# CLI
apishift diff   examples/specs/customers_v2.3.0.yaml examples/specs/customers_v2.4.0.yaml
apishift locate examples/specs/customers_v2.3.0.yaml examples/specs/customers_v2.4.0.yaml --repo examples/sample_repo
apishift eval --baseline-only                          # static benchmark, free
apishift eval --provider gemini --with-patch           # full pipeline, ~15 s
```

The LLM steps need a key. **Gemini** (free tier, default model `gemini-3.5-flash-lite`) uses `GEMINI_API_KEY` with `--provider gemini`. **Claude** uses `ANTHROPIC_API_KEY`.

## Web UI

The UI is a local, dependency-free web app. You pick a case and an LLM, and watch each pipeline step run live: the impact map with the model's reasons, the patch diff, and the validation report. It binds to localhost only, keeps the API key on the server side, accepts only whitelisted cases, and escapes everything shown from the analysed repo.

## Project layout

| Path | What |
|---|---|
| `apishift/diff.py` | OpenAPI diff engine |
| `apishift/locator.py` | AST static locator (follows imports, module aliases and class constants) |
| `apishift/verifier.py` | LLM verifier with structured outputs (Claude) |
| `apishift/gemini.py` | Gemini provider (stdlib REST, retries, schema conversion) |
| `apishift/patcher.py`, `validator.py` | Patch generation and sandboxed validation |
| `apishift/evaluate.py` | Benchmark harness: precision / recall / F1, error attribution |
| `apishift/pipeline.py`, `server.py`, `ui/` | Web UI |
| `benchmarks/cases/` | Labelled benchmark cases (specs, repo, answer key) |
| `docs/STEPS.md` | Step-by-step build notes |

## License

MIT
