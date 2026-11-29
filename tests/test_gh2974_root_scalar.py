"""gh-2974: a top-level key that is neither a reserved section nor a table
is refused at load, naming the key.

`_config.components` returned every top-level key outside jm's reserved
sections, scalars included, though its docstring said tables. 0.140.0's
project-wide record check (gh-2889) called `.get` on each one, so a manifest
whose root held ``record_name = "WidgetStats"`` died in `load_manifest`,
`jm apply` and `jm status` with ``AttributeError: 'str' object has no
attribute 'get'``; 0.139.1 had ignored the line in silence. Such a key
belongs to no component and is no setting jm has: it refers to nothing, and
is refused (gh-1914's rule, gh-2927's shape) by
`_config.root_key_errors`, in `load` and in `save`. `components` returns
tables only. A root ``[[array of tables]]`` that is not a reserved section
(``[[enum]]``, ``[[app]]``, ...) is refused the same way: it is no
component, and every reader of one took it for a table.

GATE: `load_manifest`, `jm apply` and `jm status` on a root str, int, bool,
      array of scalars and array of tables -- in the manifest or in an
      included fragment -- each refuse with one ``error:`` line naming the
      key, never a traceback, and write nothing; `save` refuses one too. The
      same key inside a component, as doppler declares it (a method's
      ``record_name`` in an ``objects/*.toml`` fragment), loads as before.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit import components, load_manifest
from just_makeit._report import Refusal

#: Each root value the gate covers, as TOML, keyed by the test id. The key
#: is the one doppler's gate-script fixtures write.
ROOT_VALUES = {
    "str": 'record_name = "WidgetStats"\n',
    "int": "record_name = 3\n",
    "bool": "record_name = true\n",
    "array": 'record_name = ["a", "b"]\n',
}

#: A method row as doppler's `objects/syncword.toml` declares one: the
#: `record_name` lives inside a component, where it means something.
_METHOD = """
[[w.methods]]
name = "find"
arg_type = "void"
return_type = "w_hit_t"
single = true
record_name = "WidgetStats"
result_fields = [{ name = "found", type = "int" }]
"""


@pytest.fixture(scope="module")
def scaffold(tmp_path_factory) -> Path:
    """One `jm new p --object w` project, the split layout doppler uses."""
    where = tmp_path_factory.mktemp("gh2974")
    r = run_cli("new", "p", "--object", "w", cwd=where)
    assert r.returncode == 0, (r.stdout + r.stderr)[-2000:]
    return where / "p"


@pytest.fixture
def project(scaffold, tmp_path) -> Path:
    """A fresh copy of the scaffold for one test to change."""
    import shutil

    root = tmp_path / "p"
    shutil.copytree(scaffold, root, symlinks=True)
    return root


def _tree(root: Path) -> "dict[str, bytes]":
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    }


def _prepend(path: Path, text: str) -> None:
    """Put *text* at the root: above the first table, where TOML puts a
    bare key in the document rather than in a table."""
    path.write_text(text + path.read_text(encoding="utf-8"), encoding="utf-8")


def _stray_in_manifest(root: Path, value: str) -> str:
    _prepend(root / C.FILENAME, value)
    return "record_name"


def _stray_in_fragment(root: Path, value: str) -> str:
    _prepend(root / "objects" / "w.toml", value)
    return "record_name"


def _stray_table_array(root: Path, value: str) -> str:
    del value
    with (root / C.FILENAME).open("a", encoding="utf-8") as f:
        f.write('\n[[widget]]\nname = "a"\n')
    return "widget"


def _cases():
    for kind, value in ROOT_VALUES.items():
        yield pytest.param(_stray_in_manifest, value, kind, id=kind)
    yield pytest.param(
        _stray_in_fragment, ROOT_VALUES["str"], "str", id="fragment-str"
    )
    yield pytest.param(
        _stray_table_array, "", "array of tables", id="array-of-tables"
    )


_KIND_WORDS = {
    "str": "a string",
    "int": "an integer",
    "bool": "a boolean",
    "array": "an array,",
    "array of tables": "an array of tables",
}


@pytest.mark.parametrize("plant, value, kind", list(_cases()))
def test_load_manifest_refuses_a_root_non_table(project, plant, value, kind):
    key = plant(project, value)
    with pytest.raises(Refusal) as got:
        load_manifest(project)
    msg = str(got.value)
    assert f"top-level key '{key}' holds {_KIND_WORDS[kind]}" in msg, msg


@pytest.mark.parametrize("verb", ["apply", "status"])
@pytest.mark.parametrize("plant, value, kind", list(_cases()))
def test_every_command_refuses_a_root_non_table(
    project, plant, value, kind, verb
):
    key = plant(project, value)
    before = _tree(project)
    r = run_cli(verb, cwd=project)
    out = r.stdout + r.stderr
    errors = [ln for ln in r.stderr.splitlines() if ln.startswith("error:")]
    assert r.returncode != 0, out[-2000:]
    assert "Traceback" not in out, out[-2000:]
    assert errors, out[-2000:]
    assert all(f"top-level key '{key}'" in e for e in errors), out[-2000:]
    assert _tree(project) == before, "a refused command wrote"


def test_save_refuses_a_root_non_table(project):
    cfg = C.load(project)
    cfg["record_name"] = "WidgetStats"
    with pytest.raises(Refusal, match="top-level key 'record_name'"):
        C.save(project, cfg)


def test_components_returns_tables_only():
    """The crash's cause, held apart from the refusal: a raw manifest that
    never went through `load` still yields no scalar to a reader."""
    assert components(
        {"record_name": "WidgetStats", "widget": [{}], "w": {}, "enum": []}
    ) == ["w"]


def test_the_key_inside_a_component_still_loads(project):
    """Doppler's layout: `record_name` on a method row in an
    `objects/*.toml` fragment, and the same key directly in the component's
    table, where the key walk names it and nothing refuses it."""
    frag = project / "objects" / "w.toml"
    text = frag.read_text(encoding="utf-8")
    assert text.startswith("[w]\n"), text
    frag.write_text(
        text.replace("[w]\n", '[w]\nrecord_name = "WidgetStats"\n', 1)
        + _METHOD,
        encoding="utf-8",
    )
    cfg = load_manifest(project)
    assert cfg["w"]["record_name"] == "WidgetStats"
    (row,) = [m for m in cfg["w"]["methods"] if m["name"] == "find"]
    assert row["record_name"] == "WidgetStats"
    assert "w" in components(cfg)
    r = run_cli("status", cwd=project)
    out = r.stdout + r.stderr
    assert "Traceback" not in out, out[-2000:]
    assert "top-level key" not in out, out[-2000:]
    assert not [ln for ln in r.stderr.splitlines() if ln.startswith("error:")]


#: A root array of tables, as a fragment would hold one.
_STRAY_AOT = '\n[[widget]]\nname = "a"\n'


def _errors(r) -> "list[str]":
    return [ln for ln in r.stderr.splitlines() if ln.startswith("error:")]


def test_a_fragments_stray_key_names_the_fragment(project):
    """A stray key in an included fragment is refused naming that file,
    not only the key: the merged manifest no longer says where it was."""
    with (project / "objects" / "w.toml").open("a", encoding="utf-8") as f:
        f.write(_STRAY_AOT)
    with pytest.raises(Refusal) as got:
        load_manifest(project)
    want = str(Path("objects") / "w.toml") + ": top-level key 'widget'"
    assert want in str(got.value), str(got.value)
    r = run_cli("status", cwd=project)
    assert r.returncode != 0 and _errors(r), (r.stdout + r.stderr)[-2000:]
    assert all(want in e for e in _errors(r)), r.stderr[-2000:]


def test_two_fragments_with_one_stray_key_are_refused_for_the_key(project):
    """Two fragments holding the same stray key: the stray-key refusal
    fires first. The merge's "'widget' already exists" would advise
    `jm remove object widget`, for an object that never existed."""
    for name in ("w", "x"):
        with (project / "objects" / f"{name}.toml").open(
            "a", encoding="utf-8"
        ) as f:
            f.write(_STRAY_AOT)
    r = run_cli("status", cwd=project)
    out = r.stdout + r.stderr
    assert r.returncode != 0 and _errors(r), out[-2000:]
    assert "already exists" not in out, out[-2000:]
    assert "top-level key 'widget'" in out, out[-2000:]


def test_apply_fragment_refuses_a_stray_key_before_copying(project, tmp_path):
    """`jm apply <fragment>` refuses a stray root key naming the fragment,
    and copies nothing into `objects/`."""
    incoming = tmp_path / "incoming" / "s.toml"
    incoming.parent.mkdir()
    incoming.write_text(
        'n = 1\n[s]\narg_type = "float"\nreturn_type = "float"\n',
        encoding="utf-8",
    )
    before = _tree(project)
    r = run_cli("apply", str(incoming), cwd=project)
    out = r.stdout + r.stderr
    assert r.returncode != 0, out[-2000:]
    assert "Traceback" not in out, out[-2000:]
    assert any(f"{incoming}: top-level key 'n'" in e for e in _errors(r)), out[
        -2000:
    ]
    assert not (project / "objects" / "s.toml").exists()
    assert _tree(project) == before, "a refused apply wrote"
