"""Tests for the Gemini provider.

No test touches the network: a fake transport plays Google's server, so the
tests are free and need no API key. We check the request we SEND and how we
handle every kind of REPLY (good, rate-limited, rejected, cut off...).
"""
import json
from pathlib import Path

import pytest

import apishift.cli as cli
from apishift.diff import diff_specs
from apishift.gemini import GeminiJudge, to_gemini_schema
from apishift.locator import locate
from apishift.spec_loader import load_spec
from apishift.verifier import VERDICT_SCHEMA, JudgeError, MissingCredentials, candidates_in_prompt, verify

ROOT = Path(__file__).parent.parent
SPECS = ROOT / "examples" / "specs"
SAMPLE_REPO = ROOT / "examples" / "sample_repo"


def ok(payload: dict, tokens=(120, 30), finish="STOP"):
    """A successful Gemini reply carrying `payload` as JSON text."""
    return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}, "finishReason": finish}],
                 "usageMetadata": {"promptTokenCount": tokens[0], "candidatesTokenCount": tokens[1]}}


class FakeServer:
    """Replays scripted (status, body) replies and records every request."""
    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []

    def __call__(self, url, headers, body):
        self.requests.append((url, headers, json.loads(body)))
        return self.replies.pop(0)


def judge_with(*replies):
    server = FakeServer(*replies)
    sleeps = []
    return GeminiJudge(model="gemini-test", api_key="test-key", transport=server, sleep=sleeps.append), server, sleeps


# --- the request ---------------------------------------------------------------

def test_schema_is_converted_to_geminis_subset():
    g = to_gemini_schema(VERDICT_SCHEMA)
    assert "additionalProperties" not in json.dumps(g)
    assert g["type"] == "OBJECT"
    item = g["properties"]["verdicts"]["items"]
    assert item["properties"]["affected"]["type"] == "BOOLEAN"
    assert item["properties"]["confidence"]["enum"] == ["high", "medium", "low"]   # values untouched
    assert item["required"] == ["id", "affected", "confidence", "reason"]


def test_request_has_system_prompt_schema_and_temperature_zero():
    judge, server, _ = judge_with(ok({"verdicts": []}))
    judge.ask("SYSTEM", "PROMPT", VERDICT_SCHEMA)
    [(url, headers, body)] = server.requests
    assert url.endswith("/models/gemini-test:generateContent")
    assert headers["x-goog-api-key"] == "test-key"           # key in a header, not in the URL
    assert body["systemInstruction"]["parts"][0]["text"] == "SYSTEM"
    assert body["contents"][0]["parts"][0]["text"] == "PROMPT"
    config = body["generationConfig"]
    assert config["temperature"] == 0 and config["responseMimeType"] == "application/json"
    assert config["responseSchema"]["type"] == "OBJECT"


# --- the reply ------------------------------------------------------------------

def test_good_reply_is_parsed_and_tokens_counted():
    judge, _, _ = judge_with(ok({"verdicts": [{"id": "C1"}]}, tokens=(100, 20)),
                             ok({"verdicts": []}, tokens=(50, 10)))
    assert judge.ask("s", "p", VERDICT_SCHEMA) == {"verdicts": [{"id": "C1"}]}
    judge.ask("s", "p", VERDICT_SCHEMA)
    assert (judge.input_tokens, judge.output_tokens) == (150, 30)
    assert judge.estimated_cost() is None


def test_thinking_parts_are_ignored():
    judge, _, _ = judge_with((200, {"candidates": [{"finishReason": "STOP", "content": {"parts": [
        {"text": "let me think...", "thought": True}, {"text": '{"verdicts": []}'}]}}]}))
    assert judge.ask("s", "p", VERDICT_SCHEMA) == {"verdicts": []}


def test_rate_limit_waits_and_retries():
    rate_limited = (429, {"error": {"message": "quota", "details": [{"retryDelay": "7s"}]}})
    judge, server, sleeps = judge_with(rate_limited, (503, {}), ok({"verdicts": []}))
    assert judge.ask("s", "p", VERDICT_SCHEMA) == {"verdicts": []}
    assert len(server.requests) == 3
    assert sleeps == [7.0, 20.0]            # the server's hint, then the default wait


def test_timeout_is_retried():
    timeout = (0, {"error": {"message": "network error: The read operation timed out"}})
    judge, server, sleeps = judge_with(timeout, ok({"verdicts": []}))
    assert judge.ask("s", "p", VERDICT_SCHEMA) == {"verdicts": []}
    assert sleeps == [5.0]


