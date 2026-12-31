"""gh-3194: ``destroy()`` on another thread while a ``consumed_fn`` call runs.

The binding asks ``consumed_fn`` how much input the kernel took. After a
GIL-free call it asked about ``self->handle``, which ``destroy()`` sets to
NULL before it waits for the call: the process died with SIGSEGV. The gates:

1. rendered: each shape asks about the handle the call saved, on the first
   statement after the call -- before anything that could run Python and let
   the waiting teardown free the state;
2. built and run: the object is destroyed while each shape is held in its
   kernel. A call that took all returns its result; a ``variable_output``
   call that did not raises with both counts; a list of records that would
   go round again raises ``destroyed``, with a fixed buffer and with a
   ``_max_out``, which the next pass would hand NULL.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from _compilers import default_cc
from _jmrun import run_cli
from test_gh2272_teardown_waits_for_nogil import (
    _HELPER,
    _PRELUDE,
    _PROBE_HEAD,
    _RUNNING,
    _SLEEP,
    _TRIP,
    _run_probe,
)

_REC = (
    'arg_type = "float"\nreturn_type = "div_t"\n'
    'result_fields = [{name = "quot", type = "int"}, '
    '{name = "rem", type = "int"}]\n'
)
_COPY = """
    size_t j = 0;
    for (; j < {n} && j < 3; j++) {{ {put} }}
    state->used = j;
    return j;"""
_PUT = "result[j].quot = (int)in[j]; result[j].rem = 0;"

#: name -> (its keys, its kernel). Every kernel takes at most three.
METHODS = {
    "vo": (
        'arg_type = "float[]"\nreturn_type = "float"\n'
        "variable_output = true\n",
        None,
    ),
    "recs": (
        _REC,
        "(void)max_results;" + _SLEEP + _COPY.format(n="n_in", put=_PUT),
    ),
    "beside": (
        _REC + 'params = [{name = "add", type = "int", default = "0"}]\n',
        "(void)max_results; (void)add;"
        + _SLEEP
        + _COPY.format(n="n_in", put=_PUT),
    ),
    "capped": (
        _REC,
        "(void)max_results;" + _SLEEP + _COPY.format(n="n_in", put=_PUT),
    ),
}


def _ok(*args: str, cwd: Path) -> None:
    r = run_cli(*args, cwd=cwd)
    assert r.returncode == 0, (args, r.stdout, r.stderr)


def _toml() -> str:
    out = (
        '[o]\narg_type = "void"\nreturn_type = "void"\nno_step = "true"\n'
        '[[o.state]]\nname = "used"\ntype = "size_t"\ndefault = "0"\n'
    )
    for name, (keys, impl) in METHODS.items():
        out += (
            f'[[o.methods]]\nname = "{name}"\n{keys}'
            'nogil = true\nconsumed_fn = "o_used"\n'
        )
        if impl:
            out += f"impl = '''{impl}'''\n"
    return out


@pytest.fixture(scope="module")
def proj(tmp_path_factory) -> Path:
    base = tmp_path_factory.mktemp("gh3194")
    _ok("new", "mp", "--no-c-prefix", cwd=base)
    root = base / "mp"
    frag = base / "frag.toml"
    frag.write_text(_toml(), encoding="utf-8")
    _ok("apply", str(frag), cwd=root)
    hdr = root / "native/inc/mp/o/o_core.h"
    text = hdr.read_text(encoding="utf-8")
    cut = text.rindex("#ifdef __cplusplus")
    hdr.write_text(
        text[:cut]
        + "size_t o_used(const o_state_t *state);\n"
        + "size_t o_capped_max_out(o_state_t *state, size_t n_in);\n"
        + text[cut:],
        encoding="utf-8",
    )
    _ok("apply", cwd=root)
    return root


def _ext(proj: Path) -> str:
    return _HELPER.sub(
        "", (proj / "native/src/o/o_ext.c").read_text(encoding="utf-8")
    )


@pytest.mark.parametrize("name", sorted(METHODS))
def test_it_asks_the_saved_handle_straight_after_the_call(proj, name):
    m = re.search(rf"^\w+_{name}\(.*?^}}$", _ext(proj), re.S | re.M)
    assert m, name
    # One for each path: `vo` has its `out=` one as well.
    tails = m[0].split("jm_inflight_leave(&self->_jm_inflight);")[1:]
    assert len(tails) == (2 if name == "vo" else 1), m[0]
    for tail in tails:
        ask = tail.index("o_used(_jm_h)")
        # Between the call and the question: jm's check for a pending error,
        # which returns, and the length `vo` compares with.
        between = re.sub(
            r"if \(PyErr_Occurred\(\)\) \{[^{}]*\}", "", tail[:ask]
        )
        assert "self->handle" not in between, between
        assert not re.search(
            r"Py_BuildValue|PyList_Append|PyMem_Free", between
        ), between
        assert "o_used(self->handle)" not in tail, tail


#: The call is held in the kernel until the teardown on the other thread has
#: observably refused new calls, which is when `self->handle` is NULL.
_DESTROYED = (
    _PROBE_HEAD
    + """
