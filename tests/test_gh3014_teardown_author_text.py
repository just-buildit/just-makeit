"""A teardown the author wrote in is kept, and one that fails its job is named.

gh-3014. A module object's kept binding fragment has three teardown
functions -- ``destroy``, ``__exit__`` and ``tp_dealloc`` -- and jm used to
decide, blind to comments, that each was still its own text, then replace it
whole. A plain ``jm apply`` deleted a comment from ``tp_dealloc``; adding a
property deleted one from ``destroy`` and ``__exit__``; and with
``[<obj>.destroy]`` declared jm deleted the author's CODE too, because the
table made the two wrappers jm's unconditionally. No output said so.

The rule now: jm replaces a teardown only when it can show the WHOLE body,
comments included, is a render of its own, layout aside. Any other body is
the author's and is kept byte for byte. A kept body that no longer does what
the manifest needs is named, and fails ``jm status --check``:

- a failed close hidden from the caller (gh-541, ``teardown-status``);
- a lending object whose destroy still frees under its views (gh-2187,
  ``deferred-free``).

Every case here drives jm through ``run_cli`` over a real project: an
author's text at each position of each function, each member verb, with and
without the table.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from _jmrun import run_cli  # noqa: E402

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from just_makeit._context._destroy import PARK_FIELD  # noqa: E402
from just_makeit._object import (  # noqa: E402
    _extract_c_function_bodies,
    reconcile_dealloc,
)

#: The three teardown functions of the object ``src`` in module ``gen``.
_FUNCS = ("Src_destroy", "Src_exit", "Src_dealloc")

#: The statement a parking teardown makes (gh-2187).
_PARK = f"self->{PARK_FIELD} = self->handle;"

#: ``[<obj>.destroy]`` tables: absent, declared but a plain void destroy,
#: and the fallible one whose point is that a failed close raises (gh-541).
_TABLES = {
    "none": "",
    "void": '\n[src.destroy]\nname = "destroy"\n',
    "int": '\n[src.destroy]\nreturns = "int"\nerror = "OSError"\n',
}

#: Every verb that rewrites a module object's fragment, after `apply`.
_VERBS = (
    ("apply",),
    ("method", "src", "poke", "--module", "gen", "--arg-type", "void",
     "--return-type", "float"),
    ("property", "src", "level", "--module", "gen", "--type", "double"),
    ("add", "--state", "extra:double:0.0", "--object", "src", "--force"),
)  # fmt: skip

_BORROW = (
    "method", "src", "wait", "--arg-type", "void",
    "--return-type", "float _Complex", "--borrow",
    "--param", "n:size_t", "--module", "gen",
)  # fmt: skip


def _jm(root: Path, *argv: str, code: int = 0) -> str:
    r = run_cli(*argv, cwd=root)
    assert r.returncode == code, (argv, (r.stdout + r.stderr)[-3000:])
    return " ".join((r.stdout + r.stderr).split())


def _project(tmp_path: Path, table: str) -> Path:
    """``src`` in module ``gen``, with ``_TABLES[table]`` applied."""
    root = tmp_path / "p"
    _jm(tmp_path, "new", "p", str(root), "--module", "gen", "--no-c-prefix")
    _jm(root, "object", "src", "--module", "gen", "--state", "gain:double:1.0")
    if _TABLES[table]:
        toml = root / "objects" / "src.toml"
        toml.write_text(
            toml.read_text(encoding="utf-8") + _TABLES[table],
            encoding="utf-8",
        )
        _jm(root, "apply")
    return root


def _frag(root: Path) -> Path:
    return root / "native/src/gen/gen_ext_src.c"


def _author(root: Path, kinds: "tuple[str, ...]") -> "list[str]":
    """Write the author's text into each teardown; the markers it left.

    ``comment`` puts one at the head (naming a brace, which a body scan that
    counts it ends the function at), one trailing the last statement;
    ``statement`` adds a real one, trailing a comment of its own.
    """
    frag = _frag(root)
    text = frag.read_text(encoding="utf-8")
    funcs = _extract_c_function_bodies(text)
    marks = []
    for fn in _FUNCS:
        body = funcs[fn]
        at = body.index("{\n") + 2
        add = ""
        if "comment" in kinds:
            add += f"    /* {fn}-head }} */\n"
            marks.append(f"{fn}-head")
        if "statement" in kinds:
            add += f"    (void)0; /* {fn}-stmt */\n"
            marks += [f"{fn}-stmt"]
        new = body[:at] + add + body[at:]
        if "comment" in kinds:
            lines = new.splitlines(True)
            last = max(i for i, ln in enumerate(lines) if ln.endswith(";\n"))
            lines[last] = lines[last][:-1] + f" /* {fn}-tail */\n"
            new = "".join(lines)
            marks.append(f"{fn}-tail")
        text = text.replace(body, new, 1)
    frag.write_text(text, encoding="utf-8")
    return marks


def _missing(root: Path, marks: "list[str]") -> "list[str]":
    text = _frag(root).read_text(encoding="utf-8")
    return [m for m in marks if m not in text]


@pytest.mark.parametrize("table", sorted(_TABLES))
@pytest.mark.parametrize(
    "kinds", [("comment",), ("statement",), ("comment", "statement")]
)
def test_author_text_survives_every_verb(tmp_path, table, kinds):
    """The gate the issue describes: text at each position of all three
    functions, `apply` twice and every member verb, with and without the
    table -- each must survive."""
    root = _project(tmp_path, table)
    marks = _author(root, kinds)
    assert not _missing(root, marks)
    for argv in (("apply",), *_VERBS):
        _jm(root, *argv)
        assert _missing(root, marks) == [], (table, argv)
    # What the author wrote does what the manifest needs, so it is no
    # finding: a body that already propagates the status is not named.
    _jm(root, "status", "--check")


@pytest.mark.parametrize("kind", ["comment", "statement"])
def test_a_lending_object_keeps_the_text_and_is_named(tmp_path, kind):
    """gh-2187: jm cannot re-render a teardown it cannot show it wrote, so a
    body the author added to is kept AND its free-under-a-view is a finding
    that fails `status --check`, naming each function."""
    root = _project(tmp_path, "none")
    marks = _author(root, (kind,))
    said = _jm(root, *_BORROW)
    assert _missing(root, marks) == []
    funcs = _extract_c_function_bodies(_frag(root).read_text(encoding="utf-8"))
    assert _PARK not in funcs["Src_destroy"], funcs["Src_destroy"]
    assert _PARK not in funcs["Src_exit"], funcs["Src_exit"]
    # tp_dealloc frees what is parked, and the author's lines stay in it.
    assert PARK_FIELD in funcs["Src_dealloc"], funcs["Src_dealloc"]
    for fn in ("destroy", "__exit__"):
        assert f"{fn}: this object lends views" in said, said
    r = run_cli("status", "--check", cwd=root)
    assert r.returncode != 0, r.stdout + r.stderr
    assert "deferred-free" in r.stdout, r.stdout


def test_a_lending_object_still_re_renders_what_it_wrote(tmp_path):
    """The gh-2187 safety change still lands for a body that is jm's whole."""
    root = _project(tmp_path, "none")
    _jm(root, *_BORROW)
    funcs = _extract_c_function_bodies(_frag(root).read_text(encoding="utf-8"))
    assert _PARK in funcs["Src_destroy"] and _PARK in funcs["Src_exit"]
    _jm(root, "status", "--check")


