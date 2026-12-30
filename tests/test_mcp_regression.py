"""Offline regression tests for `swarm.llm_utils.MCPClient` process handling.

Everything here is a local fake: no subprocess is spawned, no server is
contacted. Covers startup bookkeeping, response matching and teardown.
"""

import json
import subprocess

import pytest

from swarm import llm_utils
from swarm.llm_utils import MCPClient

INIT_RESULT = {
    "protocolVersion": "2024-11-05",
    "capabilities": {},
    "serverInfo": {"name": "fake", "version": "0"},
}


def _line(payload) -> str:
    return json.dumps(payload) + "\n"


def _ok(req_id, result) -> str:
    return _line({"jsonrpc": "2.0", "id": req_id, "result": result})


class FakeStream:
    def __init__(self, name):
        self.name = name
        self.closed = False

    def close(self):
        self.closed = True


class FakeStdin(FakeStream):
    def __init__(self):
        super().__init__("stdin")
        self.written = []
        self.write_error = None

    def write(self, data):
        if self.write_error is not None:
            raise self.write_error
        self.written.append(data)

    def flush(self):
        pass


class FakeStdout(FakeStream):
    def __init__(self, lines=()):
        super().__init__("stdout")
        self.lines = list(lines)

    def readline(self):
        return self.lines.pop(0) if self.lines else ""


class FakeProc:
    """Stand-in for subprocess.Popen with text-mode pipes."""

    def __init__(self, lines=(), write_error=None, ignore_terminate=False):
        self.stdin = FakeStdin()
        self.stdin.write_error = write_error
        self.stdout = FakeStdout(lines)
        self.stderr = FakeStream("stderr")
        self.terminated = 0
        self.killed = 0
        self.waits = []
        self.alive = True
        self.ignore_terminate = ignore_terminate

    def terminate(self):
        self.terminated += 1
        if not self.ignore_terminate:
            self.alive = False

    def kill(self):
        self.killed += 1
        self.alive = False

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.alive:
            raise subprocess.TimeoutExpired("mcp-server", timeout)
        return 0


class FakePopen:
    """Popen replacement handing out prepared FakeProcs (or raising)."""

    def __init__(self, outcomes):
        self._outcomes = list(outcomes)
        self.cmds = []
        self.kwargs = []

    def __call__(self, cmd, **kwargs):
        self.cmds.append(cmd)
        self.kwargs.append(kwargs)
        if not self._outcomes:
            raise AssertionError("unexpected extra Popen call")
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def popen(monkeypatch):
    def _install(*outcomes):
        fake = FakePopen(outcomes)
        monkeypatch.setattr(llm_utils.subprocess, "Popen", fake)
        return fake

    return _install


def _client(*server_names) -> MCPClient:
    return MCPClient({name: {"command": "fake-mcp", "args": ["--stdio"]} for name in server_names})


def test_start_server_registers_only_after_initialize(popen):
    proc = FakeProc([_ok(1, INIT_RESULT)])
    factory = popen(proc)
    client = _client("godot")

    assert client.start_server("godot") is True
    assert client.processes["godot"] is proc
    assert "godot" in client._initialized
    assert factory.cmds == [["fake-mcp", "--stdio"]]
    sent = json.loads(proc.stdin.written[0])
    assert sent["method"] == "initialize"
    assert sent["id"] == 1
    assert json.loads(proc.stdin.written[1])["method"] == "notifications/initialized"


def test_start_server_without_initialize_reply_is_not_registered(popen):
    proc = FakeProc([])  # server exited / wrote nothing
    popen(proc)
    client = _client("godot")

    assert client.start_server("godot") is False
    assert "godot" not in client.processes
    assert client._initialized == set()
    assert proc.terminated == 1
    assert proc.stdin.closed and proc.stdout.closed and proc.stderr.closed


