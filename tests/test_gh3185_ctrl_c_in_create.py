"""gh-3185: Ctrl-C during a constructor that waits is ``KeyboardInterrupt``.

A ``create()`` that waits returns NULL when a signal interrupts it. Every
generated face then raised its own exception over the pending
``KeyboardInterrupt``, so a program that catches a refusal and tries again
could not be stopped.

GATES:

1. Compiled, one project: an object, its view, a handle, its factory and a
   capsule. The C ``create()`` gets a real ``SIGINT`` and returns NULL, as an
   interrupted wait does. ``KeyboardInterrupt`` comes out, the object it was
   for refuses use, a plain refusal keeps its own exception, and the next
   construction works.
2. Compiled, a composer: the constructor, ``from_json`` and ``from_file``.
3. Rendered: the two faces a build here does not reach, the delegated JSON
   factories and the composer bridge, ask before they raise.
4. ``jm apply`` brings the check to a constructor that is jm's own, and
   ``jm status --check`` names one that lacks it. In one the author edited,
   ``apply`` names it and ``--check`` passes.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _cmake import PYTHON3_ARG
from _compilers import default_cc
from _jmrun import run_cli
from just_makeit import _composer
from just_makeit import _config as C
from just_makeit._context._diagnostics import pending_error_c
from test_gh1711_composer_owned_pointer import (
    COMPOSER_TOML,
    PLAYLIST_C,
    PLAYLIST_H,
    build_project,
)

_NO_TOOLCHAIN = shutil.which("cmake") is None or default_cc() is None
needs_cc = pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")


def _ok(*args: str, cwd: Path) -> str:
    r = run_cli(*args, cwd=cwd)
    assert r.returncode == 0, (args, r.stdout, r.stderr)
    return r.stdout + r.stderr


def _run(cmd: list, cwd: Path) -> str:
    r = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=600,
        env={**os.environ, "PYTHONPATH": str(cwd / "src")},
    )
    assert r.returncode == 0, (cmd, r.stdout[-4000:], r.stderr[-4000:])
    return r.stdout


# -- 1. object, view, handle, factory, capsule ---------------------------------

#: mode 1 refuses; mode 2 is interrupted; anything else succeeds.
_FAILS = """\
    if (mode == 2)
        raise(SIGINT);
    if (mode == 1 || mode == 2)
        return NULL;
"""

_BACKING_H = {
    "hb": "typedef struct hb hb_t;\nhb_t *hb_open(int mode);\n"
    "hb_t *hb_reopen(int mode);\nvoid hb_close(hb_t *h);\n"
    "int hb_num(hb_t *h);\n",
    "cb": "typedef struct cb_state cb_state_t;\n"
    "cb_state_t *cb_create(int mode);\nvoid cb_destroy(cb_state_t *st);\n",
}
_BACKING_C = f"""\
#include <signal.h>
#include <stdlib.h>
#include "p/hb/hb_core.h"
#include "p/cb/cb_core.h"
struct hb {{ int n; }};
struct cb_state {{ int n; }};
hb_t *hb_open(int mode)
{{
{_FAILS}    return calloc(1, sizeof(hb_t));
}}
hb_t *hb_reopen(int mode) {{ return hb_open(mode); }}
void hb_close(hb_t *h) {{ free(h); }}
int hb_num(hb_t *h) {{ return h->n + 7; }}
cb_state_t *cb_create(int mode)
{{
{_FAILS}    return calloc(1, sizeof(cb_state_t));
}}
void cb_destroy(cb_state_t *st) {{ free(st); }}
"""
_MODE = {"name": "mode", "type": "int"}
_MODULES = {
    "hb": {
        "kind": "handle",
        "backing": "hb",
        "type_name": "Hb",
        "create_fn": "hb_open",
        "close_fn": "hb_close",
        "create_args": [_MODE],
        "factories": [
            {"name": "restore", "create_fn": "hb_reopen",
             "init_params": [_MODE]},
        ],
        "methods": [
            {"name": "num", "fn": "hb_num", "args": [], "returns": "int"},
        ],
        "extra_link_libs": ["backing_core"],
    },
    "cb": {
        "kind": "capsule",
        "backing": "cb",
        "init_params": [_MODE],
        "extra_link_libs": ["backing_core"],
    },
}  # fmt: skip

_PROBE = """
import json
from p.cb import cb
from p.dsp import Acc, Burst
from p.hb import hb

