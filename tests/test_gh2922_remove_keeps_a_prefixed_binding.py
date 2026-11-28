"""gh-2922: removing a member drops exactly what jm rendered for it.

`jm remove method tune` must take `tune`'s satellites with it -- the
`tune_max_out` row and wrapper jm renders beside a variable-output method --
and nothing else. It decided which names those were by prefix (`tune` took
every `tune_*`), so an author's hand-added `tune_report` binding in the kept
fragment went too, row and wrapper. Every member remover now reads what the
module's fragments bound before its edit and after it
(`_object.bound_members` / `dropped_members`), and drops exactly that.

GATE: (a) `jm remove method tune` on a variable-output method cuts
      `tune_max_out`'s row and wrapper and keeps an author's `tune_extra`
      binding byte for byte;
      (b) the same in a view's fragment in ANOTHER module (gh-2516), which
      the removal reaches through the host re-render;
      (c) every case of `jm remove` in gh-2057's table (`CASES["remove"]`),
      on its home module shape, keeps an author's `<name>_extra` binding,
      seeded in every kept fragment, byte for byte, and `status --check`
      exits 0.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from _jmrun import run_cli
from test_gh2057_verb_leaves_what_apply_writes import (
    CASES,
    SHAPES,
    _expand,
    _home,
    shape_copy,  # noqa: F401  (the fixture)
)
from test_gh2918_verb_keeps_fragment_text import _TABLE, _fragments


def _binding(name: str) -> "tuple[str, str]":
    """An author's hand-added binding named *name*: its wrapper, its row."""
    fn = (
        "static PyObject *\n"
        f"jm_author_{name}(PyObject *self, PyObject *Py_UNUSED(ig))\n"
        "{\n"
        "    (void)self;\n"
        "    Py_RETURN_NONE;\n"
        "}\n"
        "\n"
    )
    row = (
        f'    {{"{name}", (PyCFunction)jm_author_{name}, METH_NOARGS,'
        ' "The author\'s."},\n'
    )
    return fn, row


def _seed(path: Path, name: str) -> None:
    text = path.read_text(encoding="utf-8")
    fn, row = _binding(name)
    table = _TABLE.search(text)
    assert table, path
    path.write_text(
        text[: table.start()]
        + fn
        + table.group(0)
        + row
        + text[table.end() :],
        encoding="utf-8",
    )


def _kept(text: str, name: str) -> bool:
    return all(text.count(piece) == 1 for piece in _binding(name))


def _ok(root: Path, *argv: str) -> str:
    r = run_cli(*argv, cwd=root)
    assert r.returncode == 0, (argv, (r.stdout + r.stderr)[-3000:])
    return r.stdout


def test_a_satellite_goes_and_a_prefixed_binding_stays(tmp_path):
    _ok(tmp_path, "new", "p")
    root = tmp_path / "p"
    _ok(root, "module", "m")
    _ok(root, "object", "o", "--module", "m")
    _ok(root, "method", "o", "tune", "--module", "m", "--arg-type",
        "float", "--return-type", "float", "--variable-output")  # fmt: skip
    frag = root / "native" / "src" / "m" / "m_ext_o.c"
    assert '{"tune_max_out"' in frag.read_text(encoding="utf-8")
    _seed(frag, "tune_extra")

    _ok(root, "remove", "method", "tune", "--object", "o", "--force")

    text = frag.read_text(encoding="utf-8")
    assert _kept(text, "tune_extra"), text
    assert not re.search(r'\{"tune(_max_out)?"', text), text
    assert "O_tune_max_out(" not in text, text
    s = run_cli("status", "--check", cwd=root)
    assert s.returncode == 0, s.stdout[-3000:]


def test_a_view_in_another_module_loses_the_satellite_too(tmp_path):
    _ok(tmp_path, "new", "p")
    root = tmp_path / "p"
    _ok(root, "module", "spectral")
    _ok(root, "module", "acquire")
    _ok(root, "object", "corr", "--module", "spectral")
    _ok(root, "method", "corr", "tune", "--module", "spectral",
        "--arg-type", "float", "--return-type", "float",
        "--variable-output")  # fmt: skip
    _ok(root, "view", "corr", "Acq", "--module", "acquire", "--create-fn",
        "p_corr_make")  # fmt: skip
    frag = root / "native" / "src" / "acquire" / "acquire_ext_acq.c"
    assert '{"tune_max_out"' in frag.read_text(encoding="utf-8")
    _seed(frag, "tune_extra")

    _ok(root, "remove", "method", "tune", "--object", "corr", "--force")

    text = frag.read_text(encoding="utf-8")
    assert _kept(text, "tune_extra"), text
    assert not re.search(r'\{"tune(_max_out)?"', text), text
    s = run_cli("status", "--check", cwd=root)
    assert s.returncode == 0, s.stdout[-3000:]


def _params():
    for cname, case in CASES["remove"].items():
        if case.refuses:
            continue
        for sname in sorted(_home("remove", cname)):
            if "module" in SHAPES[sname].has:
                yield pytest.param(cname, sname, id=f"{cname}@{sname}")


@pytest.mark.parametrize("cname, sname", list(_params()))
def test_every_removal_keeps_a_prefixed_binding(
    shape_copy,  # noqa: F811
    cname,
    sname,
):
    shape = SHAPES[sname]
    root = shape_copy(sname)
    argv = _expand(CASES["remove"][cname].argv, shape, root)
    name = f"{argv[2].replace('.', '_')}_extra"
    seeded = _fragments(root, shape.module)
    for path in seeded.values():
        _seed(path, name)

    _ok(root, *argv)

    for fid, path in seeded.items():
        if path.exists():
            assert _kept(path.read_text(encoding="utf-8"), name), (fid, name)
    s = run_cli("status", "--check", cwd=root)
    assert s.returncode == 0, s.stdout[-3000:]
