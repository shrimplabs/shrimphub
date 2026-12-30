"""Tests for swarm/validation_output.py."""
import pytest

from swarm.validation_output import is_ignorable


class TestIgnorableSearchHits:
    @pytest.mark.parametrize("line", [
        "603:fn defect(error: std::io::Error) -> Defect {",
        "603:pub(super) fn defect(error: ContractError) -> Defect {",
        "src/foo.rs:41:pub fn defect(error: ContractError) -> Defect { ...",
        "src/foo.rs:41:    fn defect(error: Box<dyn std::error::Error>) -> Defect {",
    ])
    def test_numbered_rust_declaration_hits_are_ignorable(self, line):
        assert is_ignorable(line, True) is True

    @pytest.mark.parametrize("line", [
        "603:pub(super) fn defect(error: ContractError) -> Defect {",
        "src/foo.rs:41:pub fn defect(error: ContractError) -> Defect { ...",
    ])
    def test_same_line_is_kept_when_the_command_failed(self, line):
        assert is_ignorable(line, False) is False

    @pytest.mark.parametrize("line", [
        "error: could not compile `defect` (lib) due to 1 previous error",
        "src/lib.rs:12:5: error: cannot find value `x` in this scope",
        "error[E0308]: mismatched types",
        "603:fn defect(count: usize) -> Defect {",
        "603:pub(super) fn defect(ContractError) -> Defect {",
        "FAILED src/defect.rs::tests::defect_reports_error",
        "  2 FAILED",
        "",
    ])
    def test_genuine_diagnostics_and_non_hits_are_kept(self, line):
        assert is_ignorable(line, True) is False

    def test_missing_line_is_not_ignorable(self):
        assert is_ignorable(None, True) is False
