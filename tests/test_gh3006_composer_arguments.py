"""A composer takes one positional argument, and no more (gh-3006).

Its ``tp_init`` reads ``segments`` out of ``args`` by hand. A second
positional was dropped without a word -- ``Mix(a, b)`` composed ``a`` alone
-- and so was a positional beside ``segments=``.

GATE, compiled, on the bundled ``composer_seams`` project: each is a
``TypeError``, and every spelling that was read still is.
"""

from __future__ import annotations

import importlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from _compilers import default_cc

SRC = Path(__file__).parent.parent / "src"
sys.path.insert(0, SRC.as_posix())

_NO_TOOLCHAIN = shutil.which("cmake") is None or default_cc() is None

_PROBE = """\
import json, sys
sys.path.insert(0, "src")
from studio.playlist.playlist import Mix, Track

t = Track(dur=4)
out = {}
for label, call in {
    "one": lambda: Mix(t),
    "keyword": lambda: Mix(segments=t),
    "fields": lambda: Mix(dur=4),
    "None": lambda: Mix(None, dur=4),
    "two": lambda: Mix(t, t),
    "None and one": lambda: Mix(None, t, dur=4),
    "both": lambda: Mix(t, segments=t),
}.items():
    try:
        call()
        out[label] = ""
    except TypeError as e:
        out[label] = str(e)
print(json.dumps(out))
"""


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
def test_a_composer_refuses_the_arguments_it_would_drop(tmp_path: Path):
    sys.path.insert(
        0, str(SRC / "just_makeit" / "examples" / "composer_seams")
    )
    try:
        sys.modules.pop("test", None)
        importlib.import_module("test").run(tmp_path)
    finally:
        sys.path.pop(0)
        sys.modules.pop("test", None)
    run = subprocess.run(
        [sys.executable, "-c", _PROBE],
        cwd=tmp_path / "studio",
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == 0, run.stderr[-2000:]
    one = "Mix() takes at most 1 positional argument"
    assert json.loads(run.stdout) == {
        "one": "",
        "keyword": "",
        "fields": "",
        "None": "",
        "two": f"{one} (2 given)",
        "None and one": f"{one} (2 given)",
        "both": "Mix() got segments by position and keyword",
    }
