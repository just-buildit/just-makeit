"""gh-3188, gh-3189: a paced ``stream()`` ends on a stop, and warns again.

After a library's own stop its clock no longer waits, so the generated
iterator handed out blocks unpaced, for ever on a continuous composition.
And with ``block_seconds`` the warning for ``realtime=1.0`` was computed on
the block already cut to one sample, so it was never given.

GATES, compiled:

1. A continuous composition, paced; another thread sets the stop: the loop
   ends by itself, without an exception, and a new loop ends at once too.
   Unpaced, ``stream()`` does not ask.
2. A block left out warns below ``1 / block_seconds`` Hz and names the time
   one sample takes; at and above it, it does not. A block that is given is
   judged by its own length, as before.
3. Rendered: without the keys, neither piece is there.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _compilers import default_cc
from _jmrun import run_cli
from just_makeit import _composer
from just_makeit import _config as C
import test_composer_codegen as codegen
from test_gh2346_composer_capsule import _cmake, _same_second_as_the_build
from test_gh2380_composer_compiled import _build as _seams

_NO_TOOLCHAIN = shutil.which("cmake") is None or default_cc() is None

#: A clock that stops waiting once the stop is set, as an interruptible
#: sleep does. Its wait is short and holds no GIL.
_CLOCK = """
static volatile int pl_stop_flag;
void pl_stop (void) { pl_stop_flag = 1; }
int pl_stopped (void) { return pl_stop_flag; }
void *pl_clock (double fs, int x) { (void) fs; (void) x; return malloc (1); }
void
pl_pace (void *c, size_t n)
{
  (void) c;
  (void) n;
  for (volatile long i = 0; !pl_stop_flag && i < 2000000; i++)
    ;
}
void pl_clock_free (void *c) { free (c); }
"""

_PROBE = """
import ctypes, json, sys, threading, warnings
sys.path.insert(0, "src")
import studio.playlist.playlist as ext
from studio.playlist.playlist import Mix, Track

lib = ctypes.PyDLL(ext.__file__)
LIMIT = 200000

def warned(*a, **k):
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        Mix([Track(dur=5000)]).stream(*a, **k)
    return [str(x.message) for x in w]

def blocks(**k):
    n = 0
    for _ in Mix([Track(dur=50)], continuous=True).stream(10, **k):
        n += 1
        if n == LIMIT:
            break
    return n

out = {
    "low": warned(realtime=1.0),
    "edge_below": warned(realtime=9.9),
    "edge": warned(realtime=10.0),
    "true_1k": warned(realtime=1000.0),
    "given_long": warned(100, realtime=1.0),
    "given_short": warned(1, realtime=1.0),
}
threading.Timer(0.3, lib.pl_stop).start()
n = blocks(realtime=1000.0)
out["ended"] = 1 < n < LIMIT
out["again"] = blocks(realtime=1000.0)
out["unpaced"] = blocks() == LIMIT
print(json.dumps(out))
"""


@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
def test_built_and_run(tmp_path: Path) -> None:
    proj = _seams(tmp_path)
    inc = next(proj.glob("native/inc/**/playlist/playlist_core.h"))
    text = inc.read_text("utf-8")
    eol = text.index("\n", text.rindex("#include")) + 1
    inc.write_text(
        text[:eol] + "void *pl_clock (double fs, int x);\n"
        "void pl_pace (void *c, size_t n);\n"
        "void pl_clock_free (void *c);\n" + text[eol:],
        "utf-8",
    )
    (inc.parent / "stop.h").write_text(
        "#ifndef STOP_H\n#define STOP_H\n"
        "void pl_stop (void);\nint pl_stopped (void);\n#endif\n",
        "utf-8",
    )
    core = proj / "native/src/backing/playlist_core.c"
    core.write_text(core.read_text("utf-8") + _CLOCK, "utf-8")
    cfg = C.load(proj)
    cfg["module"]["playlist"]["composer"] = {
        "stream": True,
        "realtime": {
            "clock_create": "pl_clock",
            "pace": "pl_pace",
            "destroy": "pl_clock_free",
            "block_seconds": 0.1,
            "stopped": "pl_stopped",
            "stopped_header": inc.parent.relative_to(
                proj / "native/inc"
            ).as_posix()
            + "/stop.h",
        },
    }
    C.save(proj, cfg)
    r = run_cli("apply", cwd=proj)
    assert r.returncode == 0, r.stdout + r.stderr
    _same_second_as_the_build(proj)
    _cmake(proj, "--build", "build", "--parallel", "4", "--clean-first")
    r = subprocess.run(
        [sys.executable, "-c", _PROBE],
        cwd=proj,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    got = json.loads(r.stdout)
    assert got["ended"] and got["unpaced"], got
    # The stop is still set: the first wait of a new loop ends it.
    assert got["again"] == 0, got
    (low,) = got["low"]
    assert "one sample would take 1 s" in low and "SAMPLE RATE" in low, low
    (below,) = got["edge_below"]
    assert "one sample would take 0.101 s" in below, below
    assert got["edge"] == got["true_1k"] == got["given_short"] == [], got
    (given,) = got["given_long"]
    assert "first block of 100 would take 100 s" in given, given


def test_without_the_keys_neither_is_rendered() -> None:
    cfg = codegen.TestRealtimeStream()._rt_cfg()
    plain = _composer.render_ext(cfg, "wfm_compose")
    assert "_derived" not in plain and "/* stopped" not in plain
    rt = cfg["module"]["wfm_compose"]["composer"]["realtime"]
    rt["stopped"] = "lib_stopped"
    text = _composer.render_ext(cfg, "wfm_compose")
    stop = text[text.index("        if (lib_stopped()) {") :]
    assert plain == text.replace(stop[: stop.index("        }\n") + 10], "")
