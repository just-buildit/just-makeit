"""gh-2926: no C name jm derives may sit in CPython's ``Py`` / ``_Py``.

``Python.h`` declares thousands of names there. A handle with
``type_name = "PyList"``, or just ``jm object py_list`` (class ``PyList``),
wrote ``typedef struct {...} PyListObject;``, exited 0, and the extension
did not compile: ``conflicting types for 'PyListObject'``. A module function
``PyList_New`` and a method ``Append`` on an object ``PyList`` failed the
same way.

Nothing here lists CPython's names, or jm's. The renders are the oracle: a
``Py`` name is written into each place a manifest takes a name, and wherever
the C then defines a reserved identifier carrying it, the manifest must be
refused. For the module kinds the places are every string in the fixtures of
gh-2838 (which switch every member on), read against both the kind's member
table and its rendered definitions; for objects, views, plain modules and
functions they are the verbs, run with the refusal off and then on.
"""

from __future__ import annotations

import copy
import inspect
import re
import shutil
import sysconfig
from pathlib import Path

import pytest
from _jmrun import run_cli
from test_gh2838_member_collisions import (
    _CASES,
    _definitions,
    _lines_run,
    _lines_that_add,
    _listed,
    _render,
)

from just_makeit import _config as C
from just_makeit import _csym, _textio
from just_makeit._docsync import _code_mask

#: A reserved spelling CPython will never declare, so any reserved name
#: carrying it was derived from where it was written.
_MARK = "PyZz"

_IDENT = re.compile(r"[A-Za-z_]\w*\Z")


def _marked(names) -> "set[str]":
    """The names among *names* that are reserved and derived from the mark."""
    return {n for n in names if _csym.is_reserved(n) and _MARK in n}


def _author_key(key: str) -> bool:
    """True for a key whose value is a C name the author spells: jm declares
    or calls it, and derives nothing from it."""
    return key in _csym.AUTHOR_NAMED_KEYS or key.endswith("_fn")


def _strings(node, key=""):
    """``(key, value)`` for every identifier-shaped string under *node*."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _strings(v, k)
    elif isinstance(node, list):
        for v in node:
            yield from _strings(v, key)
    elif isinstance(node, str) and _IDENT.match(node):
        yield key, node


def _replaced(node, old: str, new: str):
    """*node* with every string equal to *old* respelled *new*, so a name
    and each reference to it move together."""
    if isinstance(node, dict):
        return {
            _replaced(k, old, new): _replaced(v, old, new)
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [_replaced(v, old, new) for v in node]
    return new if node == old else node


def _defined(kind: str, cfg: dict) -> "set[str]":
    """Every name the kind's member table or render defines in C."""
    return _listed(kind, cfg)[0] | _definitions(_render(kind, cfg))


def _header_names() -> "tuple[set[str], list[Path]]":
    """Every ``Py*`` / ``_Py*`` identifier in the C of this interpreter's own
    headers, and the headers read.

    ``include`` and ``platinclude`` both, since ``pyconfig.h`` may sit in
    either (and is Windows's own file there); CPython's own directories
    only, not what a package installs beside them. Comments and strings are
    not C, and neither is the file an ``#include`` names.
    """
    paths = sysconfig.get_paths()
    headers = sorted(
        {
            h
            for key in ("include", "platinclude")
            for sub in ("*.h", "cpython/*.h", "internal/*.h")
            for h in Path(paths[key]).glob(sub)
        }
    )
    names: "set[str]" = set()
    for h in headers:
        mask = _code_mask(h.read_text(encoding="utf-8", errors="replace"))
        mask = re.sub(r"^\s*#\s*include.*$", "", mask, flags=re.M)
        names |= set(re.findall(r"\b_?Py\w*", mask))
    return names, headers


def test_no_name_python_h_declares_escapes_the_rule() -> None:
    """The boundary is measured, on the interpreter running the suite: every
    ``Py*`` / ``_Py*`` name its headers use is one the rule refuses. A
    CPython that adds ``Pyfoo`` fails here. Never skipped: a suite that
    builds extensions has the headers."""
    names, headers = _header_names()
    assert "Python.h" in {h.name for h in headers}, headers
    assert {"PyObject", "PyListObject", "Py_ssize_t"} <= names, "not read"
    assert len(names) > 1000, len(names)
    escaped = sorted(n for n in names if not _csym.is_reserved(n))
    assert escaped == []


