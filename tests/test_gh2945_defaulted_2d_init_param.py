"""A 2-D array init-param takes ``default = "[]"`` (gh-2945).

gh-1005 refuses two ``optional`` arrays and says to declare them
``default = "[]"``. For a ``T[][]`` array jm then refused that too: "a
defaulted (optional) array is only supported for 1-D arrays". The defaulted
branch had its own 1-D signature builder beside the required one, so it had
no 2-D form, and it also dropped a 1-D array's ``derived``.

GATE, in three parts, every project made and applied through ``run_cli``.

* Compiled: an object with two defaulted 2-D arrays and a ``create_fn``
  (and, on the same object, ``multi_output`` with a signed ``count_type``
  and ``error_negative``, with and without ``pass_capacity``), its twin in a
  module, a view with its own arrays, and an app. Each constructor records
  what it was handed -- NULL or not, both extents, the last element -- and
  the kernels are read back from Python.
* Empty: ``[]`` or any size-0 array is absent, as omission and ``None``
  are, on a constructor, a method and a module function; a method whose
  output is sized from such an array survives all of them (it segfaulted).
* Unread: a ``default`` no face would read is refused at load, naming it.
* Rendered: the ``.pyi`` says ``| None = None`` on every face, and a
  ``T[][][]`` is refused instead of being bound as a matrix.
* Advice: every refusal that recommends ``default = "[]"`` is triggered,
  the recommendation is applied as written, and jm must then accept it. A
  sweep of jm's own message strings fails when one is added without a case.
"""

from __future__ import annotations

import ast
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

SRC = Path(__file__).parent.parent / "src" / "just_makeit"


def _jm(*args: str, cwd: Path):
    r = run_cli(*args, cwd=cwd)
    assert r.returncode == 0, f"jm {args}:\n{r.stdout}\n{r.stderr}"
    return r


def _project(where: Path) -> Path:
    _jm("new", "p", cwd=where)
    return where / "p"


def _apply(root: Path, fragment: str):
    """``jm apply`` *fragment* on *root*, returning the run."""
    frag = root.parent / "frag.toml"
    frag.write_text(fragment, encoding="utf-8")
    return run_cli("apply", str(frag), cwd=root)


# -- the compiled shape -------------------------------------------------------


def _param(table: str, name: str, ctype: str, *extra: str) -> str:
    rows = [f"[[{table}.init_params]]", f'name = "{name}"']
    rows += [f'type = "{ctype}"', *extra]
    return "\n".join(rows) + "\n\n"


def _banks(table: str) -> str:
    """The issue's two arrays, after one defaulted scalar."""
    return (
        _param(table, "rate", "double", 'default = "1.0"')
        + _param(
            table,
            "bank",
            "float[][]",
            'default = "[]"',
            'derived = ["num_phases", "num_taps"]',
        )
        + _param(
            table,
            "dbank",
            "float[][]",
            'default = "[]"',
            'derived = ["dbank_phases", "dbank_taps"]',
        )
    )


def _probe(table: str) -> str:
    return (
        f'[[{table}.methods]]\nname = "probe"\narg_type = "void"\n'
        'return_type = "int64_t"\nparams = [{name = "i", type = "int"}]\n\n'
    )


def _multi(table: str, name: str, *extra: str) -> str:
    rows = [
        f"[[{table}.methods]]",
        f'name = "{name}"',
        'arg_type = "void"',
        'return_type = "float _Complex"',
        "variable_output = true",
        'params = [{name = "x", type = "float _Complex[]"}]',
        'multi_output = ["float _Complex", "uint32_t"]',
        'count_type = "int64_t"',
        "error_negative = true",
        *extra,
    ]
    return "\n".join(rows) + "\n\n"


_NO_STATE = 'no_state = "true"\nno_step = "true"\n'

#: A defaulted array on a method and a module function: the kernel answers
#: 1000 when handed NULL, plus the length. `grow` and `grow2` size their
#: output from that same array.
_XS = '{name = "xs", type = "float[]", default = "[]", rank = 1}'


def _array_method(name: str, *keys: str) -> str:
    rows = ["[[res.methods]]", f'name = "{name}"', 'arg_type = "void"']
    return "\n".join([*rows, *keys, f"params = [{_XS}]"]) + "\n\n"


