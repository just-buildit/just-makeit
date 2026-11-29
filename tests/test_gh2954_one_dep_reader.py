"""gh-2954: ``depends_on`` is read one way, by one reader.

Three ways a ``test_only`` or table entry used to be read as something else:

- a row jm could not read (``testonly``, no ``name``, ``test_only = "yes"``)
  was taken as a shipped dependency, in silence;
- ``jm app --object`` compared a table to a string and raised
  ``AttributeError``, and linked ``test_only`` entries into the application;
- the creation writers handed the raw list to the library wiring, so a
  ``test_only`` core was folded into ``lib<pkg>``; and ``view
  --create-core`` accepted a ``test_only`` link, which includes and links
  nothing.

The last test refuses a new read that goes round the reader.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit import _textio

SRC = Path(C.__file__).parent


def _jm(root: Path, *args: str) -> str:
    r = run_cli(*args, cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def _refused(root: Path, *args: str) -> str:
    r = run_cli(*args, cwd=root)
    assert r.returncode != 0, r.stdout + r.stderr
    assert "Traceback" not in r.stderr, r.stderr
    return r.stdout + r.stderr


def _project(tmp_path: Path, *new_args: str) -> Path:
    _jm(tmp_path, "new", "demo", *new_args)
    root = tmp_path / "demo"
    _jm(root, "object", "lo")
    _jm(root, "object", "wr")
    _jm(root, "object", "mix")
    return root


def _declare(root: Path, obj: str, toml: str) -> None:
    """Write ``depends_on = <toml>`` into *obj*'s fragment, as a hand would."""
    frag = root / "objects" / f"{obj}.toml"
    text = frag.read_text(encoding="utf-8")
    head = f"[{obj}]\n"
    assert text.count(head) == 1 and "depends_on" not in text, text
    _textio.write_text(
        frag, text.replace(head, f"{head}depends_on = {toml}\n")
    )


BAD_ROWS = {
    "typo": ('[{ name = "lo", testonly = true }]', "unknown key `testonly`"),
    "no-name": ("[{ test_only = true }]", "a table with a `name`"),
    "empty-name": ('[""]', "a table with a `name`"),
    "not-a-row": ("[3]", "a table with a `name`"),
    "not-a-list": ('"lo"', "must be a list"),
    "test_only-yes": (
        '[{ name = "lo", test_only = "yes" }]',
        "must be true or false",
    ),
    "link-yes": (
        '[{ name = "lo", link = "yes" }]',
        "must be true or false",
    ),
    "python-spelling": (
        '[{ name = "lo", test_only = "True" }]',
        "just-makeit upgrade",
    ),
}


@pytest.mark.parametrize("toml, said", BAD_ROWS.values(), ids=BAD_ROWS)
def test_a_row_jm_cannot_read_is_refused(
    tmp_path: Path, toml: str, said: str
) -> None:
    root = _project(tmp_path)
    _declare(root, "mix", toml)
    out = _refused(root, "apply")
    assert said in out, out
    assert "depends_on" in out, out


@pytest.mark.parametrize(
    "row, said",
    [
        ({"name": "lo", "testonly": True}, "unknown key `testonly`"),
        ({"link": True}, "a table with a `name`"),
    ],
    ids=["typo", "no-name"],
)
def test_a_kind_modules_rows_are_held_to_the_same(
    row: dict, said: str
) -> None:
    from just_makeit._keys import row_errors

    cfg = {"module": {"h": {"kind": "handle", "depends_on": [row]}}}
    (err,) = row_errors(cfg)
    assert said in err and err.startswith("module.h.depends_on[0]"), err