@pytest.mark.parametrize("kind, make", _CASES)
def test_every_reserved_name_a_kind_derives_is_refused(kind, make) -> None:
    base = make()
    assert _csym.reserved_errors(base) == [], "the fixture is legal"
    names = {
        v for k, v in _strings(base["module"]) if not _author_key(k)
    } | set(base["module"])
    unrefused, armed = [], 0
    for old in sorted(names):
        for new in (_MARK, f"_{_MARK}"):
            cfg = copy.deepcopy(base)
            cfg["module"] = _replaced(cfg["module"], old, new)
            if next(iter(cfg["module"])) == new:
                continue  # the fixtures find their module by its id
            try:
                made = _marked(_defined(kind, cfg))
            except (ValueError, NotImplementedError, KeyError, SystemExit):
                continue  # not a place a name goes; the kind refuses it
            if not made:
                continue
            armed += 1
            if not _csym.reserved_errors(cfg):
                unrefused.append((old, new, sorted(made)[:3]))
    assert not unrefused, (
        "these manifest values derive a C name in CPython's namespace and"
        " are accepted; ask their root in _csym.reserved_errors"
        " (gh-2926):\n  " + "\n  ".join(map(str, unrefused))
    )
    # A capsule writes every name behind `_fn_`.
    assert kind == "capsule" or armed >= 2, f"{kind}: {armed}; not armed"


#: The type each kind publishes, by the key that names it.
_TYPE_KEYS = {
    "handle": [("hmod", ("type_name",))],
    "composer": [
        ("wmod", ("source", "type_name")),
        ("wmod", ("segment", "type_name")),
        ("wmod", ("timeline", "type_name")),
        ("wmod", ("oo", "composer_type_name")),
    ],
}


@pytest.mark.parametrize(
    "kind, module, path",
    [
        pytest.param(kind, mod, path, id=f"{kind}-{'.'.join(path)}")
        for kind, rows in _TYPE_KEYS.items()
        for mod, path in rows
    ],
)
def test_a_type_name_is_refused_naming_the_key_and_the_c_name(
    kind, module, path
) -> None:
    """The issue's gate: each type name in each member table."""
    make = next(p.values[1] for p in _CASES if p.values[0] == kind)
    cfg = make()
    table = cfg["module"][module]
    for step in path[:-1]:
        table = table[step]
    table[path[-1]] = "PyList"
    assert "PyListObject" in _listed(kind, cfg)[0], "the table has it"
    errors = C.duplicate_name_errors(cfg) + _csym.reserved_errors(cfg)
    assert len(errors) == 1, errors
    assert path[-1] in errors[0] and "'PyList" in errors[0], errors[0]
    assert re.search(r"derives the C name 'PyList\w+'", errors[0])


# ── each refusal names the edit that clears it ────────────────────────────

#: A backticked table, and the key in it unless the table is to be renamed.
_SPEC = re.compile(r"`\[\[?([^`\]]+)\]\]?(?: (\w+))?`")


def _alternatives(error: str) -> "list[list[tuple[list[str], str | None]]]":
    """The edits *error* offers after its ``--``: each a list of
    ``(table path, key)``, any one of which is said to be enough."""
    fixes = error.rsplit(" -- ", 1)[1].split(", or ")
    out = []
    for fix in fixes:
        specs = [
            ([a or b for a, b in re.findall(r'"([^"]*)"|([^."]+)', t)], k)
            for t, k in _SPEC.findall(fix)
        ]
        assert specs, f"no key to change in: {error}"
        out.append([(path, key or None) for path, key in specs])
    return out


def _follow(cfg: dict, edits, tag: int) -> dict:
    """*cfg* after making *edits*, the way a reader of the message would: a
    clean name written at the key, or the table renamed."""
    cfg = copy.deepcopy(cfg)
    for path, key in edits:
        clean = f"Zqclean{tag}"
        at = cfg
        for step in path[:-1]:
            at = at[step]
        if key is None:
            at[clean.lower()] = at.pop(path[-1])
            continue
        node = at[path[-1]] if path[-1] in at else at.setdefault(path[-1], {})
        if isinstance(node, list):
            for i, row in enumerate(node):
                if _csym.is_reserved(str(row.get(key))):
                    row[key] = f"{clean}{i}"
        else:
            node[key] = clean
    return cfg


