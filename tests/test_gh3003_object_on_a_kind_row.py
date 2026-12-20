"""``object`` on a handle's or capsule's argument row is refused by name.

GATE: no argument row of a ``kind`` module leaves ``apply`` as a traceback.
``object = "src"`` on a handle's ``create_args`` did, as a bare ``KeyError:
'type'``: the key is read on an object's ``init_params`` and on a composer's
source field, and the row has no ``type`` without it. So did a handle
method's and factory's argument, and a capsule's ``init_params``. A row with
no ``name`` did the same, as ``KeyError: 'name'``.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from _jmrun import run_cli  # noqa: E402

_HANDLE = """
[module.wr]
kind = "handle"
backing = "wr"
header = "demo/wr/wr.h"
type_name = "Writer"
create_fn = "wr_open"
close_fn = "wr_close"
"""
_CAPSULE = """
[module.wr]
kind = "capsule"
backing = "wr"
header = "demo/wr/wr.h"
capsule_name = "demo.wr"
"""

TABLES = {
    "create_args": _HANDLE + "create_args = [{row}]\n",
    "method": _HANDLE
    + 'methods = [{{ name = "put", fn = "wr_put", args = [{row}] }}]\n',
    "factory": _HANDLE
    + 'factories = [{{ name = "mk", create_fn = "wr_mk",'
    + " init_params = [{row}] }}]\n",
    "capsule": _CAPSULE + "init_params = [{row}]\n",
}


@pytest.mark.parametrize(
    "row, which, says",
    [
        (
            '{ name = "s", object = "src" }',
            "row 's'",
            '`object = "src"` is not read',
        ),
        ('{ name = "s" }', "row 's'", "no `type`"),
        ('{ type = "int" }', "row 1", "no `name`"),
    ],
    ids=["object", "no-type", "no-name"],
)
@pytest.mark.parametrize("table", TABLES)
def test_an_incomplete_row_is_refused_naming_it(
    tmp_path, table, row, which, says
):
    for args in (
        ("new", "demo"),
        ("object", "src"),
        (
            *("property", "src", "_capsule", "--type", "capsule"),
            *("--capsule", "demo.src"),
        ),
    ):
        cwd = tmp_path if args[0] == "new" else tmp_path / "demo"
        r = run_cli(*args, cwd=cwd)
        assert r.returncode == 0, r.stderr
    proj = tmp_path / "demo"
    toml = proj / "just-makeit.toml"
    with toml.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(TABLES[table].format(row=row))
    before = {p: p.read_bytes() for p in proj.rglob("*") if p.is_file()}
    for verb in (["apply"], ["status", "--check"]):
        r = run_cli(*verb, cwd=proj)
        assert r.returncode == 1, (r.stdout, r.stderr)
        said = " ".join(r.stderr.split())
        assert "module 'wr'" in said and which in said, said
        assert says in said and "KeyError" not in said, said
    after = {p: p.read_bytes() for p in proj.rglob("*") if p.is_file()}
    assert after == before
