"""gh-2947: every place jm lists a directory stops at one it cannot list.

`test_gh2947_unlistable` meets whole commands with a directory they cannot
list, and in most the first whole-tree walk to reach it is the one that
stops: a walk over ``native/`` is met before the check under it. That shows
a command stops, not that EACH listing does, and a listing that went on
would be hidden behind the one before it.

So here each function that lists a directory through `_links` -- all of them,
read from the source -- is run on its own, and must stop:

``call``
    the function is called directly, with the directory it lists really
    unlistable (mode 0o300), and again with the error injected (see
    `test_gh2947_unlistable.unlistable`);
``command``
    a command that reaches it is run with the listing error injected ONLY
    while that function is on the stack, so no other listing can be the one
    that stops it. The command must exit 1 on one ``error:`` line naming a
    directory, and leave every byte of the project as it was.

An entry the table lists whose listing never fired fails: it proves nothing.
A listing whose reason lets it go on (the undo record, a check that can
leave the directory out) is declared so, and the same run shows the command
carrying on.

GATE: the table holds exactly the functions that call `LK.rglob`, `walk`,
      `files`, `glob` or `copytree`, so a new listing is tested the day it is
      written.
"""

from __future__ import annotations

import ast
import errno
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import _unlistable
from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit import _incpath as INC
from just_makeit import _links as LK
from test_gh2427_nested_layout import _declare, _scaffold
from test_gh2947_symlinks import _enum_project, copy_of_shape

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="mode bits and symlinks: not asked on Windows",
)

_SRC = Path(LK.__file__).parent

#: The listings of `_links`.
_LISTING = ("rglob", "walk", "files", "glob", "copytree")


# ── Where the listings are, from the source ─────────────────────────────────


def _sites() -> "set[str]":
    """``file:function`` for each function calling a `_links` listing."""
    found = set()
    for path in sorted(_SRC.rglob("*.py")):
        rel = path.relative_to(_SRC)
        if path.name == "_links.py" or rel.parts[0] in (
            "examples",
            "templates",
        ):
            continue

        def visit(node, fn):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn = node.name
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "LK"
                and node.func.attr in _LISTING
            ):
                found.add(f"{path.name}:{fn}")
            for child in ast.iter_child_nodes(node):
                visit(child, fn)

        visit(ast.parse(path.read_text(encoding="utf-8")), "<module>")
    return found


# ── Fixtures ─────────────────────────────────────────────────────────────────


@pytest.fixture
def project(tmp_path_factory, tmp_path):
    """A fresh copy of a gh-2057 shape, as `test_gh2947_symlinks` makes one."""
    return lambda sname, at: copy_of_shape(
        tmp_path_factory, tmp_path, sname, at
    )


@pytest.fixture(params=_unlistable.BLINDING)
def blind(request, monkeypatch):
    yield from _unlistable.blind_fixture(request.param, monkeypatch)


_snapshot = _unlistable.snapshot


# ── Listing fails only inside one function ──────────────────────────────────


@pytest.fixture
def fail_listing_in(monkeypatch):
    """``arm("file.py:function")``: from then on, a listing `_links` makes on
    behalf of that function fails with EIO, and no other does. ``fired`` counts
    them."""
    state = {"site": None, "fired": 0}

    def inside() -> bool:
        file, name = state["site"].split(":")
        via_links = False
        frame = sys._getframe(2)
        while frame is not None:
            code = frame.f_code
            if code.co_filename.endswith(os.sep + "_links.py"):
                via_links = True
            elif code.co_name == name and code.co_filename.endswith(
                os.sep + file
            ):
                return via_links
            frame = frame.f_back
        return False

    def hide(real):
        def call(arg=".", *a, **k):
            if state["site"] and inside():
                state["fired"] += 1
                raise OSError(errno.EIO, os.strerror(errno.EIO), str(arg))
            return real(arg, *a, **k)

        return call

    monkeypatch.setattr(os, "listdir", hide(os.listdir))
    monkeypatch.setattr(os, "scandir", hide(os.scandir))

    def arm(site: str) -> dict:
        state["site"] = site
        return state

    return arm