def _assert_each_refusal_can_be_followed(cfg: dict) -> int:
    """Every edit a refusal of *cfg* names removes that refusal, and making
    them all leaves none. Returns how many refusals there were."""
    errors = _csym.reserved_errors(cfg)
    for error in errors:
        for n, edits in enumerate(_alternatives(error)):
            after = _csym.reserved_errors(_follow(cfg, edits, n))
            assert error not in after, f"{edits} does not clear: {error}"
    rest, tag = cfg, 0
    while _csym.reserved_errors(rest):
        tag += 1
        assert tag <= len(errors), _csym.reserved_errors(rest)
        edits = _alternatives(_csym.reserved_errors(rest)[0])[0]
        rest = _follow(rest, edits, tag)
    return len(errors)


_HANDLE = {"kind": "handle", "backing": "hb"}
_COMPOSER = {
    "kind": "composer",
    "backing": "PyB",
    "source": {"type_name": "PyS"},
    "segment": {"type_name": "PyG"},
    "timeline": {"type_name": "PyT"},
    "oo": {"composer_type_name": "PyC"},
}

#: One manifest per way a name is refused; the line test below holds it to
#: running every line of the check.
_REFUSED = {
    "project": {"project": {"name": "PyD", "c_prefix": "PyD"}},
    "project-unprefixed": {"project": {"name": "PyD"}},
    "c_prefix": {"project": {"name": "p", "c_prefix": "Py"}, "o": {}},
    "object-class": {"py_list": {}},
    "object-class_name": {"o": {"class_name": "PyList"}},
    "object-stem": {"PyList": {}},
    "object-both": {"PyList": {"class_name": "PyOther"}},
    "view": {"o": {"views": [{"class_name": "PyV"}]}},
    "function": {"module": {"m": {"functions": [{"name": "PyF"}]}}},
    "dotted-function": {"module": {"a.b": {"functions": [{"name": "PyF"}]}}},
    "module": {"module": {"PyM": {}}},
    "handle-default": {"module": {"h": {**_HANDLE, "backing": "py_x"}}},
    "handle-type_name": {"module": {"h": {**_HANDLE, "type_name": "PyR"}}},
    "handle-name": {
        "module": {
            "PyH": {
                **_HANDLE,
                "type_name": "R",
                "factories": [{"name": "f"}],
            }
        }
    },
    "composer": {"module": {"c": _COMPOSER}},
    "capsule": {"module": {"c": {"kind": "capsule", "backing": "PyB"}}},
}


@pytest.mark.parametrize("case", sorted(_REFUSED))
def test_each_refusal_names_the_key_that_clears_it(case) -> None:
    found = _assert_each_refusal_can_be_followed(_REFUSED[case])
    assert (found > 0) == (case != "capsule"), case


@pytest.mark.parametrize("kind, make", _CASES)
def test_a_kind_refusal_names_the_key_that_clears_it(kind, make) -> None:
    """The same, over every place the kind fixtures take a name."""
    base = make()
    armed = 0
    for key, old in sorted(set(_strings(base["module"]))):
        if _author_key(key):
            continue
        cfg = copy.deepcopy(base)
        cfg["module"] = _replaced(cfg["module"], old, _MARK)
        try:
            if not _csym.reserved_errors(cfg):
                continue
        except (ValueError, KeyError, SystemExit):
            continue
        armed += _assert_each_refusal_can_be_followed(cfg)
    assert kind == "capsule" or armed >= 1, f"{kind}: not armed"


def test_the_refused_cases_run_every_line_of_the_check() -> None:
    """A way of refusing no case reaches is one nothing has followed."""
    for fn in (_csym.reserved_errors, _csym._ask_module_names):
        run = _lines_run(
            fn,
            lambda: [_csym.reserved_errors(c) for c in _REFUSED.values()],
        )
        source, first = inspect.getsourcelines(fn)
        unrun = [
            f"{n}: {source[n - first].strip()}"
            for n in sorted(_lines_that_add(fn) - run)
        ]
        assert not unrun, "add a case to _REFUSED:\n  " + "\n  ".join(unrun)


# ── objects, views, plain modules and functions: the verbs ────────────────