import numpy as np
name, n, kw = {ping}
kw = dict(out=np.empty(8, np.float32)) if kw else dict()
def call():
    try:
        got = getattr(w, name)(np.arange(n, dtype=np.float32), **kw)
        res["a"] = [int(g[0]) if isinstance(g, tuple) else int(g)
                    for g in got]
    except Exception as e:
        res["a"] = type(e).__name__ + ": " + str(e)
a = threading.Thread(target=call); a.start()
until(lambda: count("ENTERED") == 1, "the call in the kernel")
b = threading.Thread(target=w.{close}); b.start()
def refused():
    try:
        w.get_used()
    except RuntimeError:
        return True
    return False
until(refused, "the teardown refusing new calls")
held = b.is_alive() and count("LEFT") == 0
go(1)
a.join(); b.join()
print(res["a"], "held" if held else "gone")
"""
)


@pytest.mark.slow
@pytest.mark.skipif(
    shutil.which("cmake") is None or default_cc() is None,
    reason="no cmake / C compiler",
)
def test_destroy_during_the_call(proj):
    core = proj / "native/src/o/o_core.c"
    text = core.read_text(encoding="utf-8")

    def body(fn: str, c: str) -> None:
        nonlocal text
        text, n = re.subn(
            rf"^({fn}\([^)]*\))\n\{{.*?^\}}",
            lambda m: f"{m[1]}\n{{\n{c}\n}}",
            text,
            count=1,
            flags=re.S | re.M,
        )
        assert n == 1, (fn, text)

    (args,) = re.findall(r"^o_vo\(([^)]*)\)$", text, re.M)
    src, n = [a.split()[-1].lstrip("*") for a in args.split(",")][1:3]
    body("o_vo", _SLEEP + _COPY.format(n=n, put=f"out[j] = {src}[j];"))
    (args,) = re.findall(r"^o_vo_max_out\(([^)]*)\)$", text, re.M)
    body("o_vo_max_out", f"    (void)state;\n    return {args.split()[-1]};")
    at = re.search(r"^o_destroy\([^)]*\)\n\{\n", text, re.M)
    assert at, text
    text = text[: at.end()] + _TRIP + text[at.end() :]
    core.write_text(
        _PRELUDE
        + _RUNNING
        + text
        + "\nsize_t o_used(const o_state_t *state)\n"
        + "{\n    return state->used;\n}\n"
        # Reads the state, so that a NULL one is a crash and not a pass.
        + "\nsize_t o_capped_max_out(o_state_t *state, size_t n_in)\n"
        + "{\n    return state->used > 9 ? 0 : n_in;\n}\n",
        encoding="utf-8",
    )
    build = subprocess.run(
        ["make", f"PYTHON={sys.executable}"],
        cwd=proj,
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert build.returncode == 0, build.stderr[-3000:]
    for name, out in [("vo", 0), ("vo", 1)] + [
        (m, 0) for m in METHODS if m != "vo"
    ]:
        for n in (3, 5):
            got = _run_probe(
                proj,
                "from mp import O",
                "O()",
                "destroy",
                repr((name, n, out)),
                _DESTROYED,
            )
            assert got.endswith(" held"), (name, n, got)
            if n == 3:
                want = "[0, 1, 2]"
            elif name == "vo":
                want = "RuntimeError: O.vo: "
            else:
                want = "RuntimeError: O is destroyed"
            assert got.startswith(want), (name, n, out, got)
