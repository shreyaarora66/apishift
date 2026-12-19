# APIShift: Build Steps

APIShift is an AI-powered API migration assistant. It compares API versions, finds the code they affect, explains breaking changes with evidence, and suggests a patch with test results.

This file records each build step in plain language: what it does, why it exists, and how to run it.

| Step | What | Status |
|---|---|---|
| 1 | API diff engine | ✅ Done |
| 2a | Code locator: find candidate code (static analysis) | ✅ Done |
| 2b | Code locator: LLM judges each candidate | ✅ Done (tested with a fake judge; real run needs credentials) |
| 3a | Patch generation: LLM proposes edits, our code checks them | ✅ Done (tested with a fake model; real run needs credentials) |
| 3b | Patch validation: apply to a copy, re-scan, run the tests | ✅ Done |
| 4a | Evaluation harness: answer keys, precision/recall, baseline vs LLM | ✅ Done |
| 4b | More benchmark cases (harder traps) | ✅ Done (4 cases, 38 labelled lines) |
| 4b+ | Locator fix found by the benchmark: follow imported and class constants | ✅ Done (recall 91.3% → 100%) |
| 4c-prep | Second provider: Google Gemini (free tier), `--provider gemini` | ✅ Done |
| 4c | Real run with an LLM (Gemini free tier), results recorded | ✅ Done: 100% precision / 100% recall, 2 runs |
| 5 | Web UI connected to the real pipeline (`apishift serve`) | ✅ Done |

---

## Step 1: API diff engine

### What it does
It compares **two versions of an API spec** (OpenAPI YAML/JSON files) and lists every change, each labelled by risk:

| Label | Meaning |
|---|---|
| 🔴 BREAKING | Old apps will fail |
| 🟡 WARNING | Old apps might misbehave |
| 🟢 SAFE | Old apps keep working |

### How to run
```
.venv\Scripts\python -m apishift diff examples\specs\customers_v2.3.0.yaml examples\specs\customers_v2.4.0.yaml
.venv\Scripts\python -m apishift diff OLD.yaml NEW.yaml --json
.venv\Scripts\python -m pytest -v
```
Exit code: `0` = no breaking changes, `1` = breaking changes found, `2` = error. A CI pipeline can use this to stop a bad release.

### Basic terms
- **Model (schema):** the shape of the data, e.g. *a Customer has `user_id` and `email`*.
- **Request:** what your app **sends** (parameters like `?limit=10`, or a body).
- **Response:** what your app **receives** (data shaped like the model).
- **Required:** the field is always there. **Optional:** the field may be missing.
- **Nullable:** the field is there but can be `null` (empty).

### Example flow
```
Model:     Customer { user_id, email }
Request:   GET /customers/123
Response:  { "user_id": "123", "email": "a@b.com" }
Your code: data["user_id"]

v2 renames user_id -> customer_id
Your code: data["user_id"]  -> crash (KeyError)

APIShift:  BREAKING: user_id removed (likely renamed to customer_id)
           evidence: /components/schemas/Customer/properties/user_id
```

### How it works
1. **Read both files** and fill in `$ref` links, so each schema is complete.
2. **Compare endpoint lists:** removed (🔴), added (🟢), or present in both.
3. **For endpoints in both, compare:**
   - parameters (`?limit=10`)
   - request body (data you send)
   - responses (data you receive)
4. **Go deep:** open nested objects and lists, one level at a time, until every field has been checked (this is recursion).

### The key idea: direction
The question is always: *"Will my old app still work without changing its code?"*

