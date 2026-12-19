"""A second model provider: Google Gemini (has a free tier, no credit card).

Same `Judge` interface as ClaudeJudge: ask(system, prompt, schema) -> dict.
That's the point of the interface from Step 2b: the pipeline doesn't know
or care which model answers, so adding a provider is one small class.

Design:
  * Plain REST over Python's built-in urllib: no extra package to install.
  * Structured output: Gemini's `responseSchema`. It accepts a SUBSET of
    JSON Schema (no `additionalProperties`, upper-case type names), so we
    convert our schema. Our own validation (Steps 2b/3a) still checks every
    answer, so a model that ignores the schema can't do harm.
  * temperature 0: as repeatable as possible, which matters for evaluation.
  * Free tier = strict rate limits and sometimes slow answers. On HTTP 429
    ("too many requests"), 503 ("overloaded") or a network error/timeout we
    wait and retry a few times before giving up.
  * A missing or rejected API key is a SETUP problem: MissingCredentials,
    so the CLI stops with help instead of quietly falling back.

The HTTP call goes through `transport`, so tests use a fake one: no network,
no key, no waiting.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Callable

from .verifier import JudgeError, MissingCredentials

# gemini-2.5-flash was retired for new users in 2026; Google renames models
# over time, so check https://aistudio.google.com and use --model if needed.
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"  # fast, own free-tier quota; same benchmark scores as 3.5 Flash
API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
KEY_VARS = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
RETRIES = 3              # attempts after the first, on 429/503/network errors
DEFAULT_WAIT = 20.0      # seconds, when the API doesn't say how long to wait
NETWORK_WAIT = 5.0       # seconds before retrying after a network error or timeout
TIMEOUT = 300            # seconds per request: free-tier answers can be slow
NETWORK_ERROR = 0        # pseudo HTTP status: no answer at all (timeout, DNS, connection reset)

# transport(url, headers, body) -> (HTTP status, parsed JSON body)
Transport = Callable[[str, dict, bytes], tuple[int, dict]]


def _urllib_transport(url: str, headers: dict, body: bytes) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:   # 4xx/5xx still carry a JSON error body
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except json.JSONDecodeError:
            return exc.code, {}
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:  # no answer at all
        return NETWORK_ERROR, {"error": {"message": f"network error: {exc}"}}


def to_gemini_schema(schema):
    """JSON Schema -> Gemini's responseSchema subset (recursive)."""
    if isinstance(schema, list):
        return [to_gemini_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out = {}
    for key, value in schema.items():
        if key == "additionalProperties":
            continue                                   # not supported by Gemini
        if key == "type" and isinstance(value, str):
            out[key] = value.upper()                   # "object" -> "OBJECT"
        elif key in ("properties",):
            out[key] = {name: to_gemini_schema(s) for name, s in value.items()}
        else:
            out[key] = to_gemini_schema(value)
    return out


def _retry_delay(body: dict) -> float:
    """Gemini's 429 errors may say how long to wait, e.g. {"retryDelay": "17s"}."""
    for detail in (body.get("error") or {}).get("details") or []:
        delay = str(detail.get("retryDelay", ""))
        if delay.endswith("s"):
            try:
                return float(delay[:-1])
            except ValueError:
                pass
    return DEFAULT_WAIT


class GeminiJudge:
    """Asks Google Gemini through its REST API."""

    def __init__(self, model: str = DEFAULT_GEMINI_MODEL, api_key: str | None = None,
                 transport: Transport = _urllib_transport, sleep: Callable[[float], None] = time.sleep):
        self.model = model
        self.api_key = api_key if api_key is not None else next(
            (os.environ[v] for v in KEY_VARS if os.environ.get(v)), None)
        self.transport = transport
        self.sleep = sleep
        self.input_tokens = 0
        self.output_tokens = 0
        self._lock = threading.Lock()  # eval may call ask() from several threads

    def ask(self, system: str, prompt: str, schema: dict) -> dict:
        if not self.api_key:
            raise MissingCredentials("GEMINI_API_KEY is not set")
        body = json.dumps({
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0,
                "maxOutputTokens": 16000,
                "responseMimeType": "application/json",
                "responseSchema": to_gemini_schema(schema),
            },
        }).encode("utf-8")
        url = API_URL.format(model=self.model)
        headers = {"Content-Type": "application/json", "x-goog-api-key": self.api_key}

        for attempt in range(RETRIES + 1):
            status, data = self.transport(url, headers, body)
            if status in (429, 503, NETWORK_ERROR) and attempt < RETRIES:
                # free tier: wait, then try again
                self.sleep(NETWORK_WAIT if status == NETWORK_ERROR else _retry_delay(data))
                continue
            break
        return self._read(status, data)

    def _read(self, status: int, data: dict) -> dict:
        if status != 200:
            message = (data.get("error") or {}).get("message", "")
            if status in (400, 401, 403) and ("API key" in message or "PERMISSION" in message.upper()):
                raise MissingCredentials(f"Gemini rejected the API key: {message}")
            if status == NETWORK_ERROR:
                raise JudgeError(f"no answer from Gemini after {RETRIES + 1} tries ({message})")
            if status == 429:
                raise JudgeError(f"Gemini rate limit reached (free tier); try again later: {message}")
            if status == 404:
                raise JudgeError(f"Gemini model {self.model!r} not found; pick another with --model: {message}")
            raise JudgeError(f"Gemini returned HTTP {status}: {message}")

        usage = data.get("usageMetadata") or {}
        with self._lock:
            self.input_tokens += int(usage.get("promptTokenCount", 0))
            self.output_tokens += int(usage.get("candidatesTokenCount", 0))

        block = (data.get("promptFeedback") or {}).get("blockReason")
        if block:
            raise JudgeError(f"Gemini blocked the prompt ({block})")
        candidates = data.get("candidates") or []
        if not candidates:
            raise JudgeError("Gemini returned no answer")
        finish = candidates[0].get("finishReason")
        if finish == "MAX_TOKENS":
            raise JudgeError("the answer was cut off (MAX_TOKENS)")
        if finish not in (None, "STOP"):
            raise JudgeError(f"Gemini stopped early ({finish})")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        if not text:
            raise JudgeError("the reply contained no text")
        return json.loads(text)

    def estimated_cost(self) -> float | None:
        return None  # free tier; paid prices vary, so we don't guess
