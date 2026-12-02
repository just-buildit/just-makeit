"""gh-3029: no raw ``Path`` probe of a path that can be unreadable.

From Python 3.14, ``Path.is_file``, ``is_dir``, ``exists`` and
``is_symlink`` answer ``False`` for EVERY ``OSError``. On 3.12 and 3.13 the
same call on a file under a directory with mode 000 raises
``PermissionError``. So a path jm merely probes read as "absent" when it was
unreadable, and the command went on as if the file were not there -- on the
newest Python only, which is how #2979's CI found seven tests passing on
3.12 and failing on 3.15.

The rule: every probe goes through `_links` (``LK.is_file(path, why)`` and
the rest), which builds it on ``os.stat`` and answers an unreadable path by
`_links.verdict` -- refused, left out, or warned about -- on every Python.
Each call says why it asks: ``LK.check`` for a read, ``LK.absent`` where the
function also writes (the probe may be what shows something is not there).

GATE: this file reads the source. Any use of ``is_file``, ``is_dir``,
``exists`` or ``is_symlink`` on anything but ``LK`` -- called, aliased,
passed unbound (``map(Path.exists, xs)``), imported by name or reached
through ``getattr`` -- outside ``_links.py`` must be in `_RAW` with its
count and its reason, and the table holds exactly what is there. The
``os.path`` forms (``exists``, ``isfile``, ``isdir``, ``islink``,
``lexists``) swallow every ``OSError`` on every Python, so they are refused
the same way and `_RAW` holds none.
"""

from __future__ import annotations

import ast
import sys
from collections import Counter
from pathlib import Path

import pytest

import _unlistable
from just_makeit import _links as LK

_SRC = Path(LK.__file__).parent

_PATHLIB = frozenset({"is_file", "is_dir", "exists", "is_symlink"})
_OSPATH = frozenset({"exists", "isfile", "isdir", "islink", "lexists"})

_OWN_TREE = (
    "jm's own install or example tree, or a scratch project the example"
    " runner made: never a path in a user's project, so there is no"
    " unreadable directory of theirs to hide"
)

#: ``(file, function, name) -> (how many, why it stays raw)``.
_RAW = {
    ("__init__.py", "load_manifest", "is_file"): (
        1,
        "jm's own installed manifest copy, read to answer `--version`",
    ),
    ("_example.py", "_discover", "exists"): (1, _OWN_TREE),
    ("_example.py", "_discover", "is_dir"): (1, _OWN_TREE),
    ("_example.py", "_examples_root", "is_dir"): (1, _OWN_TREE),
    ("_example.py", "_find", "exists"): (1, _OWN_TREE),
    ("_example.py", "_find", "is_dir"): (1, _OWN_TREE),
    ("_vsexample.py", "_install_line", "is_file"): (1, _OWN_TREE),
    ("_vsexample.py", "_walk", "exists"): (2, _OWN_TREE),
}


def _is_lk(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id == "LK"


def _is_ospath(node: ast.AST) -> bool:
    """``os.path`` or a bare ``path``/``osp`` module alias."""
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "path"
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


def _probes(tree: ast.AST) -> "list[tuple[str, str]]":
    """``(function, name)`` of each raw probe in *tree*: the attribute used
    on anything but ``LK``, the ``os.path`` forms, a name imported from
    ``os.path`` or ``pathlib``, and a ``getattr(x, "exists")``."""
    found = []

    def visit(node, fn):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn = node.name
        if isinstance(node, ast.Attribute) and not _is_lk(node.value):
            if node.attr in _PATHLIB or (
                _is_ospath(node.value) and node.attr in _OSPATH
            ):
                found.append((fn, node.attr))
        if isinstance(node, ast.ImportFrom) and node.module in (
            "os.path",
            "posixpath",
            "ntpath",
            "genericpath",
        ):
            found.extend(
                (fn, a.name)
                for a in node.names
                if a.name in _OSPATH or a.name in _PATHLIB
            )
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in _PATHLIB | _OSPATH
        ):
            found.append((fn, node.args[1].value))
        for child in ast.iter_child_nodes(node):
            visit(child, fn)

    visit(tree, "<module>")
    return found