_METHODS = (
    _array_method("count", 'return_type = "int"')
    + _array_method("grow", 'return_type = "float"', "variable_output = true")
    + _array_method(
        "grow2",
        'return_type = "float"',
        "variable_output = true",
        'multi_output = ["float"]',
    )
)

_GUARDED = (
    '[[res.methods]]\nname = "exact"\narg_type = "void"\n'
    'return_type = "int"\nstrict = true\n'
    f"params = [{_XS}]\n\n"
    '[[res.methods]]\nname = "sink"\narg_type = "void"\n'
    'return_type = "int"\n'
    'params = [{name = "xs", type = "float[]", default = "[]",'
    " out = true}]\n\n"
)

_FUNCTION = (
    '[[module.mod.functions]]\nname = "total"\nreturn_type = "int"\n'
    'impl = "return (xs == NULL) * 1000 + (int)xs_len;"\n'
    f"params = [{_XS}]\n\n"
)

_FRAGMENT = (
    f'[res]\n{_NO_STATE}create_fn = "p_res_open"\n\n'
    + _banks("res")
    + _probe("res")
    + _multi("res", "execute")
    + _multi("res", "execute_cap", "pass_capacity = true")
    + _METHODS
    + _GUARDED
    + _FUNCTION
    + f'[mres]\nmodule = "mod"\n{_NO_STATE}create_fn = "p_mres_open"\n\n'
    + _banks("mres")
    + _probe("mres")
    # No `derived` on `a` (jm's own `a_dim0` names), `rank = [1, 2]` on it,
    # and a view whose own arrays include a 1-D one naming its length.
    + f'[pair]\nmodule = "mod"\n{_NO_STATE}\n'
    + _param("pair", "a", "float[][]", 'default = "[]"', "rank = [1, 2]")
    + _probe("pair")
    + '[[pair.views]]\nclass_name = "PairAlt"\ncreate_fn = "p_pair_alt"\n\n'
    + _param(
        "pair.views",
        "taps",
        "float[][]",
        'default = "[]"',
        'derived = ["ny", "nx"]',
    )
    + _param(
        "pair.views",
        "h",
        "float[]",
        'default = "[]"',
        'derived = "n_h"',
    )
)

#: Records one array into ``state->seen[k..k+3]``: is it NULL, its two
#: extents, and its last element (-1 when there is none).
_RECORD = """\
static void
record(long long *seen, const float *a, size_t d0, size_t d1)
{
    seen[0] = a == NULL;
    seen[1] = (long long)d0;
    seen[2] = (long long)d1;
    seen[3] = a && d0 * d1 ? (long long)a[d0 * d1 - 1] : -1;
}

"""

#: The kernel behind both multi-output methods: a negative real part refuses
#: with ``-(index + 1)``, a zero one is dropped, so a call can come back
#: full or short.
_KERNEL = """
    (void)state;
    int64_t n = 0;
    for (size_t i = 0; i < x_len; i++) {
        if (crealf(x[i]) < 0)
            return -(int64_t)(i + 1);
        if (crealf(x[i]) == 0)
            continue;
        out[n] = x[i];
        out1[n] = 2 * x[i];
        out2[n] = (uint32_t)i;
        n++;
    }
    return n;
"""


def _body(text: str, fn: str, body: str) -> str:
    """*text* with the body of the function *fn* replaced by *body*."""
    pattern = re.compile(
        rf"^({re.escape(fn)}\([^)]*\)\n\{{\n).*?(^\}}\n)", re.M | re.S
    )
    new, n = pattern.subn(
        lambda m: m[1] + body.strip("\n") + "\n" + m[2], text
    )
    assert n == 1, (fn, n, text)
    return new


