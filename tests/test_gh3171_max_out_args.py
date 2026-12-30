"""gh-3171: ``max_out_args``, what ``<fn>_max_out()`` is given besides a count.

A ``variable_output`` method's buffer was sized by the state and the input's
length alone. A rate converter with a control input makes ``n * (rate +
ctrl)`` samples: its bound could not be told ``ctrl``, answered 0, and the
binding allocated ``n`` samples, so ``pass_capacity`` cut the rest off with no
error.

GATES:

1. Built and run, standalone and in a module: the full output arrives, for a
   scalar and for an array control, and for a method with no array at all;
   ``out=`` of the size ``<m>_max_out()`` answers is accepted and one less is
   refused; a method without the key is unchanged beside them.
2. Every face spells the parameters alike: header, ``_core.c`` stub, binding
   and both stubs, whose signature takes the method's own names.
3. ``status`` is clean, ``apply`` is a no-op, ``jm method --max-out-arg`` and
   ``jm script`` round-trip.
4. Refusals: at load, everything nothing could pass on; at render, a header
   that does not take the parameters, with the declaration to write.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _cmake import PYTHON3_ARG
from _jmrun import run_cli, script_round_trip
from just_makeit import _config as C

METHODS = """
[[{o}.methods]]
name = "run"
arg_type = "void"
return_type = "float"
variable_output = true
pass_capacity = true
params = [{{name = "x", type = "float[]"}}]

[[{o}.methods]]
name = "steer"
arg_type = "void"
return_type = "float"
variable_output = true
pass_capacity = true
nogil = true
max_out_args = ["ctrl"]
params = [
  {{name = "x", type = "float[]"}},
  {{name = "gain", type = "float"}},
  {{name = "ctrl", type = "double", default = "0.0"}},
]

[[{o}.methods]]
name = "track"
arg_type = "void"
return_type = "float"
variable_output = true
pass_capacity = true
max_out_args = ["ctrl"]
params = [
  {{name = "x", type = "float[]"}},
  {{name = "ctrl", type = "double[]"}},
]

[[{o}.methods]]
name = "push"
arg_type = "void"
return_type = "float"
variable_output = true
max_out_args = ["ctrl"]
params = [
  {{name = "v", type = "float"}},
  {{name = "ctrl", type = "double"}},
]

[[{o}.methods]]
name = "block"
arg_type = "float[]"
return_type = "float"
variable_output = true
pass_capacity = true
max_out_args = ["ctrl"]
params = [{{name = "ctrl", type = "double"}}]
"""

HEAD = '[{o}]\narg_type = "float"\nreturn_type = "float"\n'


def _ok(*args: str, cwd: Path) -> str:
    r = run_cli(*args, cwd=cwd)
    assert r.returncode == 0, (args, r.stdout, r.stderr)
    return r.stdout + r.stderr


def _toml(o: str) -> str:
    return HEAD.format(o=o) + METHODS.format(o=o)


@pytest.fixture(scope="module")
def scaffold(tmp_path_factory) -> Path:
    """``rq``: standalone ``rate``, and module ``dsp``'s ``conv``."""
    root = tmp_path_factory.mktemp("gh3171")
    _ok("new", "rq", "--object", "seed", cwd=root)
    proj = root / "rq"
    _ok("module", "dsp", cwd=proj)
    (proj / "objects/rate.toml").write_text(_toml("rate"), "utf-8")
    (proj / "objects/conv.toml").write_text(_toml("conv"), "utf-8")
    mod = proj / "modules" / "dsp.toml"
    text = mod.read_text("utf-8")
    assert text.count("objects = []") == 1, text
    mod.write_text(text.replace("objects = []", 'objects = ["conv"]'), "utf-8")
    _ok("apply", cwd=proj)
    return proj


def _core(proj: Path, o: str) -> "tuple[Path, Path]":
    return (
        proj / f"native/inc/rq/{o}/{o}_core.h",
        proj / f"native/src/{o}/{o}_core.c",
    )


