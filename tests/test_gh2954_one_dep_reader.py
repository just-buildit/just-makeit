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

The tests at the end refuse a new read that goes round the reader; what
that gate covers, and what it does not, is stated above them.
"""

from __future__ import annotations

import ast
import functools
import re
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
#
# What it covers, exactly (gh-2954, gh-2983). A read of `depends_on` or
# `extra_link_libs` off a manifest needs the key's text, so the gate watches
# where that text comes from rather than every lookup: of the 3044 lookups in
# `src/` whose key is not a literal, almost none can be told apart from a read
# of these two keys, so a rule over lookups would refuse nearly everything.
#
# 1. The key itself -- `KEYS`, and the `_` spellings a keyword argument takes
#    (`NAMES`) -- written as a literal, folded out of literals, or held in a
#    variable that one assignment in the module gives it, is a finding
#    wherever it stands: `.get`, `.pop`, `.setdefault`, `[...]`,
#    `itemgetter(...)`, an `==` against a key from `.items()`, a
#    parameter's default. (A `case` key too; no probe shows it, as the
#    oldest Python jm supports, 3.9, cannot parse a `match` statement, so
#    neither the probe nor product code can hold one.)
#    "Folded" follows `+`, `%`, `str.format`, an f-string and `sep.join` of
#    a list, through names a module assigns a string to (and a `for` over a
#    literal tuple). It is not a finding inside one of `KEY_READERS`, as the
#    target of a store or `del`, as a dict key whose value is the raw
#    entries being carried, or at a place `ALLOWED` names with its reason.
# 2. A string built with an unknown part, where the parts the gate does see
#    hold a piece of a key at least three characters long and the result
#    could be a key (`f"{x}_on"`, `p + "_libs"`): the gate cannot tell which
#    key it is, so it is a finding.
# 3. The raw entries -- a call in `RAW`, or a name in `NAMES` -- go only to a
#    `CONSUMERS` call, into a keyword argument or dict key of the same name,
#    or back into the manifest; and the private row helpers stay in
#    `_config.py`.
#
# Not covered: a key whose every piece crosses a call (a parameter, a return
# value) or is unknown, and a walk that reads every key of a table without
# naming any (`for k, v in table.items(): use(v)`).

KEYS = {"depends_on", "extra_link_libs"}
#: The names that carry the raw entries: the keys, and the ``_`` spellings a
#: keyword argument and so the callee's parameter take (gh-2983).
NAMES = KEYS | {f"{k}_" for k in KEYS}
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
#: Every other place a key's text may stand, by the function it is in or the
#: module-level name it is assigned to, and why that is not a read of the
#: entries that could take a ``test_only`` one for a shipped one (gh-2983).
ALLOWED = {
    ("_config.py", "_NAME_LIST_KEYS"): "the names walk reads a key's value "
    "only when it is a list of plain strings, which holds no test_only row",
    ("_config.py", "_KIND_LABELS"): "the noun an error message uses",
    ("_config.py", "_walk"): "the names walk skips a link row's `name`",
    ("_config.py", "_MODULE_TAIL"): "the order keys are saved in",
    ("_config.py", "_MODULE_ORDER"): "the order keys are saved in",
    ("_config.py", "_OBJECT_ORDER"): "the order keys are saved in",
    ("_keys.py", "OBJECT_KEYS"): "the keys an object may carry",
    ("_keys.py", "_SHARED_MODULE_KEYS"): "the keys a module may carry",
    ("_keys.py", "KIND_TABLE_VOCAB"): "the keys a row of each table may carry",
    ("_keys.py", "HINTS"): "the hint for a misplaced key",
    ("_keys.py", "_object_tables"): "the key walk checks each row's keys",
    ("_keys.py", "_module_tables"): "the key walk checks each row's keys",
    ("_keys.py", "ROW_LISTS"): "the rows `row_errors` checks",
    ("_keys.py", "ROW_ISSUES"): "the issue a refused row names",
    ("_keys.py", "row_errors"): "refuses a row jm cannot read",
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


def _owner(node: ast.AST, parents: dict) -> str:
    """The function *node* is in, else the name a module-level statement
    assigns to (``_NAME_LIST_KEYS = frozenset({...})``)."""
    while node in parents:
        up = parents[node]
        if isinstance(up, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return up.name
        if isinstance(up, ast.Module):
            targets = getattr(node, "targets", None) or [
                getattr(node, "target", None)
            ]
            return next((t.id for t in targets if isinstance(t, ast.Name)), "")
        node = up
    return ""


def _carries_raw(node: ast.AST) -> bool:
    """Whether *node* is the raw entries themselves."""
    return (isinstance(node, ast.Call) and _name(node) in RAW) or (
        isinstance(node, ast.Name) and node.id in NAMES
    )


def _allowed(node: ast.AST, parents: dict, module: str) -> bool:
    """Whether raw entries at *node* go to a reader, or are only carried."""
    p = parents[node]
    if isinstance(p, ast.Call):
        if _name(p) == "list":
            return _allowed(p, parents, module)
        return _name(p) in CONSUMERS
    if isinstance(p, ast.keyword):
        return p.arg in NAMES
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


# -- what a string expression can be ------------------------------------------
#
# `_pattern` gives a regular expression every value the expression can take
# matches: a literal is itself, a part the gate cannot see is `_ANY`. A key
# is in play when the pattern can match one. A literal that is no piece of a
# key makes the whole `_NEVER`, which keeps every pattern short.

#: An unknown part. `re.escape` never writes `(?s:`, so its presence alone
#: says the value was not folded.
_ANY = "(?s:.*)"
#: A value that holds text no key does.
_NEVER = "(?!)"


def _lit(text: str) -> str:
    """*text* as a pattern: itself when it is a piece of a key."""
    return re.escape(text) if any(text in k for k in NAMES) else _NEVER


def _cat(parts: "list[str]") -> str:
    """The parts one after another."""
    if _NEVER in parts:
        return _NEVER
    out = "".join(parts)
    while _ANY + _ANY in out:
        out = out.replace(_ANY + _ANY, _ANY)
    return out


_PERCENT = re.compile(r"%%|%(?:\([^)]*\))?[-#0 +]*(?:\d+|\*)?(?:\.\d+)?\w")
_FIELD = re.compile(r"\{\{|\}\}|\{([^{}]*)\}")


def _builds(node: ast.AST) -> bool:
    """Whether *node* puts a string together out of parts."""
    if isinstance(node, ast.BinOp):
        return isinstance(node.op, (ast.Add, ast.Mod))
    if isinstance(node, ast.JoinedStr):
        return True
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"join", "format"}
        and isinstance(node.func.value, ast.Constant)
        and isinstance(node.func.value.value, str)
    )


def _pieces(spec: str, regex: "re.Pattern[str]", args: list) -> str:
    """*spec* with each placeholder *regex* finds replaced by its argument's
    pattern, in order; ``args`` holds the patterns, by position or name."""
    out, pos, i = [], 0, 0
    for m in regex.finditer(spec):
        out.append(_lit(spec[pos : m.start()]))
        pos = m.end()
        if m.group() in {"%%", "{{", "}}"}:
            out.append(_lit(m.group()[0]))
            continue
        field = (m.group(1) or "") if m.lastindex else ""
        plain = not any(c in field for c in "!:")
        if field and not field.isdigit():
            arg = dict(args[1]).get(field) if plain else None
        else:
            at = int(field) if field else i
            i += not field
            arg = args[0][at] if plain and at < len(args[0]) else None
        out.append(arg or _ANY)
    return _cat([*out, _lit(spec[pos:])])


def _pattern(node: ast.AST, env: dict, depth: int = 0) -> "str | None":
    """The pattern of the strings *node* can be, or None when it is not
    seen to be a string at all."""
    if depth > 30:
        return None

    def sub(n: "ast.AST | None") -> "str | None":
        return None if n is None else _pattern(n, env, depth + 1)

    if isinstance(node, ast.Constant):
        v = node.value
        return _lit(v) if isinstance(v, str) else None
    if isinstance(node, ast.Name):
        seen = sorted(env.get(node.id, ()))
        if not seen:
            return None
        return seen[0] if len(seen) == 1 else "(?:" + "|".join(seen) + ")"
    if isinstance(node, ast.FormattedValue):
        plain = node.conversion == -1 and node.format_spec is None
        return (sub(node.value) if plain else None) or _ANY
    if isinstance(node, ast.JoinedStr):
        return _cat([sub(v) or _ANY for v in node.values])
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = sub(node.left), sub(node.right)
        if left is None and right is None:
            return None
        return _cat([left or _ANY, right or _ANY])
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        spec = node.left
        if not (
            isinstance(spec, ast.Constant) and isinstance(spec.value, str)
        ):
            return None
        r = node.right
        args = r.elts if isinstance(r, ast.Tuple) else [r]
        named = isinstance(r, ast.Dict)
        return _pieces(
            spec.value, _PERCENT, [[] if named else [sub(a) for a in args], {}]
        )
    if _builds(node):
        sep = node.func.value.value
        if node.func.attr == "format":
            kw = {k.arg: sub(k.value) for k in node.keywords if k.arg}
            return _pieces(sep, _FIELD, [[sub(a) for a in node.args], kw])
        (items,) = node.args or [None]
        if isinstance(items, (ast.List, ast.Tuple)) and not any(
            isinstance(e, ast.Starred) for e in items.elts
        ):
            out: "list[str]" = []
            for e in items.elts:
                out += [_lit(sep)] if out else []
                out.append(sub(e) or _ANY)
            return _cat(out)
        return _ANY
    return None


def _strings(tree: ast.Module) -> dict:
    """``{name: {pattern, ...}}``: every string a module assigns a name,
    across scopes, and the items of a ``for`` over a literal tuple. A name
    also assigned something else keeps the strings it is seen to hold."""
    env: dict = {}
    for _ in range(3):  # a name built from a name built from a name
        for n in ast.walk(tree):
            if isinstance(n, ast.Assign) and len(n.targets) == 1:
                target, values = n.targets[0], [n.value]
            elif isinstance(n, ast.AnnAssign) and n.value is not None:
                target, values = n.target, [n.value]
            elif isinstance(n, ast.AugAssign) and isinstance(n.op, ast.Add):
                target, values = n.target, [ast.BinOp(n.target, n.op, n.value)]
            elif isinstance(n, ast.For) and isinstance(
                n.iter, (ast.Tuple, ast.List, ast.Set)
            ):
                target, values = n.target, n.iter.elts
            else:
                continue
            if not isinstance(target, ast.Name):
                continue
            for v in values:
                p = _pattern(v, env)
                if p not in (None, _ANY, _NEVER):
                    env.setdefault(target.id, set()).add(p)
    return env


def _part_of_a_build(node: ast.AST, parents: dict, env: dict) -> bool:
    """Whether *node* is a part of a larger string build the gate can read,
    which is judged as the whole instead."""
    p = parents.get(node)
    build = parents.get(p)
    if isinstance(p, (ast.List, ast.Tuple)):
        # `sep.join([...])`, `"%s_%s" % (...)`
        if not (
            (isinstance(build, ast.Call) and p in build.args)
            or (isinstance(build, ast.BinOp) and build.right is p)
        ):
            return False
    elif isinstance(p, ast.Attribute):
        if getattr(build, "func", None) is not p:  # `"...".format(...)`
            return False
    elif not isinstance(p, ast.keyword):
        build = p
    if isinstance(build, ast.FormattedValue):
        build = parents.get(build)
    return (
        build is not None
        and _builds(build)
        and _pattern(build, env) is not None
    )


def _key_hits(tree: ast.Module, module: str) -> "list[tuple[str, str]]":
    """``(owner, finding)`` for each place rules 1 and 2 of the gate find,
    before `ALLOWED` is consulted."""
    parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
    env = _strings(tree)
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
            p = _pattern(n, env)
        elif isinstance(n, ast.AugAssign) and isinstance(n.op, ast.Add):
            p = _pattern(ast.BinOp(n.target, n.op, n.value), env)
        elif isinstance(n, ast.Constant) or _builds(n):
            if _part_of_a_build(n, parents, env):
                continue
            p = _pattern(n, env)
        else:
            continue
        if p in (None, _ANY, _NEVER):
            continue
        keys = sorted(k for k in NAMES if re.fullmatch(p, k))
        if not keys:
            continue
        if _ANY in p:
            # Rule 2: only a part that is a piece of a key says so.
            seen = re.split(r"(?<!\\)(?:\(\?s:\.\*\)|\(\?:|\)|\|)", p)
            seen = [re.sub(r"\\(.)", r"\1", s) for s in seen]
            if not any(
                len(s) >= 3 and any(s in k for k in NAMES) for s in seen
            ):
                continue
            what = f"may build {' or '.join(map(repr, keys))}"
        else:
            what = f"names {keys[0]!r}"
        up = parents.get(n)
        if isinstance(up, ast.Subscript) and up.slice is n:
            if not isinstance(up.ctx, ast.Load):
                continue  # a store or a `del`: nothing is read
        if isinstance(up, ast.Dict) and n in up.keys:
            if _carries_raw(up.values[up.keys.index(n)]):
                continue  # carrying the raw entries, judged by rule 3
        owner = _owner(n, parents)
        if owner not in KEY_READERS.get(module, ()):
            out.append((owner, f"{module}:{n.lineno} {what}"))
    return out


def _key_findings(tree: ast.Module, module: str) -> "list[str]":
    """Rules 1 and 2 of the gate."""
    return [
        found
        for owner, found in _key_hits(tree, module)
        if (module, owner) not in ALLOWED
    ]


def _bypasses(tree: ast.Module, module: str) -> "list[str]":
    parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
    out = _key_findings(tree, module)
    for n in ast.walk(tree):
        raw = (isinstance(n, ast.Call) and _name(n) in RAW) or (
            isinstance(n, ast.Name)
            and n.id in NAMES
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


@functools.lru_cache(maxsize=None)
def _product() -> "dict[str, ast.Module]":
    out = {}
    for path in sorted(SRC.rglob("*.py")):
        if {"examples", "templates"} & set(path.relative_to(SRC).parts):
            continue
        out[str(path.relative_to(SRC))] = ast.parse(
            path.read_text(encoding="utf-8")
        )
    return out


def test_no_read_goes_round_the_reader() -> None:
    found = []
    for rel, tree in _product().items():
        found += _bypasses(tree, Path(rel).name)
    assert not found, "\n".join(found)


def test_every_allowed_place_still_names_a_key() -> None:
    """An `ALLOWED` row nothing needs any more is removed, not kept: a stale
    row would let a later read at that place through unseen."""
    used = {
        (Path(rel).name, owner)
        for rel, tree in _product().items()
        for owner, _ in _key_hits(tree, Path(rel).name)
    }
    assert set(ALLOWED) <= used, sorted(set(ALLOWED) - used)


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
        "def f(extra_link_libs_):\n    return list(extra_link_libs_) + ['m']",
        "def f(depends_on_):\n    return [d for d in depends_on_]",
        'x = cfg[m].get("extra_link" + "_libs")',
        "x = cfg[o][f'depends_{\"on\"}']",
        "x = cfg.get('_'.join(['depends', 'on']))",
        # gh-2983 review: the key, or a part of it, held in a variable.
        'k = "depends_on"\nx = cfg[o].get(k)',
        'K = "extra_link"\n\ndef f(t):\n    return t.get(K + "_libs")',
        'for p in ("depends", "extra"):\n    x = t.get(p + "_on")',
        'k = "depends"\nk += "_on"\nx = t[k]',
        'a = "depends"\nb = "_on"\nx = t.get(a + b)',
        'a = "extra"\nb = "link_libs"\nx = t[f"{a}_{b}"]',
        'x = t.pop("depends_on")',
        'x = t.setdefault("extra_link_libs", [])',
        'x = t.get("%s_on" % "depends")',
        'x = t.get("%s_%s" % ("depends", "on"))',
        'x = t.get("{}_link_libs".format("extra"))',
        'x = t.get("{a}_on".format(a="depends"))',
        'for k, v in t.items():\n    if k == "depends_on":\n        use(v)',
        'x = [v for k, v in t.items() if k in ("extra_link_libs",)]',
        'get = operator.itemgetter("depends_on")',
        'def f(**kw):\n    return kw["extra_link_libs_"]',
        'def f(t, k="depends_on"):\n    return t[k]',
        # A part the gate cannot see: it cannot tell, so it refuses.
        'x = t.get(f"{prefix}_on")',
        'x = t.get(stem + "_libs")',
        'x = t.get("extra_link_" + kind)',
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
        "link-keyword-param",
        "dep-keyword-param",
        "concatenated-key",
        "f-string-key",
        "joined-key",
        "key-in-a-variable",
        "part-in-a-module-name",
        "part-in-a-loop",
        "augmented",
        "parts-in-variables",
        "f-string-of-variables",
        "pop",
        "setdefault",
        "percent",
        "percent-tuple",
        "format",
        "format-keyword",
        "items-compare",
        "items-in",
        "itemgetter",
        "kw-subscript",
        "param-default",
        "unknown-prefix",
        "unknown-stem",
        "unknown-suffix",
    ],
)
def test_the_gate_sees_each_way_round(source: str) -> None:
    assert _bypasses(ast.parse(source), "probe.py")


@pytest.mark.parametrize(
    "source",
    [
        'x = f"{pkg}_lib"',
        'x = f"{a}_{b}"',
        'x = "_".join(parts)',
        'x = t.get("depends")',
        'cfg[o]["depends_on"] = ["lo"]',
        'kw = {"depends_on": C.depends_on_raw(cfg, o)}',
        'x = "the depends_on key"',
    ],
    ids=[
        "cannot-be-a-key",
        "no-piece-of-a-key",
        "unknown-join",
        "another-key",
        "store",
        "carried",
        "prose",
    ],
)
def test_the_gate_passes_what_is_not_a_read(source: str) -> None:
    assert not _bypasses(ast.parse(source), "probe.py"), source
