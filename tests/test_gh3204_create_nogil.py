"""gh-3204: ``create_nogil = true`` releases the GIL across a constructor.

A ``create()`` that waits ran with the GIL held, so a thread of the same
program that was to send it the first bytes never ran, and both stood still.

GATES:

1. Compiled, one module with an object and its view, and a standalone object.
   Each ``create()`` waits for a byte on a pipe that another Python thread
   writes. With the key it returns; the view and the object each state their
   own. A refusal, an omitted array, a path and a dtype dispatch still work,
   and an error the C code left set is raised though it returned a state.
2. The released block calls nothing of Python's.
3. Turned on or off in the manifest, ``jm apply`` re-renders a constructor
   that is jm's own, and ``jm status --check`` reports one that is not. A
   release the author wrote is left alone.
4. Without the key the constructor is what it was.
"""

from __future__ import annotations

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
from just_makeit import _config as C

_NO_TOOLCHAIN = shutil.which("cmake") is None or default_cc() is None
needs_cc = pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
posix = pytest.mark.skipif(os.name == "nt", reason="waits on a pipe's fd")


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
        timeout=300,
        env={**os.environ, "PYTHONPATH": str(cwd / "src")},
    )
    assert r.returncode == 0, (cmd, r.stdout[-4000:], r.stderr[-4000:])
    return r.stdout


_PARAMS = [
    {"name": "fd", "type": "int"},
    {"name": "path", "type": "path"},
    {"name": "taps", "type": "float[]", "default": "[]"},
]
_ROW = {
    "no_step": "true",
    "no_state": "true",
    "create_error": "ValueError",
    "create_error_message": "refused",
}


def _project(tmp: Path, *, on: bool = True) -> Path:
    """Module ``dsp`` with ``rd`` and its view ``Late``, and ``solo``."""
    _ok("new", "p", cwd=tmp)
    root = tmp / "p"
    cfg = C.load(root)
    cfg.setdefault("module", {})["dsp"] = {"objects": ["rd"]}
    for name in ("rd", "solo"):
        cfg[name] = {**_ROW, "init_params": [dict(p) for p in _PARAMS]}
    for name in ("rd", "solo"):
        if on:
            cfg[name]["create_nogil"] = True
    view = {
        "class_name": "Late",
        "module": "dsp",
        "create_fn": "rd_late",
        "init_params": [
            {"name": "fd", "type": "int"},
            {
                "name": "x",
                "type": "float[]",
                "real_type": "double",
                "real_create_fn": "rd_late_d",
            },
        ],
    }
    if on:
        view["create_nogil"] = True
    cfg["rd"]["views"] = [view]
    C.save(root, cfg)
    _ok("apply", cwd=root)
    return root


def _set_key(root: Path, on: bool) -> None:
    cfg = C.load(root)
    for row in (cfg["rd"], cfg["solo"], cfg["rd"]["views"][0]):
        row.pop("create_nogil", None)
        if on:
            row["create_nogil"] = True
    C.save(root, cfg)


def _bindings(root: Path) -> "dict[str, Path]":
    """The file each class's ``tp_init`` is in."""
    got = {}
    for path in sorted((root / "native" / "src").rglob("*.c")):
        for cls in re.findall(
            r"^(\w+)_init\(\w+Object \*self",
            path.read_text(encoding="utf-8"),
            re.M,
        ):
            got[cls] = path
    return got


def _init_of(text: str, cls: str) -> str:
    at = re.search(rf"^{cls}_init\(", text, re.M).start()
    return text[at : text.index("\n}", at)]


def _inits(root: Path) -> "dict[str, str]":
    return {
        c: _init_of(p.read_text(encoding="utf-8"), c)
        for c, p in _bindings(root).items()
    }


# -- 2, 4. rendered ------------------------------------------------------------


