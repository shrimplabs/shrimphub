"""Line filters for run_command output scanned for validation failures.

A successful source search (``rg -n 'fn defect\\(|fn broken\\(' src/ || true``)
prints matched source verbatim.  A Rust declaration whose parameter is named
``error`` therefore looks like a compiler diagnostic::

    603:pub(super) fn defect(error: ContractError) -> Defect {
    src/foo.rs:41:pub fn defect(error: ContractError) -> Defect { ... }

Only those numbered declaration hits are ignored, and only when the command
succeeded; every other line -- including genuine diagnostics printed in the
same output -- stays a failure line.
"""

import re

# rg -n hit line: "<lineno>:<source>" or "<path>.rs:<lineno>:<source>", where the
# source is a Rust fn declaration taking an `error: Type` parameter.
_RUST_FN_WITH_ERROR_ARG = re.compile(
    r"^(?:\S*\.rs:)?\d+:\s*"
    r"(?:pub(?:\([^()]*\))?\s+)?"
    r"(?:async\s+)?(?:unsafe\s+)?(?:extern\s+\"[^\"]*\"\s+)?"
    r"fn\s+\w+\s*\([^()]*\berror\s*:\s*[A-Za-z_][\w:<>,\s]*\)"
)


def is_ignorable(line: str, success: bool) -> bool:
    """True when ``line`` is a source-search hit, not a real failure line."""
    if not success:
        return False
    return bool(_RUST_FN_WITH_ERROR_ARG.match((line or "").strip()))