def _kernels(root: Path, comp: str, creators: "dict[str, list]") -> None:
    """Give *comp* a state that records its arrays, and bodies for it.

    *creators* maps each constructor to its ``(pointer, d0, d1)`` argument
    triples, in the order they are recorded.
    """
    header = root / f"native/inc/p/{comp}/{comp}_core.h"
    text = header.read_text("utf-8")
    marker = "/* <<IMPLEMENT: add fields >> */"
    assert text.count(marker) == 1, text
    header.write_text(
        text.replace(marker, "long long seen[8];"), encoding="utf-8"
    )

    source = root / f"native/src/{comp}/{comp}_core.c"
    text = source.read_text("utf-8")
    include = f'#include "p/{comp}/{comp}_core.h"\n'
    text = text.replace(include, include + "\n" + _RECORD, 1)
    for fn, triples in creators.items():
        calls = "".join(
            f"    record(obj->seen + {4 * k}, {a}, {d0}, {d1});\n"
            for k, (a, d0, d1) in enumerate(triples)
        )
        text = _body(
            text,
            fn,
            f"    p_{comp}_state_t *obj = calloc(1, sizeof(*obj));\n"
            "    if (!obj)\n        return NULL;\n"
            f"{calls}    return obj;",
        )
    text = _body(text, f"p_{comp}_probe", "    return state->seen[i];")
    if comp == "res":
        for name in ("execute", "execute_cap"):
            text = _body(
                text, f"p_res_{name}_max_out", "(void)state; return x_len;"
            )
            cap = "(void)max_out;" if name == "execute_cap" else ""
            text = _body(text, f"p_res_{name}", cap + _KERNEL)
        text = _body(
            text,
            "p_res_count",
            "    (void)state;\n    return (xs == NULL) * 1000 + (int)xs_len;",
        )
        for name in ("exact", "sink"):
            text = _body(
                text,
                f"p_res_{name}",
                "    (void)state;\n"
                "    return (xs == NULL) * 1000 + (int)xs_len;",
            )
        for name in ("grow", "grow2"):
            text = _body(
                text, f"p_res_{name}_max_out", "(void)state; return 0;"
            )
            second = "out1[i] = 2 * xs[i];" if name == "grow2" else ""
            text = _body(
                text,
                f"p_res_{name}",
                "    (void)state;\n"
                "    for (size_t i = 0; i < xs_len; i++) {\n"
                f"        out[i] = xs[i];\n        {second}\n"
                "    }\n"
                "    return xs_len;",
            )
    source.write_text(text, encoding="utf-8")


def _skip_reason() -> "str | None":
    if not shutil.which("cmake"):
        return "cmake not found"
    if default_cc() is None:
        return "no C compiler found"
    try:
        import numpy  # noqa: F401
    except ImportError:
        return "numpy not importable"
    return None


@pytest.fixture(scope="module")
def applied(tmp_path_factory) -> Path:
    """The fragment above, applied, plus a C and a Python app on `res`'s
    twin ``fil`` (a stepping object, which an app needs)."""
    root = _project(tmp_path_factory.mktemp("gh2945"))
    _jm("module", "mod", cwd=root)
    r = _apply(root, _FRAGMENT)
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    _jm(
        "object",
        "fil",
        "--init-param",
        "bank:float[][]:[]",
        "--init-param",
        "gain:float:1.0",
        cwd=root,
    )
    _jm("app", "--object", "fil", cwd=root)
    _jm(
        "app",
        "--object",
        "fil",
        "--target",
        "console",
        "--name",
        "pyfil",
        cwd=root,
    )
    return root


@pytest.fixture(scope="module")
def built(applied: Path) -> Path:
    """*applied* with recording kernels, compiled and its CTests passed."""
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)
    two = [
        ("bank", "num_phases", "num_taps"),
        ("dbank", "dbank_phases", "dbank_taps"),
    ]
    _kernels(applied, "res", {"p_res_open": two})
    _kernels(applied, "mres", {"p_mres_open": two})
    _kernels(
        applied,
        "pair",
        {
            "p_pair_create": [("a", "a_dim0", "a_dim1")],
            "p_pair_alt": [("taps", "ny", "nx"), ("h", "n_h", "1")],
        },
    )
    build = applied / "build"
    for cmd in (
        ["cmake", "-S", str(applied), "-B", str(build), PYTHON3_ARG],
        ["cmake", "--build", str(build)],
        ["ctest", "--test-dir", str(build), "--output-on-failure"],
    ):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, f"{cmd[:2]}:\n{r.stdout}\n{r.stderr}"
    return applied


def _outcome(root: Path, body: str) -> str:
    """What *body* prints in a fresh interpreter over the built package."""
    prelude = (
        "import sys\nimport numpy as np\n"
        "from p import Res\nfrom p.mod import Mres, Pair, PairAlt\n"
        "from p.mod import total\n"
        "def seen(o, n=8):\n    return [o.probe(i) for i in range(n)]\n"
        "b = np.arange(6, dtype=np.float32).reshape(2, 3)\n"
        "d = np.arange(20, dtype=np.float32).reshape(4, 5)\n"
    )
    r = subprocess.run(
        [sys.executable, "-c", prelude + body],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
        capture_output=True,
        text=True,
        timeout=300,
    )
    if r.returncode != 0:
        return f"CRASH {r.returncode}: {r.stderr.strip()[-600:]}"
    return r.stdout.strip()


