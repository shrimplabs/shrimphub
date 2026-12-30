"""Regression tests for SSE stream truncation handling in swarm/llm_utils.py.

A reply the provider cut off at the token limit (Anthropic stop_reason=max_tokens,
OpenAI finish_reason=length) is partial text. It must not be returned to callers as
a successful reply -- the agent loop parses tool calls out of the response and can
execute a half-written call. These tests drive call_llm against local fakes only
(scripted SSE streams via a monkeypatched requests.post); no network, no repo code
beyond llm_utils itself.
"""
import json

import pytest

import swarm.agent_runtime as rt
from swarm import llm_utils


@pytest.fixture(autouse=True)
def _clean_fault_state(monkeypatch):
    llm_utils._empty_streak.clear()
    llm_utils._faulted_phases.clear()
    llm_utils._faulted_providers.clear()
    monkeypatch.setattr(llm_utils, "_fault_retry_depth", 0)
    yield
    llm_utils._empty_streak.clear()
    llm_utils._faulted_phases.clear()
    llm_utils._faulted_providers.clear()


class FakeStream:
    """Minimal stand-in for a requests streaming response."""

    def __init__(self, events):
        self.status_code = 200
        self.headers = {}
        self.lines = []
        for e in events:
            self.lines += [f"data: {json.dumps(e)}".encode(), b""]

    def iter_lines(self, chunk_size=8192, **_):
        return iter(self.lines)


def _anthropic_events(text, stop_reason="end_turn"):
    return [
        {"type": "message_start", "message": {"usage": {"input_tokens": 5}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": stop_reason},
         "usage": {"output_tokens": 7}},
        {"type": "message_stop"},
    ]


def _openai_events(text, finish_reason):
    # Router-translated OpenAI chunks arriving on an anthropic-format call.
    return [
        {"choices": [{"delta": {"content": text}}]},
        {"choices": [{"delta": {}, "finish_reason": finish_reason}],
         "usage": {"prompt_tokens": 5, "completion_tokens": 7}},
    ]


@pytest.fixture
def scripted_provider(monkeypatch):
    """call_llm against a fake provider. `script` holds one event list per POST;
    each call to requests.post pops the next stream, so tests can script a
    truncated first reply followed by a clean retry."""
    import requests

    script = []
    calls = []

    def post(url, headers=None, json=None, stream=False, timeout=None):
        calls.append({"url": url, "headers": dict(headers or {})})
        return FakeStream(script.pop(0))

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(llm_utils.time, "sleep", lambda _: None)
    monkeypatch.setattr(rt, "LLM_PROVIDERS", {"testprov": {
        "base_url": "https://provider.invalid/v1", "format": "anthropic",
        "model": "test-model", "api_key": "x"}})
    monkeypatch.setattr(rt, "_ROUTING_PHASE", "", raising=False)
    monkeypatch.setenv("SHRIMP_ROUTER_HINTS", "0")
    return script, calls


@pytest.mark.parametrize("events", [
    _anthropic_events("TASK_COMPLETE partial", stop_reason="max_tokens"),
    _openai_events("TASK_COMPLETE partial", "length"),
])
def test_token_limit_keeps_usage_without_replaying_or_exposing_partial_text(scripted_provider, events):
    script, calls = scripted_provider
    script.append(events)
    text, tokens, thinking = llm_utils.call_llm(
        "sys", [{"role": "user", "content": "q"}], provider="testprov")
    assert text.startswith("Error: provider output limit")
    assert "TASK_COMPLETE" not in text
    assert thinking == []
    assert (tokens["input"], tokens["output"]) == (5, 7)
    assert len(calls) == 1


def test_clean_anthropic_stream_still_succeeds_first_try(scripted_provider):
    script, calls = scripted_provider
    script.append(_anthropic_events("hello there", stop_reason="end_turn"))
    text, tokens, _thinking = llm_utils.call_llm(
        "sys", [{"role": "user", "content": "q"}], provider="testprov")
    assert text == "hello there"
    assert tokens["output"] == 7
    assert len(calls) == 1


def test_clean_openai_stream_still_succeeds_first_try(scripted_provider):
    script, calls = scripted_provider
    script.append(_openai_events("hi", "stop"))
    text, _tokens, _thinking = llm_utils.call_llm(
        "sys", [{"role": "user", "content": "q"}], provider="testprov")
    assert text == "hi"
    assert len(calls) == 1