def _tree(proj: Path) -> "dict[str, str]":
    return {
        p.relative_to(proj).as_posix(): p.read_text("utf-8", "replace")
        for p in sorted(proj.rglob("*"))
        if p.is_file()
        and p.suffix in (".c", ".h", ".pyi", ".py", ".toml", ".txt")
        and "build" not in p.parts
    }


# -- 2, 3. the scaffold --------------------------------------------------------


@pytest.mark.parametrize("o", ["rate", "conv"])
def test_header_and_source_take_the_parameters(scaffold: Path, o: str) -> None:
    st = f"rq_{o}_state_t *state"
    want = {
        "run": f"{st}, size_t x_len",
        "steer": f"{st}, size_t x_len, double ctrl",
        "track": f"{st}, size_t x_len, const double *ctrl, size_t ctrl_len",
        "push": f"{st}, double ctrl",
        "block": f"{st}, size_t n_in, double ctrl",
    }
    for path in _core(scaffold, o):
        text = path.read_text("utf-8")
        got = {
            k: re.search(rf"rq_{o}_{k}_max_out\s*\(([^)]*)\)", text)
            for k in want
        }
        assert {k: m and " ".join(m[1].split()) for k, m in got.items()} == (
            want
        ), path.name


def test_both_stubs_spell_the_methods_own_parameters(scaffold: Path) -> None:
    pyi = "".join(
        p.read_text("utf-8")
        for p in scaffold.joinpath("src/rq").rglob("*.pyi")
    )
    for sig in (
        "def run_max_out(self, x_len: int, /) -> int:",
        "def steer_max_out(self, x_len: int, ctrl: float = 0.0) -> int:",
        "def track_max_out(self, x_len: int, "
        "ctrl: npt.NDArray[np.float64]) -> int:",
        "def push_max_out(self, ctrl: float) -> int:",
        "def block_max_out(self, n_in: int, ctrl: float) -> int:",
    ):
        assert pyi.count(sig) == 2, (sig, pyi.count(sig))


def test_the_scaffold_is_settled(scaffold: Path, tmp_path: Path) -> None:
    r = run_cli("status", "--check", cwd=scaffold)
    assert r.returncode == 0, r.stdout + r.stderr
    proj = tmp_path / "rq"
    shutil.copytree(scaffold, proj)
    before = _tree(proj)
    _ok("apply", cwd=proj)
    assert _tree(proj) == before


def test_the_verb_and_script_round_trip(tmp_path: Path) -> None:
    _ok("new", "rq", cwd=tmp_path)
    proj = tmp_path / "rq"
    _ok("object", "o", cwd=proj)
    _ok(
        "method", "o", "steer", "--arg-type", "void", "--return-type",
        "float", "--variable-output", "--pass-capacity", "--param",
        "x:float[]", "--param", "ctrl:double", "--max-out-arg", "ctrl",
        cwd=proj,
    )  # fmt: skip
    orig, replayed = script_round_trip(proj, tmp_path / "replay")
    (row,) = [m for m in orig["o"]["methods"] if m["name"] == "steer"]
    assert row["max_out_args"] == ["ctrl"]
    assert orig == replayed


def test_a_lifted_body_returns_the_bound_it_was_sized_by(
    tmp_path: Path,
) -> None:
    """gh-2248's completing ``return`` for a kernel with no count."""
    _ok("new", "rq", cwd=tmp_path)
    proj = tmp_path / "rq"
    _ok("object", "o", cwd=proj)
    (proj / "impl.c").write_text("void\nlifted(void)\n{\n}\n", "utf-8")
    _ok(
        "method", "o", "g", "--arg-type", "void", "--return-type", "float",
        "--variable-output", "--param", "k:int", "--max-out-arg", "k",
        "--impl", "impl.c::lifted", cwd=proj,
    )  # fmt: skip
    c = (proj / "native/src/o/o_core.c").read_text("utf-8")
    assert "return rq_o_g_max_out(state, k);" in c, c


# -- 1. built and run ----------------------------------------------------------