ABSENT = [1, 0, 0, -1]
B = [0, 2, 3, 5]
D = [0, 4, 5, 19]

#: ``(arguments, what create() recorded for bank, then dbank)``.
BANK_CALLS = [
    ("", ABSENT + ABSENT),
    ("bank=None, dbank=None", ABSENT + ABSENT),
    ("bank=b", B + ABSENT),
    ("dbank=d", ABSENT + D),
    ("bank=b, dbank=d", B + D),
    ("1.0, b, d", B + D),
    ("1.0, None, d", ABSENT + D),
    ("bank=b.tolist()", B + ABSENT),
    # An empty input is an absent one, whatever its rank or shape.
    ("bank=[], dbank=[]", ABSENT + ABSENT),
    ("bank=[[]]", ABSENT + ABSENT),
    ("bank=np.zeros(0)", ABSENT + ABSENT),
    ("bank=np.zeros((0, 3), np.float32)", ABSENT + ABSENT),
    ("bank=np.zeros((2, 0, 4))", ABSENT + ABSENT),
    ("bank=[], dbank=d", ABSENT + D),
    ("bank=b, dbank=()", B + ABSENT),
]


@pytest.mark.parametrize("cls", ["Res", "Mres"])
@pytest.mark.parametrize(
    ("args", "want"), BANK_CALLS, ids=[a or "none" for a, _ in BANK_CALLS]
)
def test_create_is_handed_what_the_caller_passed(built, cls, args, want):
    assert _outcome(built, f"print(seen({cls}({args})))") == str(want)


#: ``(call, what its create() recorded)`` for the other constructors.
OTHER_CALLS = [
    ("Pair()", ABSENT),
    ("Pair(b)", B),
    ("Pair(np.arange(4, dtype=np.float32))", [0, 1, 4, 3]),
    ("PairAlt()", ABSENT + [1, 0, 1, -1]),
    ("PairAlt(taps=b)", B + [1, 0, 1, -1]),
    ("PairAlt(h=b[1])", ABSENT + [0, 3, 1, 5]),
    ("PairAlt(b, b[0])", B + [0, 3, 1, 2]),
    ("Pair([])", ABSENT),
    ("PairAlt(taps=[], h=[])", ABSENT + [1, 0, 1, -1]),
    ("PairAlt(h=np.zeros((0, 2)))", ABSENT + [1, 0, 1, -1]),
]


@pytest.mark.parametrize(
    ("call", "want"), OTHER_CALLS, ids=[c for c, _ in OTHER_CALLS]
)
def test_view_and_unnamed_extents(built, call, want):
    got = _outcome(built, f"print(seen({call}, {len(want)}))")
    assert got == str(want)


#: ``(arguments, what the exception says)``.
REFUSED = [
    ("bank=b[0]", "bank must be a 2-D array"),
    ("bank=b[None]", "bank must be a 2-D array"),
    ("dbank=d[0]", "dbank must be a 2-D array"),
    ("bank=[[1.0, 2.0], [3.0]]", "inhomogeneous"),
    ("bank=b, dbank=d[0]", "dbank must be a 2-D array"),
    ("bank=b, dbank=[[1.0], [1.0, 2.0]]", "inhomogeneous"),
]


@pytest.mark.parametrize("cls", ["Res", "Mres"])
@pytest.mark.parametrize(
    ("args", "says"), REFUSED, ids=[a for a, _ in REFUSED]
)
def test_wrong_rank_and_ragged_are_refused(built, cls, args, says):
    """300 refusals leave `b`'s refcount where it started."""
    got = _outcome(
        built,
        "before = sys.getrefcount(b)\n"
        "for _ in range(300):\n"
        "    try:\n"
        f"        {cls}({args})\n"
        "    except ValueError as e:\n"
        "        last = str(e)\n"
        "    else:\n"
        "        raise SystemExit('ACCEPTED')\n"
        "print(sys.getrefcount(b) == before, last)\n",
    )
    assert got.startswith("True "), got
    assert says in got, got


