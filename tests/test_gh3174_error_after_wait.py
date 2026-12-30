"""gh-3174: a Python error a GIL-free kernel left set is the call's outcome.

A C library that waits can take the GIL at each slice and run
``PyErr_CheckSignals()``, so that Ctrl-C ends the wait. The generated code
went straight on to the result: a ``KeyboardInterrupt`` surfaced as
``SystemError``, or a status table's exception replaced it. And the library
had nowhere to install that stop check, so a module names a C function its
``PyInit_`` ends by calling: ``module_init_fn``.

GATES:

1. Rendered: in every kind, the statement after a released call's
   ``jm_inflight_leave`` is the check, and it releases what the call holds.
2. Compiled, a module object: one kernel per shape stops with
   ``KeyboardInterrupt`` through a hook that ``module_init_fn`` installed.
   The error arrives as itself, no reference is lost, and the next call
   works.
3. Compiled, a composer: ``execute``, ``compose`` and ``stream()``.
4. ``module_init_fn``: a non-zero return fails the import, with its own
   error or a default one; every kind calls it; a bad name is refused.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _compilers import default_cc
from _jmrun import run_cli
from just_makeit import _capsule, _composer, _handle, _procglobal
from just_makeit import _config as C
from test_capsule_codegen import _cfg as _capsule_cfg
from test_composer_codegen import TestRealtimeStream, _gen_cfg
from test_gh2272_teardown_waits_for_nogil import _HELPER

_NO_TOOLCHAIN = shutil.which("cmake") is None or default_cc() is None


def _ok(*args: str, cwd: Path) -> str:
    r = run_cli(*args, cwd=cwd)
    assert r.returncode == 0, (args, r.stdout, r.stderr)
    return r.stdout + r.stderr


# -- 1. rendered ---------------------------------------------------------------

_LEAVE = re.compile(
    r"jm_inflight_leave\(&\w+->_jm_inflight\);\n"
    r"(\s*if \(PyErr_Occurred\(\)\) \{\n(?:(.*)\n)??\s*return NULL;\n)?"
)


def _held(c: str) -> "list[str | None]":
    """What each released call gives back on an error; ``None``: no check."""
    return [
        (m[2] or "").strip() if m[1] else None
        for m in _LEAVE.finditer(_HELPER.sub("", c))
    ]


def _ring() -> dict:
    arr = {"name": "x", "type": "float[]"}
    n = {"name": "n", "type": "size_t"}
    rows = [
        {"name": "nil", "fn": "r_nil", "args": []},
        {"name": "num", "fn": "r_num", "args": [], "returns": "int"},
        {"name": "read", "fn": "r_read", "args": [n], "returns": "float[]"},
        {"name": "put", "fn": "r_put", "args": [arr], "returns": "size_t"},
        {
            "name": "send",
            "fn": "r_send",
            "args": [arr],
            "returns": "int",
            "status_return": True,
        },
        {
            "name": "run",
            "fn": "r_run",
            "args": [
                arr,
                {"name": "out", "type": "float[]", "writable": True},
            ],
            "returns": "float[]",
        },
        {
            "name": "all",
            "fn": "r_all",
            "args": [],
            "returns": "float[]",
            "out_len_fn": "r_len",
        },
        {
            "name": "blob",
            "fn": "r_blob",
            "args": [],
            "returns": "bytes",
            "out_len_fn": "r_len",
        },
        {
            "name": "open",
            "fn": "r_open",
            "args": [{"name": "p", "type": "path"}],
        },
    ]
    return {
        "project": {"name": "p"},
        "module": {
            "ring": {
                "kind": "handle",
                "backing": "ring",
                "header": "p/ring.h",
                "handle_type": "ring_t",
                "type_name": "Ring",
                "create_fn": "r_new",
                "close_fn": "r_free",
                "create_args": [],
                "methods": [{**r, "nogil": True} for r in rows],
            }
        },
    }


def test_a_handle_checks_and_releases() -> None:
    x = "Py_DECREF(x_arr);"
    assert _held(_handle.render_ext(_ring(), "ring")) == [
        "",
        "",
        "Py_DECREF(arr);",
        x,
        x,
        f"{x} Py_DECREF(out_arr);",
        "Py_DECREF(arr);",
        "PyMem_Free(_buf);",
        "Py_XDECREF(p);",
    ]


def test_every_other_kind_checks() -> None:
    cap = _capsule_cfg()
    ((name, mod),) = cap["module"].items()
    for m in mod["methods"]:
        m["nogil"] = "true"
    rt = TestRealtimeStream()._rt_cfg()
    for text in (
        _capsule.render_ext(cap, name),
        _composer.render_composer_type(rt, "wfm_compose"),
        _composer.render_source_type(_gen_cfg(), "wfm_compose"),
    ):
        held = _held(text)
        assert held and None not in held, held


# -- 2. compiled: a module object, and the hook its init installs --------------

#: The stop: the core calls what `module_init_fn` installed, and gives up.
_HOOK_H = "extern int (*p_stop)(void);\nenum { W_STOPPED = 1 };\n"
_HOOK_C = "int (*p_stop)(void);\n"
_STOPPED = "p_stop && p_stop()"

_EXTRA = """\
static int
raise_it(void)
{
    PyGILState_STATE g = PyGILState_Ensure();
    PyErr_SetNone(PyExc_KeyboardInterrupt);
    PyGILState_Release(g);
    return 1;
}