# ── The table ────────────────────────────────────────────────────────────────


def _ctx(project, tmp_path, shape="module", prep=None) -> SimpleNamespace:
    root = project(shape, "live")
    if prep is not None:
        prep(root)
    return SimpleNamespace(
        root=root,
        cfg=C.load(root),
        replay=project(shape, "replay"),
        tmp=tmp_path,
    )


def _call(fn, dir_, shape="module", prep=None, *, kind, reason, rule):
    """*fn* with the context; *dir_* is the directory it lists, below the
    project, or below the replay tree when it starts ``replay:``. *kind* and
    *reason* are what the source says (`_links.<kind>("<reason>")`), held to
    it by `test_the_table_says_what_the_source_says`; *rule* is the answer
    `_links.verdict` gives for *dir_* unreadable: ``refuse``, ``warn`` or
    ``skip``."""
    return ("call", fn, dir_, shape, prep, kind, reason, rule)


def _command(argv, setup="module", *, kind, reason, rule):
    return ("command", argv, setup, kind, reason, rule)


def _rm_in_project(c) -> None:
    """`remove` of a directory reached through a link, as a command runs it:
    with the project it is confined to."""
    from just_makeit import _remove

    with LK.confined(c.root):
        _remove._rm(_link_dir(c), rebuild=False)


def _no_core_header(root: Path) -> None:
    """Neither of the places `misplaced` looks has the core header."""
    (root / "native/inc/p/o/o_core.h").unlink()


def _link_dir(c) -> Path:
    """``lnk -> store`` with ``store/sub`` below it: a directory reached
    through a link, as `remove` meets one."""
    (c.root / "store" / "sub").mkdir(parents=True, exist_ok=True)
    if not (c.root / "lnk").is_symlink():
        (c.root / "lnk").symlink_to("store", target_is_directory=True)
    return c.root / "lnk" / "sub"


def _import(module: str):
    return __import__(f"just_makeit.{module}", fromlist=["x"])


