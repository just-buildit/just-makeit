"""gh-3001: a container's accessors a header already declares stay the header's.

A container property added in the manifest -- to a module object or to a view
-- is owed its count, key and value accessors, the prototypes `jm property`
writes. When a header ``_core.h`` includes, directly or through others,
already declares one of them (an author names them with ``count_fn`` /
``key_fn`` / ``value_fn``), `apply` adds no second prototype whatever its
signature: with `int` where jm would write `size_t` the second one stopped
the build with ``conflicting types for 'row_count'``.

Every shape of container, a module object's, a view's and a view hosted by
another module whose constructor lives in a ``create_core`` object.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from _cmake import PYTHON3_ARG
from _compilers import default_cc
from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit import _incpath as INC
from just_makeit import _textio

_NEEDS_BUILD = pytest.mark.skipif(
    shutil.which("cmake") is None or default_cc() is None,
    reason="needs cmake and a compiler",
)

ROWS = "demo/rows/rows.h"

#: Each container, with the author's accessors for it. The signatures are
#: not jm's (`int` where it writes `size_t`, `const void *` for the state).
CASES = {
    "list": (
        {
            "name": "rows",
            "type": "list",
            "value_type": "int",
            "count_fn": "row_count",
            "value_fn": "row_at",
        },
        ("row_count", "row_at"),
    ),
    "tuple": (
        {
            "name": "rows",
            "type": "tuple",
            "value_type": "int",
            "count_fn": "row_count",
            "value_fn": "row_at",
        },
        ("row_count", "row_at"),
    ),
    "dict": (
        {
            "name": "rows",
            "type": "dict",
            "value_type": "int",
            "count_fn": "row_count",
            "key_fn": "row_key",
            "value_fn": "row_at",
        },
        ("row_count", "row_key", "row_at"),
    ),
    "codec": (
        {
            "name": "rows",
            "type": "dict",
            "codec": "kw",
            "count_fn": "row_count",
            "key_fn": "row_key",
            "entry_fn": "row_entry",
            "entry_type": "row_rec_t",
            "type_field": "type",
            "count_field": "count",
            "value_field": "value",
        },
        ("row_count", "row_key"),
    ),
}
CODEC = {
    "discriminant": "char",
    "scalar_collapse": True,
    "entries": [{"code": "X", "ctype": "int64_t"}],
}

#: The author's declarations. A static inline one and a macro are declared
#: too, and are exercised for a list.
PROTOS = {
    "row_count": "int row_count(const void *s);",
    "row_at": "int row_at(const void *s, int i);",
    "row_key": "const char *row_key(const void *s, int i);",
    "row_entry": "int row_entry(const void *s, int i);",
}


def _jm(root: Path, *args: str) -> str:
    r = run_cli(*args, cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def _build(root: Path) -> None:
    build = root / "build"
    for cmd in (
        ["cmake", "-S", root, "-B", build, PYTHON3_ARG],
        ["cmake", "--build", build],
    ):
        r = subprocess.run(
            [str(c) for c in cmd], capture_output=True, text=True
        )
        assert r.returncode == 0, r.stdout + r.stderr


def _snapshot(root: Path) -> "dict[str, bytes]":
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "build" not in p.relative_to(root).parts
    }


def _include_rows(root: Path, comp: str) -> None:
    core_h = INC.core_h(root, comp)
    text = core_h.read_text(encoding="utf-8")
    anchor = '#include "demo/clib_common.h"'
    assert text.count(anchor) == 1
    _textio.write_text(
        core_h, text.replace(anchor, f'{anchor}\n#include "{ROWS}"')
    )


def _project(tmp_path: Path, names: "tuple[str, ...]", style: str) -> Path:
    """``dsp.lo`` and, in module ``far``, ``burst``; the author's header
    declares *names* (*style*: a prototype or a ``static inline``) and the
    core of ``lo`` includes it, and defines each when it is a prototype."""
    _jm(tmp_path, "new", "demo")
    root = tmp_path / "demo"
    _jm(root, "module", "dsp")
    _jm(root, "object", "lo", "--module", "dsp")
    _jm(root, "module", "far")
    _jm(root, "object", "burst", "--module", "far")
    cfg = C.load(root)
    cfg["burst"]["depends_on"] = [{"name": "lo", "link": True}]
    cfg["codec"] = {"kw": CODEC}
    C.save(root, cfg)
    _jm(root, "apply")
    lines = []
    for n in names:
        proto = PROTOS[n]
        if style == "inline":
            head = proto.rsplit(")", 1)[0]
            lines.append(f"static inline {head}) {{ return 0; }}")
        else:
            lines.append(proto)
    path = INC.resolve(root, ROWS)
    path.parent.mkdir(parents=True)
    _textio.write_text(
        path,
        "#ifndef ROWS_H\n#define ROWS_H\n#include <stddef.h>\n"
        + "\n".join(lines)
        + "\n#endif\n",
    )
    _include_rows(root, "lo")
    if style == "proto":
        core_c = INC.src_path(root, "lo") / "lo_core.c"
        with core_c.open("a", encoding="utf-8") as fh:
            for n in names:
                head = PROTOS[n].rstrip(";")
                fh.write(f"\n{head}\n{{\n    (void)s;\n    return 0;\n}}\n")
    return root


def _place(root: Path, where: str, prop: dict) -> None:
    """Add *prop* to the object, or to a view of it, in the manifest."""
    cfg = C.load(root)
    if where == "object":
        cfg["lo"]["properties"] = [prop]
        C.save(root, cfg)
        return
    far = where == "hosted-view"
    extra = ("--create-core", "burst") if far else ()
    _jm(
        root,
        *("view", "lo", "Slow", "--module", "far" if far else "dsp"),
        *("--create-fn", "demo_lo_slow", *extra),
    )
    cfg = C.load(root)
    cfg["lo"]["views"][0]["properties"] = [prop]
    C.save(root, cfg)
    module = "far" if far else "dsp"
    (INC.src_path(root, module) / f"{module}_ext_slow.c").unlink()


def _declares(root: Path, comp: str, names: "tuple[str, ...]") -> "list[str]":
    """The names the sacred core header declares itself."""
    text = INC.core_h(root, comp).read_text(encoding="utf-8")
    return [n for n in names if f" {n}(" in text or f"*{n}(" in text]


WHERES = ["object", "view", "hosted-view"]


@pytest.mark.parametrize("where", WHERES)
@pytest.mark.parametrize("style", ["proto", "inline"])
@pytest.mark.parametrize("case", CASES)
def test_apply_declares_nothing_the_author_declares(
    tmp_path: Path, case: str, style: str, where: str
) -> None:
    prop, names = CASES[case]
    root = _project(tmp_path, names, style)
    _place(root, where, prop)
    _jm(root, "apply")
    assert _declares(root, "lo", names) == []
    before = _snapshot(root)
    _jm(root, "apply")
    assert _snapshot(root) == before


@pytest.mark.parametrize("where", WHERES)
def test_a_name_the_author_does_not_declare_still_is(
    tmp_path: Path, where: str
) -> None:
    """The author declares the count and the value; the key is jm's."""
    prop, names = CASES["dict"]
    root = _project(tmp_path, ("row_count", "row_at"), "proto")
    _place(root, where, prop)
    _jm(root, "apply")
    assert _declares(root, "lo", names) == ["row_key"]