@pytest.mark.parametrize("method", ["execute", "execute_cap"])
def test_multi_output_with_a_signed_count(built, method):
    """A full call, a short one (the arrays are resized), an empty one, and
    a negative count raising with its code."""
    got = _outcome(
        built,
        f"f = Res().{method}\n"
        "for x in ([1, 2, 3], [1, 0, 3], []):\n"
        "    a, c, i = f(np.array(x, np.complex64))\n"
        "    print(a.dtype, c.dtype, i.dtype, a.real.tolist(),\n"
        "          c.real.tolist(), i.tolist())\n"
        "try:\n"
        "    f(np.array([1, 2, -1], np.complex64))\n"
        "except ValueError as e:\n"
        "    print(e)\n",
    )
    head = "complex64 complex64 uint32 "
    assert got.splitlines() == [
        head + "[1.0, 2.0, 3.0] [2.0, 4.0, 6.0] [0, 1, 2]",
        head + "[1.0, 3.0] [2.0, 6.0] [0, 2]",
        head + "[] [] []",
        f"{method} failed (rc=-3)",
    ], got


#: ``(arguments, was the C handed NULL, the length it was handed)``.
ARRAY_ARGS = [
    ("", True, 0),
    ("None", True, 0),
    ("[]", True, 0),
    ("np.zeros(0, np.float32)", True, 0),
    ("np.zeros((3, 0))", True, 0),
    ("xs=[[]]", True, 0),
    ("[1.0, 2.0, 3.0]", False, 3),
]


@pytest.mark.parametrize(
    ("args", "null", "n"),
    ARRAY_ARGS,
    ids=[a or "none" for a, *_ in ARRAY_ARGS],
)
def test_a_method_and_a_function_read_empty_as_absent(built, args, null, n):
    """The `rank = 1` guard is asked only of an array with elements, and a
    method sizing its output from the array survives having none."""
    got = _outcome(
        built,
        f"print(Res().count({args}), total({args}))\n"
        f"print(Res().grow({args}).tolist())\n"
        f"print([a.tolist() for a in Res().grow2({args})])\n",
    )
    seen = 1000 * null + n
    out = [1.0, 2.0, 3.0][:n]
    assert got.splitlines() == [
        f"{seen} {seen}",
        str(out),
        str([out, [2 * v for v in out]]),
    ], got


@pytest.mark.parametrize("method", ["exact", "sink"])
def test_empty_is_absent_before_the_dtype_is_asked(built, method):
    got = _outcome(
        built,
        f"f = Res().{method}\n"
        "print(f(), f(None), f([]), f(()), f(np.zeros((0, 2))))\n"
        "print(f(np.zeros(2, np.float32)))\n"
        "try:\n"
        "    f([1.0])\n"
        "except TypeError:\n"
        "    print('refused')\n",
    )
    assert got.splitlines() == [" ".join(["1000"] * 5), "2", "refused"], got


@pytest.mark.parametrize("call", ["Res().count", "Res().grow", "total"])
def test_a_wrong_rank_with_data_is_still_refused(built, call):
    got = _outcome(
        built,
        "try:\n"
        f"    {call}(np.ones((2, 2), np.float32))\n"
        "except ValueError as e:\n"
        "    print(e)\n",
    )
    assert "must be a 1-D array" in got, got


def test_the_manifest_still_matches_the_built_tree(built):
    r = run_cli("status", "--check", cwd=built)
    assert r.returncode == 0, r.stdout + r.stderr


# -- what is rendered ---------------------------------------------------------


def _signature(pyi: str, cls: str) -> str:
    """The ``__init__`` parameter list of *cls* in a stub, on one line."""
    after = pyi.split(f"class {cls}:", 1)[1]
    params = after.split("def __init__(", 1)[1].split(") -> None", 1)[0]
    return " ".join(params.split())


@pytest.mark.parametrize(
    ("stub", "cls", "names"),
    [
        ("src/p/res.pyi", "Res", ["bank", "dbank"]),
        ("src/p/mod/mod.pyi", "Mres", ["bank", "dbank"]),
        ("src/p/mod/mod.pyi", "Pair", ["a"]),
        ("src/p/mod/mod.pyi", "PairAlt", ["taps", "h"]),
        ("src/p/fil.pyi", "Fil", ["bank"]),
    ],
)
def test_the_stub_defaults_the_array_to_none(applied, stub, cls, names):
    sig = _signature((applied / stub).read_text("utf-8"), cls)
    for name in names:
        want = f"{name}: npt.NDArray[np.float32] | None = None"
        assert want in sig, sig


