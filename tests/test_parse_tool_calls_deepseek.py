"""DeepSeek V4.1 Flash tool-call shapes seen on the OpenCode Go fallback
(2026-11-12): 263 work loops logged "No tool calls" although most carried a
valid JSON call -- only the tags around it were off."""

import pytest

from swarm.llm_utils import parse_tool_calls

READ = {"tool": "read_file_range", "args": {"path": "Source/JamGame/Public/ScrapRules.h",
                                            "start_line": 1, "end_line": 120}}
JSON = '{"tool": "read_file_range", "args": {"path": "Source/JamGame/Public/ScrapRules.h", "start_line": 1, "end_line": 120}}'


@pytest.mark.parametrize("text", [
    f"[TOOL_CALL]{JSON}</｜DSML｜ parameter> </｜DSML｜ invoke> </｜DSML｜ calls>",
    f"  <TOOL_CALL]{JSON}</｜DSML｜ parameter>",
    f"<TOOL_CALL>{JSON}</TOOL_CALL> </TOOL_",
    f"  [TOOL_CALL]{JSON}[/TOOL_CALL>",
    f"[TOOL_CALL]{JSON}</[TOOL_CALL]>",
    f"  [TOOL_CALL]{JSON}</p>",
    f"[TOOL_CALL]{JSON}[/TOOL_CALL]",  # the canonical form still works
])
def test_deepseek_tag_variants_parse(text):
    assert parse_tool_calls(text) == [READ]


def test_unclosed_call_takes_only_the_json_object():
    text = '[TOOL_CALL]{"tool": "run_command", "args": {"command": "echo \\"}\\" && ls"}} trailing prose {not json}'
    assert parse_tool_calls(text) == [{"tool": "run_command", "args": {"command": 'echo "}" && ls'}}]


def test_native_dsml_calls_parse():
    text = ('  <｜DSML｜ calls> <｜DSML｜ invoke name="run_command"> '
            '<｜DSML｜ parameter name="command" string="true">cd /w && rg -n "Grid{" Source</｜DSML｜ parameter> '
            '<｜DSML｜ parameter name="timeout" string="false">60</｜DSML｜ parameter> '
            '</｜DSML｜ invoke> <｜DSML｜ invoke name="read_file"> '
            '<｜DSML｜ parameter name="path" string="true">a.h</｜DSML｜ parameter> </｜DSML｜ invoke> </｜DSML｜ calls>')
    assert parse_tool_calls(text) == [
        {"tool": "run_command", "args": {"command": 'cd /w && rg -n "Grid{" Source', "timeout": 60}},
        {"tool": "read_file", "args": {"path": "a.h"}},
    ]


def test_lower_case_tool_call_tags_are_untouched():
    assert parse_tool_calls(f"<tool_call>{JSON}</tool_call>") == [READ]


def test_two_calls_closed_with_bracketed_closer_both_parse():
    text = f"[TOOL_CALL]{JSON}</[TOOL_CALL]> then [TOOL_CALL]{JSON}</[TOOL_CALL]>"
    assert parse_tool_calls(text) == [READ, READ]


def test_call_is_rescued_from_reasoning_only_when_present():
    from swarm.llm_utils import _call_from_reasoning
    blocks = [{"thinking": f"I should read the header first. [TOOL_CALL]{JSON}[/TOOL_CALL]"}]
    assert parse_tool_calls(_call_from_reasoning(blocks)) == [READ]
    assert _call_from_reasoning([{"thinking": "Mention [TOOL_CALL] syntax but no call."}]) == ""
    assert _call_from_reasoning([]) == ""


def test_shell_escapes_inside_json_strings_are_repaired():
    """DeepSeek writes shell quoting into JSON: \\' and grep's \\| are not
    valid JSON escapes, so the whole call was dropped (17 of 42 failures)."""
    text = ('[TOOL_CALL]{"tool": "run_command", "args": {"command": '
            '"printf \\\'%s\\\\n\\\' x && grep -n \\"a\\|b\\" f"}}</TOOL_CALL>')
    assert parse_tool_calls(text) == [
        {"tool": "run_command", "args": {"command": "printf '%s\\n' x && grep -n \"a\\|b\" f"}}]


def test_valid_escapes_are_left_alone():
    text = '[TOOL_CALL]{"tool": "write_file", "args": {"path": "a", "content": "x\\\\y \\"q\\" \\n\\t"}}[/TOOL_CALL]'
    assert parse_tool_calls(text) == [{"tool": "write_file", "args": {"path": "a", "content": 'x\\y "q" \n\t'}}]


def test_full_width_bar_in_the_tag():
    assert parse_tool_calls(f"  <｜TOOL_CALL]{JSON}</TOOL_CALL>") == [READ]


def test_raw_double_quotes_inside_a_string_value():
    """DeepSeek leaves the quotes of a shell command unescaped inside the
    JSON string; strict JSON fails, the lenient fallback recovers it."""
    text = ('  [TOOL_CALL]{"tool": "run_command", "args": {"command": '
            '"cd /w && grep -n "RepairCost\\|Cost" Source/Rules.h | head -40", "timeout": 30}}</TOOL_CALL>')
    assert parse_tool_calls(text) == [{"tool": "run_command", "args": {
        "command": 'cd /w && grep -n "RepairCost\\|Cost" Source/Rules.h | head -40', "timeout": 30}}]


def test_lenient_fallback_needs_the_tool_args_shape():
    from swarm.llm_utils import _lenient_call
    assert _lenient_call('{"tool": "x", "args": {"a": "b "c" d"}}') == {"tool": "x", "args": {"a": 'b "c" d'}}
    assert _lenient_call('{"not": "a call"}') is None
    assert _lenient_call('{"tool": "x", "args": {"a": unquoted}}') is None