def _table() -> "dict[str, tuple]":
    from just_makeit import _apply, _bench, _build, _cfmt, _codecheck
    from just_makeit import _createonly, _csym, _ctorsig, _extrahook, _hollow
    from just_makeit import _libwiring, _object, _pyfmt, _remove, _status
    from just_makeit import _upgrade

    return {
        # -- the whole project -------------------------------------------
        "_apply.py:enum_hook_errors": _call(
            lambda c: _apply.enum_hook_errors(c.cfg, c.root, c.root),
            "native/src/o",
            kind="check",
            reason="a hook that defines an enum table",
            rule="refuse",
        ),
        "_apply.py:refuse_stale_hooks": _call(
            lambda c: _apply.refuse_stale_hooks(c.root),
            "native/src/o",
            kind="check",
            reason="a hook that defines an enum table",
            rule="refuse",
        ),
        "_apply.py:enum_fragment_errors": _call(
            lambda c: _apply.enum_fragment_errors(c.cfg, c.root),
            "native/src/mod",
            kind="check",
            reason="a fragment that defines an enum table",
            rule="refuse",
        ),
        "_apply.py:component_core_sources": _call(
            lambda c: _apply.component_core_sources(c.root, "o"),
            "native/src/o",
            kind="check",
            reason="what a component's own C defines",
            rule="refuse",
        ),
        "_apply.py:_new_places": _command(
            ("apply",),
            setup="layout",
            kind="writes",
            reason="the files a layout move brings to a directory",
            rule="refuse",
        ),
        "_apply.py:_refuse_unverified_moves": _command(
            ("apply",),
            setup="layout",
            kind="writes",
            reason="the files a layout move takes from a directory",
            rule="refuse",
        ),
        "_apply.py:_replay": _command(
            ("apply",),
            kind="check",
            reason="a hand-written hook the replay carries",
            rule="refuse",
        ),
        "_apply.py:_sync_missing": _command(
            ("apply",),
            kind="writes",
            reason="the files of the render the project may lack",
            rule="refuse",
        ),
        "_apply.py:_apply_manifest": _command(
            ("apply",),
            kind="writes",
            reason="the module fragments apply refreshes",
            rule="refuse",
        ),
        # The one that goes on: the undo record.
        "_apply.py:walk": _command(
            ("apply",),
            kind="forwarded",
            reason="the caller's own why",
            rule="refuse",
        ),
        # -- benchmarks and builds ---------------------------------------
        "_bench.py:_find_bench_binary": _call(
            lambda c: _bench._find_bench_binary(c.root / "build", "o"),
            "build/sub",
            kind="needs",
            reason="the benchmark binary the build made",
            rule="refuse",
        ),
        "_bench.py:build_writes": _call(
            lambda c: _bench.build_writes(c.root),
            "src/p/mod",
            kind="needs",
            reason="the extension files a build writes",
            rule="refuse",
        ),
        "_bench.py:_python_bench_files": _call(
            lambda c: _python_bench_files_over_budget(c),
            "src/p",
            kind="needs",
            reason="the Python benchmarks to run",
            rule="refuse",
        ),
        "_bench.py:_prev_snapshot": _call(
            lambda c: _bench._prev_snapshot(
                c.root / "benchmarks" / "history", "20260101T000000Z", False
            ),
            "benchmarks/history",
            kind="needs",
            reason="the last benchmark snapshot",
            rule="refuse",
        ),
        "_bench.py:_baseline_snapshot": _call(
            lambda c: _bench._baseline_snapshot(
                c.root / "benchmarks" / "history", False
            ),
            "benchmarks/history",
            kind="needs",
            reason="the baseline benchmark snapshot",
            rule="refuse",
        ),
        "_build.py:run_generated_pytest": _call(
            lambda c: _build.run_generated_pytest(c.root),
            "vault",
            kind="needs",
            reason="the built extensions the tests import",
            rule="refuse",
        ),
        "_build.py:cmd_dry_run": _command(
            ("dry-run",),
            kind="needs",
            reason="the files a build would compile or package",
            rule="refuse",
        ),
        "_cfmt.py:_generated_c_files": _call(
            lambda c: _cfmt._generated_c_files(c.root),
            "native/src/o",
            kind="writes",
            reason="the generated C the formatter rewrites",
            rule="refuse",
        ),
        "_pyfmt.py:generated_py_files": _call(
            lambda c: _pyfmt.generated_py_files(c.root),
            "src/p",
            kind="writes",
            reason="the generated Python the formatter rewrites",
            rule="refuse",
        ),
        "_config.py:_resolve_includes": _call(
            lambda c: C._resolve_includes(c.root, ["frag/*.toml"]),
            "frag",
            kind="needs",
            reason="the fragments the manifest includes",
            rule="refuse",
        ),
        # -- checks ------------------------------------------------------
        "_codecheck.py:scan": _call(
            lambda c: _codecheck.scan(c.root, c.cfg, 79),
            "src/p",
            kind="check",
            reason="the stubs' lines that are too wide",
            rule="refuse",
        ),
        "_codecheck.py:scan_docs": _call(
            lambda c: _codecheck.scan_docs(c.root, c.cfg, 79),
            "src/p",
            kind="check",
            reason="the stubs' docstrings that are too wide",
            rule="refuse",
        ),
        "_createonly.py:outdated": _call(
            lambda c: _createonly.outdated(c.root, c.replay),
            "replay:vault",
            kind="check",
            reason="the create-only files that are behind",
            rule="refuse",
        ),
        "_createonly.py:missing_anchors": _call(
            lambda c: _createonly.missing_anchors(c.root, c.replay),
            "replay:vault",
            kind="check",
            reason="the anchors a create-only file lacks",
            rule="refuse",
        ),
        "_csym.py:_derived_by_dir": _call(
            lambda c: _csym._derived_by_dir(c.root, c.cfg),
            "native/inc/p/o",
            kind="check",
            reason="the names the headers derive",
            rule="refuse",
        ),
        "_csym.py:renames": _call(
            lambda c: _csym.renames(c.root, c.cfg),
            "native/src/o",
            kind="check",
            reason="the C names a c_prefix respells",
            rule="refuse",
        ),
        "_csym.py:collisions": _call(
            lambda c: _csym.collisions(c.root, c.root, c.cfg),
            "vault",
            kind="check",
            reason="the C files a derived name could collide in",
            rule="warn",
        ),
        "_ctorsig.py:order_drift": _call(
            lambda c: _ctorsig.order_drift(c.root, c.root, c.cfg),
            "native/inc/p/o",
            kind="check",
            reason="the constructor parameter order",
            rule="refuse",
        ),
        "_ctorsig.py:why_drift": _call(
            lambda c: _ctorsig.why_drift(c.root, c.replay, c.cfg),
            "native/src/o",
            shape="members",
            kind="check",
            reason="the constructors' failure reasons",
            rule="refuse",
        ),
        "_enumc.py:hook_errors": _command(
            ("apply",),
            setup="enum",
            kind="check",
            reason="the enum tables the author's C defines",
            rule="refuse",
        ),
        "_extrahook.py:unwired_hooks": _call(
            lambda c: _extrahook.unwired_hooks(c.root, c.cfg),
            "native/src/mod",
            kind="check",
            reason="the hooks the binding does not include",
            rule="refuse",
        ),
        "_hollow.py:_build_files": _call(
            lambda c: _hollow._build_files(c.root),
            "vault",
            kind="check",
            reason="the CMakeLists that compile the sources",
            rule="warn",
        ),
        "_object.py:orphan_fragments": _call(
            lambda c: _object.orphan_fragments(c.root, c.cfg),
            "native/src/mod",
            kind="check",
            reason="the fragments no binding owns",
            rule="refuse",
        ),
        # -- layout ------------------------------------------------------
        "_incpath.py:native_sources": _call(
            lambda c: INC.native_sources(c.root, "native/tests", c.cfg),
            "native/tests",
            kind="check",
            reason="the native sources by name",
            rule="refuse",
        ),
        "_incpath.py:misplaced": _call(
            lambda c: INC.misplaced(c.root, c.cfg),
            "native/vault",
            prep=_no_core_header,
            kind="check",
            reason="where a component's header is",
            rule="refuse",
        ),
        "_incpath.py:relocations_by_name": _command(
            ("apply",),
            setup="layout",
            kind="writes",
            reason="the files a layout move relocates",
            rule="refuse",
        ),
        "_incpath.py:occupied": _call(
            lambda c: INC.occupied(c.root, c.cfg, "o"),
            "native/src/o",
            kind="absent",
            reason="that a new component's directory is free",
            rule="refuse",
        ),
        "_libwiring.py:declared_cores": _call(
            lambda c: _libwiring.declared_cores(c.root),
            "native/src/o",
            kind="check",
            reason="the CMakeLists that wire the cores",
            rule="refuse",
        ),
        "_libwiring.py:_shipped_pairs": _call(
            lambda c: _libwiring._shipped_pairs(c.root),
            "native/vault",
            kind="check",
            reason="the CMakeLists that wire the cores",
            rule="refuse",
        ),
        "_libwiring.py:wired_pairs": _call(
            lambda c: _libwiring.wired_pairs(c.root),
            "native/vault",
            kind="check",
            reason="the CMakeLists that wire the cores",
            rule="refuse",
        ),
        # -- commands that list as they go -------------------------------
        "_regenerate.py:run": _command(
            ("regenerate", "o", "--force"),
            kind="writes",
            reason="the files a rebuild deletes and rewrites",
            rule="refuse",
        ),
        "_remove.py:_behind": _call(
            lambda c: (_link_dir(c), _remove._behind(c.root / "lnk")),
            "store/sub",
            kind="writes",
            reason="the files behind a link remove keeps",
            rule="refuse",
        ),
        "_remove.py:_rm": _call(
            lambda c: _rm_in_project(c),
            "store/sub",
            kind="writes",
            reason="the files remove deletes",
            rule="refuse",
        ),
        "_status.py:_walk_managed": _call(
            lambda c: _status._walk_managed(c.root),
            "vault",
            kind="check",
            reason="the files status compares",
            rule="warn",
        ),
        "_status.py:run": _command(
            ("status",),
            kind="compare",
            reason="the project's files, copied to compare",
            rule="refuse",
        ),
        "_upgrade.py:_repair_complex_spelling": _call(
            lambda c: _upgrade._repair_complex_spelling(c.root),
            "native/src/o",
            kind="whole",
            reason="the C an upgrade respells",
            rule="refuse",
        ),
        "_upgrade.py:_nested_projects": _call(
            lambda c: _upgrade._nested_projects(
                c.root, why=LK.whole("a test")
            ),
            "vault",
            kind="forwarded",
            reason="the caller's own why",
            rule="refuse",
        ),
        "_upgrade.py:_project_files": _call(
            lambda c: _upgrade._project_files(
                c.root, lambda p: True, why=LK.whole("a test")
            ),
            "vault",
            kind="forwarded",
            reason="the caller's own why",
            rule="refuse",
        ),
        "_upgrade.py:_prefix_headers": _call(
            lambda c: _upgrade._prefix_headers(c.root),
            "native/inc/p/o",
            kind="whole",
            reason=(
                "the headers an upgrade moves | every CMake file whose paths"
                " an upgrade respells | the projects an upgrade leaves alone"
            ),
            rule="refuse",
        ),
    }