static int armed;
static int
stop(void)
{
    return armed ? raise_it() : 0;
}

static PyObject *
W_arm(PyObject *self, PyObject *arg)
{
    (void)self;
    armed = PyObject_IsTrue(arg);
    Py_RETURN_NONE;
}
"""

_INIT = """\
int
dsp_module_init(PyObject *m)
{
    const char *how = getenv("P_INIT");
    p_stop = stop;
    if (how && *how == 'e')
        PyErr_SetString(PyExc_OSError, "no stop check");
    if (how && *how)
        return -1;
    return PyModule_AddIntConstant(m, "installed", 1);
}
"""

_METHODS = """
[[w.extra_methods]]
name = "arm"
fn = "W_arm"
flags = "METH_O"

[[w.methods]]
name = "scalar"
arg_type = "void"
return_type = "int"
nogil = true

[[w.methods]]
name = "status"
arg_type = "void"
return_type = "int"
status_return = true
nogil = true
status_errors = [{status = "W_STOPPED", error = "ValueError", message = "row"}]
params = [{name = "x", type = "float[]"}]

[[w.methods]]
name = "block"
arg_type = "float[]"
return_type = "float"
variable_output = true
nogil = true

[[w.methods]]
name = "lend"
arg_type = "void"
return_type = "float"
borrow = true
nogil = true
params = [{name = "n", type = "size_t"}]
"""

#: Each kernel's body: what a stopped call returns, then what a whole one does.
_BODIES = {
    "scalar": f"    (void)state;\n    return ({_STOPPED}) ? -1 : 7;\n",
    "status": "    (void)state; (void)x; (void)x_len;\n"
    f"    return ({_STOPPED}) ? W_STOPPED : 0;\n",
    "block_max_out": "    (void)state;\n    return n_in;\n",
    "block": f"    (void)state;\n    if ({_STOPPED}) return 0;\n"
    "    for (size_t i = 0; i < n_in; i++) out[i] = in[i];\n"
    "    return n_in;\n",
    "lend": "    static float buf[8];\n    (void)state; (void)n;\n"
    f"    return ({_STOPPED}) ? NULL : buf;\n",
}

_PROBE = """
import json, sys
import numpy as np
sys.path.insert(0, "src")
import p.dsp
from p.dsp import W
import p.dsp.dsp as ext

w = W()
x = np.ones(8, np.float32)
out = np.zeros(8, np.float32)
calls = {
    "scalar": lambda: w.scalar(),
    "status": lambda: w.status(x),
    "block": lambda: len(w.block(x)),
    "block_out": lambda: len(w.block(x, out=out)),
    "lend": lambda: len(w.lend(8)),
}
res = {}
for name, f in calls.items():
    before = sys.getrefcount(x), sys.getrefcount(out)
    w.arm(True)
    got = []
    for _ in range(50):
        try:
            got.append(repr(f()))
        except BaseException as e:
            got.append(type(e).__name__)
    w.arm(False)
    res[name] = [
        sorted(set(got)),
        f(),
        (sys.getrefcount(x), sys.getrefcount(out)) == before,
    ]
