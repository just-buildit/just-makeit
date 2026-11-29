"""gh-2109: a method's fixed output must be sized by something the call carries.

A method's fixed ``out_type`` hands its kernel a bare ``T *out``, never its
length, so the binding allocates what `_outbuf.length` reads off the call:
an array input's length, else the first integer param (gh-65). With neither
-- ``--arg-type float --out-type float``, or a ``--param g:double`` that is
no count -- it allocated ZERO elements, and a kernel writing anything wrote
past them. gh-1888 refused the function face's version; this is the
method's. One predicate, `_outbuf.length_why_not(..., method=True)`, asked
by the binding, so `jm method`, `apply` (whose replay renders it) and
`status` (which runs that replay) refuse alike, naming the remedy.

The frozen ``stale_project/tree`` declares exactly such a row, ``fir.shape``,
and is now that refusal's end-to-end gate in the examples (``tree2`` is the
same project without it).

GATE: `jm method` refuses each unsized shape, naming the method and the
      remedy, and writes nothing; it accepts each sized one; a manifest that
      already declares one is refused by `apply` and by `status`, naming it,
      with the tree byte for byte.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit import _outbuf

#: (id, `jm method` arguments after the name, sized?)
SHAPES = [
    ("scalar-input", ("--arg-type", "float", "--out-type", "float"), False),
    ("void-input", ("--arg-type", "void", "--out-type", "float"), False),
    (
        "a-param-that-is-no-count",
        ("--arg-type", "float", "--out-type", "float", "--param", "g:double"),
        False,
    ),
    (
        "an-integer-param",
        ("--arg-type", "float", "--out-type", "float", "--param", "n:size_t"),
        True,
    ),
    ("an-array-input", ("--arg-type", "float[]", "--out-type", "float"), True),
]


def _tree(root: Path) -> "dict[str, bytes]":
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


@pytest.fixture
def project(tmp_path) -> Path:
    assert run_cli("new", "p", cwd=tmp_path).returncode == 0
    root = tmp_path / "p"
    assert run_cli("object", "o", cwd=root).returncode == 0
    return root


@pytest.mark.parametrize(
    "args, sized",
    [(a, s) for _, a, s in SHAPES],
    ids=[i for i, _, _ in SHAPES],
)
def test_jm_method_refuses_an_unsized_output(project, args, sized):
    before = _tree(project)
    r = run_cli("method", "o", "m", *args, cwd=project)
    if sized:
        assert r.returncode == 0, r.stderr[-2000:]
        return
    errors = [ln for ln in r.stderr.splitlines() if ln.startswith("error:")]
    assert r.returncode != 0 and errors, r.stderr[-2000:]
    assert "method 'o.m' returns a fresh out_type 'float'" in errors[0]
    assert "--param n:size_t" in r.stderr, r.stderr[-2000:]
    assert "--arg-type 'float[]'" in r.stderr, r.stderr[-2000:]
    assert _tree(project) == before, "a refused `jm method` wrote"


@pytest.mark.parametrize("verb", ["apply", "status"])
def test_a_row_already_in_the_manifest_is_refused(project, verb):
    """What an older jm wrote meets the same refusal (the issue's stale
    project row, in miniature)."""
    cfg = C.load(project)
    cfg["o"]["methods"] = [
        {"name": "shape", "arg_type": "float", "out_type": "float",
         "return_type": "void"}
    ]  # fmt: skip
    C.save(project, cfg)
    before = _tree(project)
    r = run_cli(verb, cwd=project)
    assert r.returncode != 0, r.stdout[-2000:]
    assert "method 'o.shape' returns a fresh out_type" in r.stderr, r.stderr
    assert _tree(project) == before, f"a refused `jm {verb}` wrote"


@pytest.mark.parametrize(
    "args, sized",
    [(a, s) for _, a, s in SHAPES],
    ids=[i for i, _, _ in SHAPES],
)
def test_the_predicate_is_the_binding_s_rule(args, sized):
    """`length_why_not(method=True)` answers exactly where `length` with the
    method's fallback does not -- one rule, read two ways."""
    a = dict(zip(args[::2], args[1::2]))
    params = (
        [{"name": a["--param"].split(":")[0],
          "type": a["--param"].split(":")[1]}]
        if "--param" in a
        else []
    )  # fmt: skip
    sizing = _outbuf.method_sizing(
        a["--arg-type"] if a["--arg-type"] != "void" else "", params
    )
    why = _outbuf.length_why_not(
        "method 'o.m'", sizing, out_type=a["--out-type"], method=True
    )
    length = _outbuf.length(
        sizing, out_type=a["--out-type"], count_fallback=True
    )
    assert bool(why) == (not sized) == (not length), (why, length)
