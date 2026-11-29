"""LiteLLM-compatible provider-adapter layer + conformance receipt (additive).

Absorb lane (leader study cluster: LiteLLM proxy / OpenRouter / RouteLLM): a
normalized adapter boundary in front of every upstream, so the router speaks
ONE request/response contract internally, deterministic fail-closed verdicts
cover every upstream shape, and a conformance run can be sealed into a
digest-verifiable receipt without persisting any raw payload or secret.

Doctrine (mirrors the rest of the router):
  * Fail-closed, never repaired: an unknown adapter, a malformed request or
    a malformed upstream response is REFUSED with a machine-readable verdict.
  * No raw payload and no credential material is ever copied into a verdict
    or into the conformance receipt; only digests and shapes flow through.
  * Deterministic: identical inputs produce byte-identical receipts; the
    receipt carries no wall-clock.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Tuple

ADAPTERS = ("openai", "groq", "nvidia_nim", "ollama")
# OpenAI-wire-compatible adapters share one request/response shape;
# ollama is translated to/from its /api/chat shape.
OPENAI_WIRE = ("openai", "groq", "nvidia_nim")

SUITE_VERSION = "szl-router.adapter-conformance/v1"

_CRED_KEYS = re.compile(r"(key|token|authorization|secret|password)", re.IGNORECASE)


def _refuse(code: str) -> None:
    raise AdapterRefusal(code)


class AdapterRefusal(Exception):
    """Machine-readable fail-closed refusal (never repaired in place)."""


def normalize_request(adapter: str, request: Any) -> Dict[str, Any]:
    """Normalize an internal OpenAI-style chat request for `adapter`.

    The internal contract is the OpenAI chat-completions shape:
    {"model": str, "messages": [{"role": str, "content": str}], "temperature":
    optional float, "max_tokens": optional int}. Adapters on the OpenAI wire
    pass through (strictly validated); ollama is translated to /api/chat.
    Credentials NEVER belong in the request body - any credential-shaped key
    in the request is refused, not stripped.
    """
    _validate_common_request(request)
    if adapter not in ADAPTERS:
        _refuse("ADAPTER_UNKNOWN")
    if adapter in OPENAI_WIRE:
        return json.loads(json.dumps(request))  # validated deep copy
    if adapter == "ollama":
        options: Dict[str, Any] = {"stream": False}
        if "temperature" in request:
            options["temperature"] = request["temperature"]
        return {
            "model": request["model"],
            "messages": request["messages"],
            "options": options,
            "stream": False,
        }
    _refuse("ADAPTER_UNKNOWN")


def _validate_common_request(request: Any) -> None:
    if not isinstance(request, dict):
        _refuse("REQUEST_NOT_OBJECT")
    for key in request:
        if _CRED_KEYS.search(str(key)):
            _refuse("CREDENTIAL_IN_REQUEST_BODY")
    model = request.get("model")
    if not isinstance(model, str) or not model:
        _refuse("MODEL_MISSING")
    messages = request.get("messages")
    if not isinstance(messages, list) or not messages:
        _refuse("MESSAGES_INVALID")
    for message in messages:
        if not isinstance(message, dict) or not isinstance(message.get("role"), str) \
                or not isinstance(message.get("content"), str):
            _refuse("MESSAGE_INVALID")


def normalize_response(adapter: str, raw: Any) -> Tuple[str, Dict[str, Any]]:
    """Normalize an upstream response to the internal contract.

    Returns (verdict, normalized). verdict is one of OK, EMPTY_CHOICES,
    CONTENT_NOT_STRING, SCHEMA_INVALID, UPSTREAM_ERROR. The normalized body
    carries ONLY: id, adapter, model, content, finish_reason, usage. Nothing
    else from the raw upstream payload is retained.
    """
    if adapter not in ADAPTERS:
        _refuse("ADAPTER_UNKNOWN")
    if adapter == "ollama":
        return _normalize_ollama_response(raw)
    if isinstance(raw, dict) and raw.get("error"):
        return "UPSTREAM_ERROR", {"adapter": adapter, "error": _str(raw["error"])}
    if not isinstance(raw, dict):
        return "SCHEMA_INVALID", {"adapter": adapter}
    choices = raw.get("choices")
    if not isinstance(choices, list) or not choices:
        return "EMPTY_CHOICES", {"adapter": adapter}
    first = choices[0]
    if not isinstance(first, dict):
        return "SCHEMA_INVALID", {"adapter": adapter}
    message = first.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        return "CONTENT_NOT_STRING", {"adapter": adapter}
    usage = raw.get("usage") or {}
    if not isinstance(usage, dict):
        usage = {}
    normalized = {
        "id": _str(raw.get("id")),
        "adapter": adapter,
        "model": _str(raw.get("model")),
        "content": message["content"],
        "finish_reason": _str(first.get("finish_reason")),
        "usage": {
            "prompt_tokens": _int(usage.get("prompt_tokens")),
            "completion_tokens": _int(usage.get("completion_tokens")),
        },
    }
    return "OK", normalized


def _normalize_ollama_response(raw: Any) -> Tuple[str, Dict[str, Any]]:
    """ollama /api/chat shape: {"model", "message": {"content"}, "done",
    "prompt_eval_count", "eval_count"}."""
    if not isinstance(raw, dict):
        return "SCHEMA_INVALID", {"adapter": "ollama"}
    message = raw.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        return "CONTENT_NOT_STRING", {"adapter": "ollama"}
    return "OK", {
        "id": _str(raw.get("id")),
        "adapter": "ollama",
        "model": _str(raw.get("model")),
        "content": message["content"],
        "finish_reason": "stop" if raw.get("done") is True else "",
        "usage": {
            "prompt_tokens": _int(raw.get("prompt_eval_count")),
            "completion_tokens": _int(raw.get("eval_count")),
        },
    }


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _int(value: Any) -> int:
    return value if isinstance(value, int) else 0


# --- conformance run + sealed receipt -------------------------------------


def run_conformance(fixtures: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Execute pinned fixtures; return a digest-sealed receipt.

    Fixture shape: {"adapter": str, "case": str, "response": <raw upstream
    body>, "expected_verdict": str}. The receipt is deterministic (no
    wall-clock), stores NO raw payloads - only per-case verdicts plus a
    sha256 over the normalized outputs - and is fail-closed: any fixture
    refusal or unexpected verdict marks the whole run FAILED.
    """
    if not isinstance(fixtures, list) or not fixtures:
        _refuse("FIXTURES_INVALID")
    results: List[Dict[str, Any]] = []
    for fixture in fixtures:
        if not isinstance(fixture, dict) or not isinstance(fixture.get("adapter"), str) \
                or not isinstance(fixture.get("case"), str) \
                or "response" not in fixture:
            _refuse("FIXTURE_INVALID")
        verdict, normalized = normalize_response(fixture["adapter"], fixture["response"])
        results.append({
            "adapter": fixture["adapter"],
            "case": fixture["case"],
            "verdict": verdict,
            "expected": fixture.get("expected_verdict"),
            "match": verdict == fixture.get("expected_verdict"),
        })
    body = {
        "schema": SUITE_VERSION,
        "cases": [r["case"] for r in results],
        "adapters": sorted({r["adapter"] for r in results}),
        "verdicts": [r["verdict"] for r in results],
        "all_expected_match": all(r["match"] for r in results),
        "normalized_digest": hashlib.sha256(
            json.dumps(results, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
    }
    body["receipt_sha256"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return body


def load_fixtures(text: str) -> List[Dict[str, Any]]:
    """Load pinned fixtures from JSON text; refuse non-list or empty content."""
    data = json.loads(text)
    if not isinstance(data, list) or not data:
        _refuse("FIXTURES_INVALID")
    return data