print(json.dumps([ext.installed, res]))
"""


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> Path:
    if _NO_TOOLCHAIN:
        pytest.skip("no cmake / C compiler")
    root = tmp_path_factory.mktemp("gh3174")
    _ok("new", "p", "--no-c-prefix", cwd=root)
    proj = root / "p"
    _ok("module", "dsp", cwd=proj)
    _ok("object", "w", "--module", "dsp", "--state", "k:int:0", cwd=proj)
    frag = proj / "objects/w.toml"
    frag.write_text(frag.read_text("utf-8") + _METHODS, "utf-8")
    mod = proj / "modules/dsp.toml"
    text = mod.read_text("utf-8")
    head = "[module.dsp]\n"
    assert text.count(head) == 1, text
    mod.write_text(
        text.replace(head, head + 'module_init_fn = "dsp_module_init"\n'),
        "utf-8",
    )
    src = proj / "native/src/dsp"
    (src / "dsp_ext_w_extra.c").write_text(_EXTRA, "utf-8")
    (src / "dsp_ext_extra.c").write_text(_INIT, "utf-8")
    _ok("apply", cwd=proj)
    hdr = proj / "native/inc/p/w/w_core.h"
    text = hdr.read_text("utf-8")
    eol = text.index("\n", text.rindex("#include")) + 1
    hdr.write_text(text[:eol] + _HOOK_H + text[eol:], "utf-8")
    core = proj / "native/src/w/w_core.c"
    text = core.read_text("utf-8")
    for fn, body in _BODIES.items():
        pat = re.compile(rf"^(w_{fn}\([^)]*\))\n\{{.*?^\}}", re.M | re.S)
        text, n = pat.subn(lambda m, b=body: f"{m[1]}\n{{\n{b}}}", text)
        assert n == 1, (fn, text)
    core.write_text(text + "\n" + _HOOK_C, "utf-8")
    r = subprocess.run(
        ["make", f"PYTHON={sys.executable}"],
        cwd=proj,
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert r.returncode == 0, (r.stdout + r.stderr)[-4000:]
    return proj


def _python(proj: Path, code: str, **env: str) -> subprocess.CompletedProcess:
    import os

    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=proj,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, **env},
    )


def test_the_error_arrives_as_itself(built: Path) -> None:
    r = _python(built, _PROBE)
    assert r.returncode == 0, r.stdout + r.stderr
    installed, res = json.loads(r.stdout)
    assert installed == 1
    stop = ["KeyboardInterrupt"]
    assert res == {
        "scalar": [stop, 7, True],
        "status": [stop, None, True],
        "block": [stop, 8, True],
        "block_out": [stop, 8, True],
        "lend": [stop, 8, True],
    }


@pytest.mark.parametrize(
    "how, said",
    [
        ("e", "OSError: no stop check"),
        ("x", "ImportError: dsp_module_init() failed"),
    ],
)
def test_a_failing_init_fails_the_import(
    built: Path, how: str, said: str
) -> None:
    r = _python(
        built,
        "import sys; sys.path.insert(0, 'src'); import p.dsp.dsp",
        P_INIT=how,
    )
    assert r.returncode == 1, r.stdout + r.stderr
    assert r.stderr.strip().splitlines()[-1] == said, r.stderr


def test_the_tree_is_settled(built: Path) -> None:
    r = run_cli("status", "--check", cwd=built)
    assert r.returncode == 0, r.stdout + r.stderr


def test_a_kept_fragment_without_the_check_is_named(
    built: Path, tmp_path: Path
) -> None:
    """Named by ``apply``, and no failure of ``status --check``: only a
    kernel written against the check needs it."""
    proj = tmp_path / "p"
    shutil.copytree(built, proj, ignore=shutil.ignore_patterns("build*"))
    frag = proj / "native/src/dsp/dsp_ext_w.c"
    text, n = re.subn(
        r"    if \(PyErr_Occurred\(\)\) \{\n(?:.*\n)??\s*return NULL;\n    \}\n",
        "",
        frag.read_text("utf-8"),
    )
    assert n, "nothing removed"
    frag.write_text(text, "utf-8")
    assert "SystemError" in _ok("apply", cwd=proj)
    r = run_cli("status", "--check", cwd=proj)
    assert r.returncode == 0, r.stdout + r.stderr


# -- 4. module_init_fn ---------------------------------------------------------


def test_every_kind_calls_it_last() -> None:
    call = "extern int f(PyObject *);"
    ring = _ring()
    ring["module"]["ring"]["module_init_fn"] = "f"
    cap = _capsule_cfg()
    ((name, mod),) = cap["module"].items()
    mod["module_init_fn"] = "f"
    wc = TestRealtimeStream()._rt_cfg()
    wc["module"]["wfm_compose"]["module_init_fn"] = "f"
    for text in (
        _handle.render_ext(ring, "ring"),
        _capsule.render_ext(cap, name),
        _composer.render_ext(wc, "wfm_compose"),
    ):
        tail = text[text.index("PyMODINIT_FUNC") :]
        assert tail.count(call) == 1, tail
        assert tail.rstrip().endswith("}\n    }\n    return m;\n}"), tail


def test_after_the_process_global_hand_off() -> None:
    from test_gh1117_process_global import _cfg

    cfg = _cfg()
    cfg["module"]["own"]["module_init_fn"] = "f"
    text = _procglobal.init_tail_c(cfg, "own")
    assert 0 <= text.index("_jm_pg_") < text.index("f(m)"), text


def test_a_name_c_could_not_call_is_refused(tmp_path: Path) -> None:
    _ok("new", "p", cwd=tmp_path)
    proj = tmp_path / "p"
    _ok("module", "dsp", cwd=proj)
    mod = proj / "modules/dsp.toml"
    head = "[module.dsp]\n"
    text = mod.read_text("utf-8")
    mod.write_text(
        text.replace(head, head + 'module_init_fn = "f(m)"\n'), "utf-8"
    )
    r = run_cli("status", cwd=proj)
    assert r.returncode != 0
    assert "is not a C function name" in r.stderr, r.stderr
    assert C.module_init_fn({"module": {"m": {}}}, "m") == ""
