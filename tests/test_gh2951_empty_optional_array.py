"""An empty ``optional`` array is an absent one (gh-2951).

gh-2945 ruled that ``[]``, ``()`` or any size-0 array passed to a defaulted
array is absent, as omission and ``None`` are. An ``optional`` (dispatch)
array was left out: omitted it selected ``create()``, passed ``[]`` it
selected its ``create_fn`` and handed it length 0.

GATE, compiled, every project made and applied through ``run_cli``: each
constructor records which one ran and what it was handed. On a standalone
object, a module object and views, 1-D and 2-D, every empty input runs the
same constructor omission and ``None`` run; an array with elements still
runs ``create_fn``, and one of the wrong rank or dtype is still refused.
The defaulted array beside it is given the same value, and reads it the
same way.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from _compilers import default_cc

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))

from _cmake import PYTHON3_ARG  # noqa: E402
from _jmrun import run_cli  # noqa: E402

_NO_STATE = 'no_state = "true"\nno_step = "true"\n'


def _params(table: str, ctype: str, create_fn: str) -> str:
    """A defaulted scalar, a defaulted array and the ``optional`` one.

    A 1-D ``x`` declares ``rank = 1``: the guard is asked only of an array
    with elements.
    """
    rank = "" if ctype.endswith("[][]") else "rank = 1\n"
    rows = [
        f'[[{table}.init_params]]\nname = "rate"\ntype = "double"\n'
        'default = "1.0"\n',
        f'[[{table}.init_params]]\nname = "tag"\ntype = "{ctype}"\n'
        'default = "[]"\n',
        f'[[{table}.init_params]]\nname = "x"\ntype = "{ctype}"\n'
        f'optional = true\ncreate_fn = "{create_fn}"\n{rank}',
    ]
    return "\n".join(rows) + "\n"


def _probe(table: str) -> str:
    return (
        f'[[{table}.methods]]\nname = "probe"\narg_type = "void"\n'
        'return_type = "int64_t"\nparams = [{name = "i", type = "int"}]\n\n'
    )


#: ``class: (core, primary constructor, optional array's, element, ndim)``.
CLASSES = {
    "Res": ("res", "p_res_create", "p_res_with", "float", 1),
    "Mres": ("mres", "p_mres_create", "p_mres_with", "float", 2),
    "VOne": ("v", "p_v_one", "p_v_one_with", "float", 1),
    "VTwo": ("v", "p_v_two", "p_v_two_with", "float", 2),
    "Raw": ("raw", "p_raw_create", "p_raw_with", "uint8_t", 1),
}


def _ctype(cls: str) -> str:
    elem, ndim = CLASSES[cls][3:]
    return elem + "[]" * ndim


def _fragment() -> str:
    out = ""
    for cls in ("Res", "Raw", "Mres"):
        core, _, alt = CLASSES[cls][:3]
        home = 'module = "mod"\n' if cls == "Mres" else ""
        out += f"[{core}]\n{home}{_NO_STATE}\n"
        out += _params(core, _ctype(cls), alt) + _probe(core)
    out += f'[v]\nmodule = "mod"\n{_NO_STATE}\n' + _probe("v")
    for cls in ("VOne", "VTwo"):
        _, create, alt = CLASSES[cls][:3]
        out += f'[[v.views]]\nclass_name = "{cls}"\ncreate_fn = "{create}"\n\n'
        out += _params("v.views", _ctype(cls), alt)
    return out


def _body(text: str, fn: str, body: str) -> str:
    """*text* with the body of the function *fn* replaced by *body*."""
    pattern = re.compile(
        rf"^({re.escape(fn)}\([^)]*\)\n\{{\n).*?(^\}}\n)", re.M | re.S
    )
    new, n = pattern.subn(lambda m: m[1] + body + "\n" + m[2], text)
    assert n == 1, (fn, n, text)
    return new


def _record(core: str, which: int, d0: str, d1: str, last: str) -> str:
    """A constructor that records which one it is and what it was handed."""
    return (
        f"    p_{core}_state_t *obj = calloc(1, sizeof(*obj));\n"
        "    if (!obj)\n        return NULL;\n"
        f"    obj->seen[0] = {which};\n"
        f"    obj->seen[1] = (long long)({d0});\n"
        f"    obj->seen[2] = (long long)({d1});\n"
        f"    obj->seen[3] = {last};\n"
        "    obj->seen[4] = tag ? 1 : 0;\n"
        "    (void)rate;\n    return obj;"
    )


def _kernels(root: Path) -> None:
    done: set = set()
    for cls, (core, create, alt, _, ndim) in CLASSES.items():
        header = root / f"native/inc/p/{core}/{core}_core.h"
        source = root / f"native/src/{core}/{core}_core.c"
        text = source.read_text("utf-8")
        if core not in done:
            done.add(core)
            marker = "/* <<IMPLEMENT: add fields >> */"
            h = header.read_text("utf-8")
            assert h.count(marker) == 1, h
            header.write_text(
                h.replace(marker, "long long seen[5];"), encoding="utf-8"
            )
            text = _body(text, f"p_{core}_probe", "    return state->seen[i];")
            if core == "v":
                text = _body(text, "p_v_create", "    return NULL;")
        d0, d1 = ("x_len", "1") if ndim == 1 else ("x_dim0", "x_dim1")
        n = "x_len" if ndim == 1 else "x_dim0 * x_dim1"
        text = _body(text, create, _record(core, 1, "0", "0", "-1"))
        last = f"({n}) ? (long long)x[({n}) - 1] : -1"
        text = _body(text, alt, _record(core, 2, d0, d1, last))
        source.write_text(text, encoding="utf-8")


@pytest.fixture(scope="module")
def applied(tmp_path_factory) -> Path:
    where = tmp_path_factory.mktemp("gh2951")
    r = run_cli("new", "p", cwd=where)
    assert r.returncode == 0, r.stderr
    root = where / "p"
    r = run_cli("module", "mod", cwd=root)
    assert r.returncode == 0, r.stderr
    (where / "frag.toml").write_text(_fragment(), encoding="utf-8")
    r = run_cli("apply", str(where / "frag.toml"), cwd=root)
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    return root


@pytest.fixture(scope="module")
def built(applied: Path) -> Path:
    if not shutil.which("cmake") or default_cc() is None:
        pytest.skip("cmake or a C compiler not found")
    _kernels(applied)
    build = applied / "build"
    for cmd in (
        ["cmake", "-S", str(applied), "-B", str(build), PYTHON3_ARG],
        ["cmake", "--build", str(build)],
    ):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, f"{cmd[:2]}:\n{r.stdout}\n{r.stderr}"
    return applied


_PRELUDE = """\
import sys
import numpy as np
from p import Raw, Res
from p.mod import Mres, VOne, VTwo