def outcome(f, *a):
    try:
        f(*a)
        return "made"
    except BaseException as e:
        return type(e).__name__

faces = {"object": Acc, "view": Burst, "handle": hb.Hb,
         "factory": hb.restore, "capsule": cb.cb_create}
out = {n: [outcome(f, m) for m in (2, 1, 0)] for n, f in faces.items()}

# The object a stopped __init__ was for holds nothing, and says so. The
# handle is a live one initialised again: its first state is closed by then.
half = hb.Hb(0)
out["half"] = [outcome(half.__init__, 2), outcome(half.num)]
half = Acc.__new__(Acc)
out["half object"] = [outcome(half.__init__, 2), outcome(half.reset)]
print(json.dumps(out))
"""


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> Path:
    if _NO_TOOLCHAIN:
        pytest.skip("no cmake / C compiler")
    root = tmp_path_factory.mktemp("gh3185")
    _ok("new", "p", "--no-c-prefix", cwd=root)
    proj = root / "p"
    _ok("module", "dsp", cwd=proj)
    _ok(
        "object", "acc", "--module", "dsp", "--state", "k:int:0",
        "--init-param", "mode:int:0", cwd=proj,
    )  # fmt: skip
    _ok(
        "view", "acc", "Burst", "--module", "dsp",
        "--create-fn", "acc_create_burst", cwd=proj,
    )  # fmt: skip
    for name, text in _BACKING_H.items():
        inc = proj / "native/inc/p" / name
        inc.mkdir(parents=True)
        guard = f"{name.upper()}_CORE_H"
        (inc / f"{name}_core.h").write_text(
            f"#ifndef {guard}\n#define {guard}\n{text}#endif\n", "utf-8"
        )
    backing = proj / "native/src/backing"
    backing.mkdir(parents=True)
    (backing / "backing.c").write_text(_BACKING_C, "utf-8")
    (backing / "CMakeLists.txt").write_text(
        "add_library(backing_core OBJECT backing.c)\n"
        "target_include_directories(backing_core PUBLIC"
        " ${CMAKE_SOURCE_DIR}/native/inc)\n",
        "utf-8",
    )
    cfg = C.load(proj)
    cfg["project"]["c_deps"] = ["backing"]
    cfg["module"].update(_MODULES)
    C.save(proj, cfg)
    _ok("apply", cwd=proj)
    core = proj / "native/src/acc/acc_core.c"
    text = "#include <signal.h>\n" + core.read_text("utf-8")
    for fn in ("acc_create", "acc_create_burst"):
        text, n = re.subn(
            rf"^({fn}\(int mode\)\n)\{{.*?^\}}",
            lambda m: (
                f"{m[1]}{{\n{_FAILS}"
                "    return calloc(1, sizeof(acc_state_t));\n}"
            ),
            text,
            flags=re.M | re.S,
        )
        assert n == 1, (fn, text)
    core.write_text(text, "utf-8")
    _run(["cmake", "-S", ".", "-B", "build", PYTHON3_ARG], proj)
    _run(["cmake", "--build", "build", "--parallel", "4"], proj)
    return proj


def test_ctrl_c_comes_out_as_itself(built: Path) -> None:
    got = json.loads(_run([sys.executable, "-c", _PROBE], built))
    stop = "KeyboardInterrupt"
    assert got == {
        "object": [stop, "MemoryError", "made"],
        "view": [stop, "MemoryError", "made"],
        "handle": [stop, "RuntimeError", "made"],
        "factory": [stop, "ValueError", "made"],
        "capsule": [stop, "MemoryError", "made"],
        "half": [stop, "RuntimeError"],
        "half object": [stop, "RuntimeError"],
    }


# -- 2. a composer -------------------------------------------------------------

_CREATE = "playlist_create (const track_t *tracks, size_t n, int repeat, "
_COMPOSER_PROBE = """
import json, os, tempfile
from studio.playlist.playlist import Clip, Mix, Track