@pytest.mark.parametrize(
    "body, name",
    [
        ("return p.exists()", "exists"),
        ("return p.is_file()", "is_file"),
        ("return map(Path.is_dir, xs)", "is_dir"),
        ("find = p.is_symlink\n    return find()", "is_symlink"),
        ("return os.path.exists(p)", "exists"),
        ("return os.path.isfile(p)", "isfile"),
        ("return os.path.lexists(p)", "lexists"),
        ("from os.path import isdir\n    return isdir(p)", "isdir"),
        ("return getattr(p, 'exists')()", "exists"),
        ("return (a / b).is_dir()", "is_dir"),
    ],
)
def test_the_gate_sees_each_shape(body, name):
    assert _probes(ast.parse(f"def f(p):\n    {body}")) == [("f", name)]
    through = (
        "def f(p):\n    return LK.is_file(p, w), LK.exists(p, w),"
        " LK.is_dir(p, w), LK.is_symlink(p, w), os.path.join(p, p)"
    )
    assert _probes(ast.parse(through)) == []


def test_no_raw_probe_of_a_path_outside_the_table():
    """Every raw probe in the source is in `_RAW` with its reason, and
    `_RAW` has nothing the source no longer holds."""
    found: "Counter[tuple[str, str, str]]" = Counter()
    for path in sorted(_SRC.rglob("*.py")):
        rel = path.relative_to(_SRC)
        if path.name == "_links.py" or rel.parts[0] in (
            "examples",
            "templates",
        ):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn, name in _probes(tree):
            found[(rel.as_posix(), fn, name)] += 1
    assert dict(found) == {k: n for k, (n, _why) in _RAW.items()}


def test_every_reason_is_given():
    assert all(len(why) > 20 for _n, why in _RAW.values())


# ── A probe goes through `_links`, so an unreadable path is not absent ──────


@pytest.fixture(params=_unlistable.BLINDING)
def blind(request, monkeypatch):
    yield from _unlistable.blind_fixture(request.param, monkeypatch)


def test_a_converted_probe_does_not_read_unreadable_as_absent(tmp_path, blind):
    """`_projversion._copies` asks whether each file that carries the
    version is there. With ``src/p`` unable to be entered it must not read
    them as absent (what a bare ``Path.is_file`` answered from 3.14, so a
    version bump skipped a file it could not see): it refuses, on every
    Python. Where the directory can be entered it finds them."""
    from _jmrun import run_cli
    from just_makeit import _config as C
    from just_makeit import _projversion

    assert run_cli("new", "p", cwd=tmp_path).returncode == 0
    root = tmp_path / "p"
    cfg = C.load(root)
    blind(root / "src" / "p")
    with LK.confined(root):
        if blind.enters:
            with pytest.raises((LK.Unlistable, OSError)):
                _projversion._copies(root, cfg)
        else:
            assert any(
                c.path.name == "__init__.py"
                for c in _projversion._copies(root, cfg)
            )
    blind.lift()


def test_the_stdlib_probe_on_this_python(tmp_path, blind):
    """The fact the gate is built on, asked of the interpreter running it
    (no skip: each Python has its answer). A bare ``Path.is_file`` of a file
    under a directory that cannot be entered RAISES ``PermissionError`` up
    to 3.13 and answers False from 3.14 -- the error `_links` refuses."""
    directory = tmp_path / "d"
    directory.mkdir()
    (directory / "f").write_text("x\n", encoding="utf-8")
    blind(directory)
    if blind.enters:
        if sys.version_info >= (3, 14):
            assert (directory / "f").is_file() is False
        else:
            with pytest.raises(OSError):
                (directory / "f").is_file()
    else:
        assert (directory / "f").is_file() is True
    blind.lift()