@pytest.mark.parametrize("kind", ["none", "comment", "statement"])
def test_a_table_declared_after_the_body_was_written(tmp_path, kind):
    """gh-541: a body written before `returns = "int"` was declared must end
    up raising a failed close, or fail `status --check`."""
    root = _project(tmp_path, "none")
    marks = _author(root, (kind,)) if kind != "none" else []
    toml = root / "objects" / "src.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8") + _TABLES["int"], encoding="utf-8"
    )
    said = _jm(root, "apply")
    text = _frag(root).read_text(encoding="utf-8")
    funcs = _extract_c_function_bodies(text)
    assert _missing(root, marks) == []
    if kind == "none":
        # jm's own render, whole: replaced, so both now raise.
        assert "PyErr_SetString(PyExc_OSError" in funcs["Src_destroy"]
        assert "PyErr_SetString(PyExc_OSError" in funcs["Src_exit"]
        _jm(root, "status", "--check")
        return
    assert "PyErr_SetString(PyExc_OSError" not in funcs["Src_destroy"]
    assert "teardown-status" in said or "does not raise on a failed" in said
    r = run_cli("status", "--check", cwd=root)
    assert r.returncode != 0, r.stdout + r.stderr
    assert "teardown-status" in r.stdout, r.stdout
    for fn in ("destroy", "__exit__"):
        assert f"  ! native/src/gen/gen_ext_src.c: {fn}" in r.stdout, r.stdout


def test_a_brace_in_a_comment_or_message_does_not_end_the_body():
    """The scan that finds a function counted a `}` in a comment or a string,
    so what jm replaced as "the function" left the rest of it behind."""
    for tail in ("/* } */", "// {", 'x("}");', "x('}');"):
        src = (
            "static PyObject *\nf(O *self)\n{\n"
            f"    {tail}\n    Py_RETURN_NONE;\n}}\n"
        )
        assert _extract_c_function_bodies(src)["f"] == src.rstrip("\n"), tail


_DISK = (
    "static void\nP_dealloc(PObject *self)\n{\n"
    "    Py_XDECREF(self->_jm_a); /* mine-a */\n"
    "    Py_XDECREF(self->_jm_b); /* mine-b */\n"
    "    Py_TYPE(self)->tp_free((PyObject *)self); /* mine-free */\n}\n"
)
_REF = (
    "static void\nP_dealloc(PObject *self)\n{\n"
    "    Py_XDECREF(self->_jm_a);\n"
    "    Py_TYPE(self)->tp_free((PyObject *)self);\n}\n"
)


def test_dealloc_keeps_a_comment_beside_a_line_jm_keeps_or_drops():
    """Line-level edits to jm's own fields stay (gh-2227) and leave every
    other byte alone: a comment on a jm line that stays stays, and one on a
    jm line that goes is not taken with it."""
    out, changed = reconcile_dealloc(_DISK, _REF, "P")
    assert changed
    assert "Py_XDECREF(self->_jm_a); /* mine-a */" in out
    assert "_jm_b" not in out.replace("/* mine-b */", "")
    assert "/* mine-b */" in out and "/* mine-free */" in out
    assert reconcile_dealloc(out, _REF, "P")[1] is False


def test_dealloc_is_replaced_whole_only_when_it_is_a_known_render():
    """What jm can show it wrote is replaced, comments and all; the same
    text with one comment added is not."""
    old = _REF.replace(
        "    Py_XDECREF(self->_jm_a);\n",
        "    Py_XDECREF(self->_jm_a);\n    x();\n",
    )
    out, changed = reconcile_dealloc(old, _REF, "P", known=lambda: [old])
    assert changed and out == _REF
    mine = old.replace("x();", "x(); /* mine */")
    out, _ = reconcile_dealloc(mine, _REF, "P", known=lambda: [old])
    assert "/* mine */" in out
