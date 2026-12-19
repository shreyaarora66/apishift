# APIShift

**AI-powered API migration assistant.** Give it two versions of an OpenAPI spec and a Python codebase. It finds every breaking change, locates the exact lines of code it breaks, writes a patch, and checks the patch by running your tests.

## How it works

```
old spec + new spec ──► 1. Diff      deterministic OpenAPI diff, each change labelled BREAKING / risky / safe
                        2. Locate    AST static analysis finds candidate lines (high recall)
                        3. Verify    an LLM judges each candidate with evidence (high precision)
                        4. Patch     the LLM proposes search/replace edits; each must match exactly once and parse as valid Python
                        5. Validate  apply the patch to a sandbox copy, re-scan for leftovers, run tests before and after,
                                     and flag test files the patch weakened
```

The LLM never edits files directly: every step it takes is checked by deterministic code. When the model is unsure or fails, the tool keeps the line (fail-safe) instead of dropping it.

## Results (benchmark: 4 cases, 38 hand-labelled lines)

| Approach | Precision | Recall | F1 |
|---|---|---|---|
| Static locator only | 62.2% | 100% | 76.7% |
| Static + LLM verifier (Gemini 3.5 Flash) | **100%** | **100%** | **100%** |

**End to end with patches** (Gemini 3.5 Flash-Lite, free tier): **3 / 4 patches pass validation**, and all 4 cases finish in **about 15 seconds** (cases run in parallel). The 4th patch deleted the only test for an endpoint the new API removes, and the validator flagged it for human review ("patch weakened tests: assertions 1 -> 0") instead of passing it.

Both LLM runs gave the same result. Each costs about 6k input and 2k output tokens, on the free tier. The benchmark includes traps such as same-named fields from other APIs, nested keys, constants imported across modules, and class constants. Results are in `benchmarks/results/`.

## Quick start

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows  (macOS/Linux: source .venv/bin/activate)
pip install pyyaml anthropic pytest
pytest                            # 130 tests

# Web UI at http://127.0.0.1:8765
python -m apishift serve

# CLI
python -m apishift diff   examples/specs/customers_v2.3.0.yaml examples/specs/customers_v2.4.0.yaml
python -m apishift locate examples/specs/customers_v2.3.0.yaml examples/specs/customers_v2.4.0.yaml --repo examples/sample_repo
python -m apishift eval --baseline-only
python -m apishift eval --provider gemini --model gemini-3.5-flash-lite --with-patch   # ~15 s
```

The LLM steps need a key. **Gemini** (free tier) uses `GEMINI_API_KEY` with `--provider gemini`. **Claude** uses `ANTHROPIC_API_KEY`.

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