def test_the_header_names_the_extents(applied):
    def declared(comp: str) -> str:
        return (applied / f"native/inc/p/{comp}/{comp}_core.h").read_text(
            "utf-8"
        )

    banks = (
        "(double rate, const float *bank, size_t num_phases,"
        " size_t num_taps, const float *dbank, size_t dbank_phases,"
        " size_t dbank_taps);"
    )
    assert "p_res_open" + banks in " ".join(declared("res").split())
    assert "p_mres_open" + banks in " ".join(declared("mres").split())
    pair = " ".join(declared("pair").split())
    assert "(const float *a, size_t a_dim0, size_t a_dim1);" in pair
    assert (
        "(const float *taps, size_t ny, size_t nx, size_t n_h,"
        " const float *h);" in pair
    )


def test_jm_owned_c_calls_pass_null_and_zero_extents(applied):
    smoke = (applied / "native/tests/test_res_core.c").read_text("utf-8")
    assert "p_res_open(1.0, NULL, 0, 0, NULL, 0, 0)" in smoke
    app = (applied / "native/src/app/p.c").read_text("utf-8")
    assert "p_fil_create(NULL, 0, 0, gain)" in app


_OMITTABLE_PARAM = '{name = "xs", type = "float[]", default = "[]"}'


@pytest.mark.parametrize("module", [False, True], ids=["alone", "module"])
def test_a_method_and_a_function_say_the_same(tmp_path, module):
    """The one contract of ``default = "[]"`` has one stub spelling."""
    root = _project(tmp_path)
    home = 'module = "m"\n' if module else ""
    _jm("module", "m", cwd=root)
    r = _apply(
        root,
        f"[o]\n{home}{_NO_STATE}\n[[o.methods]]\n"
        'name = "put"\narg_type = "void"\nreturn_type = "void"\n'
        f"params = [{_OMITTABLE_PARAM}]\n\n"
        '[[module.m.functions]]\nname = "f"\nreturn_type = "int"\n'
        f"params = [{_OMITTABLE_PARAM}]\n",
    )
    assert r.returncode == 0, r.stderr
    want = "xs: npt.NDArray[np.float32] | None = None"
    obj = "src/p/m/m.pyi" if module else "src/p/o.pyi"
    for stub in (obj, "src/p/m/m.pyi"):
        text = " ".join((root / stub).read_text("utf-8").split())
        assert want in text and "xs: npt.NDArray[np.float32] = " not in text


def _named(name: str, ctype: str, derived: str) -> str:
    return _param("o", name, ctype, 'default = "[]"', f"derived = {derived}")


@pytest.mark.parametrize(
    "params",
    [
        _named("a", "float[][]", '["r", "c"]')
        + _named("b", "float[][]", '["r", "d"]'),
        _named("a", "float[][]", '["r", "r"]'),
        _param("o", "r", "double") + _named("a", "float[]", '"r"'),
    ],
    ids=["two-arrays", "one-array-twice", "a-scalar"],
)
def test_one_extent_name_per_parameter(tmp_path, params):
    """A repeated name is a prototype that does not compile."""
    r = _apply(_project(tmp_path), f"[o]\n{_NO_STATE}\n{params}")
    assert r.returncode != 0, r.stdout
    assert "create() takes each parameter name once" in r.stderr, r.stderr


# -- three dimensions ---------------------------------------------------------


@pytest.mark.parametrize(
    "fragment",
    [
        f"[o]\n{_NO_STATE}\n" + _param("o", "x", "float[][][]"),
        f"[o]\n{_NO_STATE}\n"
        + _param("o", "x", "float[][][]", 'default = "[]"'),
        f"[o]\n{_NO_STATE}\n[[o.methods]]\n"
        'name = "m"\narg_type = "void"\nreturn_type = "void"\n'
        'params = [{name = "x", type = "float[][][]"}]\n',
    ],
    ids=["required", "defaulted", "method"],
)
def test_three_dimensions_are_refused(tmp_path, fragment):
    r = _apply(_project(tmp_path), fragment)
    assert r.returncode != 0, r.stdout
    assert "'float[][][]' is 3-D" in r.stderr, r.stderr


# -- a default nothing would read -------------------------------------------