def _python_bench_files_over_budget(c):
    """`_python_bench_files` lists with `rglob` only when pytest's own
    listing ran over its budget."""
    import subprocess
    from unittest import mock

    from just_makeit import _bench

    expired = subprocess.TimeoutExpired("pytest", 1)
    with mock.patch.object(_bench._testrun, "pytest", side_effect=expired):
        return _bench._python_bench_files(c.root, sys.executable, 1)


def test_the_table_is_every_function_that_lists():
    assert set(_table()) == _sites()


_KINDS = (
    "writes",
    "absent",
    "whole",
    "needs",
    "compare",
    "check",
    "record",
    "rollback",
)

#: Functions that take a ``why`` and hand it to a listing: what their
#: callers say is what the listing is for, so each CALL is held too.
_FORWARDERS = {
    "walk": "_apply.py",
    "_project_files": "_upgrade.py",
    "_nested_projects": "_upgrade.py",
}


def _why_of(
    node: ast.Call, source: ast.Module, params: "frozenset[str]" = frozenset()
) -> "tuple[str, str] | None":
    """``(kind, reason)`` of the ``why=`` a call passes: written inline as
    ``LK.<kind>("reason")``, or a module-level name holding one. A name that
    holds no such call is a forwarded ``why``. ``None`` for anything else,
    which the gate refuses."""
    for kw in node.keywords:
        if kw.arg != "why":
            continue
        value = kw.value
        if isinstance(value, ast.Name) and value.id in params:
            return ("forwarded", value.id)
        if isinstance(value, ast.Name):
            held = value.id
            for top in ast.walk(source):
                if (
                    isinstance(top, ast.Assign)
                    and len(top.targets) == 1
                    and isinstance(top.targets[0], ast.Name)
                    and top.targets[0].id == held
                ):
                    value = top.value
            if isinstance(value, ast.Name):
                return ("forwarded", value.id)
        if (
            isinstance(value, ast.Call)
            and (
                (
                    isinstance(value.func, ast.Attribute)
                    and isinstance(value.func.value, ast.Name)
                    and value.func.value.id == "LK"
                    and value.func.attr in _KINDS
                )
                # `_undo` imports the two it uses by name.
                or (
                    isinstance(value.func, ast.Name)
                    and value.func.id in ("record", "rollback")
                )
            )
            and len(value.args) == 1
            and isinstance(value.args[0], ast.Constant)
            and isinstance(value.args[0].value, str)
        ):
            kind = (
                value.func.attr
                if isinstance(value.func, ast.Attribute)
                else value.func.id
            )
            return (kind, value.args[0].value)
    return None


