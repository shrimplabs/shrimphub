"""Context compaction never leaves an agent without its task.

Regression (2026-11-04, lantern-keeper gate): 160k tokens of conversation came
back as a 292-char summary; the task prompt was part of what got summarised, so
the agent re-read GAME_DESIGN.md from scratch, lost operator hints, and retried
blocked commands.
"""
from unittest.mock import patch

from swarm import agent_loop_helpers as h


def _conversation(n_turns=40, chunk=6000):
    conv = [{"role": "system", "content": "sys"},
            {"role": "user", "content": "TASK: build tests/playthrough_bot.py and reach the result screen"}]
    for i in range(n_turns):
        conv.append({"role": "assistant",
                     "content": f'step {i} [TOOL_CALL]{{"tool": "read_file", "args": {{"path": "Source/F{i}.cpp"}}}}[/TOOL_CALL]'})
        conv.append({"role": "user", "content": "x" * chunk})
    return conv


def _compact(conv, summary):
    with patch.object(h, "call_llm", return_value=(summary, {}, None)) as llm:
        out = h.compact_conversation(conv, "sys", compact_token_threshold=1000, log_fn=lambda _m: None)
    return out, llm


def test_task_prompt_survives_compaction_verbatim():
    conv = _conversation()
    out, _ = _compact(conv, "A" * 3000)
    assert out[0] == conv[0]
    assert out[1]["content"] == conv[1]["content"]
    assert out[2]["content"].startswith("[CONTEXT SUMMARY")


def test_thin_summary_gets_a_tool_call_digest():
    out, _ = _compact(_conversation(), "ok")
    summary = out[2]["content"]
    assert "Tool calls made before this point" in summary
    assert "read_file: Source/F" in summary


def test_history_sent_for_summary_is_capped():
    out, llm = _compact(_conversation(n_turns=60, chunk=8000), "A" * 3000)
    sent = llm.call_args[0][1][0]["content"]
    assert len(sent) <= h.COMPACT_HISTORY_MAX_CHARS + 100
    assert "earliest history omitted" in sent


def test_thin_summary_uses_the_models_reasoning():
    conv = _conversation()
    reasoning = "The agent is building the bot; it fixed the menu overlap in LanternMenuWidget.cpp. " * 20
    with patch.object(h, "call_llm", return_value=("Continue.", {}, reasoning)):
        out = h.compact_conversation(conv, "sys", compact_token_threshold=1000, log_fn=lambda _m: None)
    summary = out[2]["content"]
    assert "LanternMenuWidget.cpp" in summary and "Tool calls made before this point" in summary


def test_digest_handles_raw_newlines_and_broken_json():
    msgs = [
        {"role": "assistant", "content": '[TOOL_CALL]{"tool": "run_command", "args": {"command": "cd w && python3 -m py_compile\ntests/bot.py"}}[/TOOL_CALL]'},
        {"role": "assistant", "content": '[TOOL_CALL]{"tool": "write_file", "args": {"path": "tests/bot.py", "content": "a "unescaped" quote"}}[/TOOL_CALL]'},
    ]
    digest = h._tool_call_digest(msgs)
    assert "run_command: cd w && python3" in digest
    assert "write_file: tests/bot.py" in digest