@_NEEDS_BUILD
@pytest.mark.parametrize("where", WHERES)
@pytest.mark.parametrize("style", ["proto", "inline"])
@pytest.mark.parametrize("case", ["list", "tuple", "dict"])
def test_a_container_over_the_authors_accessors_builds(
    tmp_path: Path, case: str, style: str, where: str
) -> None:
    prop, names = CASES[case]
    root = _project(tmp_path, names, style)
    _place(root, where, prop)
    _jm(root, "apply")
    _build(root)


CODEC_HEADER = """#ifndef ROWS_H
#define ROWS_H
#include <stddef.h>
typedef struct {
    char tag[8];
    char type;
    size_t count, elem_size;
    unsigned char *value;
} row_rec_t;
int row_count(const void *s);
const char *row_key(const void *s, int i);
const row_rec_t *row_entry(const void *s, size_t i);
#endif
"""
CODEC_BODY = """
#include <string.h>
int row_count(const void *s) { (void)s; return 1; }
const char *row_key(const void *s, int i) { (void)s; (void)i; return "K"; }
const row_rec_t *row_entry(const void *s, size_t i)
{
    static row_rec_t rec;
    static long long v = 7;
    (void)s; (void)i;
    strcpy(rec.tag, "K");
    rec.type = 'X';
    rec.count = 1;
    rec.elem_size = 8;
    rec.value = (unsigned char *)&v;
    return &rec;
}
"""


@_NEEDS_BUILD
@pytest.mark.parametrize("where", WHERES)
def test_a_codec_container_over_the_authors_accessors_builds(
    tmp_path: Path, where: str
) -> None:
    """The count, key and entry cursor are the author's, in `int` and
    `const void *` forms jm does not write; none is declared again."""
    prop, _ = CASES["codec"]
    root = _project(tmp_path, (), "proto")
    _textio.write_text(INC.resolve(root, ROWS), CODEC_HEADER)
    core_c = INC.src_path(root, "lo") / "lo_core.c"
    with core_c.open("a", encoding="utf-8") as fh:
        fh.write(CODEC_BODY)
    _place(root, where, prop)
    _jm(root, "apply")
    assert _declares(root, "lo", ("row_count", "row_key", "row_entry")) == []
    _build(root)
