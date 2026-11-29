"""gh-2918 / gh-2910: a verb updates a kept fragment in place.

A module object's binding fragment (``<cname>_ext_<obj>.c``) is sacred: the
author may write in it. `jm apply` reconciled one in place, but every
member verb re-rendered it and carried back only what it could name -- the
bodies of functions the render also has, and hand-added bindings -- so a
static helper, a comment or a ``#define`` the author put there was dropped
by `jm method`, `jm property`, `jm warning`, `jm remove ...`; and `jm add`
deleted the fragment outright (gh-2910). Now every verb updates a kept
fragment through apply's own reconcile (`_docsync.reconcile_fragment`),
with the author's file as the base.

GATE: for every case of every command `_cli.COMMANDS` classifies MUTATING
      -- the verb list is the one `test_gh2057_verb_leaves_what_apply_writes`
      derives and holds complete, not a list here -- run on a module shape,
      with every kept fragment of the module seeded with a ``#define``, a
      comment, a static helper and a hand-added binding with its row:

      (1) the author's text survives: each seed is in the fragment once,
          byte for byte, where it was put;
      (2) jm's parts equal a fresh render: the fragment with the seeds
          taken out is the one `jm apply` writes when the fragment is
          deleted, byte for byte;
      (3) `jm status --check` exits 0.

      A case that ends without the fragment (it removed the object) or that
      exists to discard it (`DISCARDS`) is held to that instead, both ways.

As in gh-2057, each case runs on its home module shape in every `make
test`, and on every module shape that admits it where
``JM_VERB_GATE_FULL=1``.
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

import pytest

from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit import _incpath as INC
from test_gh2057_verb_leaves_what_apply_writes import (
    CASES,
    FULL_ENV,
    SHAPES,
    _expand,
    _home,
    _runs,
    shape_copy,  # noqa: F401  (the fixture)
)

#: The cases that exist to give the fragment up, and the reason each may.
#: Held both ways: a listed case must lose the seeds, and no other may.
#: The cases that ask whether a fragment is jm's own -- `adopt` flips one to
#: ``fragment = "generated"`` only when nothing in it is the author's. On a
#: seeded fragment each refuses: exit 1, naming the author's units, and the
#: fragment left byte for byte.
REFUSES_AUTHORED = {
    ("adopt", "all"): "flipping would delete the author's units",
    ("adopt", "a-module"): "flipping would delete the author's units",
    ("adopt", "check"): "the read-only report of the same question",
}

DISCARDS = {
    ("regenerate", "discard"): "`--discard` is the full reset, and names "
    "each fragment it deletes",
}


def _seeds(fid: str) -> "tuple[str, str, str]":
    """The author's three pieces of text for fragment *fid*: one block
    after the core include, a binding before the method table, its row."""
    top = (
        "\n"
        f"#define JM_AUTHOR_SCALE_{fid.upper()} 2.0\n"
        f"/* jm-author: a note the author keeps in {fid}'s fragment. */\n"
        "static double\n"
        f"jm_author_twice_{fid}(double x)\n"
        "{\n"
        f"    return JM_AUTHOR_SCALE_{fid.upper()} * x;\n"
        "}\n"
    )
    binding = (
        "static PyObject *\n"
        f"jm_author_hello_{fid}(PyObject *self, PyObject *Py_UNUSED(ig))\n"
        "{\n"
        "    (void)self;\n"
        f"    return PyFloat_FromDouble(jm_author_twice_{fid}(1.0));\n"
        "}\n"
        "\n"
    )
    row = (
        f'    {{"jm_author_hello_{fid}", (PyCFunction)jm_author_hello_{fid},'
        ' METH_NOARGS, "Hand-added."},\n'
    )
    return top, binding, row


_INCLUDE = re.compile(r'^#include "[^"]+_core\.h"\n', re.M)
_TABLE = re.compile(r"^static PyMethodDef \w+\[\] = \{\n", re.M)


def _fragments(root: Path, module: str) -> "dict[str, Path]":
    """Every fragment of *module* on disk, by fragment id."""
    cfg = C.load(root)
    cname = C.module_paths(module).cname
    ext_dir = INC.src_path(root, cname, cfg)
    prefix = f"{cname}_ext_"
    return {
        p.name[len(prefix) : -2]: p
        for p in sorted(ext_dir.glob(f"{prefix}*.c"))
    }


def _seed(path: Path, fid: str) -> None:
    text = path.read_text(encoding="utf-8")
    top, binding, row = _seeds(fid)
    inc, table = _INCLUDE.search(text), _TABLE.search(text)
    assert inc and table, path
    text = (
        text[: inc.end()]
        + top
        + text[inc.end() : table.start()]
        + binding
        + table.group(0)
        + row
        + text[table.end() :]
    )
    path.write_text(text, encoding="utf-8")


def _unseeded(text: str, fid: str) -> str:
    for piece in _seeds(fid):
        text = text.replace(piece, "", 1)
    return text


def _kept_where_put(text: str, fid: str) -> "list[str]":
    """What is wrong with the seeds in *text*, or nothing."""
    top, binding, row = _seeds(fid)
    wrong = [
        f"{name} is in the fragment {text.count(piece)} times, not once"
        for name, piece in (("top", top), ("binding", binding), ("row", row))
        if text.count(piece) != 1
    ]
    if wrong:
        return wrong
    inc = _INCLUDE.search(text)
    if not inc or text[inc.end() :].find(top) != 0:
        wrong.append("the top block no longer follows the core include")
    table = _TABLE.search(text)
    if not table or not (
        text.index(top) < text.index(binding) < table.start()
    ):
        wrong.append("the binding is not between the top block and table")
    if not table or text.find(row, table.end()) != table.end():
        wrong.append("the row is not the method table's first")
    return wrong


def _fresh(root: Path, tmp: Path) -> "dict[str, str]":
    """Each fragment as `jm apply` writes it when the fragment is gone."""
    other = tmp / "fresh"
    shutil.copytree(root, other, symlinks=True)
    for sname, shape in SHAPES.items():
        pass
    return other


#: gh-2918: the shapes whose fragment render varies with the members (the
#: stream glue, the teardown, the serializable triplet, the constructor), in
#: `test_gh2057_verb_leaves_what_apply_writes.SHAPES`. Every case of a verb
#: that adds or removes a member runs on each in every `make test`: the
#: stream glue went unrefreshed because no home shape had any.
MEMBER_SHAPES = frozenset(
    {
        "stream-in-module",
        "async-stream-in-module",
        "serializable-in-module",
        "destroy-in-module",
        "blockwise-in-module",
        "varout-in-module",
        "init-param-in-module",
        "required-in-module",
        "no-state-in-module",
    }
)
#: The verbs that add or take out a member of an existing object.
MEMBER_VERBS = frozenset(
    {"method", "property", "warning", "error", "view", "add", "remove",
     "record"}
)  # fmt: skip


def _params():
    full = os.environ.get(FULL_ENV) == "1"
    for verb, cname, sname in _runs():
        case, shape = CASES[verb][cname], SHAPES[sname]
        if "module" not in shape.has or case.refuses:
            continue
        member = sname in MEMBER_SHAPES and verb in MEMBER_VERBS
        if full or member or sname in _home(verb, cname):
            yield pytest.param(
                verb, cname, sname, id=f"{verb}-{cname}@{sname}"
            )


@pytest.mark.parametrize("verb, cname, sname", list(_params()))
def test_a_verb_keeps_the_authors_fragment_text(
    shape_copy,  # noqa: F811
    tmp_path_factory,
    verb,
    cname,
    sname,
):
    shape = SHAPES[sname]
    root = shape_copy(sname)
    seeded = _fragments(root, shape.module)
    assert seeded, sname
    for fid, path in seeded.items():
        _seed(path, fid)
    s = run_cli("status", "--check", cwd=root)
    assert s.returncode == 0, ("the seeded shape", s.stdout[-3000:])

    before = {fid: p.read_bytes() for fid, p in seeded.items()}
    r = run_cli(*_expand(CASES[verb][cname].argv, shape, root), cwd=root)
    if (verb, cname) in REFUSES_AUTHORED:
        assert r.returncode == 1, (r.stdout + r.stderr)[-3000:]
        for fid, path in seeded.items():
            assert f"jm_author_hello_{fid}" in r.stdout, r.stdout[-3000:]
            assert path.read_bytes() == before[fid], path
        return
    assert r.returncode == 0, (r.stdout + r.stderr)[-3000:]

    cfg = C.load(root)
    module_left = shape.module in C.modules(cfg)
    after = _fragments(root, shape.module) if module_left else {}
    lost = {
        fid: _kept_where_put(after[fid].read_text(encoding="utf-8"), fid)
        for fid in seeded
        if fid in after
    }
    lost = {fid: why for fid, why in lost.items() if why}
    if (verb, cname) in DISCARDS:
        assert lost, f"{verb} {cname} is listed as discarding, and kept"
        # A reset says what it resets: each fragment it gives up is named
        # in the list it prints before it asks, not only as it goes.
        listing = r.stdout.split("This discards hand-written bodies")[0]
        unnamed = [fid for fid in lost if str(seeded[fid]) not in listing]
        assert not unnamed, (unnamed, r.stdout[-3000:])
        return
    assert not lost, (lost, r.stdout[-3000:])
    gone = [fid for fid in seeded if fid not in after]
    for fid in gone:
        # A fragment may go only with what it binds.
        comps = set(C.components(cfg)) | {
            C.view_frag_id(v)
            for c in C.components(cfg)
            for v in C.views(cfg, c)
        }
        assert fid not in comps, f"{fid}'s fragment is gone, and it is not"

    s = run_cli("status", "--check", cwd=root)
    assert s.returncode == 0, s.stdout[-3000:]

    other = tmp_path_factory.mktemp("fresh") / "p"
    shutil.copytree(root, other, symlinks=True)
    for path in after.values():
        (other / path.relative_to(root)).unlink()
    a = run_cli("apply", cwd=other)
    assert a.returncode == 0, (a.stdout + a.stderr)[-3000:]
    differ = {}
    for fid, path in after.items():
        ours = path.read_text(encoding="utf-8")
        if fid in seeded:
            ours = _unseeded(ours, fid)
        theirs = (other / path.relative_to(root)).read_text(encoding="utf-8")
        if ours != theirs:
            differ[fid] = _first_difference(ours, theirs)
    assert not differ, differ


def _first_difference(ours: str, theirs: str) -> str:
    a, b = ours.splitlines(), theirs.splitlines()
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return f"line {i + 1}: in place {x!r} / fresh {y!r}"
    return f"lengths {len(a)} / {len(b)}"


# ── the dealloc's teardown is recognised whole, never by substring ──────────
#
# A dealloc that is jm's render but for its jm lines is re-rendered whole,
# so the handle's teardown -- which `[<obj>.destroy]` reshapes (gh-541) --
# counts as jm's. Only in a form jm renders (`_destroy.handle_teardown`):
# an author's line touching the handle, inside the guard or outside it, is
# theirs, and must survive a verb.

#: (where, the author's dealloc text replacing jm's teardown).
_AUTHOR_TEARDOWN = {
    "inside-the-guard": (
        "    if (self->handle) {\n"
        "        p_o_flush(self->handle);\n"
        "        p_o_destroy(self->handle);\n"
        "    }\n"
    ),
    "outside-the-guard": (
        "    if (self->handle)\n"
        "        p_o_destroy(self->handle);\n"
        "    self->handle = NULL;\n"
    ),
}


def test_an_author_line_inside_the_guard_is_not_a_pristine_dealloc():
    """The reported case, on the function itself: a dealloc whose guard
    holds an author's call is not jm's, so it is not replaced whole."""
    from just_makeit._object import reconcile_dealloc

    ref = (
        "static void\nP_dealloc(PObject *self)\n{\n"
        "    if (self->handle)\n        p_destroy(self->handle);\n"
        "    Py_TYPE(self)->tp_free((PyObject *)self);\n}\n"
    )
    disk = ref.replace(
        "    if (self->handle)\n        p_destroy(self->handle);\n",
        "    if (self->handle) {\n        p_flush(self->handle);\n"
        "        p_destroy(self->handle);\n    }\n",
    )
    out, _ = reconcile_dealloc(disk, ref, "P")
    assert "p_flush(self->handle);" in out, out


@pytest.mark.parametrize("where", sorted(_AUTHOR_TEARDOWN))
def test_an_author_line_touching_the_handle_survives_a_verb(
    shape_copy,  # noqa: F811
    where,
):
    root = shape_copy("module")
    frag = _fragments(root, "mod")["o"]
    text = frag.read_text(encoding="utf-8")
    jm_teardown = "    if (self->handle)\n        p_o_destroy(self->handle);\n"
    assert text.count(jm_teardown) == 1, text
    authored = _AUTHOR_TEARDOWN[where]
    frag.write_text(text.replace(jm_teardown, authored), encoding="utf-8")
    # The destroy table reshapes jm's teardown, so the dealloc no longer
    # matches its old render: the case the whole re-render is for.
    cfg = C.load(root)
    cfg["o"]["destroy"] = {"returns": "int"}
    C.save(root, cfg)
    for argv in (
        ("method", "o", "m2", "--module", "mod"),
        ("apply",),
    ):
        r = run_cli(*argv, cwd=root)
        assert r.returncode == 0, (argv, (r.stdout + r.stderr)[-3000:])
        # In the dealloc itself: `O_new` sets the handle to NULL too, so a
        # search of the whole file would find the line wherever it went.
        from just_makeit._object import _extract_c_function_bodies

        dealloc = _extract_c_function_bodies(frag.read_text(encoding="utf-8"))[
            "O_dealloc"
        ]
        for line in authored.splitlines():
            if "flush" in line or "= NULL" in line:
                assert line in dealloc.splitlines(), (argv, line, dealloc)