#: A converter that makes ``round(n * (1 + ctrl))`` samples, and counts up.
FILL = (
    "    size_t k = 0;\n"
    "    for (; k < {n}{cap}; k++)\n        out[k] = (float)k;\n"
    "    return k;\n"
)
CAP = " && k < max_out"
LAST = "(size_t)((double)x_len * (1.0 + ctrl[ctrl_len - 1]) + 0.5)"
BOUND = "(size_t)((double){} * (1.0 + ctrl) + 0.5)"
BODIES = {
    "run_max_out": "    (void)state;\n    return x_len;\n",
    "run": "    (void)state; (void)x;\n" + FILL.format(n="x_len", cap=CAP),
    "steer_max_out": "    (void)state;\n    return "
    + BOUND.format("x_len")
    + ";\n",
    "steer": "    (void)state; (void)x; (void)gain;\n"
    + FILL.format(n=BOUND.format("x_len"), cap=CAP),
    "track_max_out": f"    (void)state;\n    return {LAST};\n",
    "track": "    (void)state; (void)x;\n" + FILL.format(n=LAST, cap=CAP),
    "push_max_out": "    (void)state;\n    return (size_t)ctrl;\n",
    "push": "    (void)state; (void)v;\n"
    + FILL.format(n="(size_t)ctrl", cap=""),
    "block_max_out": "    (void)state;\n    return "
    + BOUND.format("n_in")
    + ";\n",
    "block": "    (void)state; (void)in;\n"
    + FILL.format(n=BOUND.format("n_in"), cap=CAP),
}

_PROBE = """
import json, sys
import numpy as np
sys.path.insert(0, "src")
from rq import Rate
from rq.dsp import Conv


def run(f):
    try:
        r = f()
        return r if isinstance(r, int) else [len(r), float(r[-1])]
    except Exception as e:
        return [type(e).__name__, str(e)]


out = {}
x = np.zeros(1000, dtype=np.float32)
c = np.full(1000, 0.711)
for cls in (Rate, Conv):
    o = cls()
    out[cls.__name__] = {
        "run": run(lambda: o.run(x)),
        "steer": run(lambda: o.steer(x, 1.0, 0.711)),
        "steer_default": run(lambda: o.steer(x, 1.0)),
        "track": run(lambda: o.track(x, c)),
        "push": run(lambda: o.push(0.5, 9.0)),
        "push_zero": run(lambda: o.push(0.5, 0.0)),
        "block": run(lambda: o.block(x, 0.711)),
        "steer_mo": run(lambda: o.steer_max_out(1000, 0.711)),
        "steer_mo_kw": run(lambda: o.steer_max_out(x_len=1000, ctrl=0.711)),
        "steer_mo_default": run(lambda: o.steer_max_out(1000)),
        "track_mo": run(lambda: o.track_max_out(1000, c)),
        "track_mo_bad": run(lambda: o.track_max_out(1000, "no"))[0],
        "push_mo": run(lambda: o.push_max_out(9.0)),
        "negative": run(lambda: o.steer_max_out(-1, 0.0))[0],
        "exact": run(lambda: o.steer(
            x, 1.0, 0.711, out=np.zeros(1711, np.float32))),
        "short": run(lambda: o.steer(
            x, 1.0, 0.711, out=np.zeros(1710, np.float32))),
        "doc": cls.steer_max_out.__doc__.split(chr(10))[0],
    }
    o.destroy()
    out[cls.__name__]["destroyed"] = run(lambda: o.steer_max_out(1, 0.0))[0]
print(json.dumps(out))
"""


