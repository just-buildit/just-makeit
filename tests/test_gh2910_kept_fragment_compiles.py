"""gh-2910 / gh-2918: a fragment a verb updated in place compiles and runs.

`tests/test_gh2918_verb_keeps_fragment_text.py` holds the text: the
author's survives, jm's equals a fresh render. Text equality cannot see a
unit spliced in without one it depends on -- a wrapper calling a record's
dtype builder, whose cache nothing declared -- so the verbs whose in-place
splice carries the most are built here and imported.

GATE: on a module object whose kept fragment holds the author's helper,
      ``#define`` and hand-added binding (the oracle's seeds), each case
      below leaves a module extension that compiles, imports, constructs
      with the manifest's keyword arguments, and still calls the author's
      binding -- which reads the author's helper and ``#define``.
      For the issue's own case, `jm add --state` on a module object, the
      new keyword is accepted and the constructor's re-render is named.
"""

from __future__ import annotations

import subprocess
import sys

import _cbuild as cbuild
import pytest

from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit import _incpath as INC
from test_gh2057_verb_leaves_what_apply_writes import (
    CASES,
    SHAPES,
    _expand,
    shape_copy,  # noqa: F401  (the fixture)
)
from test_gh2918_verb_keeps_fragment_text import _fragments, _seed

#: (verb, case, shape): the in-place splices with the most to carry.
RUNS = [
    ("add", "state", "module"),
    ("remove", "state", "members-in-module"),
    ("remove", "property", "members-in-module"),
    ("record", "a-column-change", "struct-in-module"),
    ("method", "varargs", "module"),
    ("method", "reads-the-struct", "struct-in-module"),
]


def _declare_records(root, cfg) -> None:
    """Write each declared record struct into `o`'s sacred header, as its
    author would: jm names the columns (gh-1405) and never the struct."""
    header = INC.core_h(root, "o", cfg)
    text = header.read_text(encoding="utf-8")
    decls = "".join(
        "typedef struct {\n"
        + "".join(f"    {f['type']} {f['name']};\n" for f in rec["fields"])
        + f"}} {rec['name']};\n"
        for rec in C.records(cfg, "o")
        if rec.get("fields")
    )
    if decls:
        last = text.rindex("#include")
        at = text.index("\n", last) + 1
        header.write_text(text[:at] + decls + text[at:], encoding="utf-8")


@pytest.mark.parametrize(
    "verb, cname, sname", RUNS, ids=[f"{v}-{c}@{s}" for v, c, s in RUNS]
)
def test_an_updated_fragment_compiles_and_runs(
    shape_copy,  # noqa: F811
    verb,
    cname,
    sname,
):
    pytest.importorskip("numpy")
    shape = SHAPES[sname]
    root = shape_copy(sname)
    seeded = _fragments(root, shape.module)
    for fid, path in seeded.items():
        _seed(path, fid)
    r = run_cli(*_expand(CASES[verb][cname].argv, shape, root), cwd=root)
    assert r.returncode == 0, (r.stdout + r.stderr)[-3000:]
    if verb == "add":
        assert "constructor re-rendered whole" in r.stdout, r.stdout

    cfg = C.load(root)
    _declare_records(root, cfg)
    cname_ = C.module_paths(shape.module).cname
    ext_dir = INC.src_path(root, cname_, cfg)
    # The aggregator #includes each fragment; every other C source under
    # native/src is a core or a function the extension links.
    sources = [ext_dir / f"{cname_}_ext.c"] + [
        p
        for p in sorted((root / "native" / "src").rglob("*.c"))
        if "_ext" not in p.name
    ]
    pkg = C.project_name(cfg)
    out_dir = root / "src" / pkg / C.module_paths(shape.module).pypath
    cbuild.build(
        "ext",
        sources,
        cbuild.output(out_dir, C.module_paths(shape.module).leaf, "ext"),
        std="gnu99",
        includes=[root / INC.INC_DIR],
        numpy=True,
    )
    # The issue's case: the keyword `add` gave the constructor is taken.
    kwargs = "y=1.5" if verb == "add" else ""
    mod = f"{pkg}.{shape.module}"
    Cls = C.resolved_class_name(cfg, "o")
    prog = (
        "import sys; sys.path.insert(0, 'src')\n"
        f"from {mod} import {Cls}\n"
        f"obj = {Cls}({kwargs})\n"
        "print('hello', obj.jm_author_hello_o())\n"
        + ("print('y', obj.get_y())\n" if verb == "add" else "")
    )
    run = subprocess.run(
        [sys.executable, "-c", prog],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, (prog, run.stderr[-3000:])
    assert "hello 2.0" in run.stdout, run.stdout
    if verb == "add":
        assert "y 1.5" in run.stdout, run.stdout