| Change | In a **response** (you read) | In a **request** (you send) |
|---|---|---|
| Field removed | 🔴 your code reads nothing | 🟡 the server ignores what you send |
| Field added | 🟢 your code ignores it | 🔴 if required (you don't send it), 🟢 if optional |
| Required → optional | 🟡 it may now be missing | (nothing) the server became more relaxed |
| Optional → required | (n/a) | 🔴 calls that skip it are rejected |
| Became nullable | 🟡 it may now be empty | (nothing) |
| Type changed | 🔴 | 🔴 (cautious for now, see limitations) |

### Parameter cases
| Case | Example | Result |
|---|---|---|
| Removed | `sort` deleted | 🟡 still works, but sorting is lost |
| Added, optional | `search` | 🟢 |
| Added, required | `region` | 🔴 old calls don't send it |
| Optional → required | `limit` | 🔴 |
| Required → optional | `X-Trace-Id` | nothing to report |
| Path label renamed | `/orders/{id}` → `/orders/{order_id}` | nothing to report: same URL |

Try it: `examples\specs\params_demo_v1.yaml` vs `params_demo_v2.yaml`.

### Extra features
- **Rename guessing:** if exactly one field disappears and one appears with the same type, it says "likely renamed". It is strict on purpose: a wrong guess is worse than none.
- **No false alarms:** renamed path placeholders and the OpenAPI 3.0 vs 3.1 ways of writing "nullable" are not reported as changes.
- **Evidence:** every finding has a JSON Pointer (e.g. `/components/schemas/Customer/properties/user_id`) to the exact place in the spec where it is defined.
- **Grouping:** one change that affects 3 endpoints is shown once.

### Why there is no AI in this step
Comparing two structured files has one correct answer. Plain code is always right, instant, free and testable. The AI is used in Step 2, where the problem gets messy (real human-written code).

### Files
| File | Job |
|---|---|
| `apishift/diff.py` | The comparison rules |
| `apishift/spec_loader.py` | Reads spec files and resolves `$ref` |
| `apishift/models.py` | The `Change` record: one finding |
| `apishift/report.py` | Groups and prints results |
| `apishift/cli.py` | The `apishift diff` command |
| `tests/test_diff.py` | 18 tests |
| `examples/specs/` | Example specs (customers, parameter demo) |

### Tests: 18, all passing
- **Endpoints (3):** removed/added; renamed path placeholder is not a change; identical specs produce no changes.
- **Responses (7):** removed/added field; rename guess only when unambiguous; type change; became optional/nullable (🟡); 3.1 nullable style is not a type change; nested fields and lists; removed success status code.
- **Requests (3):** new required vs optional field; removed request field is only 🟡; parameter rules.
- **Evidence and loading (4):** evidence points at the definition; circular `$ref` doesn't loop forever; YAML `200` vs `'200'`; a non-OpenAPI file is rejected.
- **End-to-end (1):** runs the real command on the customer example, checks the result and exit code 1.

Two kinds of test: some check that **nothing is missed** (recall), others that **there are no false alarms** (precision).

### Known limitations
- Every type change counts as 🔴, even harmless ones (e.g. number → text in a request).
- `enum` values, `oneOf`/`anyOf`, and `$ref` to other files are not checked yet.
- Evidence gives a location in the spec, not a line number.
- Not yet tested on large real-world specs.
- No automated tests yet for: parameter removed or optional added, request body changes, `allOf`, JSON input/output, exit codes 0 and 2.

### Interview one-liner
> "Step 1 is a deterministic OpenAPI diff engine that classifies every change as breaking, warning or safe based on whether data flows to or from the client, with each finding backed by a pointer to the exact spot in the spec."

---

## Step 2a: Code locator (static analysis)

### What it does
Step 1 says *"`user_id` was removed."* Step 2a answers: ***"Where in my code do I use it?"***
It scans a Python codebase and lists every **candidate** line, with file, line number, function name and the code itself.

### How to run
```
.venv\Scripts\python -m apishift locate examples\specs\customers_v2.3.0.yaml examples\specs\customers_v2.4.0.yaml --repo examples\sample_repo
```
Add `--json` for machine-readable output. Exit code `1` = breaking change with affected code found.

### Why two halves (2a + 2b)
Think of searching a house for lost keys:
- **2a = metal detector:** beeps at everything metal. Misses almost nothing (**high recall**) but has false alarms.
- **2b = the LLM:** looks at each beep and decides whether it's really the keys (**adds precision**).

Cheap code finds candidates, and the LLM judges them. This is a common pattern in real AI systems.

### What it searches for
| Step 1 change | What's affected in your code | So we search for |
|---|---|---|
| Response field changed/removed | Code that **reads** the field | The field name used as data (`user_id`) |
| Request-side change, or endpoint removed | Code that **calls** the endpoint | URLs like `f"{BASE}/customers/{id}"` |

SAFE changes are skipped, since they can't break anything.

### Why not just `grep`?
`grep "user_id"` finds text, not meaning. It can't tell `data["user_id"]` from a comment or from `user_id_cache`.
We use Python's **AST** (Abstract Syntax Tree), the structured view of code Python itself uses:
```
response["user_id"]   ->   Subscript(value=Name "response", slice=Constant "user_id")
```
So we know it's "reading the key user_id". (For other languages, Tree-sitter does the same job.)

### Patterns it recognises
| Kind | Example | Strength |
|---|---|---|
| `subscript` | `data["user_id"]` | strong |
| `dict_get` | `data.get("user_id")` | strong |
| `dict_key` | `{"user_id": "cus_123"}` | strong |
| `url` | `f"{BASE}/customers/{cid}"` | strong |
| `keyword_arg` | `Customer(user_id=...)` | medium |
| `model_field` | `class Customer: user_id: str` | medium |
| `constant` | `ID_FIELD = "user_id"` | medium |
| `attribute` | `customer.user_id` | weak (common names often belong to something else) |
| `string_literal` | `"user_id"` anywhere else | weak |

**Smart extra:** constants are followed, so `ID_FIELD = "user_id"` ... `customer[ID_FIELD]` is still found. Since Step 4b+, this also works for constants imported from other files and for class constants (`Keys.ZIP`).

### Result on the sample repo
`examples/sample_repo` is a fake codebase with planted cases. Found **11 candidates**:
- **9 real:** handlers, model, report export (hidden via `ID_FIELD`), tests
- **2 false alarms:** `src/auth/session.py`, our own login `Session.user_id`, which has nothing to do with the API. Static analysis can't tell the difference. **That's Step 2b's job.**

### Files
| File | Job |
|---|---|
| `apishift/locator.py` | Turns changes into search targets, and walks each file's AST |
| `apishift/models.py` | New `Usage` record: one candidate location |
| `apishift/report.py` | `format_locate_text` prints the results |
| `apishift/cli.py` | New `locate` command |
| `tests/test_locator.py` | 11 tests |
| `examples/sample_repo/` | Fake codebase with planted cases |

### Tests: 11 new (29 total, all passing)
- **Targets:** response change → field search; request change → endpoint search; URL matching (`/customers/{id}` doesn't match `/customers` or `/customers/{id}/invoices`).
- **Sample repo:** finds all 9 real usages; reports the 2 `session.py` false alarms; gives the correct line and code.
- **Edge cases:** comments and lookalike names (`user_id_cache`) ignored; endpoint calls found inside f-strings; a broken file is skipped instead of crashing; `.venv` folders not scanned; CLI exit code.

### Known limitations
- Python only.
- Doesn't follow data across functions (e.g. a dict passed to another file under a new name).
- Doesn't check the HTTP method of a URL (GET vs POST).
- Nested fields are searched by their last name only (`address.zip` → `zip`), which can be noisy.
- Can't tell an API field from a same-named unrelated one, which is why Step 2b exists.

### Interview one-liner
> "Step 2a uses AST-based static analysis to find every candidate usage of a changed field or endpoint, tuned for high recall; an LLM then filters the candidates for precision."

---

## Step 2b: LLM verification

### What it does
Step 2a finds every line that **might** be affected, including false alarms (like our login `Session.user_id`). Step 2b asks an LLM (Claude) to judge each candidate: ***"Does this code really use data from this API, or does it just share the name?"***

### How to run
```
# Free: print exactly what would be sent to Claude (no API call)
.venv\Scripts\python -m apishift verify examples\specs\customers_v2.3.0.yaml examples\specs\customers_v2.4.0.yaml --repo examples\sample_repo --dry-run

# Real run (needs credentials, about 3 cents with Opus 5.5)
ant auth login        # or set ANTHROPIC_API_KEY
.venv\Scripts\python -m apishift verify examples\specs\customers_v2.3.0.yaml examples\specs\customers_v2.4.0.yaml --repo examples\sample_repo
```
Options: `--model claude-haiku-5-5` (cheaper), `--json`. Exit code `2` with a help message if no credentials are found.

### How it works
1. **Group candidates by line.** `Customer(user_id=response["user_id"])` matched twice, but it's one decision. 11 matches become 10 candidates.
2. **Build one prompt per change.** For each candidate the prompt has the code around it (the whole function or class if it's short), the file's imports and its docstring. Imports are strong clues: `from src.api_client import ...` means "this uses the API".
3. **Ask Claude once**, with all candidates together. That's cheaper than one call per line, and the model can connect the dots (the handler builds `Customer(...)` from the response, so the `Customer` model is part of the API's data).
4. **Get strict JSON back** (structured outputs). For each candidate: `affected`, `confidence` (high/medium/low) and a one-sentence `reason`.
5. **Check every answer before using it** (next section).

### Safety rules (guardrails)
| Situation | What we do | Why |
|---|---|---|
| Model answers an ID we never sent | Ignore it, add a warning | Don't trust made-up data |
| Model skips a candidate, or gives an invalid value | **Keep** it as affected | Missing a real breakage is worse than a false alarm |
| Model call fails (network, refusal, cut-off) | **Keep all** candidates | Fail safe: never hide problems because of an error |
| No credentials | **Stop** with a help message | A setup problem; don't quietly pretend |
| Model declines (refusal) | The API retries on a fallback model (`fallbacks: "default"`) | More reliable |

The prompt also tells the model: *"If unsure, say affected with low confidence."* That's the same recall-first rule as Step 2a.

### Testing AI code without paying
The model sits behind a tiny `Judge` interface with one method, `ask(system, prompt, schema)`:
- **`ClaudeJudge`:** calls the real API.
- **`FakeJudge`:** returns scripted answers. Free, instant and repeatable, so all the tests use it.

The tests check **our** code: the prompt we build and how we handle every kind of answer, good or bad. A stub client also checks that the real `ClaudeJudge` sends the right request and handles refusals.

### Files
| File | Job |
|---|---|
| `apishift/verifier.py` | Prompt building, judges, answer validation |
| `apishift/report.py` | `format_verify_text` prints verdicts |
| `apishift/cli.py` | New `verify` command (`--dry-run`, `--model`, `--json`) |
| `tests/test_verifier.py` | 12 tests |

### Tests: 12 new (41 total, all passing)
- **Prompt:** same-line matches grouped; the prompt contains the change, the evidence, imports, the marked line and the surrounding code; a dry run builds prompts without judging.
- **Answers:** unrelated candidates filtered; a missing verdict is kept; unknown IDs and bad values are not trusted; a judge failure keeps everything.
- **Real judge (stubbed):** sends a structured-output request with fallbacks and counts tokens and cost; rejects refusal and cut-off answers; missing credentials stop with a help message.
- **CLI:** the dry run prints the prompt for free.

### Known limitations
- **Not yet run against the real model.** The tests prove our code works, not that Claude judges well. Measuring that is Step 4 (evaluation).
- Context is limited to the candidate's function or class plus imports. The model doesn't see how data flows across files beyond the other candidates.
- One request per change: a huge codebase with hundreds of candidates would need splitting into batches.
- The cost estimate is approximate (it uses list prices).

### Interview one-liner
> "Step 2b sends all candidates for a change to Claude in one structured-output request with code context, validates every verdict, and fails safe: anything missing or failed is kept, because hiding a real breakage is worse than a false alarm. It's behind a Judge interface, so tests run with a fake model at zero cost."

---

## Step 3a: Patch generation

### What it does
Steps 1 and 2 tell you **what broke and where**. Step 3a proposes **the fix**: Claude writes the code edits, our code checks every one of them, and the result is a normal `.patch` file for a developer to review.

**Your repo is never modified.** Edits are applied to copies of the files in memory. You decide whether to apply the patch.

### How to run
```
# Free: print exactly what would be sent to Claude (no API call)
.venv\Scripts\python -m apishift patch examples\specs\customers_v2.3.0.yaml examples\specs\customers_v2.4.0.yaml --repo examples\sample_repo --dry-run

# Real run (needs credentials): verify (Step 2b) + patch, then save it
.venv\Scripts\python -m apishift patch examples\specs\customers_v2.3.0.yaml examples\specs\customers_v2.4.0.yaml --repo examples\sample_repo --out fix.patch

# Review fix.patch, then apply it yourself
git apply fix.patch
```
Options: `--model`, `--json`, `--out FILE`. Exit code `0` = clean patch, `1` = needs manual work (a file was rejected, or there were warnings), `2` = error.

Note: the dry run skips Step 2b, so the false alarm (`src/auth/session.py`) shows up in the prompt. A real run filters it out first.

### The key idea: search/replace, not a diff
We could ask the model for a ready-made diff, but LLMs often get diff line numbers and `@@` headers wrong. So the model answers with **search/replace edits**:

```json
{"file": "src/reports/export.py",
 "edits": [{"old": "ID_FIELD = \"user_id\"",
            "new": "ID_FIELD = \"customer_id\"",
            "why": "The API renamed user_id to customer_id"}]}
```

Our code checks that the `old` text exists, applies the edit, and then builds the diff itself with Python's `difflib`. **The model decides what to change; plain code does the precise part.**

### How it works
1. **Collect the affected lines.** Only lines Step 2b marked "affected", so false alarms never get edited.
2. **Build one prompt for the whole migration.** It contains the API changes (with spec evidence), each affected file **in full**, and the exact flagged lines. Files go together because they must change together: if the model renames `Customer.user_id`, the code that builds `Customer(...)` must change too.
3. **Ask Claude once**, with structured outputs (strict JSON, as in Step 2b).
4. **Check every edit** (next section), apply the good ones in memory, and build the diff.

### Safety rules (guardrails)
| Situation | What we do | Why |
|---|---|---|
| Edit to a file we didn't send (e.g. `../outside.py`) | Ignore it, add a warning | The model may only touch the files it was shown |
| `old` text not found | **Reject the file** | The model "remembered" code that isn't there |
| `old` text appears 2+ times | **Reject the file** | We'd be guessing which one to change |
| Patched file isn't valid Python | **Reject the file** | Never hand over code that can't even load |
| Model skips a file | Leave it unchanged, warn: "review by hand" | Silence isn't the same as "no change needed" |
| Model call fails | No patch, warning explains why | Fail loudly, not quietly |
| Prompt too big (over 200k characters) | Don't send it, warn | Avoid a huge, costly request |

**Why reject the whole file, not just the bad edit?** Half a patch is worse than none, because it *looks* finished. If one edit in a file is wrong, a human fixes that whole file.

### Example
For the sample repo, a good answer:
- `src/handlers/customer.py`: `response["user_id"]` → `response["customer_id"]` (2 edits)
- `src/reports/export.py`: `ID_FIELD = "user_id"` → `"customer_id"` (the hidden case from Step 2a)
- `tests/test_customer_api.py`: the fixture and assertion use the new field
- `src/models/customer.py`: **no change**. The model can keep the internal field name `user_id`, because the fix happens where API data is read (the "boundary").

That last point is a real design choice: **fix at the boundary** (smallest change) vs **rename everywhere** (more consistent, bigger diff). The prompt asks for the smallest correct change.

### Files
| File | Job |
|---|---|
| `apishift/patcher.py` | Prompt, edit checking, applying in memory, diff |
| `apishift/report.py` | `format_patch_text` prints what changed and what was rejected |
| `apishift/cli.py` | New `patch` command (`--dry-run`, `--model`, `--out`, `--json`) |
| `tests/test_patcher.py` | 12 tests |

It reuses Step 2b's `Judge` interface, so the same `ClaudeJudge` (real) and `FakeJudge` (tests) work here. A real run uses one client for both calls, so the printed cost is the total.

### Tests: 12 new (53 total, all passing)
- **Prompt:** contains the changes, whole files and flagged lines; the filtered-out false alarm is not included; a dry run builds the prompt without asking.
- **Good answer:** becomes a correct unified diff; edits apply in order; **the repo's files are byte-for-byte unchanged afterwards**.
- **Bad answers:** invented text, ambiguous text and broken syntax each reject the whole file (even its good edits); edits to files not sent (including `../outside.py`) are ignored; a failed call gives no patch plus a warning; a skipped file is flagged for review.
- **CLI:** the dry run prints the prompt for free.

### Known limitations
- **Not yet run against the real model.** The tests prove our checks work, not that Claude writes good fixes. Step 4 measures that.
- "Valid Python" only means it parses. It doesn't prove the code is *correct*. That's Step 3b (re-scan + run the tests).
- Whole files go in the prompt: fine for small files, costly for huge ones (hence the size limit).
- Only Python files.

### Interview one-liner
> "Step 3a has the LLM return search/replace edits instead of a raw diff, because exact text can be verified and line numbers can't. Every edit must match exactly once and the result must parse, otherwise the whole file is rejected. Edits go to in-memory copies, and the output is a reviewable patch, so a human always approves the change."

---

## Step 3b: Patch validation

### What it does
Step 3a checks that the patch **parses**. But "it parses" isn't "it works". Step 3b applies the patch to a **temporary copy** of the repo and collects evidence:

1. **Re-scan:** does any code still read the old field?
2. **Tests:** do the repo's own tests pass before **and** after the patch?
3. **Test edits:** did the patch change the tests, and did it **weaken** them?

Then it gives one verdict: ✅ **READY FOR REVIEW**, ⚠️ **NEEDS ATTENTION** or ❌ **FAILED**.

### How to run
It runs automatically as part of `patch` (after the patch is generated):
```
.venv\Scripts\python -m apishift patch examples\specs\customers_v2.3.0.yaml examples\specs\customers_v2.4.0.yaml --repo examples\sample_repo --out fix.patch
```
Options:
- `--no-tests`: skip the test run (the re-scan still runs; the verdict becomes "needs attention")
- `--test-cmd "python -m pytest tests/unit -q"`: use your own test command (default: `python -m pytest -q`)

Exit code: `0` only if the verdict is READY FOR REVIEW, otherwise `1`. So a CI pipeline can block a bad patch.

### Check 1: re-scan
We run the **Step 2a locator again**, this time on the patched copy. What's left is split into two groups:

| Leftover | Example | Meaning | Verdict |
|---|---|---|---|
| **Field name used as data** (a string key) | `data["user_id"]`, `.get("user_id")`, `{"user_id": ...}`, `ID_FIELD = "user_id"` | This code still reads a field the API no longer sends | ❌ FAIL |
| **Plain Python name** | `Customer.user_id`, `Customer(user_id=...)`, `self.user_id` | Fine if internal: "fix at the boundary" keeps internal names | Listed for review, not a failure |

Matches that Step 2b judged unrelated (the login `Session.user_id`) are skipped. They're matched by file and code text, **not line number**, because a patch can shift lines.

**Example.** If the model only patches `handlers/customer.py` and forgets the others, the re-scan catches it:
```
STILL USES OLD FIELD  src/reports/export.py:1      constant   ID_FIELD = "user_id"
STILL USES OLD FIELD  tests/test_customer_api.py:2 dict_key   body = {"user_id": ...}
```

### Check 2: tests before and after
We run the tests **twice** in the copy: before the patch (the baseline) and after it.

| Before | After | Verdict | Why |
|---|---|---|---|
| passed | passed | ✅ | The patch broke nothing |
| passed | **failed** | ❌ | **The patch broke something.** This is the case we're looking for |
| failed | failed | ⚠️ | Already broken; we can't judge the patch, so we don't blame it |
| no tests | no tests | ⚠️ | Only the re-scan checked the patch |

**Why the baseline matters:** without it, a test that was already failing would make every patch look bad. Comparing before and after is the same idea as checking a CI result against the main branch.

Other safety details:
- The copy leaves out `.git`, `.venv`, `node_modules` and caches (big and not needed), and is deleted afterwards.
- Each test run has a **5-minute timeout**, so a hanging test can't freeze the tool.
- Your real repo is **never touched**. A test checks this byte for byte.

### Check 3: did the patch edit (or weaken) the tests?
**The risk:** the patch is written by an LLM, and it's allowed to edit test files (the test data has to match the new API shape). So a bad patch could **"pass" the tests by changing the tests**, for example by deleting the assertion that fails.

**Example of cheating:**
```diff
-    assert body["user_id"] == "cus_123"
+    pass
```
The tests now pass, but only because the check is gone.

**What we do:**
- **Every test file the patch changes is listed** for the reviewer. pytest's conventions decide what counts as a test file: `test_*.py`, `*_test.py`, `conftest.py`, or anything in a `tests/` folder.
- We **count the checks** before and after, using the AST: `assert` statements (plus `pytest.raises`) and test functions (`def test_...`).
- If either count **goes down**, the patch has **weakened** the tests, and the verdict becomes ⚠️ **NEEDS ATTENTION**.

| Patch changes a test file by... | Result |
|---|---|
| Updating test data (`"user_id"` → `"customer_id"`) | Listed as `ok`; the verdict isn't affected |
| Deleting an `assert` | `WEAKENED` → ⚠️ needs attention |
| Deleting or renaming a test function | `WEAKENED` → ⚠️ needs attention |

**Why "attention" and not "fail"?** Sometimes deleting a check is correct (the API really removed a feature). That needs a human decision, not an automatic rejection.

**Interview point:** this is "guarding against the AI gaming its own checks". Any metric an AI is optimised against (here: "tests pass") can be gamed, so we also check *how* it was achieved.

⚠️ **Running tests means running the repo's code.** That's the point (it's your own test suite), but only validate repos you trust.

### Sample output
```
Validation: READY FOR REVIEW

Re-scan of the patched code:
  ok: no code reads the old field as data any more
  names kept (fine if internal, e.g. a model field; check them):
    src/handlers/customer.py:8       keyword_arg  return Customer(user_id=response["customer_id"], ...)
    src/models/customer.py:6         model_field  user_id: str
    src/models/customer.py:10        attribute    return f"{self.user_id} <{self.email}>"

Test files changed by the patch (review these carefully: a patch could pass by editing tests):
  ok       tests/test_customer_api.py  assertions 1 -> 1, test functions 1 -> 1

Tests (run in a temporary copy):
  before patch: passed    1 passed in 0.02s
  after patch:  passed    1 passed in 0.02s
```

And for the cheating patch above:
```
Validation: NEEDS ATTENTION
  - the patch weakened tests/test_customer_api.py: assertions 1 -> 0, test functions 1 -> 1
...
Tests (run in a temporary copy):
  before patch: passed    1 passed
  after patch:  passed    1 passed      <- the tests pass, but only because the check was deleted
```

### Files
| File | Job |
|---|---|
| `apishift/validator.py` | Temp copy, re-scan, running the tests, test-edit check, verdict |
| `apishift/report.py` | `format_validation_text` prints the result |
| `apishift/cli.py` | `patch` now validates; `--no-tests`, `--test-cmd` |
| `tests/test_validator.py` | 19 tests |

### Tests: 19 new (72 total, all passing)
- **Re-scan:** a good patch passes; internal names are listed but don't fail; an incomplete patch fails and names **exactly** the 4 lines it missed; unrelated code (login) is ignored; the real repo is byte-for-byte unchanged.
- **Tests before/after:** tiny repos made just for the test: passed → failed **fails**; already failing is **not blamed** on the patch; no tests or skipped tests need attention; a hanging test times out.
- **Test edits:** test files are recognised correctly (6 cases); updating test data is listed but still passes; deleting an assertion gives "attention" **even though the tests pass**; deleting a test function gives "attention".
- **Whole pipeline:** the `patch` command runs diff → locate → verify → patch → validate end to end with a fake Claude, writes `fix.patch` and reports READY FOR REVIEW.

The suite now takes about 20 seconds instead of 1, because these tests really start pytest in a copy.

### Known limitations
- **Tests are only as good as the repo's tests.** The sample repo's single test checks a hard-coded dictionary, so it passes either way. Real projects with real tests get much more out of this.
- The re-scan only finds what Step 2a can find (same patterns, Python only).
- Tests run with the same Python that runs APIShift. If the repo needs its own environment, use `--test-cmd` to point at it.
- It validates a patch made in the same run. Validating an existing `.patch` file isn't supported yet.

### Interview one-liner
> "Step 3b applies the patch to a throwaway copy and checks it three ways: a deterministic re-scan to prove no code still reads the removed field; the repo's tests run before and after, so we only blame the patch for tests it actually broke; and a check that the patch didn't pass by weakening the tests (fewer assertions or test functions). The result is one verdict, ready, attention or failed, and the exit code can gate CI. The real repo is never touched."

---

## Step 4a: Evaluation harness

### What it does
The tests (Steps 1 to 3) prove **our code** works, but they use a fake Claude that gives scripted answers. They can't tell us whether **real Claude** is any good. Step 4a measures that: it runs the pipeline on **benchmark cases** whose right answers we already know, and scores the results.

Think of it as an **exam with an answer sheet**: the tool takes the exam, and we mark it.

### How to run
```
# Free: score static analysis alone (no LLM)
.venv\Scripts\python -m apishift eval --baseline-only

# Real (needs an API key): static vs static + LLM
.venv\Scripts\python -m apishift eval --out benchmarks\results\run1.json

# Also generate and validate a patch for each case (costs more)
.venv\Scripts\python -m apishift eval --with-patch
```

### The answer key (a benchmark case)
Each case is a folder in `benchmarks/cases/` with a `case.yaml`:
```yaml
name: customers_rename
old_spec: ../../../examples/specs/customers_v2.3.0.yaml
new_spec: ../../../examples/specs/customers_v2.4.0.yaml
repo: ../../../examples/sample_repo
affected:                        # a perfect tool flags these
  - src/handlers/customer.py:8
  - src/reports/export.py:5      # the hidden use via ID_FIELD
  ...
unrelated:                       # a perfect tool does NOT flag these
  - src/auth/session.py:7        # our own login system
  - src/auth/session.py:12
```
If the tool finds a line that's in **neither** list, the evaluation warns "answer key is incomplete" and leaves that line out of the scores, instead of guessing.

### The four outcomes
Every line ends up in one box:

| | Really affected | Really unrelated |
|---|---|---|
| **Flagged** | ✅ **TP** (true positive) | ❌ **FP** (false alarm) |
| **Not flagged** | ❌ **FN** (missed!) | ✅ **TN** (true negative) |

### The three numbers
| Metric | Formula | Question it answers | Low means |
|---|---|---|---|
| **Precision** | TP / (TP + FP) | Of what we flagged, how much was right? | Lots of false alarms (annoying) |
| **Recall** | TP / (TP + FN) | Of what's really affected, how much did we find? | Missed breakages (**dangerous**) |
| **F1** | 2·P·R / (P + R) | One number balancing both | Either one is bad |

**Example:** the tool flags 10 lines, 8 really affected and 2 false alarms, and there are 8 affected lines in total:
- precision = 8 / 10 = **80%**
- recall = 8 / 8 = **100%**

For APIShift, **recall matters most**: a missed breakage crashes in production, while a false alarm just wastes a minute of review.

### Baseline vs LLM
We always score **two systems** on the same cases:
- **static only (Step 2a):** keep everything the locator finds.
- **static + LLM (2a + 2b):** let Claude filter the candidates.

**The difference between them is what the LLM is worth.** A number without a baseline means little: "95% precision" sounds great, unless static analysis alone already gets 95%.

### Who missed it?
Every missed line (FN) is labelled with **who** missed it, because the fixes are different:

| Label | Meaning | Fix |
|---|---|---|
| `MISSED, never found (2a)` | The static search never found the line | Teach the locator a new pattern |
| `MISSED, filtered by LLM` | Found, but Claude wrongly threw it out | Improve the prompt, or use a better model |

### Result so far (baseline, free)
```
Finding affected code       precision   recall      F1    TP  FP  FN  TN
  static only (Step 2a)        80.0%   100.0%   88.9%     8   2   0   0

Mistakes:
  customers_rename: false alarm kept (static)      src/auth/session.py:7
  customers_rename: false alarm kept (static)      src/auth/session.py:12
```
Static analysis finds **everything** (100% recall), but 2 of its 10 flags are false alarms. **The question for the real run (4c):** can Claude push precision to 100% **without** dropping recall?

### Files
| File | Job |
|---|---|
| `apishift/evaluate.py` | Loads cases, runs the pipeline, scores it |
| `apishift/report.py` | `format_eval_text` prints the table |
| `apishift/cli.py` | New `eval` command (`--baseline-only`, `--with-patch`, `--out`, `--json`) |
| `benchmarks/cases/customers_rename/case.yaml` | The first answer key |
| `tests/test_evaluate.py` | 15 tests |

### Tests: 15 new (87 total, all passing)
They check that the **scoring math** is right. Fake judges make known mistakes, and each test checks the mistake lands in the right box:
- **Loading:** a valid case loads; a line in both lists, a bad `file:line` format, a missing path and an empty folder are all rejected.
- **Scoring:** the baseline gives 8/2/0/0 (80% / 100%); a perfect judge gives 100%; filtering a real line costs recall and is blamed on the LLM; keeping a false alarm costs precision; a line the locator never finds is blamed on the locator; an incomplete answer key warns instead of scoring; precision is "n/a" when nothing is flagged; `--with-patch` records the Step 3b verdict.
- **CLI:** the baseline run is free and prints the table; an LLM run saves JSON; missing credentials point to `--baseline-only`.

### Known limitations
- **One case is far too few.** 10 lines can't give reliable numbers. That's Step 4b.
- **The cases are written by us,** so the tool may do better on them than on real code. Real open-source migrations would be a stronger test.
- **LLMs aren't perfectly repeatable:** the same run can give slightly different answers. A serious evaluation runs each case several times and reports the average.
- Patch quality is only scored as "did it pass validation", which is only as good as each repo's tests.

### Interview one-liner
> "I evaluate against hand-labelled answer keys and always compare to a no-LLM baseline, so the number shows what the LLM actually adds. Static analysis alone gets 100% recall but 80% precision; the LLM's job is to raise precision without losing recall. Every miss is attributed to the locator or the LLM, so I know which part to fix."

---

## Step 4b: More benchmark cases

### What it does
One case (10 lines) is far too few to trust a number. Step 4b adds **3 new cases with deliberately hard traps**, so the benchmark now has **4 cases and 38 labelled lines** (23 affected, 15 unrelated).

**Rule for a good benchmark:** it must include cases the tool **gets wrong**. A benchmark your tool passes easily proves nothing.

### The cases
| Case | API change | What makes it hard |
|---|---|---|
| `customers_rename` | `user_id` → `customer_id` | A constant `ID_FIELD`; an unrelated login `Session.user_id` |
| `payments_status_rename` | `status` → `state` | `status` is everywhere: HTTP `resp.status`, our job queue `job["status"]`, our health check `{"status": "ok"}`, our `Order.status` model. Plus a constant **imported from another file** |
| `invoices_endpoint_changes` | `currency` becomes required; `DELETE /invoices/{id}` removed | A `GET` to the same URL as the removed `DELETE`; **our own** portal routes with the same paths; a call that **already** sends `currency` (so it isn't broken) |
| `users_nested_zip` | nested `address.zip` → `address.postal_code` | `ARCHIVE_FORMAT = "zip"` (a file format); Python's built-in `zip()`; a **class** constant `Keys.ZIP` |

Each case is self-contained: `benchmarks/cases/<name>/` holds `case.yaml` (the answer key), `specs/` (old and new API) and `repo/` (a small fake codebase with its own test).

**How the answer keys were written:** the truth for each line comes from **reading the code**, not from what the tool found. Lines the tool misses are in the key too, which is how misses get counted.

### Baseline result (free)
```
APIShift evaluation: 4 case(s)   baseline only (no LLM, free)
answer keys: 23 affected line(s), 15 unrelated line(s)

Finding affected code       precision   recall      F1    TP  FP  FN  TN
  static only (Step 2a)        60.0%    91.3%   72.4%    21  14   2   1

Per case:
  customers_rename            static P 80.0% R 100.0%
  invoices_endpoint_changes   static P 42.9% R 100.0%
  payments_status_rename      static P 36.4% R 80.0%
  users_nested_zip            static P 85.7% R 85.7%
```
The numbers went **down** from the single case (80% / 100%). That's expected and good: the old case was too easy.

### What we learned (before using any AI)
1. **Precision is low (60%) because common names are noisy.** In `payments_status_rename`, 7 of 11 matches are traps, and some are **"strong"** matches (`job["status"]`). Static analysis can't tell them apart; this is exactly the LLM's job.
2. **The locator has 2 real blind spots**, and both are counted as `MISSED, never found (2a)`:
   - `p[STATUS]` where `STATUS` is **imported from another file**
   - `addr[Keys.ZIP]`, a **class** constant
3. **The LLM can't fix those misses.** It only judges lines the locator found. So on this benchmark, **the LLM's recall can never go above 91.3%**. One test checks exactly this: even a *perfect* fake judge gets 21 TP, 0 FP, 2 FN.
4. **AST beats grep:** the built-in `zip(names, values)` is correctly **not** flagged (it's in the key as unrelated and counts as a TN). A plain text search would have flagged it.

So the evaluation already says what to improve next: **teach the locator to follow imported and class constants**. That fixes recall; the LLM handles precision.

### Tests: 3 new (90 total, all passing)
- **Every answer key is complete:** each line the locator finds is labelled (no "unlabelled" lines).
- **The baseline numbers are pinned** (21 / 14 / 2 / 1, and the 2 misses by name). If the locator or a key changes, this test fails and someone has to look at why.
- **A perfect judge is capped by the locator:** 100% precision but 91.3% recall.

Earlier tests that scored "the benchmark" now explicitly score `customers_rename`, so adding cases doesn't break them.

### Known limitations
- Still small (38 lines), and **written by us**, so the cases may be easier than real code. Real open-source migrations would be the next level.
- Lines are scored once even if two changes hit the same line (it hasn't happened yet).
- Python only.

### Interview one-liner
> "I built a 4-case benchmark with deliberate traps. The free static baseline gets 60% precision and 91% recall, and the evaluation shows exactly why: common field names cause false alarms, which is the LLM's job, while imported and class constants are locator blind spots that no LLM can fix, because it only sees what the locator finds."

---

## Step 4b+: Fixing the locator's blind spots

### Why
Step 4b's evaluation showed **2 lines the locator never found**:
```
payments_status_rename: MISSED, never found (2a)  src/payments/reconcile.py:7    p[STATUS]
users_nested_zip:       MISSED, never found (2a)  src/users/shipping.py:11       addr[Keys.ZIP]
```
Both are **constants the locator couldn't follow**:
- `STATUS` was defined in **another file** (`fields.py`) and imported.
- `Keys.ZIP` was a **class** constant.

The LLM can't fix this: it only judges lines the locator found. So recall was capped at 91.3%. **This is the "measure → find the weakness → fix → measure again" loop.**

### What changed
The locator now works in **two passes** over the repo:

1. **Pass 1:** read every file and record the constants it **defines**:
   - module level: `STATUS = "status"`
   - class level: `class Keys: ZIP = "zip"`
2. **Pass 2:** search each file. When a name is used as a key, look it up through the file's **imports**:

| Code | Now resolved to |
|---|---|
| `from src.payments.fields import STATUS` → `p[STATUS]` | `"status"` |
| `from src.payments.fields import STATUS as S` → `p[S]` | `"status"` |
| `from .fields import STATUS` (relative import) | `"status"` |
| `from src.payments import fields` → `p[fields.STATUS]` | `"status"` |
| `import src.payments.fields as f` → `p[f.STATUS]` | `"status"` |
| `class Keys: ZIP = "zip"` → `addr[Keys.ZIP]` (same file or imported) | `"zip"` |

The class-level definition itself (`ZIP = "zip"`) is now reported as a `constant` (medium) instead of a weak `string_literal`.

**Avoiding new false alarms:** a name only resolves to the module it was actually imported from. If `use.py` imports `ID` from `other.py` (where `ID = "order_id"`), it is **not** confused with `fields.py`'s `ID = "user_id"`. And a file's own definition wins over an import, like in Python.

### Result
| | Precision | Recall | F1 | TP | FP | FN |
|---|---|---|---|---|---|---|
| Before | 60.0% | 91.3% | 72.4% | 21 | 14 | 2 |
| **After** | **62.2%** | **100.0%** | **76.7%** | **23** | **14** | **0** |

- **Recall: 100%.** Every affected line in the benchmark is found.
- **No new false alarms** (FP is still 14).
- The LLM's ceiling is now 100% too: a perfect judge would score 100% / 100%.

The remaining weakness is **precision (62%)**: 14 false alarms from common names (`status`, `zip`, our own routes). That's the job the LLM is there for, and Step 4c will measure how well it does it.

### Tests: 4 new (94 total, all passing)
- A constant imported from another file is followed, including `import ... as`.
- Relative imports (`from .fields import ID`) and module aliases (`fields.ID`, `import pkg.fields as flds`) are followed.
- Class constants are followed, in the same file and when the class is imported.
- **No over-matching:** the same constant name from an unrelated module isn't confused, and a local definition shadows an import.

The 3 benchmark guard tests failed after the change, **as designed**: the numbers moved, so I checked why (the 2 lines were now found, and nothing else changed) and then updated the expected numbers. The old numbers are kept in a comment.

### Known limitations
- Only `NAME = "text"` constants. Values built at runtime (`"sta" + "tus"`), dicts of keys and constants passed as function arguments still aren't followed.
- Only top-level imports (not imports inside functions).
- Star imports (`from x import *`) aren't resolved.

### Interview one-liner
> "The benchmark showed the static locator missed two lines, both constants defined elsewhere. I made the locator two-pass, indexing every module's constants first and then resolving imports, which took recall from 91% to 100% with zero new false alarms. That's the loop I follow: measure, find the weakness, fix it, measure again."

---

## Step 4c-prep: A free model provider (Google Gemini)

### Why
The real evaluation run (Step 4c) needs a real LLM. Claude's API is paid, and this project has to run for **free**. Google's Gemini API has a **free tier with no credit card**, so APIShift now supports it as a second provider.

### How to run
```
# 1. Get a free key: https://aistudio.google.com -> "Get API key" (no card needed)
# 2. Save it (then open a NEW terminal / restart VS Code):
setx GEMINI_API_KEY "your-key"

# 3. Use it with any LLM command:
.venv\Scripts\python -m apishift eval   --provider gemini
.venv\Scripts\python -m apishift verify OLD NEW --repo REPO --provider gemini
.venv\Scripts\python -m apishift patch  OLD NEW --repo REPO --provider gemini --out fix.patch
```
`--model` picks a different Gemini model (default `gemini-3.5-flash`; `gemini-2.5-flash` was retired for new users). Without a key, the command stops and explains how to get one.

⚠️ On the free tier, Google may use requests to improve its models. That's fine for our fake benchmark repos, but **don't send private company code** through a free tier.

### The key idea: the `Judge` interface paid off
In Step 2b we put the LLM behind a one-method interface: `ask(system, prompt, schema) -> dict`. Adding Gemini was **one new class**, `GeminiJudge`, plus a `--provider` option. The diff engine, locator, verifier, patcher, validator and evaluation didn't change at all.

This is called being **model-agnostic**: you can switch providers (for cost, quality, privacy or availability) without touching the pipeline. It also means the evaluation can **compare models** on the same benchmark.

### How `GeminiJudge` works
| Topic | What it does | Why |
|---|---|---|
| HTTP | Plain REST with Python's built-in `urllib` | No extra package to install |
| API key | Read from `GEMINI_API_KEY`, sent in a **header** (`x-goog-api-key`) | Keys in URLs end up in logs |
| Structured output | Gemini's `responseSchema` | Same strict-JSON idea as Claude's structured outputs |
| Schema conversion | Removes `additionalProperties`, upper-cases types (`"object"` → `"OBJECT"`) | Gemini accepts only a subset of JSON Schema |
| `temperature: 0` | The least random setting | Evaluation runs should be as repeatable as possible |
| Rate limits (HTTP 429/503) | Waits (using the server's `retryDelay` hint if given) and retries up to 3 times | The free tier allows only a few requests per minute |
| Missing or rejected key | `MissingCredentials` → the CLI stops with help | A setup problem; don't quietly keep everything |
| Cut off, blocked, empty answer | `JudgeError` → the pipeline's fail-safe kicks in | Same guardrails as Claude |
| "Thinking" parts in the reply | Ignored; only the answer text is parsed | Some Gemini models return their reasoning separately |

**Our validation still checks every answer** (Steps 2b and 3a). Even if Gemini ignored the schema, a bad answer couldn't do harm.

### Files
| File | Job |
|---|---|
| `apishift/gemini.py` | `GeminiJudge` and the schema conversion |
| `apishift/cli.py` | `--provider {claude,gemini}` on `verify`, `patch` and `eval`; one `_make_judge()` builds the client |
| `tests/test_gemini.py` | 17 tests |

### Tests: 17 new (111 total, all passing)
A **fake transport** plays Google's server, so there's no network and no key:
- **Request:** schema converted correctly; system prompt, schema and `temperature: 0` sent; key in a header.
- **Reply:** JSON parsed and tokens counted; "thinking" parts ignored; 429 → waits and retries (using the server's hint); a rate limit that never clears gives a clear error; cut-off, safety stop, blocked prompt, empty answer, unknown model and server error each raise `JudgeError`.
- **Key:** missing or rejected → `MissingCredentials`; read from the environment.
- **Pipeline:** `GeminiJudge` drops into `verify()` unchanged and filters the false alarm.
- **CLI:** without a key it explains how to get a free one; `eval --provider gemini` reports `gemini/<model>`.

### Known limitations
- **Not yet run against the real Gemini API.** The default model name may need updating; Google renames models over time.
- No cost estimate (free tier).
- Free-tier rate limits make large runs slow.

### Interview one-liner
> "The LLM sits behind a one-method Judge interface, so adding Google Gemini as a free second provider was one class: REST with structured output, temperature 0 for reproducible evals, retries for free-tier rate limits, and the same validation on every answer. The pipeline is model-agnostic, and the eval can compare providers on the same benchmark."

---

## Step 4c: The real run (Gemini 3.5 Flash, free tier)

### What we did
We ran the whole benchmark (4 cases, 38 labelled lines) with a **real LLM** for the first time:
```
.venv\Scripts\python -m apishift eval --provider gemini --out benchmarks\results\2026-12-20_gemini-3.5-flash.json
```
Cost: **$0** (free tier). About 6,000 input and 2,000 output tokens per run.

### The result
```
Finding affected code       precision   recall      F1    TP  FP  FN  TN
  static only (Step 2a)        62.2%   100.0%   76.7%    23  14   0   1
  static + LLM (2a + 2b)      100.0%   100.0%  100.0%    23   0   0  15

Per case:
  customers_rename            static P 80.0% R 100.0%  |  LLM P 100.0% R 100.0%
  invoices_endpoint_changes   static P 42.9% R 100.0%  |  LLM P 100.0% R 100.0%
  payments_status_rename      static P 41.7% R 100.0%  |  LLM P 100.0% R 100.0%
  users_nested_zip            static P 87.5% R 100.0%  |  LLM P 100.0% R 100.0%

Mistakes: none
```
- **The LLM removed all 14 false alarms** (precision 62.2% → 100%): the login `Session.user_id`, HTTP `resp.status`, our own job queue and health check, our `Order` model, our own web routes, the GET that shares a URL with the removed DELETE, the call that already sends `currency`, and `ARCHIVE_FORMAT = "zip"`.
- **It kept all 23 real lines** (recall stayed at 100%), including the hidden ones: `p[STATUS]` via an import, `addr[Keys.ZIP]` and `customer[ID_FIELD]`.
- **Repeated twice, with the same result both times** (`..._gemini-3.5-flash.json` and `..._run2.json` in `benchmarks/results/`). LLMs aren't perfectly repeatable, so one run alone could have been luck.

### Things that went wrong along the way (and what they taught us)
| What happened | What it showed | What I changed |
|---|---|---|
| Run 1: `gemini-2.5-flash` was **retired** for new users, so every call failed | **The fail-safe worked**: all candidates were kept, nothing was hidden, and the warnings said why. But the scores just equalled the baseline | Default model is now `gemini-3.5-flash`; the run was thrown away |
| Run 2: one request **timed out** (120 s), so that case's lines were kept by the fail-safe | The report said "false alarm kept (LLM)", which **blamed the LLM for lines it never judged** | Timeouts are now retried (wait 5 s, up to 3 more tries; 300 s per request). The report now marks fail-safe keeps separately and prints `!! INCOMPLETE` when any line wasn't judged |
| Run 3 and run 4 | Clean: no warnings | Those are the reported results |

**Lesson:** an evaluation must show **why** a number is what it is. A score that silently includes failed calls looks like a real result, but isn't.

### Honest caveats (say these in interviews)
- **The benchmark is small (38 lines) and written by us.** 100% here doesn't mean 100% on real code. Real open-source migrations would be the next test.
- **Two runs** show it's stable, but more runs would make it a stronger claim.
- **Free-tier speed:** about 1 to 2 minutes per case, because free requests can be slow.
- On the free tier Google may use the requests, so use it only on non-private code like our benchmark.

### Files
| File | What |
|---|---|
| `benchmarks/results/2026-12-20_gemini-3.5-flash.json` | Run 1 (clean) |
| `benchmarks/results/2026-12-20_gemini-3.5-flash_run2.json` | Run 2 (clean, same scores) |
| `apishift/gemini.py` | New default model, retries on timeouts |
| `apishift/evaluate.py`, `apishift/report.py` | `not_judged` lines; honest INCOMPLETE warning |

Tests: 4 new (115 total, all passing): timeouts retried; a timeout that never clears gives a clear error; the real transport turns a timeout into a network error; lines the LLM never judged aren't blamed on it.

### Patch quality: the full pipeline, end to end
`apishift eval --provider gemini --model gemini-3.5-flash-lite --with-patch` (2 runs, same result both times):

| | Result |
|---|---|
| Finding affected code (LLM) | 100% precision, 100% recall (same as Flash) |
| Patches passing validation | **3 / 4** |
| Time for all 4 cases | **~15 seconds** (cases run at the same time) |
| Tokens | ~9.6k in / ~4.4k out, $0 (free tier) |

**The 4th case (`invoices_endpoint_changes`) got "attention", and that is the safety check working.** The new API removes `DELETE /invoices/{id}`. The repo's only test checks exactly that DELETE call. The model's patch deleted the test (reasonable: the feature is gone). APIShift doesn't silently accept that: it reports "the patch weakened tests/test_client.py: assertions 1 -> 0" and "no tests are left after the patch", so a human must review it. That is what Check 3 in Step 3b was built for.

**Why Flash-Lite?** The free tier allows only **20 requests per day per model** for Gemini 3.5 Flash. The first patch run used up that quota and then kept waiting on "quota exceeded" errors, so it looked frozen for 30+ minutes. Flash-Lite has its own quota, answers in about 1 second instead of 8 to 17, and scored the same on finding affected code.

**Speed fixes that came out of this:**
- `--workers N` (default 4): runs cases at the same time. LLM calls mostly wait on the network, so threads help a lot. Results keep the same order, and token counters are protected with a lock.
- A progress line per finished case (`[2/4] users_nested_zip  12.3s  patch: pass`), so a run never looks frozen again.
- A clearer message when a patch removes every test ("no tests are left after the patch" instead of "the repo has no tests").

Tests: 2 new (130 total, all passing): a parallel run gives the same scores in the same order as a one-by-one run and reports progress; the new "no tests left" message.

### Interview one-liner
> "On my 4-case benchmark, static analysis alone gets 100% recall but 62% precision. Adding the LLM filter (Gemini 3.5 Flash, free tier) took precision to 100% with no loss of recall, and it was consistent over two runs. I also caught an evaluation bug where failed LLM calls were being counted as LLM mistakes, and made the report flag incomplete runs."

---

## Step 5: Web UI connected to the real pipeline

### What it does
The old `index.html` was a **concept demo**: nice design, but every number was hard-coded ("no real model, repository, or tests are connected"). Step 5 keeps the design and connects it to the **real pipeline**: pick a case, pick an LLM, press **Run analysis**, and watch every step happen with real results.

The old demo is kept for history at `docs/concept_demo.html`.

### How to run
```
.venv\Scripts\python -m apishift serve
```
It opens **http://127.0.0.1:8765** in your browser (`--no-browser` to skip, `--port N` to change the port). Stop it with **Ctrl+C**.

For Gemini, the server reads `GEMINI_API_KEY` from your environment, so start it from a terminal opened **after** the key was set.

### What you see
| Part | Shows |
|---|---|
| **Controls** | Case (the sample repo + the 4 benchmark cases), LLM (none / Gemini / Claude), "run the repo's tests" |
| **Metric cards** | Breaking changes (root causes), candidate lines (affected vs filtered), files in the patch, validation verdict |
| **Sidebar** | Contract changes by severity; affected files (highlighted if the patch changes them); tokens used |
| **Overview tab** | **Live pipeline progress** (each step with its real time and result), the root cause with spec evidence, and the **impact map**: every candidate line with its verdict (affected / unrelated / kept), the LLM's reason and its confidence |
| **Patch tab** | The diff per file (coloured, with line numbers), each file's status (patched / unchanged / rejected and why), Copy and Download `.patch` |
| **Validation tab** | The verdict and reasons; 1. re-scan leftovers and kept names; 2. tests before and after (with output if they fail); 3. test files the patch changed (WEAKENED if it removed checks) |
| **Benchmark tab** | Every saved `apishift eval` run: static vs LLM precision, recall and F1 |

"No LLM" mode is free and instant: it shows the diff and every candidate (nothing filtered, no patch).

### How it works
```
Browser (apishift/ui/index.html)          Python (apishift/server.py)
  POST /api/runs {case, provider}  ─────►  starts the run in a background thread, returns an id
  GET  /api/runs/<id>  (every 1 s) ─────►  progress of each step, then the full result (JSON)
                                            └─ apishift/pipeline.py: diff → locate → verify → patch → validate
```
- **`pipeline.py`** chains the existing steps (unchanged) into one `analyze()` call that returns **plain JSON data**, and reports progress before and after each step.
- **Why background runs + polling?** A Gemini run takes 1 to 2 minutes. One long request would look frozen and could time out. Instead the server answers at once with a run id, and the page asks "how far along?" every second. This is a standard pattern for slow jobs.
- **Standard library only** (`http.server`): nothing to install.

### Safety
| Risk | What we do |
|---|---|
| Other computers reaching the server | It listens on **127.0.0.1** only |
| The API key leaking to the browser | The key stays in the server's environment; the page never sees it |
| The page asking the server to read any folder | The browser picks a case **by name** from a fixed list. `"../../etc"` is rejected with 400 |
| Code from the repo running in the browser (**XSS**) | Every piece of text is **escaped** before it's shown (`esc()`), so `<script>` in a repo stays plain text |
| A huge request body | Requests over 10 KB are refused |
| An error in a run | It's shown in the page (with the reason), not a silent hang |

### A bug the tests caught
The "Breaking changes" card first said **3** for the `user_id` rename. The pipeline counted one change **per endpoint** (it affects 3 endpoints). The text report groups them into **1 root cause**, so the UI now does the same.

### Files
| File | Job |
|---|---|
| `apishift/pipeline.py` | `analyze()`: all steps in one call, JSON-ready result, progress callback |
| `apishift/server.py` | The local server: runs in the background, the JSON API, serves the page |
| `apishift/ui/index.html` | The page: same design as the concept demo, now data-driven |
| `apishift/cli.py` | New `serve` command |
| `docs/concept_demo.html` | The old static demo (kept for history) |
| `tests/test_server.py` | 13 tests |

### Tests: 13 new (128 total, all passing)
- **Pipeline:** a static run keeps everything and skips the LLM steps; an LLM run (fake) reaches a validated patch and reports progress in order; changes are grouped with breaking ones first; the result is JSON-ready.
- **Server (a real server on a free port, over HTTP):** serves the page; lists the cases; a static run and an LLM run complete via polling; a missing API key shows a clear error; an unknown case (including a path like `../../etc`) or provider is rejected with 400; unknown paths give 404; saved benchmark results are listed; it listens on localhost only.

The JavaScript is checked for syntax errors (`node --check`); the page itself is checked by hand in the browser.

### Known limitations
- Runs are kept in memory: restarting the server forgets them.
- Only the fixed cases can be analysed from the UI (by design, for safety). Your own specs and repo still go through the CLI.
- No automated browser tests for the page's JavaScript.

### Interview one-liner
> "The UI is a dependency-free local web app: the browser starts a run, the server executes the pipeline in a background thread, and the page polls for progress, so a two-minute LLM run shows each step live. It binds to localhost only, keeps the API key server-side, only accepts whitelisted cases, and escapes every string from the analysed repo to prevent XSS."

---

## Bug found by CI: stale bytecode could pass a broken patch

When the repo went on GitHub, CI (Linux and Windows, Python 3.11 and 3.13) failed one validator test on 2 of 4 machines.

**What happened:** the "before" test run made Python save compiled `.pyc` files. The test's patch changes `a + b` to `a - b`, which keeps the file **the same size**. Python treats a `.pyc` as fresh if the source's **size and modification time (whole seconds)** match. On a fast machine the patch was written in the same second, so the "after" run used the **old compiled code**, and a broken patch looked like it passed.

**Fix:** validation runs tests with `PYTHONDONTWRITEBYTECODE=1`, so no `.pyc` is left between the two runs.

**Tests:** 2 new (132 total): tests run without writing bytecode; a same-size patch is still caught (repeated 3 times).

**Interview point:** "CI on several OS and Python versions found a race my laptop never hit: Python's `.pyc` freshness check uses whole-second mtimes, so a same-size patch could be validated against stale bytecode. Exactly the kind of false 'pass' a validator must never give."