def test_the_released_block_calls_nothing_of_pythons(tmp_path):
    inits = _inits(_project(tmp_path))
    assert len(inits) == 3, inits.keys()
    calls = 0
    for cls, body in inits.items():
        blocks = re.findall(
            r"Py_BEGIN_ALLOW_THREADS\n(.*?)Py_END_ALLOW_THREADS", body, re.S
        )
        assert blocks, (cls, body)
        for b in blocks:
            calls += 1
            assert not re.search(r"\bPy|self", b), (cls, b)
        # No constructor call is left outside a block.
        assert not re.search(r"self->handle = \w+\(", body), (cls, body)
    # The object, the standalone one, and both of the view's dispatch.
    assert calls == 4


def test_off_is_byte_for_byte_what_it_was(tmp_path):
    inits = _inits(_project(tmp_path, on=False))
    assert len(inits) == 3
    for body in inits.values():
        assert "ALLOW_THREADS" not in body
        assert "_jm_new" not in body
        assert re.search(r"self->handle = \w+\(", body)


def test_a_view_and_its_parent_each_state_their_own(tmp_path):
    root = _project(tmp_path)
    cfg = C.load(root)
    del cfg["rd"]["create_nogil"]
    C.save(root, cfg)
    _ok("apply", cwd=root)
    inits = _inits(root)
    late = next(v for k, v in inits.items() if k.startswith("Late"))
    rd = next(v for k, v in inits.items() if k.startswith("Rd"))
    assert "Py_BEGIN_ALLOW_THREADS" in late
    assert "Py_BEGIN_ALLOW_THREADS" not in rd


# -- 3. the key on a project that exists ---------------------------------------


@pytest.mark.parametrize("on", [True, False])
def test_apply_brings_a_change_to_every_constructor(tmp_path, on):
    root = _project(tmp_path, on=not on)
    before = _inits(root)
    _set_key(root, on)
    r = run_cli("status", "--check", cwd=root)
    assert r.returncode != 0, r.stdout
    assert "create_nogil is " + ("on" if on else "off") in r.stdout + r.stderr
    _ok("apply", cwd=root)
    after = _inits(root)
    assert before.keys() == after.keys()
    for cls, body in after.items():
        assert ("Py_BEGIN_ALLOW_THREADS" in body) is on, (cls, body)
    _ok("status", "--check", cwd=root)
    assert C.load(root)["rd"].get("create_nogil", False) is on


def _edit_rd(root: Path, edit) -> Path:
    cls, path = next(
        (c, p) for c, p in _bindings(root).items() if c.startswith("Rd")
    )
    text = path.read_text(encoding="utf-8")
    body = _init_of(text, cls)
    new = edit(body)
    assert new != body
    path.write_text(text.replace(body, new), encoding="utf-8")
    return path


def test_an_edited_constructor_is_reported_and_kept(tmp_path):
    root = _project(tmp_path, on=False)
    path = _edit_rd(
        root,
        lambda b: b.replace("    return 0;", "    mine();\n    return 0;"),
    )
    _set_key(root, True)
    r = run_cli("apply", cwd=root)
    assert "create_nogil is on in the manifest, off here" in (
        r.stdout + r.stderr
    )
    assert "mine();" in path.read_text(encoding="utf-8")
    assert run_cli("status", "--check", cwd=root).returncode != 0


def test_a_release_the_author_wrote_is_left_alone(tmp_path):
    root = _project(tmp_path, on=False)

    def edit(body: str) -> str:
        return re.sub(
            r"( +)(self->handle = \w+\(.*?\);)",
            r"\1Py_BEGIN_ALLOW_THREADS\n\1\2\n\1Py_END_ALLOW_THREADS",
            body,
            count=1,
            flags=re.S,
        )

    path = _edit_rd(root, edit)
    for on in (False, True):
        _set_key(root, on)
        kept = path.read_text(encoding="utf-8")
        r = run_cli("apply", cwd=root)
        # The view's, which nobody edited, does follow the manifest.
        said = (r.stdout + r.stderr).splitlines()
        assert not [
            s for s in said if path.name in s and "create_nogil is" in s
        ]
        assert path.read_text(encoding="utf-8") == kept