#: Each place a verb takes a name: the commands that build a project with
#: ``{n}`` there. ``new`` runs in the scratch directory, the rest inside it.
_NEW = ("new", "p", "p")
_FN = ("--param", "n:int", "--return-type", "int")
_VERBS = {
    "project": [("new", "{n}", "p")],
    "project-unprefixed": [("new", "{n}", "p", "--no-c-prefix")],
    "c_prefix": [(*_NEW, "--c-prefix", "{n}"), ("object", "o")],
    "object": [_NEW, ("object", "{n}")],
    "object-unprefixed": [(*_NEW, "--no-c-prefix"), ("object", "{n}")],
    "class_name": [_NEW, ("object", "o", "--class-name", "{n}")],
    "module": [_NEW, ("module", "{n}"), ("function", "f", "--module", "{n}")],
    "module-object": [
        (*_NEW, "--module", "m"),
        ("object", "{n}", "--module", "m"),
    ],
    "view": [
        (*_NEW, "--module", "m"),
        ("object", "o", "--module", "m"),
        ("view", "o", "{n}", "--module", "m", "--create-fn", "o_open"),
    ],
    "function": [
        (*_NEW, "--module", "m"),
        ("function", "{n}", "--module", "m", *_FN),
    ],
    "function-unprefixed": [
        (*_NEW, "--module", "m", "--no-c-prefix"),
        ("function", "{n}", "--module", "m", *_FN),
    ],
    "new-object": [(*_NEW, "--object", "{n}")],
    "new-module": [(*_NEW, "--module", "{n}", "--no-c-prefix")],
    # The names that stay behind a stem, so none is refused.
    "method": [_NEW, ("object", "o"), ("method", "o", "{n}")],
    "property": [
        _NEW,
        ("object", "o"),
        ("property", "o", "{n}", "--type", "int"),
    ],
    "state": [_NEW, ("object", "o", "--state", "{n}:int:0")],
}

#: Where the mark is the author's own spelling (a struct member, a
#: parameter), not something jm derives: only a longer name counts.
_AUTHOR_SPELLED = {"method", "property", "state"}


def _run(tmp_path, slot: str, name: str):
    """Run *slot*'s verbs with *name*; the last result and the project."""
    root = tmp_path / "p"
    for argv in _VERBS[slot]:
        argv = [a.replace("{n}", name) for a in argv]
        r = run_cli(*argv, cwd=tmp_path if argv[0] == "new" else root)
        if r.returncode:
            break
    return r, root


@pytest.fixture
def writes(monkeypatch) -> "list[str]":
    """Every file jm writes, as it writes it: the one writer, `_textio`
    (gh-1368), and the one copy of a fragment (`apply <path>`)."""
    seen: "list[str]" = []

    def watch(module, name, at):
        real = getattr(module, name)

        def spy(*args, **kwargs):
            seen.append(str(args[at]))
            return real(*args, **kwargs)

        monkeypatch.setattr(module, name, spy)

    watch(_textio, "write_text", 0)
    watch(shutil, "copy2", 1)
    return seen


def _c_names(root) -> "set[str]":
    """Every identifier in the project's C, comments and strings apart.

    A header guard is upper case, so it is never in the namespace.
    """
    names: "set[str]" = set()
    for p in sorted(root.rglob("*.[ch]")):
        mask = _code_mask(p.read_text(encoding="utf-8"))
        mask = re.sub(r"^\s*#\s*include.*$", "", mask, flags=re.M)
        names |= set(re.findall(r"[A-Za-z_]\w*", mask))
    return names


@pytest.mark.parametrize("name", [_MARK, "py_zz"])
@pytest.mark.parametrize("slot", sorted(_VERBS))
def test_a_verb_is_refused_where_its_c_takes_the_prefix(
    tmp_path, monkeypatch, writes, slot, name
) -> None:
    (tmp_path / "off").mkdir()
    (tmp_path / "on").mkdir()
    with monkeypatch.context() as off:
        off.setattr(_csym, "reserved_errors", lambda cfg: [])
        r, root = _run(tmp_path / "off", slot, name)
        assert r.returncode == 0, r.stderr
        made = _marked(_c_names(root))
        written = C.load(root)
    if slot in _AUTHOR_SPELLED:
        made -= {name}
        assert not made, f"{slot} derives {made}; refuse it"
    # The manifest these verbs write, refused by every later command, can
    # be edited out of the refusal as the messages say.
    assert bool(_assert_each_refusal_can_be_followed(written)) == bool(made)
    if not made:
        r, _root = _run(tmp_path / "on", slot, name)
        assert r.returncode == 0, r.stderr
        return
    # The verbs before the one taking the name write; that one must not.
    at = next(i for i, argv in enumerate(_VERBS[slot]) if "{n}" in argv)
    setup, refused = _VERBS[slot][:at], _VERBS[slot][at]
    root = tmp_path / "on" / "p"
    for argv in setup:
        r = run_cli(*argv, cwd=tmp_path / "on" if argv[0] == "new" else root)
        assert r.returncode == 0, r.stderr
    writes.clear()
    r = run_cli(
        *(a.replace("{n}", name) for a in refused),
        cwd=tmp_path / "on" if refused[0] == "new" else root,
    )
    assert r.returncode == 1, f"accepted, and the C defines {made}"
    errors = [ln for ln in r.stderr.splitlines() if "error:" in ln]
    assert len(errors) == 1, r.stderr
    assert "derives the C name" in errors[0] and name in errors[0], errors
    assert writes == [], "written before it was refused"
    if refused[0] == "new":
        assert not root.exists()


