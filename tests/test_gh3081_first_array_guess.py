"""An output length is never guessed among several arrays (gh-3081).

``jm function cmul --module m --param 'a:float[]' --param 'b:float[]'
--out-type float`` allocated its output from ``a_len`` alone -- the
documented default, "as long as the first array param". With one array
that is the only reading. With two it is a guess, and the C is never told
the length, so both ways it goes wrong are silent: a kernel writing
``min(a_len, b_len)`` returns an uninitialized tail as data, and one
writing ``a_len`` reads ``b`` past its end.

The guess is now refused, by one predicate (``_outbuf.guess_why_not``),
wherever an output the C fills blind would be sized from the first of two
or more arrays and nothing declares the length:

* a module function's ``out_type`` -- fixed, ``variable_output``, ``str``;
* a method's fixed ``out_type``, unless its first array is the method's
  array ``arg_type`` input, whose length is its sample count.

``jm function`` and ``jm method`` refuse it, and so does the manifest
loader, so ``apply`` and ``status`` meet it before anything renders. The
refusal names every array and the line to add. ``out_size`` now sizes a
FIXED function output too -- it was read for a variable one only -- so
``out_size = "a_len"`` keeps today's length.

GATE: every face refuses the guess; one array, a declared length, and a
method's block input are accepted; and every place that computes an
output length (``_outbuf.length``) is one that asks the refusal first.
"""

from __future__ import annotations

import ast
import re
import shutil
from pathlib import Path

import pytest
from _jmrun import run_cli

import just_makeit
from just_makeit import _config as C

_SRC = Path(just_makeit.__file__).parent

_TWO = ["--param", "a:float[]", "--param", "b:float[]"]


@pytest.fixture(scope="module")
def blank(tmp_path_factory) -> Path:
    """A project with one module and one object, copied per case."""
    base = tmp_path_factory.mktemp("gh3081_blank")
    assert run_cli("new", "p", cwd=base).returncode == 0
    root = base / "p"
    assert run_cli("module", "m", cwd=root).returncode == 0
    assert run_cli("object", "o", cwd=root).returncode == 0
    return root


def _copy(src: Path, dst: Path) -> Path:
    shutil.copytree(src, dst / "p")
    return dst / "p"


def _snapshot(root: Path) -> "dict[str, bytes]":
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    }


def _words(text: str) -> str:
    return " ".join(text.split())


def _refused(root: Path, args: "list[str]", *want: str) -> None:
    """*args* exit 1 on one refusal holding every *want*, writing nothing."""
    before = _snapshot(root)
    r = run_cli(*args, cwd=root)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "Traceback" not in r.stderr, r.stderr
    assert "error:" in r.stderr, r.stderr
    for w in want:
        assert w in _words(r.stderr), (w, r.stderr)
    assert _snapshot(root) == before, f"a refused `jm {args[0]}` wrote"


def _ok(root: Path, *args: str) -> None:
    r = run_cli(*args, cwd=root)
    assert r.returncode == 0, (args, r.stdout + r.stderr)


#: Every function face whose length would be the first array's:
#: (args after `jm function f --module m`, the arrays it names).
FUNCTIONS = {
    "fixed": (_TWO + ["--out-type", "float"], "(a, b)"),
    "variable-output": (
        _TWO + ["--out-type", "float", "--variable-output"]
        + ["--return-type", "size_t"],
        "(a, b)",
    ),
    "three": (
        _TWO + ["--param", "c:float[]", "--out-type", "float"],
        "(a, b, c)",
    ),
    "beside-a-count": (
        _TWO + ["--param", "n:size_t", "--out-type", "float"],
        "(a, b)",
    ),
}  # fmt: skip


@pytest.mark.parametrize("case", sorted(FUNCTIONS))
def test_jm_function_refuses_the_guess(blank, tmp_path, case):
    args, names = FUNCTIONS[case]
    root = _copy(blank, tmp_path)
    _refused(
        root,
        ["function", "f", "--module", "m", *args],
        f"function 'f' takes {names.count(',') + 1} array parameters {names}",
        'out_size = "a_len" keeps today\'s',
        'out_size = "a_len < b_len ? a_len : b_len"'
        if names == "(a, b)"
        else "the least of a_len, b_len, c_len",
    )