def test_script_says_what_it_cannot_replay(tmp_path):
    out = _ok("script", cwd=_project(tmp_path))
    assert "[rd] create_nogil = true has no CLI flag" in out
    assert "'Late' create_nogil = true has no CLI flag" in out


def test_a_value_that_is_no_flag_is_refused(tmp_path):
    root = _project(tmp_path, on=False)
    cfg = C.load(root)
    cfg["rd"]["create_nogil"] = "yes"
    C.save(root, cfg)
    r = run_cli("apply", cwd=root)
    assert r.returncode != 0
    assert "create_nogil" in r.stderr


# -- 1. compiled ---------------------------------------------------------------

#: Waits for a byte. 'n' is refused; 'e' leaves a Python error and succeeds.
_WAIT = """\
#include <Python.h>
#include <stdlib.h>
#include <unistd.h>
static int
wait_byte(int fd)
{
    char c = 0;
    if (read(fd, &c, 1) != 1 || c == 'n')
        return 0;
    if (c == 'e') {
        PyGILState_STATE g = PyGILState_Ensure();
        PyErr_SetString(PyExc_OSError, "left set");
        PyGILState_Release(g);
    }
    return 1;
}
"""

_PROBE = """
import os, sys, threading, time
import numpy as np
from p.dsp import Late, Rd
from p.solo import Solo

def sent(byte, make):
    r, w = os.pipe()
    def send():
        time.sleep(0.05)
        os.write(w, byte)
    t = threading.Thread(target=send)
    t.start()
    try:
        make(r)
        return "ok"
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    finally:
        t.join(); os.close(r); os.close(w)

f32, f64 = np.zeros(3, "f4"), np.zeros(3, "f8")
for name, make in {
    "rd": lambda fd: Rd("a/b", fd=fd),
    "rd taps": lambda fd: Rd("a/b", fd=fd, taps=f32),
    "solo": lambda fd: Solo("a/b", fd=fd),
    "late f32": lambda fd: Late(f32, fd=fd),
    "late f64": lambda fd: Late(f64, fd=fd),
}.items():
    print(name, [sent(b, make) for b in (b"y", b"n", b"e")], flush=True)
"""


@needs_cc
@posix
def test_another_thread_runs_while_create_waits(tmp_path):
    root = _project(tmp_path)
    for name in ("rd", "solo"):
        path = next((root / "native" / "src").rglob(f"{name}_core.c"))
        text = path.read_text(encoding="utf-8")
        # Each constructor waits, then succeeds.
        text, n = re.subn(
            r"(^(\w*_state_t) \*\s*\w+\([^)]*\bfd\b[^)]*\)\s*\{\n)",
            r"\1    return wait_byte(fd) ? calloc(1, sizeof(\2)) : NULL;\n",
            text,
            flags=re.M,
        )
        assert n == (3 if name == "rd" else 1), text
        path.write_text(_WAIT + text, encoding="utf-8")
    inc = subprocess.run(
        [sys.executable, "-c",
         "import sysconfig; print(sysconfig.get_paths()['include'])"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    _run(
        ["cmake", "-S", ".", "-B", "build", PYTHON3_ARG,
         f"-DCMAKE_C_FLAGS=-I{inc}", "-DBUILD_TESTING=OFF"],
        root,
    )  # fmt: skip
    # Only the extensions: the C bench and test link the core without Python.
    _run(["cmake", "--build", "build", "-j2", "--target", "dsp", "solo"], root)
    want = "['ok', 'ValueError: refused', 'OSError: left set']"
    out = _run([sys.executable, "-c", _PROBE], root)
    assert out.splitlines() == [
        f"{n} {want}"
        for n in ("rd", "rd taps", "solo", "late f32", "late f64")
    ]