def test_timeout_that_never_clears_gives_a_clear_error():
    timeout = (0, {"error": {"message": "network error: timed out"}})
    judge, server, _ = judge_with(*[timeout] * 4)
    with pytest.raises(JudgeError, match="no answer from Gemini after 4 tries"):
        judge.ask("s", "p", VERDICT_SCHEMA)


def test_real_transport_turns_a_timeout_into_a_network_error(monkeypatch):
    import apishift.gemini as gemini
    def slow(*args, **kwargs):
        raise TimeoutError("The read operation timed out")
    monkeypatch.setattr(gemini.urllib.request, "urlopen", slow)
    status, body = gemini._urllib_transport("https://example.invalid", {}, b"{}")
    assert status == gemini.NETWORK_ERROR and "timed out" in body["error"]["message"]


def test_rate_limit_that_never_clears_gives_a_clear_error():
    judge, server, sleeps = judge_with(*[(429, {"error": {"message": "quota exceeded"}})] * 4)
    with pytest.raises(JudgeError, match="rate limit reached"):
        judge.ask("s", "p", VERDICT_SCHEMA)
    assert len(server.requests) == 4 and len(sleeps) == 3


@pytest.mark.parametrize("reply, message", [
    (ok({}, finish="MAX_TOKENS"), "cut off"),
    (ok({}, finish="SAFETY"), "stopped early"),
    ((200, {"promptFeedback": {"blockReason": "OTHER"}}), "blocked"),
    ((200, {"candidates": []}), "no answer"),
    ((404, {"error": {"message": "models/x is not found"}}), "not found"),
    ((500, {"error": {"message": "internal"}}), "HTTP 500"),
])
def test_unusable_replies_raise_judge_error(reply, message):
    judge, _, _ = judge_with(reply)
    with pytest.raises(JudgeError, match=message):
        judge.ask("s", "p", VERDICT_SCHEMA)


def test_missing_or_rejected_key_is_a_setup_problem(monkeypatch):
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(MissingCredentials):
        GeminiJudge(transport=FakeServer()).ask("s", "p", VERDICT_SCHEMA)
    judge, _, _ = judge_with((400, {"error": {"message": "API key not valid. Please pass a valid API key."}}))
    with pytest.raises(MissingCredentials, match="rejected the API key"):
        judge.ask("s", "p", VERDICT_SCHEMA)


def test_key_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "from-env")
    assert GeminiJudge().api_key == "from-env"


# --- it plugs into the pipeline ---------------------------------------------------

def test_gemini_judge_works_in_step_2b():
    """The pipeline doesn't know which model answers: same verify() call."""
    changes = diff_specs(load_spec(SPECS / "customers_v2.3.0.yaml"), load_spec(SPECS / "customers_v2.4.0.yaml"))
    located = locate(changes, SAMPLE_REPO)

    def server(url, headers, body):
        prompt = json.loads(body)["contents"][0]["parts"][0]["text"]
        return ok({"verdicts": [{"id": cid, "affected": not f.startswith("src/auth/"),
                                 "confidence": "high", "reason": "fake"}
                                for cid, f, _ in candidates_in_prompt(prompt)]})
    result = verify(located, SAMPLE_REPO, GeminiJudge(api_key="k", transport=server))
    dropped = {(v.candidate.file, v.candidate.line) for v in result.verdicts[0] if not v.affected}
    assert dropped == {("src/auth/session.py", 7), ("src/auth/session.py", 12)}


def test_cli_without_gemini_key_explains_how_to_get_a_free_one(capsys, monkeypatch):
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(ROOT)
    assert cli.main(["eval", "--provider", "gemini"]) == 2
    err = capsys.readouterr().err
    assert "aistudio.google.com" in err and "--baseline-only" in err


def test_cli_eval_with_gemini_reports_provider_and_model(capsys, monkeypatch, tmp_path):
    from test_validator import FakeClaude
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(cli, "GeminiJudge", FakeClaude)   # FakeClaude has the same Judge interface
    from test_evaluate import write_case
    assert cli.main(["eval", "--provider", "gemini", "--cases", str(write_case(tmp_path))]) == 0
    out = capsys.readouterr().out
    assert "model: gemini/gemini-3.5-flash-lite" in out