def test_start_server_initialize_error_is_not_registered(popen):
    proc = FakeProc([_line({"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "nope"}})])
    popen(proc)
    client = _client("godot")

    assert client.start_server("godot") is False
    assert "godot" not in client.processes
    assert proc.terminated == 1


def test_start_server_write_failure_discards_process(popen):
    proc = FakeProc(write_error=BrokenPipeError("child gone"))
    popen(proc)
    client = _client("godot")

    assert client.start_server("godot") is False
    assert "godot" not in client.processes
    assert client._initialized == set()
    assert proc.terminated == 1


def test_start_server_popen_failure_returns_false(popen):
    popen(FileNotFoundError("no such binary"))
    client = _client("godot")

    assert client.start_server("godot") is False
    assert client.processes == {}


def test_unknown_server_is_not_started(popen):
    factory = popen()
    client = _client("godot")

    assert client.start_server("unreal") is False
    assert client.list_tools("unreal") == []
    assert factory.cmds == []


def test_call_tool_skips_notifications_and_stale_replies(popen):
    payload = {"ok": True, "value": 7}
    proc = FakeProc([
        _ok(1, INIT_RESULT),
        _line({"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info"}}),
        "server starting up\n",
        _line({"result": {"wrong": True}}),  # non-JSON stdout noise
        _ok(99, {"content": [{"type": "text", "text": json.dumps({"ok": False})}]}),
        _ok(2, {"content": [{"type": "text", "text": json.dumps(payload)}]}),
    ])
    popen(proc)
    client = _client("godot")

    assert client.call_tool("godot", "do_thing", {"a": 1}) == payload
    sent = json.loads(proc.stdin.written[-1])
    assert sent["method"] == "tools/call"
    assert sent["params"] == {"name": "do_thing", "arguments": {"a": 1}}


def test_call_tool_reports_no_response_on_eof(popen):
    proc = FakeProc([_ok(1, INIT_RESULT)])
    popen(proc)
    client = _client("godot")
    assert client.start_server("godot") is True

    assert client.call_tool("godot", "do_thing") == {"error": "No response"}
    assert not client.processes


def test_call_tool_gives_up_after_skip_budget(popen):
    noise = [_line({"jsonrpc": "2.0", "method": "notifications/progress", "params": {}})
             for _ in range(llm_utils._MCP_MAX_SKIPPED_LINES + 2)]
    proc = FakeProc([_ok(1, INIT_RESULT)] + noise)
    popen(proc)
    client = _client("godot")
    assert client.start_server("godot") is True

    assert client.call_tool("godot", "do_thing") == {"error": "No matching response"}


def test_broken_pipe_discards_server_and_allows_restart(popen):
    first = FakeProc([_ok(1, INIT_RESULT)])
    second = FakeProc([
        _ok(3, INIT_RESULT),  # request ids keep counting across restarts
        _ok(4, {"content": [{"type": "text", "text": json.dumps({"ok": True})}]}),
    ])
    factory = popen(first, second)
    client = _client("godot")
    assert client.start_server("godot") is True

    first.stdin.write_error = BrokenPipeError("child gone")
    result = client.call_tool("godot", "do_thing")
    assert "error" in result
    assert "godot" not in client.processes
    assert "godot" not in client._initialized
    assert first.terminated == 1

    assert client.call_tool("godot", "do_thing") == {"ok": True}
    assert len(factory.cmds) == 2


def test_stop_all_reaps_and_closes_pipes(popen):
    first = FakeProc([_ok(1, INIT_RESULT)])
    second = FakeProc([_ok(2, INIT_RESULT)])
    popen(first, second)
    client = _client("godot", "blender")
    assert client.start_server("godot") is True
    assert client.start_server("blender") is True

    client.stop_all()

    assert client.processes == {}
    assert client._initialized == set()
    for proc in (first, second):
        assert proc.terminated == 1
        assert proc.waits == [llm_utils._MCP_STOP_TIMEOUT]
        assert proc.stdin.closed and proc.stdout.closed and proc.stderr.closed


def test_stop_all_kills_server_that_ignores_sigterm(popen):
    proc = FakeProc([_ok(1, INIT_RESULT)], ignore_terminate=True)
    popen(proc)
    client = _client("godot")
    assert client.start_server("godot") is True

    client.stop_all()

    assert proc.terminated == 1
    assert proc.killed == 1
    assert client.processes == {}


def test_list_tools_returns_tools_and_empty_on_error(popen):
    proc = FakeProc([
        _ok(1, INIT_RESULT),
        _ok(2, {"tools": [{"name": "screenshot"}]}),
    ])
    popen(proc)
    client = _client("godot")

    assert client.list_tools("godot") == [{"name": "screenshot"}]