_HANDLE = (
    '[module.h]\nkind = "handle"\nbacking = "thing"\n'
    'handle_type = "Thing"\n\n[[module.h.methods]]\nname = "put"\n'
    'fn = "thing_put"\nreturns = "int"\n'
    'args = [{name = "x", type = "float[]", default = "[]"}]\n'
)


def _composer(part: str, shape: str) -> str:
    return (
        '[module.c]\nkind = "composer"\n\n'
        f"[[module.c.{part}.fields]]\n"
        f'name = "x"\n{shape} = true\ndefault = "[]"\n'
    )


#: ``id: (a fragment declaring a default no face reads, where it says so)``.
UNREAD = {
    "handle-method-array": (_HANDLE, "method 'put' args row 'x'"),
    "composer-bytes": (_composer("source", "bytes"), "source field 'x'"),
    "composer-complex": (_composer("source", "complex"), "source field 'x'"),
    "composer-segment": (_composer("segment", "bytes"), "segment field 'x'"),
    "optional-dispatch": (
        f"[o]\n{_NO_STATE}\n"
        + _param(
            "o",
            "x",
            "float[]",
            "optional = true",
            'create_fn = "p_o_x"',
            'default = "[]"',
        ),
        "'o' init_param 'x'",
    ),
    "view-optional": (
        f'[o]\nmodule = "mod"\n{_NO_STATE}\n[[o.views]]\n'
        'class_name = "V"\ncreate_fn = "p_v"\n\n'
        + _param(
            "o.views",
            "x",
            "float[]",
            "optional = true",
            'create_fn = "p_v_x"',
            'default = "[]"',
        ),
        "'o' view 'V' init_param 'x'",
    ),
    "array_args": (
        f"[o]\n{_NO_STATE}\n[[o.array_args]]\n"
        'name = "x"\ntype = "float32"\ndefault = "[]"\n',
        "'o' array_arg 'x'",
    ),
    "path": (
        f"[o]\n{_NO_STATE}\n" + _param("o", "x", "path", 'default = "a.bin"'),
        "'o' init_param 'x'",
    ),
    "bytes": (
        f"[o]\n{_NO_STATE}\n" + _param("o", "x", "bytes", 'default = "ab"'),
        "'o' init_param 'x'",
    ),
}


@pytest.mark.parametrize("case", sorted(UNREAD))
def test_a_default_nothing_reads_is_refused(tmp_path, case):
    fragment, where = UNREAD[case]
    root = _project(tmp_path)
    _jm("module", "mod", cwd=root)
    r = _apply(root, fragment)
    assert r.returncode != 0, r.stdout
    assert where in r.stderr, r.stderr
    assert "`default = " in r.stderr, r.stderr
    assert "is read by nothing here" in r.stderr, r.stderr


# -- every refusal that recommends the default --------------------------------

_O = f'[o]\n{_NO_STATE}create_fn = "p_o_open"\n\n'
_OPT = ("optional = true", 'create_fn = "p_o_with_{}"')
_REAL = ('real_type = "float[]"', 'real_create_fn = "p_o_real_{}"')
_DEF = ('default = "[]"',)


def _opt(name: str, ctype: str = "float[][]") -> str:
    return _param("o", name, ctype, _OPT[0], _OPT[1].format(name))


def _real(name: str) -> str:
    return _param(
        "o", name, "float _Complex[]", _REAL[0], _REAL[1].format(name)
    )


def _dflt(name: str, ctype: str = "float[][]") -> str:
    return _param("o", name, ctype, *_DEF)


def _method(default: str, ctype: str = "float[]") -> str:
    return (
        f'[o]\n{_NO_STATE}\n[[o.methods]]\nname = "m"\n'
        'arg_type = "void"\nreturn_type = "void"\n'
        f'params = [{{name = "x", type = "{ctype}", default = "{default}"}}]\n'
    )