def test_jm_method_refuses_the_guess(blank, tmp_path):
    """A method's fixed out_type has no `out_size` and no `[n]`: its
    remedy is the array that sizes it, as the method's input."""
    root = _copy(blank, tmp_path)
    _refused(
        root,
        ["method", "o", "g", *_TWO, "--out-type", "float"],
        "method 'o.g' takes 2 array parameters (a, b)",
        'arg_type = "float[]"',
    )


def _dim(root: Path, module: str, fn: str) -> str:
    """The length the binding of *fn* allocates, read off its `_ext.c`."""
    text = (root / "native" / "src" / module / f"{module}_ext.c").read_text(
        "utf-8"
    )
    body = text[text.index(f"_bind_{fn}(") :]
    return re.search(r"_dim_need = \(size_t\)\((.*)\);", body).group(1)


def test_one_array_is_unchanged(blank, tmp_path):
    root = _copy(blank, tmp_path)
    _ok(root, "function", "f", "--module", "m", "--param", "a:float[]",
        "--out-type", "float")  # fmt: skip
    assert _dim(root, "m", "f") == "a_len"


@pytest.mark.parametrize(
    "decl, dim",
    [
        (["--out-size", "a_len"], "a_len"),
        (["--out-size", "a_len < b_len ? a_len : b_len"],
         "a_len < b_len ? a_len : b_len"),
    ],
)  # fmt: skip
def test_a_declared_length_is_accepted_and_sizes_the_output(
    blank, tmp_path, decl, dim
):
    """`out_size` sizes a FIXED output now, and `jm script` re-emits it."""
    root = _copy(blank, tmp_path)
    _ok(root, "function", "f", "--module", "m", *_TWO, "--out-type",
        "float", *decl)  # fmt: skip
    assert _dim(root, "m", "f") == dim
    r = run_cli("script", cwd=root)
    assert r.returncode == 0, r.stderr
    assert "--out-size" in r.stdout, r.stdout


def test_a_named_count_is_accepted(blank, tmp_path):
    root = _copy(blank, tmp_path)
    _ok(root, "function", "f", "--module", "m", *_TWO, "--param",
        "n:size_t", "--out-type", "float[n]")  # fmt: skip
    assert _dim(root, "m", "f") == "n"


def test_a_methods_block_input_sizes_it(blank, tmp_path):
    """An array `arg_type` is the method's input, not one array among
    peers: its length is the method's sample count, as `sizing_param`
    reads it for a variable output too."""
    root = _copy(blank, tmp_path)
    _ok(root, "method", "o", "g", "--arg-type", "float[]", "--param",
        "h:float[]", "--out-type", "float")  # fmt: skip


_A = {"name": "a", "type": "float[]"}
_B = {"name": "b", "type": "float[]"}

#: A row an older jm accepted that relies on the guess, written straight
#: into the manifest: (table, row, the refusal). `str` has no command-line
#: spelling, so a manifest row is its only face.
ROWS = {
    "function": (
        "functions",
        {"name": "f", "out_type": "float", "params": [_A, _B]},
        "function 'f' takes 2 array parameters (a, b)",
    ),
    "variable-output": (
        "functions",
        {"name": "f", "out_type": "float", "variable_output": True,
         "return_type": "size_t", "params": [_A, _B]},
        "function 'f' takes 2 array parameters (a, b)",
    ),
    "str": (
        "functions",
        {"name": "f", "out_type": "str", "variable_output": True,
         "return_type": "size_t", "params": [_A, _B]},
        "function 'f' takes 2 array parameters (a, b)",
    ),
    "method": (
        "methods",
        {"name": "g", "out_type": "float", "params": [_A, _B]},
        "method 'o.g' takes 2 array parameters (a, b)",
    ),
}  # fmt: skip