@pytest.fixture(scope="module")
def probe(scaffold: Path, tmp_path_factory) -> dict:
    if not shutil.which("cmake"):
        pytest.skip("cmake not found")
    proj = tmp_path_factory.mktemp("gh3171b") / "rq"
    shutil.copytree(scaffold, proj)
    for o in ("rate", "conv"):
        path = _core(proj, o)[1]
        text = path.read_text("utf-8")
        for fn, body in BODIES.items():
            pat = re.compile(
                rf"^(rq_{o}_{fn}\([^)]*\))\n\{{.*?^\}}", re.M | re.S
            )
            text, n = pat.subn(
                lambda m, b=body: f"{m.group(1)}\n{{\n{b}}}", text
            )
            assert n == 1, (o, fn)
        path.write_text(text, "utf-8")
    for cmd in (
        ["cmake", "-S", ".", "-B", "build", PYTHON3_ARG],
        ["cmake", "--build", "build", "--parallel", "4"],
        ["ctest", "--test-dir", "build", "--output-on-failure"],
        [sys.executable, "-c", _PROBE],
    ):
        r = subprocess.run(cmd, cwd=proj, capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr
        warned = re.findall(r".*:\d+: warning:.*", r.stdout + r.stderr)
        assert not warned, warned
    return json.loads(r.stdout)


@pytest.mark.parametrize("cls", ["Rate", "Conv"])
def test_the_whole_output_arrives(probe: dict, cls: str) -> None:
    p = probe[cls]
    for key in ("steer", "track", "block"):
        assert p[key] == [1711, 1710.0], (key, p[key])
    assert p["run"] == p["steer_default"] == [1000, 999.0], p
    assert p["push"] == [9, 8.0], p


@pytest.mark.parametrize("cls", ["Rate", "Conv"])
def test_the_accessor_answers_for_the_same_arguments(
    probe: dict, cls: str
) -> None:
    p = probe[cls]
    for key in ("steer_mo", "steer_mo_kw", "track_mo"):
        assert p[key] == 1711, (key, p[key])
    assert p["steer_mo_default"] == 1000 and p["push_mo"] == 9, p
    assert p["track_mo_bad"] in ("TypeError", "ValueError"), p
    assert p["negative"] in ("OverflowError", "ValueError"), p
    assert p["destroyed"] == "RuntimeError", p
    assert p["doc"] == "steer_max_out(x_len, ctrl) -> int", p


@pytest.mark.parametrize("cls", ["Rate", "Conv"])
def test_an_out_buffer_is_held_to_the_same_bound(
    probe: dict, cls: str
) -> None:
    p = probe[cls]
    assert p["exact"] == [1711, 1710.0], p
    assert p["short"] == ["ValueError", "out has 1710 elements, need >= 1711"]


@pytest.mark.parametrize("cls", ["Rate", "Conv"])
def test_a_zero_bound_is_still_refused_without_a_length(
    probe: dict, cls: str
) -> None:
    """gh-1085: ``push`` has no input length and no ``pass_capacity``."""
    kind, said = probe[cls]["push_zero"]
    assert kind == "RuntimeError" and "cannot size its output" in said, said


# -- 4. refusals ---------------------------------------------------------------

_X = {"name": "x", "type": "float[]"}
_CTRL = {"name": "ctrl", "type": "double"}
_K = {"name": "k", "type": "int"}


def _why(**over: object) -> str:
    m = {
        "name": "m",
        "arg_type": "void",
        "return_type": "float",
        "variable_output": True,
        "params": [_X, _CTRL, _K],
        **over,
    }
    return "\n".join(C._max_out_fn_errors({"o": {"methods": [m]}}))


@pytest.mark.parametrize(
    "over, said",
    [
        ({"max_out_args": ["ctrl", "k"]}, ""),
        ({"max_out_args": ["rate"]}, "'rate', which is not a parameter"),
        ({"max_out_args": ["x"]}, "already gets as its count"),
        ({"max_out_args": ["k", "ctrl"]}, "in the order"),
        ({"max_out_args": ["ctrl", "ctrl"]}, "once"),
        ({"max_out_args": "ctrl"}, "is a list of parameter names"),
        ({"max_out_args": [1]}, "is a list of parameter names"),
        (
            {"max_out_args": ["ctrl"], "variable_output": False},
            "only a variable_output method",
        ),
        (
            {
                "max_out_args": ["y"],
                "params": [_X, {"name": "y", "type": "float[]", "out": True}],
            },
            "an out parameter",
        ),
        ({"max_out_args": ["n"], "params": []}, "which takes none"),
    ],
)
def test_the_loader_refuses_what_could_not_be_passed(
    over: dict, said: str
) -> None:
    why = _why(**over)
    assert (said in why) if said else not why, why


def test_two_methods_cannot_share_a_bound_at_two_signatures() -> None:
    row = {
        "arg_type": "void",
        "variable_output": True,
        "params": [_X, _CTRL],
        "max_out_fn": "o_cap",
    }
    cfg = {
        "project": {"name": "p"},
        "o": {
            "methods": [
                {**row, "name": "a"},
                {**row, "name": "b", "max_out_args": ["ctrl"]},
            ]
        },
    }
    (why,) = C._max_out_fn_errors(cfg)
    assert "o_cap(state, size_t x_len, double ctrl)" in why, why


@pytest.mark.parametrize("was", ["", ", size_t x_len"])
def test_a_header_without_the_parameters_is_refused(
    scaffold: Path, tmp_path: Path, was: str
) -> None:
    """The header owns the declaration: a method that gains the key is told
    what to write there, not handed a call that does not compile."""
    proj = tmp_path / "rq"
    shutil.copytree(scaffold, proj)
    h = _core(proj, "rate")[0]
    text, n = re.subn(
        r"(rq_rate_steer_max_out\(rq_rate_state_t \*state)[^)]*\)",
        rf"\1{was})",
        h.read_text("utf-8"),
    )
    assert n == 1
    h.write_text(text, "utf-8")
    r = run_cli("apply", cwd=proj)
    assert r.returncode != 0, r.stdout
    assert (
        "size_t rq_rate_steer_max_out(rq_rate_state_t *state, size_t x_len, "
        "double ctrl);" in " ".join((r.stdout + r.stderr).split())
    ), r.stdout + r.stderr


@pytest.mark.parametrize("o", ["rate", "conv"])
def test_a_method_that_gains_the_key_is_brought_along(
    scaffold: Path, tmp_path: Path, o: str
) -> None:
    """The way doppler meets it: the method exists, the author adds the key
    and the parameter in header and source, and ``apply`` does the rest,
    or ``status`` says what is left."""
    proj = tmp_path / "rq"
    shutil.copytree(scaffold, proj)
    frag = proj / f"objects/{o}.toml"
    t = frag.read_text("utf-8")
    old = 'params = [{name = "x", type = "float[]"}]'
    new = (
        'params = [{name = "x", type = "float[]"}, '
        '{name = "ctrl", type = "double"}]'
    )
    # First as a method whose bound cannot see `ctrl`...
    assert t.count(old) == 1, t
    t = t.replace(old, new)
    t = t.replace('name = "run"', 'name = "late"')
    frag.write_text(t, "utf-8")
    _ok("apply", cwd=proj)
    # ...then with the key.
    frag.write_text(
        t.replace('name = "late"', 'name = "late"\nmax_out_args = ["ctrl"]'),
        "utf-8",
    )
    for path in _core(proj, o):
        text, n = re.subn(
            rf"(rq_{o}_late_max_out\(rq_{o}_state_t \*state, size_t x_len)",
            r"\1, double ctrl",
            path.read_text("utf-8"),
        )
        assert n == 1, path
        path.write_text(text, "utf-8")
    _ok("apply", cwd=proj)
    r = run_cli("status", "--check", cwd=proj)
    if o == "conv":
        # A module object's fragment is kept as written: `status` says what
        # it lacks, and what to do.
        assert r.returncode != 0, r.stdout
        said = " ".join((r.stdout + r.stderr).split())
        assert "late bound-arg:ctrl: the manifest declares max_out_args" in (
            said
        ), said
        (proj / "native/src/dsp/dsp_ext_conv.c").unlink()
        _ok("apply", cwd=proj)
        r = run_cli("status", "--check", cwd=proj)
    assert r.returncode == 0, r.stdout + r.stderr
    ext = "".join(
        p.read_text("utf-8") for p in (proj / "native/src").rglob("*_ext*.c")
    )
    calls = re.findall(rf"rq_{o}_late_max_out\(self->handle, ([^;]*)\);", ext)
    # The allocation, the `out=` bound and the accessor's two uses of it.
    assert len(calls) >= 3 and all("ctrl" in c for c in calls), calls
