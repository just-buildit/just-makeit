"""Patch my_stats_running_stats_step stub with an implementation.

Run from the project root (STEPS is this example's .steps/ directory
inside the installed just-makeit; the README shows how to set it):
    python3 "$STEPS/02_patch.py"                  # base body (mean/var only)
    python3 "$STEPS/02_patch.py" 02_step_after.c  # full body (+ min/max)

The implementation file is resolved next to this script. It is applied by
replacing `my_stats_running_stats_step()` in the public header -- the
generated stub, or a body this script wrote before. `jm add` keeps the body
(it merges the new state into the header), so after adding min_val/max_val,
pass 02_step_after.c to replace the base algorithm with one that uses them.
"""

import pathlib
import re
import sys

header = pathlib.Path("native/inc/my_stats/running_stats/running_stats_core.h")
impl_name = sys.argv[1] if len(sys.argv) > 1 else "02_base_step.c"
impl = pathlib.Path(__file__).with_name(impl_name)

stub_re = re.compile(
    r"(?:^//[^\n]*\n)*static inline float _Complex\s+"
    r"my_stats_running_stats_step\s*\(\s*(?:const )?"
    r"my_stats_running_stats_state_t \*state.*?\n\}",
    re.DOTALL | re.MULTILINE,
)

text = header.read_text(encoding="utf-8")
if not stub_re.search(text):
    print(
        "ERROR: step() not found — the header changed",
        file=sys.stderr,
    )
    sys.exit(1)

patched = stub_re.sub(impl.read_text(encoding="utf-8").strip(), text)
header.write_text(patched, encoding="utf-8")
print(f"patched {header} with {impl_name}")