@pytest.mark.parametrize("row", sorted(ROWS))
def test_apply_and_status_refuse_a_manifest_row(blank, tmp_path, row):
    """The loader asks, so a row an older jm wrote is refused before
    anything renders -- the one-line migration the changelog names."""
    table, entry, want = ROWS[row]
    root = _copy(blank, tmp_path)
    cfg = C.load(root)
    if table == "functions":
        cfg["module"]["m"]["functions"] = [entry]
    else:
        cfg["o"]["methods"] = [entry]
    C.save(root, cfg)
    for command in (["apply"], ["status"], ["status", "--check"]):
        _refused(root, command, want)


@pytest.mark.parametrize("row", sorted(ROWS))
def test_the_loader_refuses_a_manifest_row(blank, tmp_path, row):
    """At load, not only when a binding renders: `just_makeit.load_manifest`
    and every command that reads the manifest refuse the row."""
    from just_makeit._report import Refusal

    table, entry, want = ROWS[row]
    root = _copy(blank, tmp_path)
    cfg = C.load(root)
    if table == "functions":
        cfg["module"]["m"]["functions"] = [entry]
    else:
        cfg["o"]["methods"] = [entry]
    C.save(root, cfg)
    with pytest.raises(Refusal) as e:
        C.load(root)
    assert want in _words(str(e.value)), str(e.value)


def test_the_binding_asks_too():
    """The refusal a binding asks before it renders holds the guess, for a
    row that did not come through `load` -- as gh-1888's length does."""
    from just_makeit import _outbuf
    from just_makeit._render import out_length_why_not

    row = {"name": "f", "out_type": "float", "params": [_A, _B]}
    assert "takes 2 array parameters (a, b)" in out_length_why_not(row)
    assert not out_length_why_not({**row, "out_size": "a_len"})
    sizing = _outbuf.method_sizing("", [_A, _B])
    why = _outbuf.length_why_not(
        "method 'o.g'", sizing, out_type="float", method=True
    )
    assert "takes 2 array parameters (a, b)" in why
    sizing = _outbuf.method_sizing("float[]", [_B])
    assert not _outbuf.length_why_not(
        "method 'o.g'", sizing, out_type="float", method=True,
        block_input=True,
    )  # fmt: skip


def _calls(fn: ast.AST, name: str) -> bool:
    """Whether *fn* calls *name*, bare or as an attribute."""
    return any(
        isinstance(n, ast.Call)
        and (
            (isinstance(n.func, ast.Name) and n.func.id == name)
            or (isinstance(n.func, ast.Attribute) and n.func.attr == name)
        )
        for n in ast.walk(fn)
    )


#: The refusals an output length may be computed behind: each reaches
#: `_outbuf.guess_why_not` (asserted below, so this list cannot go stale).
_ASKS = ("length_why_not", "out_length_why_not")


def test_every_output_length_asks_the_refusal_first():
    """Registration-free: every function in jm that computes an output
    length through `_outbuf.length` also asks the refusal that holds the
    guess, so a new face cannot reach the first-array fallback unrefused.
    """
    sources = sorted(
        p for p in _SRC.rglob("*.py") if "templates" not in p.parts
    )
    found = []
    for path in sources:
        tree = ast.parse(path.read_text("utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef):
                continue
            direct = path.name == "_outbuf.py" and _calls(fn, "length")
            via = any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr == "length"
                and isinstance(n.func.value, ast.Name)
                and n.func.value.id == "_outbuf"
                for n in ast.walk(fn)
            )
            if not (direct or via) or fn.name in _ASKS:
                continue
            found.append(fn.name)
            assert any(_calls(fn, a) for a in _ASKS), (
                f"{path.name}:{fn.lineno} {fn.name} computes an output "
                "length without asking length_why_not"
            )
    assert found, "the scan found no caller of _outbuf.length: unarmed"
    outbuf = ast.parse((_SRC / "_outbuf.py").read_text("utf-8"))
    (lwn,) = [
        f
        for f in ast.walk(outbuf)
        if isinstance(f, ast.FunctionDef) and f.name == "length_why_not"
    ]
    assert _calls(lwn, "guess_why_not")
