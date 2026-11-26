"""Empty replies are a provider fault: detected per agent, routed around,
and reported in /api/health (the router stream bug went unseen for 5 days)."""
import json
import os
import time

import pytest

import swarm.agent_runtime as rt
from swarm import llm_utils, model_faults


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    llm_utils._empty_streak.clear()
    llm_utils._faulted_phases.clear()
    llm_utils._faulted_providers.clear()
    monkeypatch.setattr(llm_utils, "_fault_retry_depth", 0)
    yield
    llm_utils._empty_streak.clear()
    llm_utils._faulted_phases.clear()
    llm_utils._faulted_providers.clear()


def test_three_empty_replies_in_a_row_are_a_fault():
    logged = []
    fault = lambda text: llm_utils._empty_reply_fault("router", "scout", "athena", text, {"output": 0}, logged.append)
    assert [fault(""), fault("  "), fault(None)] == [False, False, True]
    assert sum("EMPTY_REPLY" in l for l in logged) == 3 and sum("PROVIDER_FAULT" in l for l in logged) == 1
    # A real answer resets the streak.
    assert [fault(""), fault(""), fault("ok"), fault("")] == [False, False, False, False]


class FakeStream:
    def __init__(self, text, backend):
        self.status_code = 200
        self.headers = {"X-Backend": backend}
        events = [{"type": "message_start", "message": {"usage": {"input_tokens": 5}}}]
        if text:
            events += [{"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                       {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
                       {"type": "content_block_stop", "index": 0}]
        events += [{"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": len(text.split()) if text else 0}},
                   {"type": "message_stop"}]
        self.lines = []
        for e in events:
            self.lines += [f"event: {e['type']}".encode(), f"data: {json.dumps(e)}".encode(), b""]

    def iter_lines(self, chunk_size=8192, **_):
        return iter(self.lines)

    def close(self):
        pass


@pytest.fixture
def fake_router(monkeypatch):
    """A router whose scout backend answers with nothing; its default answers."""
    calls = []

    def post(url, headers=None, json=None, stream=False, timeout=None):
        calls.append(dict(headers or {}))
        if headers.get("X-Phase") == "scout":
            return FakeStream("", "athena")
        return FakeStream("DIAGNOSE_COMPLETE root cause found", "minimax")

    import requests
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(llm_utils.time, "sleep", lambda s: None)
    monkeypatch.setattr(rt, "LLM_PROVIDERS", {"router": {
        "base_url": "http://localhost:8090/v1", "format": "anthropic", "model": "MiniMax-M2.7", "api_key": "x"}})
    monkeypatch.setattr(rt, "_ROUTING_PHASE", "scout", raising=False)
    monkeypatch.setenv("SHRIMP_ROUTER_HINTS", "1")
    return calls


def test_a_router_phase_that_answers_nothing_falls_back_to_the_default(fake_router):
    for _ in range(2):
        text, _tok, _think = llm_utils.call_llm("sys", [{"role": "user", "content": "q"}], provider="router")
        assert text.strip() == ""
    text, tokens, _think = llm_utils.call_llm("sys", [{"role": "user", "content": "q"}], provider="router")
    assert "DIAGNOSE_COMPLETE" in text and tokens["output"] > 0
    assert [c.get("X-Phase") for c in fake_router] == ["scout", "scout", "scout", ""]
    # Later calls in this agent skip the faulty route straight away.
    text, _tok, _think = llm_utils.call_llm("sys", [{"role": "user", "content": "q"}], provider="router")
    assert "DIAGNOSE_COMPLETE" in text and fake_router[-1].get("X-Phase") == ""
    assert "scout" in llm_utils._faulted_phases
    # Every call names its conversation for per-session providers (OpenCode Go).
    assert {c.get("X-Session-Id") for c in fake_router} == {f"swarm-{rt.TASK_ID}-{os.getpid()}"}


def test_health_scan_reports_recent_faults_only(tmp_path):
    now = time.time()
    (tmp_path / "agent_aaaa1111-x.log").write_text(
        "[LLM] EMPTY_REPLY provider=router phase=scout backend=athena out=0 streak=1\n"
        "[LLM] EMPTY_REPLY provider=router phase=scout backend=athena out=0 streak=2\n"
        "[LLM] EMPTY_REPLY provider=router phase=scout backend=athena out=0 streak=3\n"
        "[LLM] PROVIDER_FAULT provider=router phase=scout backend=athena -- 3 empty replies in a row\n")
    (tmp_path / "agent_bbbb2222-y.log").write_text(
        "[LLM] EMPTY_REPLY provider=router phase=scout backend=athena out=0 streak=1\n")
    old = tmp_path / "agent_cccc3333-z.log"
    old.write_text("[LLM] PROVIDER_FAULT provider=claude phase=- backend=- -- 3 empty replies\n")
    os.utime(old, (now - 7200, now - 7200))
    (tmp_path / "agent_dddd4444-ok.log").write_text("[LLM] in=5 out=40 t=1.0s\n")
    report = model_faults.scan(tmp_path, now=now)
    assert report == {"router/scout/athena": {"empty_replies": 4, "faults": 1, "agents": 2}}


def test_the_backend_that_answered_is_counted_for_the_dashboard(fake_router, monkeypatch, tmp_path):
    monkeypatch.setattr(llm_utils, "_served_by", {})
    monkeypatch.setattr(rt, "DATA_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(rt, "TASK_ID", "t-served", raising=False)
    monkeypatch.setattr(rt, "_ROUTING_PHASE", "work", raising=False)
    for _ in range(2):
        llm_utils.call_llm("sys", [{"role": "user", "content": "q"}], provider="router")
    assert json.loads((tmp_path / "agent_t-served_served.json").read_text()) == {"minimax": 2}


def test_agents_endpoint_reports_served_by(tmp_path):
    from swarm.api import create_app
    app = create_app(config={"workspace": str(tmp_path / "ws")}, data_dir=tmp_path / "data",
                     config_file=tmp_path / "config.json")
    from swarm import db
    from datetime import datetime
    db.agent_upsert({"id": "agentserved1", "project": "p", "task_type": "feature", "status": "active",
                     "spawned_at": datetime.now().isoformat(), "pid": 1, "log_path": "", "script_path": "",
                     "task_id": "t-served"})
    (tmp_path / "data" / "agent_t-served_served.json").write_text(json.dumps({"mistral-deepseek": 5, "minimax": 1}))
    agents = app.test_client().get("/api/agents").get_json()["agents"]
    mine = [a for a in agents if a["id"] == "agentserved1"]
    assert mine and mine[0]["metadata"]["served_by"] == {"mistral-deepseek": 5, "minimax": 1}