def test_the_verbs_reach_the_prefix_where_this_expects(
    tmp_path, monkeypatch
) -> None:
    """Arms the test above: with the refusal off, these slots do write a
    reserved name, so a refusal is what stops them. A function under the
    default ``c_prefix`` is ``p_PyZz``, behind the prefix, and writes none."""
    monkeypatch.setattr(_csym, "reserved_errors", lambda cfg: [])
    quiet = []
    for slot in sorted(set(_VERBS) - _AUTHOR_SPELLED):
        (tmp_path / slot).mkdir()
        r, root = _run(tmp_path / slot, slot, _MARK)
        assert r.returncode == 0, r.stderr
        if not _marked(_c_names(root)):
            quiet.append(slot)
    assert quiet == ["function"]


@pytest.mark.parametrize("name", ["python", "pyramid", "Pyramid", "py"])
def test_an_ordinary_word_beginning_py_is_judged_by_its_c_name(
    tmp_path, name
) -> None:
    """``Python`` and ``Pyramid`` are outside the namespace; ``py`` alone is
    class ``Py``, whose struct is ``PyObject``."""
    r, _root = _run(tmp_path, "object", name)
    if name == "py":
        assert r.returncode == 1 and "'PyObject'" in r.stderr, r.stderr
    else:
        assert r.returncode == 0, r.stderr


def test_a_hand_written_manifest_is_refused_by_apply(tmp_path) -> None:
    r = run_cli("new", "p", "p", cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    root = tmp_path / "p"
    toml = root / "just-makeit.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8")
        + '\n[module.h]\nkind = "handle"\nbacking = "hb"\n'
        'type_name = "PyList"\ncreate_fn = "hb_open"\n',
        encoding="utf-8",
    )
    r = run_cli("apply", cwd=root)
    assert r.returncode == 1, r.stdout
    assert "handle module 'h': type_name 'PyList'" in r.stderr, r.stderr
    assert "'PyListObject'" in r.stderr
    assert not (root / "native" / "src" / "h").exists()


def test_a_refused_fragment_is_never_copied(tmp_path, writes) -> None:
    r = run_cli("new", "p", "p", cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    frag = tmp_path / "py_zz.toml"
    frag.write_text("[py_zz]\n", encoding="utf-8")
    writes.clear()
    r = run_cli("apply", str(frag), cwd=tmp_path / "p")
    assert r.returncode == 1, r.stdout
    assert "'PyZzObject'" in r.stderr, r.stderr
    assert writes == []


def test_a_reserved_project_name_is_one_refusal(tmp_path) -> None:
    """`jm new PyDsp`: the default `c_prefix` is the name, said once."""
    r = run_cli("new", "PyDsp", cwd=tmp_path)
    errors = [ln for ln in r.stderr.splitlines() if "error:" in ln]
    assert r.returncode == 1 and len(errors) == 1, r.stderr
    assert "[project] name 'PyDsp'" in errors[0], errors
    assert "c_prefix, by default the same" in errors[0], errors
    assert list(tmp_path.iterdir()) == []


def test_bind_is_refused_for_an_undeclared_component(
    tmp_path, monkeypatch
) -> None:
    with monkeypatch.context() as off:
        off.setattr(_csym, "reserved_errors", lambda cfg: [])
        r, root = _run(tmp_path, "object", "py_zz")
        assert r.returncode == 0, r.stderr
    toml = root / "just-makeit.toml"
    for fragment in (root / "objects").glob("*.toml"):
        fragment.unlink()
    assert "[py_zz]" not in toml.read_text(encoding="utf-8")
    r = run_cli("bind", "py_zz", cwd=root)
    assert r.returncode == 1, r.stdout
    assert "'PyZzObject'" in r.stderr, r.stderr