def _whys() -> "dict[str, set[tuple[str, str]]]":
    """``file:function -> {(kind, reason)}`` for each listing call, and for
    each call of a forwarder, read from the source."""
    found: "dict[str, set]" = {}
    bad = []
    for path in sorted(_SRC.rglob("*.py")):
        rel = path.relative_to(_SRC)
        if path.name == "_links.py" or rel.parts[0] in (
            "examples",
            "templates",
        ):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))

        def visit(node, fn, params=frozenset()):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn = node.name
                params = frozenset(a.arg for a in node.args.kwonlyargs)
            if isinstance(node, ast.Call):
                f = node.func
                listing = (
                    isinstance(f, ast.Attribute)
                    and isinstance(f.value, ast.Name)
                    and f.value.id == "LK"
                    and f.attr in _LISTING
                )
                name = (
                    f.attr
                    if isinstance(f, ast.Attribute)
                    else getattr(f, "id", "")
                )
                forwarded = (
                    not listing
                    and fn not in _FORWARDERS
                    and (
                        (
                            name == "walk"
                            and isinstance(f, ast.Name)
                            and path.name in ("_apply.py", "_undo.py")
                        )
                        or (name in _FORWARDERS and name != "walk")
                    )
                )
                if listing or forwarded:
                    why = _why_of(node, tree, params)
                    key = f"{path.name}:{fn}"
                    if why is None or (why[0] == "forwarded" and not listing):
                        bad.append((key, node.lineno))
                    else:
                        found.setdefault(key, set()).add(why)
            for child in ast.iter_child_nodes(node):
                visit(child, fn, params)

        visit(tree, "<module>")
    assert not bad, f"a listing with no why: {bad}"
    return found