#: ``id: (fragment jm refuses, what the refusal says, the fragment with its
#: recommendation applied as written)``.
ADVICE = {
    "optional-without-create_fn": (
        _O + _param("o", "x", "float[][]", "optional = true"),
        "optional = true with no create_fn",
        _O + _dflt("x"),
    ),
    "two-optionals": (
        _O + _opt("x") + _opt("y"),
        "both declare optional = true",
        _O + _dflt("x") + _dflt("y"),
    ),
    "optional-then-dispatch": (
        _O + _opt("x") + _real("y"),
        "select a constructor per call",
        _O + _opt("x") + _dflt("y", "float _Complex[]"),
    ),
    "dispatch-then-optional": (
        _O + _real("x") + _opt("y"),
        "select a constructor per call",
        _O + _real("x") + _dflt("y"),
    ),
    "two-dispatches": (
        _O + _real("x") + _real("y"),
        "select a constructor per call",
        _O + _real("x") + _dflt("y", "float _Complex[]"),
    ),
    "another-init-default": (
        _O + _param("o", "x", "float[][]", 'default = "[1]"'),
        'only default = "[]"',
        _O + _dflt("x"),
    ),
    "another-method-default": (
        _method("[1]"),
        'takes only default = "[]"',
        _method("[]"),
    ),
}


@pytest.mark.parametrize("case", sorted(ADVICE))
def test_a_recommended_default_is_accepted(tmp_path, case):
    refused, says, remedied = ADVICE[case]
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    r = _apply(_project(tmp_path / "a"), refused)
    assert r.returncode != 0 and says in r.stderr, r.stderr
    assert 'default = "[]"' in r.stderr, r.stderr
    r = _apply(_project(tmp_path / "b"), remedied)
    assert r.returncode == 0, r.stderr


def test_no_default_is_advised_on_a_shape_that_takes_none(tmp_path):
    """A 2-D method array has no binding whatever its default, so the
    refusal is the shape's and says nothing about the default."""
    r = _apply(_project(tmp_path), _method("[1]", "float[][]"))
    assert r.returncode != 0 and "is 2-D" in r.stderr, r.stderr
    assert 'default = "[]"' not in r.stderr, r.stderr


def _app_refusal(where: Path, *params: str):
    root = _project(where)
    args = [a for p in params for a in ("--init-param", p)]
    _jm("object", "o", *args, cwd=root)
    return root, run_cli("app", "--object", "o", cwd=root)


def test_the_app_refusal_advises_a_default_that_works(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    _, r = _app_refusal(tmp_path / "a", "x:float[][]")
    assert r.returncode != 0, r.stdout
    assert "Declare 'x' `default = \"[]\"`" in r.stderr, r.stderr
    _, r = _app_refusal(tmp_path / "b", "x:float[][]:[]")
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize(
    "fragment",
    [
        _O + _real("x"),
        f"[o]\n{_NO_STATE}\n" + _param("o", "x", "path"),
    ],
    ids=["dtype-dispatch", "path"],
)
def test_the_app_refusal_advises_none_where_none_is_taken(tmp_path, fragment):
    root = _project(tmp_path)
    r = _apply(root, fragment)
    assert r.returncode == 0, r.stderr
    r = run_cli("app", "--object", "o", cwd=root)
    assert r.returncode != 0 and "'x'" in r.stderr, r.stderr
    assert "default" not in r.stderr, r.stderr


#: Every function of jm whose message strings recommend the default, and the
#: test above that applies the recommendation.
ADVISERS = {
    ("_context/_state.py", "_two_dispatches"): "two-dispatches",
    ("_context/_state.py", "_build_no_state_init_ctx"): "two-optionals",
    ("_config.py", "_param_default_error"): "another-method-default",
    ("_app.py", "_omittable_advice"): "app",
}


def _advisers() -> "set[tuple[str, str]]":
    """``(file, function)`` of every non-docstring string in jm that spells
    ``default = "[]"``."""
    spelled = re.compile(r'default\s*=\s*"\[\]"')
    found = set()
    for path in sorted(SRC.rglob("*.py")):
        if "templates" in path.parts:
            continue  # placeholders, not Python
        tree = ast.parse(path.read_text("utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            body = fn.body[1:] if ast.get_docstring(fn) else fn.body
            for node in (n for stmt in body for n in ast.walk(stmt)):
                if isinstance(node, ast.JoinedStr):
                    text = "".join(
                        str(v.value)
                        for v in node.values
                        if isinstance(v, ast.Constant)
                    )
                elif isinstance(node, ast.Constant):
                    text = node.value
                else:
                    continue
                if isinstance(text, str) and spelled.search(text):
                    found.add((path.relative_to(SRC).as_posix(), fn.name))
    return found


def test_every_message_recommending_the_default_has_a_case():
    assert _advisers() == set(ADVISERS)