EMPTY = np.zeros((0, 3), np.float32)


class Lazy:
    \"\"\"Empty only once converted: the binding holds the array, then not.\"\"\"

    def __array__(self, dtype=None, copy=None):
        return EMPTY


def seen(o):
    return [o.probe(i) for i in range(5)]


"""


def _outcome(root: Path, body: str) -> str:
    """What *body* prints in a fresh interpreter over the built package."""
    r = subprocess.run(
        [sys.executable, "-c", _PRELUDE + body],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
        capture_output=True,
        text=True,
        timeout=300,
    )
    if r.returncode != 0:
        return f"CRASH {r.returncode}: {r.stderr.strip()[-600:]}"
    return r.stdout.strip()


#: Every spelling of "no array" gh-2945 names.
EMPTIES = [
    "None",
    "[]",
    "()",
    "[[]]",
    "[[], []]",
    "np.zeros(0)",
    "np.zeros(0, np.float32)",
    "np.zeros((0, 3))",
    "np.zeros((2, 0, 4))",
    "np.empty((0, 0), np.complex128)",
    "np.array([], dtype=object)",
    "Lazy()",
]

#: create() ran: no extents, no element, no `tag`.
ABSENT = [1, 0, 0, -1, 0]


@pytest.mark.parametrize("cls", [c for c in CLASSES if c != "Raw"])
def test_omitted_runs_the_primary_constructor(built, cls):
    assert _outcome(built, f"print(seen({cls}()))") == str(ABSENT)


@pytest.mark.parametrize("cls", [c for c in CLASSES if c != "Raw"])
@pytest.mark.parametrize("value", EMPTIES)
def test_empty_runs_what_omission_runs(built, cls, value):
    got = _outcome(
        built,
        f"print(seen({cls}(x={value})))\n"
        f"print(seen({cls}(1.0, [], {value})))\n"
        f"print(seen({cls}(tag={value})))\n",
    )
    assert got.splitlines() == [str(ABSENT)] * 3, got


@pytest.mark.parametrize(
    "value", ["b''", "bytearray()", "memoryview(b'')", "[]"]
)
def test_an_empty_byte_buffer_is_absent(built, value):
    got = _outcome(
        built,
        f"print(seen(Raw(x={value})))\nprint(seen(Raw(tag={value})))\n",
    )
    assert got.splitlines() == [str(ABSENT)] * 2, got


_B = "np.arange(6, dtype=np.float32).reshape(2, 3)"

#: ``(call, what the optional array's constructor recorded)``.
GIVEN = [
    ("Res(x=[1, 2, 3])", [2, 3, 1, 3, 0]),
    ("Res(tag=[7], x=[1, 2, 3])", [2, 3, 1, 3, 1]),
    ("VOne(x=[0])", [2, 1, 1, 0, 0]),
    (f"Mres(x={_B})", [2, 2, 3, 5, 0]),
    (f"VTwo(x={_B})", [2, 2, 3, 5, 0]),
    ("Raw(x=b'ab')", [2, 2, 1, 98, 0]),
]


@pytest.mark.parametrize(("call", "want"), GIVEN, ids=[c for c, _ in GIVEN])
def test_an_array_with_elements_still_dispatches(built, call, want):
    assert _outcome(built, f"print(seen({call}))") == str(want)


#: ``(class, value, the exception, what it says)``.
REFUSED = [
    ("Res", "np.ones((2, 2), np.float32)", "ValueError", "1-D array"),
    ("VOne", "np.ones((2, 2), np.float32)", "ValueError", "1-D array"),
    ("Mres", "np.ones(3, np.float32)", "ValueError", "2-D array"),
    ("VTwo", "np.ones((1, 1, 1), np.float32)", "ValueError", "2-D array"),
    ("Res", "np.ones(2, np.complex64)", "TypeError", "complex64"),
    ("Mres", "[[1.0, 2.0], [3.0]]", "ValueError", "inhomogeneous"),
]


@pytest.mark.parametrize(
    ("cls", "value", "exc", "says"),
    REFUSED,
    ids=[f"{c}-{v}" for c, v, *_ in REFUSED],
)
def test_an_array_with_elements_is_still_checked(built, cls, value, exc, says):
    got = _outcome(
        built,
        f"try:\n    {cls}(x={value})\nexcept {exc} as e:\n    print(e)\n",
    )
    assert says in got, got


@pytest.mark.parametrize("cls", ["Res", "Mres", "VOne", "VTwo"])
def test_a_dropped_conversion_is_released(built, cls):
    got = _outcome(
        built,
        "before = sys.getrefcount(EMPTY)\n"
        "for _ in range(300):\n"
        f"    {cls}(x=Lazy())\n"
        "print(sys.getrefcount(EMPTY) - before)\n",
    )
    assert got == "0", got


@pytest.mark.parametrize(
    "stub", ["src/p/res.pyi", "src/p/raw.pyi", "src/p/mod/mod.pyi"]
)
def test_the_stub_says_the_array_is_omittable(applied, stub):
    """As a defaulted array's does (gh-2945), on every face."""
    text = " ".join((applied / stub).read_text("utf-8").split())
    found = re.findall(r"\bx: (npt\.NDArray\[[^,]*?)(?=, \)|, [a-z]+:)", text)
    assert found, text
    assert all(a.endswith("| None = None") for a in found), found


def test_the_manifest_still_matches_the_built_tree(built):
    r = run_cli("status", "--check", cwd=built)
    assert r.returncode == 0, r.stdout + r.stderr