#: What a forwarder's callers say: ``file:caller -> (kind, reason)``.
_FORWARDED = {
    "_apply.py:_tree_digests": ("record", "what apply reports it changed"),
    "_undo.py:__init__": ("record", "the files a failed command puts back"),
    "_undo.py:rollback": ("rollback", "the files being put back"),
    "_csym.py:collisions": (
        "check",
        "the C files a derived name could collide in",
    ),
    "_csym.py:_author_files": (
        "check",
        "the author's C files a refusal names",
    ),
    "_remove.py:_refuse_what_stays_needing": (
        "whole",
        "the files that may still name what is removed",
    ),
    "_csym.py:project_macros": ("check", "the macros that paste a name"),
    "_csym.py:walked": (
        "check",
        "the C files an impl file's function name follows",
    ),
}


def test_the_table_says_what_the_source_says():
    """Each listing's kind and reason are the table's: a listing whose
    reason changed, or one added with a reason nobody wrote down here,
    fails. Every call carries its ``why=`` as a literal or a module name; a
    function that forwards its caller's is ``forwarded``, and its callers
    are held by `_FORWARDED`."""
    said = _whys()
    mismatched = {}
    for key, row in _table().items():
        kind, reason = row[-3], row[-2]
        got = said.get(key, set())
        if kind == "forwarded":
            ok = {k for k, _ in got} == {"forwarded"}
        else:
            ok = {k for k, _ in got} == {kind} and {r for _, r in got} == set(
                reason.split(" | ")
            )
        if not ok:
            mismatched[key] = (got, kind, reason)
    assert mismatched == {}


def test_every_forwarded_why_is_the_callers_own():
    said = _whys()
    for key, (kind, reason) in _FORWARDED.items():
        assert (kind, reason) in said.get(key, set()), key
    # `_upgrade`'s own callers rewrite the project: every one says `whole`.
    for key, whys in said.items():
        if (
            key.startswith("_upgrade.py:")
            and key not in _FORWARDED
            and key.split(":")[1] not in _FORWARDERS
        ):
            assert {g[0] for g in whys} <= {"whole", "check"}, key