@pytest.mark.parametrize(
    "rows",
    ['[{ name = "lo", testonly = true }]', "[{ test_only = true }]", '"lo"'],
    ids=["typo", "no-name", "not-a-list"],
)
def test_a_plain_modules_rows_are_warned_about_not_refused(
    tmp_path: Path, rows: str
) -> None:
    """jm reads no `depends_on` on a module that is not a `kind` one."""
    root = _project(tmp_path)
    _jm(root, "module", "dsp")
    frag = root / "modules" / "dsp.toml"
    text = frag.read_text(encoding="utf-8")
    assert text.count("[module.dsp]\n") == 1, text
    _textio.write_text(
        frag,
        text.replace("[module.dsp]\n", f"[module.dsp]\ndepends_on = {rows}\n"),
    )
    r = run_cli("apply", cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "depends_on" in r.stdout + r.stderr, r.stdout + r.stderr


def test_a_note_on_a_row_is_not_refused(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _declare(root, "mix", '[{ name = "lo", doc = "the oscillator" }]')
    _jm(root, "apply")
    assert C.depends_on(C.load(root), "mix") == ["lo"]


def test_upgrade_respells_the_older_spelling(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _declare(root, "mix", '[{ name = "lo", test_only = "True" }]')
    _jm(root, "upgrade")
    assert C.depends_on(C.load(root), "mix") == []


@pytest.mark.parametrize(
    "entries, linked",
    [
        ('["lo", "wr"]', ["lo_core", "wr_core"]),
        (
            '[{ name = "lo", link = true }, '
            '{ name = "wr", test_only = true }]',
            ["lo_core"],
        ),
    ],
    ids=["names", "tables"],
)
def test_an_app_links_what_ships(
    tmp_path: Path, entries: str, linked: "list[str]"
) -> None:
    root = _project(tmp_path)
    _declare(root, "mix", entries)
    _jm(root, "apply")
    _jm(root, "app", "--object", "mix", "--name", "mixapp")
    text = (root / "CMakeLists.txt").read_text(encoding="utf-8")
    start = text.index("target_link_libraries(mixapp ")
    items = text[start : text.index(")", start)].split()
    assert [i for i in items if i.endswith("_core")] == ["mix_core", *linked]


def _with_helper(tmp_path: Path) -> Path:
    """``mix`` test-only-depends on a hand-written ``c_deps`` core."""
    root = _project(tmp_path, "--c-dep", "helper")
    helper = root / "native" / "src" / "helper"
    helper.mkdir(parents=True, exist_ok=True)
    _textio.write_text(
        helper / "CMakeLists.txt",
        "add_library(helper_core OBJECT helper.c)\n",
    )
    return root


def _folded(root: Path, core: str) -> bool:
    text = (root / "CMakeLists.txt").read_text(encoding="utf-8")
    return f"$<TARGET_OBJECTS:{core}>" in text


@pytest.mark.parametrize("module", [False, True], ids=["standalone", "member"])
def test_a_test_only_core_is_folded_into_no_library(
    tmp_path: Path, module: bool
) -> None:
    root = _with_helper(tmp_path)
    _jm(root, "module", "dsp")
    cfg = C.load(root)
    cfg["probe"] = {
        "depends_on": [{"name": "helper", "test_only": True}],
        "arg_type": "float",
        "return_type": "float",
    }
    if module:
        cfg["module"]["dsp"]["objects"] = ["probe"]
    C.save(root, cfg)
    _jm(root, "apply")
    assert _folded(root, "probe_core")
    assert not _folded(root, "helper_core")


def test_a_shipped_one_still_is(tmp_path: Path) -> None:
    root = _with_helper(tmp_path)
    cfg = C.load(root)
    cfg["probe"] = {
        "depends_on": ["helper"],
        "arg_type": "float",
        "return_type": "float",
    }
    C.save(root, cfg)
    _jm(root, "apply")
    assert _folded(root, "helper_core")


def test_create_core_needs_a_link_that_ships(tmp_path: Path) -> None:
    _jm(tmp_path, "new", "demo")
    root = tmp_path / "demo"
    _jm(root, "module", "spectral")
    _jm(root, "object", "corr", "--module", "spectral")
    _jm(root, "module", "acquire")
    _jm(root, "object", "acq", "--module", "acquire")
    cfg = C.load(root)
    cfg["acq"]["depends_on"] = [
        {"name": "corr", "link": True, "test_only": True}
    ]
    C.save(root, cfg)
    _jm(root, "apply")
    out = _refused(
        root,
        "view",
        "corr",
        "Acquisition",
        "--module",
        "acquire",
        "--create-fn",
        "acq_corr_search",
        "--create-core",
        "acq",
        "--init-param",
        "gain:double",
    )
    assert "must depend on the view's parent with a link" in out, out


# -- the gate: no read goes round the reader ----------------------------------

KEYS = {"depends_on", "extra_link_libs"}
#: The functions that may read the two keys off a manifest: the accessors,
#: and the checks that report on the raw value.
KEY_READERS = {
    "_config.py": {
        "depends_on_raw",
        "capsule_depends_on",
        "component_link_entries",
        "module_link_entries",
    },
    "_keys.py": {"unknown_keys"},
}
#: Calls returning the raw entries, ``test_only`` ones included.
RAW = {
    "depends_on_raw",
    "capsule_depends_on",
    "handle_depends_on",
    "component_link_entries",
    "module_link_entries",
}
#: Where raw entries may go: each of these drops, or is asked about, the
#: ``test_only`` ones itself.
CONSUMERS = {
    "shipped_deps",
    "test_only_deps",
    "dep_link_libs",
    "transitive_dep_cores",
    "test_only_dep_cores",
    "dep_core_libs",
    "_dep_core_libs",
    "_core_h_includes",
    "_inject_includes_into_core_h",
    "test_only_libs",
    "every_link_name",
}
PRIVATE = {"_dep_name", "_dep_links", "_dep_test_only"}


def _name(call: ast.Call) -> str:
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")


def _function(node: ast.AST, parents: dict) -> str:
    while node in parents:
        node = parents[node]
        if isinstance(node, ast.FunctionDef):
            return node.name
    return ""


def _allowed(node: ast.AST, parents: dict, module: str) -> bool:
    """Whether raw entries at *node* go to a reader, or are only carried."""
    p = parents[node]
    if isinstance(p, ast.Call):
        if _name(p) == "list":
            return _allowed(p, parents, module)
        return _name(p) in CONSUMERS
    if isinstance(p, ast.keyword):
        return p.arg in KEYS | {f"{k}_" for k in KEYS}
    if isinstance(p, ast.Dict):
        key = p.keys[p.values.index(node)]
        return isinstance(key, ast.Constant) and key.value in KEYS
    # `list(extra_link_libs or [])`, and a store back into the manifest.
    if isinstance(p, ast.BoolOp):
        return _allowed(p, parents, module)
    if isinstance(p, ast.Assign):
        return all(
            isinstance(t, ast.Subscript)
            and isinstance(t.slice, ast.Constant)
            and t.slice.value in KEYS
            for t in p.targets
        )
    if isinstance(p, ast.Return):
        return _function(node, parents) == "handle_depends_on"
    if isinstance(p, ast.If):
        return node is p.test
    return False


def _bypasses(tree: ast.Module, module: str) -> "list[str]":
    parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
    out = []
    for n in ast.walk(tree):
        key = None
        if isinstance(n, ast.Call) and _name(n) == "get" and n.args:
            key = n.args[0]
        elif isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Load):
            key = n.slice
        if isinstance(key, ast.Constant) and key.value in KEYS:
            if _function(n, parents) not in KEY_READERS.get(module, ()):
                out.append(f"{module}:{n.lineno} reads {key.value!r}")
        raw = (isinstance(n, ast.Call) and _name(n) in RAW) or (
            isinstance(n, ast.Name)
            and n.id in KEYS
            and isinstance(n.ctx, ast.Load)
            # `_config.depends_on(cfg, c)`, the accessor of shipped names.
            and not (isinstance(parents[n], ast.Call) and parents[n].func is n)
        )
        if raw and not _allowed(n, parents, module):
            out.append(f"{module}:{n.lineno} uses raw entries")
        used = getattr(n, "attr", getattr(n, "id", None))
        if used in PRIVATE and module != "_config.py":
            out.append(f"{module}:{n.lineno} uses {used}")
    return out


def test_no_read_goes_round_the_reader() -> None:
    found = []
    for path in sorted(SRC.rglob("*.py")):
        if {"examples", "templates"} & set(path.relative_to(SRC).parts):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found += _bypasses(tree, path.name)
    assert not found, "\n".join(found)


@pytest.mark.parametrize(
    "source",
    [
        'for d in cfg.get(o, {}).get("depends_on", []):\n    d.endswith("x")',
        'x = cfg[o]["extra_link_libs"]',
        "y = [d for d in C.depends_on_raw(cfg, o) if d]",
        "def f(depends_on):\n    return [d + '_core' for d in depends_on]",
        "z = C.dep_names(C.depends_on_raw(cfg, o))",
        "w = C._dep_name(d)",
        "def f(extra_link_libs):\n    return list(extra_link_libs) + ['m']",
        "v = ' '.join(C.component_link_entries(cfg, o))",
    ],
    ids=[
        "get",
        "subscript",
        "iterate",
        "param",
        "dep_names",
        "private",
        "link-param",
        "link-entries",
    ],
)
def test_the_gate_sees_each_way_round(source: str) -> None:
    assert _bypasses(ast.parse(source), "probe.py")