def outcome(f, *a):
    try:
        f(*a).close()
        return "made"
    except BaseException as e:
        return type(e).__name__

def mix(gain):
    return Mix(Track.sum(Clip(gain=gain), dur=1))

m = mix(1.0)
doc = json.loads(m.to_json())
m.close()
doc["segments"][0]["sources"][0]["gain"] = 2000.0
bad = json.dumps(doc)
fd, path = tempfile.mkstemp(suffix=".json")
with os.fdopen(fd, "w") as fh:
    fh.write(bad)
try:
    print(json.dumps([outcome(mix, 2000.0), outcome(Mix.from_json, bad),
                      outcome(Mix.from_file, path), outcome(mix, 1.0)]))
finally:
    os.unlink(path)
"""


@needs_cc
def test_a_composer_does_the_same(tmp_path: Path) -> None:
    at = PLAYLIST_C.index("{\n", PLAYLIST_C.index(_CREATE)) + 2
    core = (
        "#include <signal.h>\n"
        + PLAYLIST_C[:at]
        + "  if (n && tracks[0].n_sources && tracks[0].sources[0].gain > 1000.)"
        "\n    {\n      raise (SIGINT);\n      return NULL;\n    }\n"
        + PLAYLIST_C[at:]
    )
    root = build_project(tmp_path / "studio", PLAYLIST_H, core, COMPOSER_TOML)
    got = json.loads(_run([sys.executable, "-c", _COMPOSER_PROBE], root))
    assert got == ["KeyboardInterrupt"] * 3 + ["made"]


# -- 3. rendered ---------------------------------------------------------------


@pytest.mark.parametrize("why", [False, True])
def test_a_delegated_json_factory_asks_first(why: bool) -> None:
    c = _composer._factory_refusal_c("m", "m_load", "json", "OSError", why)
    head, tail = c.split("    if (!st) {\n")
    assert tail.startswith(pending_error_c("return NULL;")), c


@pytest.mark.parametrize("extra", [{}, {"bridge_error_fn": "why_not"}])
def test_the_composer_bridge_asks_first(extra: dict) -> None:
    c = _composer._bridge_refusal_c({"bridge_fn": "bridge", **extra})
    assert c.startswith(pending_error_c("return -1;", 12)), c


# -- 4. a kept constructor -----------------------------------------------------


def test_apply_brings_it_to_a_kept_constructor(tmp_path: Path) -> None:
    _ok("new", "p", cwd=tmp_path)
    proj = tmp_path / "p"
    _ok("module", "dsp", cwd=proj)
    _ok("object", "acc", "--module", "dsp", cwd=proj)
    frag = proj / "native/src/dsp/dsp_ext_acc.c"
    text = frag.read_text("utf-8")
    check = pending_error_c("return -1;")
    assert text.count(check) == 1
    frag.write_text(text.replace(check, ""), "utf-8")
    r = run_cli("status", "--check", cwd=proj)
    assert r.returncode != 0, r.stdout
    assert "keeps a pending Ctrl-C" in r.stdout, r.stdout
    _ok("apply", cwd=proj)
    assert frag.read_text("utf-8") == text
    _ok("status", "--check", cwd=proj)


def test_an_edited_constructor_is_named_not_failed(tmp_path: Path) -> None:
    _ok("new", "p", cwd=tmp_path)
    proj = tmp_path / "p"
    _ok("module", "dsp", cwd=proj)
    _ok("object", "acc", "--module", "dsp", cwd=proj)
    frag = proj / "native/src/dsp/dsp_ext_acc.c"
    text = frag.read_text("utf-8")
    check = pending_error_c("return -1;")
    head = "    if (!self->handle) {\n" + check
    assert text.count(head) == 1
    mine = text.replace(
        head, "    (void)self; /* mine */\n" + head.replace(check, "")
    )
    frag.write_text(mine, "utf-8")
    assert "pending Ctrl-C" in _ok("apply", cwd=proj)
    assert frag.read_text("utf-8") == mine
    _ok("status", "--check", cwd=proj)