def test_the_rule_in_the_table_is_the_one_verdict_gives(tmp_path):
    """The table's *rule* for a directory is what `_links.verdict` answers
    for its kind there -- never a rule a caller decided."""
    for key, row in _table().items():
        if row[0] != "call":
            continue
        dir_, kind, reason, rule = row[2], row[-3], row[-2], row[-1]
        if dir_.startswith("replay:") or kind == "forwarded":
            assert rule == "refuse", key
            continue
        made = getattr(LK, kind)(reason)
        with LK.confined(tmp_path):
            got = LK.verdict(tmp_path / dir_, made)
        assert got == rule, (key, got, rule)


# ── Each function, called on its own ─────────────────────────────────────────

_CALLS = sorted(k for k, v in _table().items() if v[0] == "call")
_COMMANDS = sorted(k for k, v in _table().items() if v[0] == "command")


@pytest.mark.parametrize("site", _CALLS)
def test_a_listing_is_answered_by_its_rule_where_it_cannot_list(
    site, project, tmp_path, blind
):
    """Each way a directory is unreadable, the directory that function
    lists: the rule the table gives, and nothing but that rule."""
    _kind, fn, dir_, shape, prep, _k, _reason, rule = _table()[site]
    c = _ctx(project, tmp_path, shape, prep)
    base, _, rel = dir_.rpartition(":")
    target = (c.replay if base == "replay" else c.root) / rel
    target.mkdir(parents=True, exist_ok=True)
    if rel == "vault":
        (target / "theirs.txt").write_text("theirs\n", encoding="utf-8")
    blind(target)
    with LK.confined(c.root):
        if rule == "refuse":
            # A refusal from the listing, or -- where the function first
            # asks of a path the command itself names -- the error that
            # `_cli.main` turns into one line (`_links.explain`).
            with pytest.raises((LK.Unlistable, OSError)) as refused:
                fn(c)
            if isinstance(refused.value, LK.Unlistable):
                got = Path(os.path.realpath(refused.value.directory))
                there = Path(os.path.realpath(target))
                assert got == there or there in got.parents, got
            else:
                assert LK.explain(refused.value), refused.value
        else:
            fn(c)
            said = {r["path"] for r in LK.unchecked()}
            if rule == "warn":
                assert target.relative_to(c.root).as_posix() in said, said
            else:
                assert said == set(), said
    blind.lift()


@pytest.mark.parametrize("site", _CALLS)
def test_a_listing_stops_even_where_only_it_can_fail(
    site, project, tmp_path, fail_listing_in
):
    """Nothing else is unreadable: only this function's own listing fails,
    and everything it lists -- the project, a directory jm writes in -- is a
    place that is refused whatever the reason."""
    _kind, fn, _dir, shape, prep, _k, _r, _rule = _table()[site]
    c = _ctx(project, tmp_path, shape, prep)
    for rel in ("build/sub", "benchmarks/history", "vault", "frag"):
        (c.root / rel).mkdir(parents=True, exist_ok=True)
    state = fail_listing_in(site)
    with LK.confined(c.root), pytest.raises(LK.Unlistable):
        fn(c)
    assert state["fired"] > 0, f"{site} never listed"


# ── Each function, reached by a command ──────────────────────────────────────


@pytest.mark.parametrize("site", _COMMANDS)
def test_a_command_stops_where_only_one_listing_fails(
    site, project, tmp_path, fail_listing_in
):
    _kind, argv, setup, _k, _r, _rule = _table()[site]
    if setup == "layout":
        (tmp_path / "scaffold").mkdir()
        root = _scaffold(tmp_path / "scaffold", "")
        _declare(root, "nested")
    elif setup == "enum":
        (tmp_path / "enum").mkdir()
        root = _enum_project(tmp_path / "enum")
        (root / "native/src/solo/solo_ext_extra.c").write_text(
            "/* the _enum tables are jm's */\n", encoding="utf-8"
        )
    else:
        root = project("module", "live")
    before = _snapshot(root)
    state = fail_listing_in(site)

    r = run_cli(*argv, cwd=root)

    out = (r.stdout + r.stderr)[-3000:]
    assert state["fired"] > 0, f"{site} was never reached by {argv}"
    assert "Traceback" not in r.stderr, out
    errors = [x for x in r.stderr.splitlines() if x.startswith("error:")]
    assert r.returncode == 1 and len(errors) == 1, out
    assert "cannot be listed" in errors[0], out
    state["site"] = None
    assert _snapshot(root) == before, out


# ── Reading a listed entry ───────────────────────────────────────────────────

#: ``(file, function) -> how many probes of a listed entry``: every
#: ``is_file``, ``exists``, ``stat``, ``read_text`` and the rest, on a name
#: that came out of a `_links` listing. The entry was just listed through
#: `_links`, which asked whether it exists, is a file and (for a check) can
#: be read, so a probe of it is the answer the listing already gave.
_PROBED = {
    ("_apply.py", "_new_places"): 1,
    ("_apply.py", "_sync_missing"): 3,
    ("_apply.py", "component_core_sources"): 1,
    ("_apply.py", "enum_fragment_errors"): 1,
    ("_apply.py", "enum_hook_errors"): 1,
    ("_apply.py", "refuse_stale_hooks"): 2,
    ("_bench.py", "_find_bench_binary"): 2,
    ("_codecheck.py", "scan"): 1,
    ("_codecheck.py", "scan_docs"): 1,
    ("_createonly.py", "missing_anchors"): 2,
    ("_createonly.py", "outdated"): 2,
    ("_csym.py", "_derived_by_dir"): 1,
    ("_csym.py", "collisions"): 2,
    ("_csym.py", "renames"): 1,
    ("_ctorsig.py", "order_drift"): 1,
    ("_enumc.py", "hook_errors"): 1,
    ("_hollow.py", "_build_files"): 1,
    ("_libwiring.py", "declared_cores"): 1,
    ("_object.py", "orphan_fragments"): 2,
    ("_regenerate.py", "run"): 4,
    ("_remove.py", "_behind"): 1,
    ("_remove.py", "_rm"): 1,
    ("_status.py", "_walk_managed"): 1,
    ("_upgrade.py", "_prefix_headers"): 1,
    ("_upgrade.py", "_repair_complex_spelling"): 3,
}


def _probed() -> "dict[tuple[str, str], int]":
    """Every probe or read of a name that came out of a `_links` listing,
    counted per function, from the source."""
    stat = {
        "is_file",
        "is_dir",
        "exists",
        "stat",
        "lstat",
        "is_symlink",
        "samefile",
        "read_bytes",
        "read_text",
    }

    def names(node):
        return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}

    def lists(node):
        return any(
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and isinstance(n.func.value, ast.Name)
            and n.func.value.id == "LK"
            and n.func.attr in _LISTING
            for n in ast.walk(node)
        )

    found: "dict[tuple[str, str], int]" = {}
    for path in sorted(_SRC.glob("*.py")):
        if path.name == "_links.py":
            continue
        for fn in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(fn, ast.FunctionDef):
                continue
            targets = set()
            for n in ast.walk(fn):
                if isinstance(n, (ast.For, ast.comprehension)) and lists(
                    n.iter
                ):
                    targets |= names(n.target)
            if not targets:
                continue
            count = sum(
                1
                for n in ast.walk(fn)
                if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr in stat
                and names(n.func.value) & targets
            )
            if count:
                found[(path.name, fn.name)] = count
    return found


def test_every_probe_of_a_listed_entry_is_known():
    """A listing answers for the entries it returns; a NEW probe or read of
    one is a new place a directory that cannot be reached can show up as
    ``PermissionError``, so it is written down here with the others."""
    assert _probed() == _PROBED
