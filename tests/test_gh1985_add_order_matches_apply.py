"""gh-1985: every adder writes the root CMakeLists and the umbrella header in
the order `apply` writes them.

`jm new a && cd a && jm object q && jm object o` left `status --check` red on
both files. `apply` listed the components in manifest order -- the replay
materializes them in that order, each block going directly under its
sentinel and each include going last -- while the adders inserted the same
way in the order their COMMANDS ran. The two agree only when those orders
do, and they differ:

- in a split layout, whose fragments load sorted by path (the issue);
- when a standalone object follows a module object -- the replay builds
  every standalone object first, in either layout;
- when the new block lands above a ``c_dep`` that `apply` keeps on top;
- after ``migrate-to-fragments`` / ``split-objects``, which change the
  manifest's order without touching either file;
- on `apply --only`, whose own copy of the umbrella insert also dropped the
  blank line a full `apply` writes.

There is now one order (`_config.object_order`, `_libwiring.section_order`)
and one sort per file (`_libwiring.order_sections`,
`_init.order_umbrella_includes`). The writers sort what they write by the
manifest ON DISK, so every adder saves its manifest entry first; `apply`
sorts its result by the same functions.

GATE: every function that calls one of those writers (derived from the
source -- `test_every_adder_has_a_case`) has a scenario here that adds in
the order `apply` does not list, and the scenario must reach it and leave
`status --check` at exit 0. The writers are themselves derived: the
functions outside `_apply` that read the sort. An adder reached only from
inside `apply`'s replay is exempt, also by derivation -- `apply` re-sorts
everything the replay leaves (`test_apply_orders_whatever_the_replay_left`).
And the order is the one `apply` wrote before the fix, so no project that
was in sync is reported stale by it
(`test_the_order_is_the_one_apply_always_wrote`).
"""

from __future__ import annotations

import ast
import functools
import re
from pathlib import Path

import pytest

import just_makeit
from _jmrun import run_cli
from just_makeit import _apply
from just_makeit import _textio

SRC = Path(just_makeit.__file__).parent

#: The one sort per file. Everything else here is derived from these.
ORDER_FNS = {"order_sections", "order_umbrella_includes"}


# ── Deriving the adders from the source ──────────────────────────────────────


_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _modules() -> "dict[str, ast.Module]":
    """jm's library modules, by dotted name under the package (``_init``,
    ``_context._state``) -- the name a frame's ``__name__`` gives too."""
    out = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).with_suffix("")
        if rel.parts[0] in ("templates", "examples"):
            continue
        out[".".join(rel.parts)] = ast.parse(path.read_text(encoding="utf-8"))
    return out


def _own(fn: ast.AST):
    """*fn*'s own nodes: a nested function is its own frame, so its body is
    its own caller, not the enclosing function's."""
    todo = list(ast.iter_child_nodes(fn))
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, _DEFS):
            todo.extend(ast.iter_child_nodes(node))


def _functions(tree: ast.Module):
    """Every function in *tree*, by its own name."""
    for node in ast.walk(tree):
        if isinstance(node, _DEFS):
            yield node


def _aliases(tree: ast.Module, names: "set[str]") -> "dict[str, str]":
    """``local name -> imported name`` for every ``from ... import`` of one of
    *names* in *tree*, at any depth (jm imports inside functions)."""
    out = {n: n for n in names}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for a in node.names:
                if a.name in names:
                    out[a.asname or a.name] = a.name
    return out


def _references(fn: ast.AST, local: "dict[str, str]") -> "set[str]":
    """Which of *local*'s targets *fn* names -- called or passed along."""
    out = set()
    for node in _own(fn):
        if isinstance(node, ast.Name) and node.id in local:
            out.add(local[node.id])
        elif isinstance(node, ast.Attribute) and node.attr in local.values():
            out.add(node.attr)
    return out


def _callers(
    mods: "dict[str, ast.Module]", names: "set[str]", skip=()
) -> "set[str]":
    """``module.function`` for every function naming one of *names*."""
    out = set()
    for name, tree in mods.items():
        local = _aliases(tree, names)
        for fn in _functions(tree):
            if fn.name in names or name in skip:
                continue
            if _references(fn, local):
                out.add(f"{name}.{fn.name}")
    return out


def _sites(mods: "dict[str, ast.Module]", target: str) -> "set[str]":
    """Every function that refers to *target* (``module.function``)."""
    tmod, tfn = target.rsplit(".", 1)
    leaf = tmod.rsplit(".", 1)[-1]
    out = set()
    for name, tree in mods.items():
        modnames = {leaf} if name != tmod else set()
        fnnames = {tfn} if name == tmod else set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for a in node.names:
                    if a.name == leaf:
                        modnames.add(a.asname or a.name)
                    if node.module and node.module.endswith(leaf):
                        if a.name == tfn:
                            fnnames.add(a.asname or a.name)
        for fn in _functions(tree):
            for node in _own(fn):
                hit = (
                    isinstance(node, ast.Attribute)
                    and node.attr == tfn
                    and isinstance(node.value, ast.Name)
                    and node.value.id in modnames
                ) or (isinstance(node, ast.Name) and node.id in fnnames)
                if hit and f"{name}.{fn.name}" != target:
                    out.add(f"{name}.{fn.name}")
    return out


@functools.cache
def derived():
    """``(writers, adders, replay_only)``, all read from the source.

    - writers: the functions outside `_apply` that read the sort -- the ones
      that put an entry into either file in order;
    - adders: every function that calls a writer;
    - replay_only: the adders reached from nowhere but `_apply._replay`.

    Derived once per process (gh-2097, gh-2949): it parses every module of
    jm's source and walks each tree once per adder, ~14 s on a CI runner,
    and the source does not change under a test run. Every case asked it
    again, so most of each case's cost was this. Frozen, so the one answer
    the cases share cannot be changed by one of them.
    """
    mods = _modules()
    writers = {
        c.rsplit(".", 1)[1] for c in _callers(mods, ORDER_FNS, skip={"_apply"})
    }
    adders = _callers(mods, writers)
    replay_only = {a for a in adders if _sites(mods, a) == {"_apply._replay"}}
    return frozenset(writers), frozenset(adders), frozenset(replay_only)


# ── The scenarios ────────────────────────────────────────────────────────────


def _root_cmake(root: Path) -> Path:
    return root / "CMakeLists.txt"


def _drop_block(name: str):
    """Delete ``add_subdirectory(native/src/<name>)`` and its wiring, by hand
    -- an interrupted edit `jm` must then put back where `apply` would."""

    def edit(root: Path) -> None:
        path = _root_cmake(root)
        text = path.read_text(encoding="utf-8")
        new = re.sub(
            rf"^add_subdirectory\(native/src/{name}\)\n"
            r"(?:target_sources\(.*\n)*",
            "",
            text,
            count=1,
            flags=re.M,
        )
        assert new != text, f"no block for {name} to drop"
        _textio.write_text(path, new)

    edit.__name__ = f"drop-block-{name}"
    return edit


def _drop_include(name: str):
    """Delete ``<name>``'s include line (and the blank line after it) from
    the umbrella header, by hand."""

    def edit(root: Path) -> None:
        (umbrella,) = (root / "native" / "inc").rglob(f"{root.name}.h")
        text = umbrella.read_text(encoding="utf-8")
        new = re.sub(
            rf'^#include "[\w/]*{name}/{name}_core\.h"\n\n',
            "",
            text,
            count=1,
            flags=re.M,
        )
        assert new != text, f"no include for {name} to drop"
        _textio.write_text(umbrella, new)

    edit.__name__ = f"drop-include-{name}"
    return edit


def _hand_written(module: str):
    """Make *module* ``no_generate``, as an author taking it over does: the
    manifest says so, and its CMakeLists is the author's (one with no core
    of its own, so nothing is left for `status` to call unwired)."""

    def edit(root: Path) -> None:
        frag = root / "modules" / f"{module}.toml"
        head = f"[module.{module}]\n"
        text = frag.read_text(encoding="utf-8")
        assert head in text, text
        _textio.write_text(
            frag,
            text.replace(
                head,
                f'{head}no_generate = true\nno_generate_reason = "mine"\n',
                1,
            ),
        )
        _textio.write_text(
            root / "native" / "src" / module / "CMakeLists.txt",
            "# hand-written\n",
        )

    edit.__name__ = f"hand-written-{module}"
    return edit


_FN = ("--param", "x:double", "--return-type", "double")


def _depend_on_filt(root: Path, *members: str) -> None:
    """Make each of *members* depend on module ``filt``'s collocated core."""
    for name in members:
        frag = root / "objects" / f"{name}.toml"
        text = frag.read_text(encoding="utf-8")
        assert text.count(f"[{name}]\n") == 1
        frag.write_text(
            text.replace(f"[{name}]\n", f'[{name}]\ndepends_on = ["filt"]\n'),
            encoding="utf-8",
        )


def _biq_depends_on_filt(root: Path) -> None:
    _depend_on_filt(root, "biq")


def _biq_and_zed_depend_on_filt(root: Path) -> None:
    _depend_on_filt(root, "biq", "zed")


#: adder (``module.function``) -> flavor -> (`jm new` flags, steps).
#:
#: Every flavor but the one marked adds in an order the manifest does not
#: list -- so on the code before gh-1985 it ends with `status --check` red.
#: A step is argv for `jm`, or a hand edit of the tree. Keyed by what
#: `test_every_adder_has_a_case` derives from the source.
CASES = {
    "_init.run": {
        # The issue: a split layout loads objects/*.toml sorted.
        "reverse-sorted": ((), [("object", "q"), ("object", "o")]),
        "new-reverse-sorted": (("--object", "q", "--object", "o"), []),
        # The replay builds standalone objects before module objects --
        # in a central manifest too.
        "after-a-module-object": (
            ("--no-fragments",),
            [("module", "m"), ("object", "x", "--module", "m"),
             ("object", "s")],
        ),
        # `apply` keeps the c_deps on top; the adder put its block above.
        "below-a-c-dep": (
            ("--c-dep", "vend"),
            [("object", "x"), ("apply",), ("object", "y")],
        ),
    },
    "_new._write_project_wiring": {
        # gh-2062: `jm new` wires its own c_deps, each on top of the last,
        # so two of them land in reverse until the sort.
        "two-c-deps": (("--c-dep", "vend", "--c-dep", "alpha"), []),
    },
    "_remove._rewire_dependents": {
        # gh-2141: with the collocated object gone, `apply` wires its core
        # with the member that depends on it, not under the module.
        "dependent-of-the-collocated-core": (
            (),
            [("module", "filt"), ("object", "filt", "--module", "filt"),
             ("object", "biq", "--module", "filt"), _biq_depends_on_filt,
             ("apply",), ("remove", "object", "filt", "--force")],
        ),
        # Two dependents: `apply` gives the core to the one it replays
        # first, so the order the re-wire walks them in is load-bearing.
        "two-dependents": (
            (),
            [("module", "filt"), ("object", "filt", "--module", "filt"),
             ("object", "biq", "--module", "filt"),
             ("object", "zed", "--module", "filt"),
             _biq_and_zed_depend_on_filt,
             ("apply",), ("remove", "object", "filt", "--force")],
        ),
        # A header-only dependent's core is INTERFACE: nothing of its own
        # to fold in, so the re-wire must not add a line for it.
        "header-only-dependent": (
            (),
            [("module", "filt"), ("object", "filt", "--module", "filt"),
             ("object", "biq", "--module", "filt", "--header-only"),
             _biq_depends_on_filt,
             ("apply",), ("remove", "object", "filt", "--force")],
        ),
    },
    "_object.run": {
        # A module object's place follows its MODULE's, and modules/*.toml
        # load sorted too.
        "reverse-sorted-modules": (
            (),
            [("module", "q"), ("module", "o"),
             ("object", "x", "--module", "q"),
             ("object", "y", "--module", "o")],
        ),
    },
    "_object._regenerate_module_now": {
        # `jm module`: since gh-2070 a new module is written by the one
        # module render, so its wiring is this splice's too.
        "reverse-sorted": ((), [("module", "q"), ("module", "o")]),
        # Green before gh-1985 too: it pins the other half of the order,
        # where `apply` keeps a `no_generate` module's bare block last.
        "beside-a-no-generate-module": (
            (),
            [("module", "a"), ("module", "b"), _hand_written("b"),
             ("apply",), ("module", "c")],
        ),
        # Its splice re-adds a module's wiring that is missing -- at the
        # top, before gh-1985, wherever the module belonged.
        "self-heal": (
            (),
            [("module", "o"), ("module", "q"), _drop_block("o"),
             ("function", "f", "--module", "o", *_FN)],
        ),
    },
    "_apply._add_umbrella_include": {
        # `apply --only` adds one component's lines; a full `apply` must
        # then have nothing to move.
        "only": (
            (),
            [("object", "o"), ("object", "q"), _drop_block("o"),
             _drop_include("o"), ("apply", "--only=o")],
        ),
    },
    # gh-3133: a module's header is in the umbrella while it has functions.
    "_function.run": {
        "reverse-sorted": (
            (),
            [("module", "q"), ("module", "o"),
             ("function", "f", "--module", "q", *_FN),
             ("function", "g", "--module", "o", *_FN)],
        ),
    },
    "_remove._remove_function": {
        "last-of-one-module": (
            (),
            [("module", "q"), ("module", "o"),
             ("function", "f", "--module", "q", *_FN),
             ("function", "g", "--module", "o", *_FN),
             ("remove", "function", "g", "--module", "o", "--force")],
        ),
    },
    "_remove._remove_module": {
        "with-functions": (
            (),
            [("module", "q"), ("module", "o"),
             ("function", "f", "--module", "q", *_FN),
             ("function", "g", "--module", "o", *_FN),
             ("remove", "module", "o", "--force")],
        ),
    },
    "_remove._remove_object": {
        "module-of-its-name-keeps-the-header": (
            (),
            [("object", "z"), ("module", "o"), ("object", "o", "--module", "o"),
             ("function", "f", "--module", "o", *_FN),
             ("remove", "object", "o", "--force")],
        ),
    },
    "_migrate.run": {
        "central-to-fragments": (
            ("--no-fragments",),
            [("object", "q"), ("object", "o"), ("migrate-to-fragments",)],
        ),
    },
    "_split_objects.run": {
        "central-to-fragments": (
            ("--no-fragments",),
            [("object", "q"), ("object", "o"), ("split-objects",)],
        ),
    },
}  # fmt: skip


def test_every_adder_has_a_case():
    """The adders are the source's, not this file's: a new call to a writer
    fails here until it has a scenario -- or is reachable only from inside
    `apply`'s replay, whose result `apply` re-sorts."""
    writers, adders, replay_only = derived()
    # Not vacuous: the derivation finds the writers it exists to find.
    assert {"splice_cmake_component", "insert_umbrella_include"} <= writers
    assert set(CASES) == adders - replay_only, (
        f"adders without a case: {sorted(adders - replay_only - set(CASES))};"
        f" cases for no adder: {sorted(set(CASES) - adders)}"
    )


def _jm_modules() -> list:
    """Every jm library module, imported -- so a rebinding reaches the ones
    a command would import later, too."""
    import importlib
    import pkgutil

    return [
        importlib.import_module(info.name)
        for info in pkgutil.walk_packages(
            just_makeit.__path__, prefix="just_makeit."
        )
        if not info.name.startswith(
            ("just_makeit.templates", "just_makeit.examples")
        )
    ]


def _rebind(monkeypatch, name: str, make) -> None:
    """Replace jm's function *name* by ``make(original)`` under every name
    any jm module binds it to (``_object`` imports one under an alias)."""
    mods = _jm_modules()
    (fn,) = {
        f
        for m in mods
        if callable(f := getattr(m, name, None))
        and getattr(f, "__module__", "").startswith("just_makeit.")
    }
    replacement = make(fn)
    for mod in mods:
        for attr, value in list(vars(mod).items()):
            if value is fn:
                monkeypatch.setattr(mod, attr, replacement)


def _record_writers(monkeypatch) -> "set[str]":
    """Wrap every writer wherever jm binds it; return the set the wrappers
    fill with each caller's ``module.function``."""
    import sys

    seen: "set[str]" = set()

    def wrap(fn):
        def recording(*args, **kwargs):
            caller = sys._getframe(1)
            mod = caller.f_globals["__name__"].removeprefix("just_makeit.")
            seen.add(f"{mod}.{caller.f_code.co_name}")
            return fn(*args, **kwargs)

        return recording

    writers, _, _ = derived()
    for name in writers:
        _rebind(monkeypatch, name, wrap)
    return seen


def _ok(root: Path, *argv: str) -> None:
    r = run_cli(*argv, cwd=root)
    assert r.returncode == 0, (argv, (r.stdout + r.stderr)[-3000:])


def _run(tmp_path: Path, new_flags, steps) -> Path:
    _ok(tmp_path, "new", "p", *new_flags)
    root = tmp_path / "p"
    for step in steps:
        if callable(step):
            step(root)
        else:
            _ok(root, *step)
    return root


@pytest.mark.parametrize(
    "adder, flavor",
    [(a, f) for a, flavors in CASES.items() for f in flavors],
    ids=[f"{a}-{f}" for a, flavors in CASES.items() for f in flavors],
)
def test_the_add_leaves_what_apply_writes(
    tmp_path, monkeypatch, adder, flavor
):
    new_flags, steps = CASES[adder][flavor]
    seen = _record_writers(monkeypatch)
    root = _run(tmp_path, new_flags, steps)
    s = run_cli("status", "--check", cwd=root)
    assert s.returncode == 0, s.stdout
    # Not vacuous: the scenario reached the adder it is filed under.
    assert adder in seen, f"{adder} was never reached; reached: {sorted(seen)}"


def _aggregates(root: Path) -> "dict[Path, bytes]":
    """The two files this is about, as bytes."""
    return {
        p: p.read_bytes()
        for p in (_root_cmake(root), *(root / "native" / "inc").rglob("p.h"))
    }


def test_the_order_is_the_one_apply_always_wrote(tmp_path, monkeypatch):
    """No project in sync before gh-1985 is reported stale by it.

    With the two sorts made inert, `jm` is what it was: the writers put a
    block on top and an include last, and `apply` copies the replay's
    order, prepending the ``c_deps`` and appending the ``no_generate``
    modules. The order the sorts declare must be exactly that one -- for
    every kind of block -- or the fix itself would rewrite every project
    with two components in a section.
    """
    root = _run(
        tmp_path,
        ("--c-dep", "vend"),
        [("module", "b"), ("module", "a"), ("module", "h"),
         _hand_written("h"), ("object", "q"), ("object", "o"),
         ("object", "y", "--module", "b"), ("object", "x", "--module", "a"),
         ("apply",)],
    )  # fmt: skip
    before = _aggregates(root)
    for name in ORDER_FNS:
        _rebind(monkeypatch, name, lambda fn: lambda text, cfg: text)
    _ok(root, "apply")
    assert _aggregates(root) == before, (
        "the declared order is not the one `apply` wrote before gh-1985"
    )


def test_apply_orders_whatever_the_replay_left(tmp_path, monkeypatch):
    """`apply`'s order is the sort's, not the replay's.

    The replay's writers sort too, so on today's replay `apply`'s own sort
    changes nothing -- which is exactly why it needs this: a replay that
    materialized in another order (a reordered loop, a writer that does not
    sort, the replay-only adders exempted above) would otherwise reach the
    project as that order, and every adder would disagree with it.
    """
    root = _run(
        tmp_path,
        (),
        [("module", "m"), ("module", "n"), ("object", "o"), ("object", "q"),
         ("object", "x", "--module", "m"), ("object", "y", "--module", "n")],
    )  # fmt: skip
    before = _aggregates(root)
    real_replay = _apply.replay_project

    def shuffled(cfg, temp_root, project_root, **kw):
        real_replay(cfg, temp_root, project_root, **kw)
        # Reverse every run of jm's blocks, and the umbrella's includes.
        cmake = temp_root / "CMakeLists.txt"
        text = cmake.read_text(encoding="utf-8")
        for sentinel in ("# ── Components", "# ── Modules"):
            start = text.index("\n", text.index(sentinel)) + 1
            run, end = [], start
            while m := _apply._SUBDIR_BLOCK.match(text, end):
                run.append(m.group(0))
                end = m.end()
            assert len(run) >= 2, f"nothing to shuffle under {sentinel}"
            text = text[:start] + "".join(reversed(run)) + text[end:]
        _textio.write_text(cmake, text)
        (umbrella,) = (temp_root / "native" / "inc").rglob("p.h")
        lines = umbrella.read_text(encoding="utf-8").splitlines(True)
        slots = [i for i, ln in enumerate(lines) if ln.startswith("#include")]
        assert len(slots) >= 2, "nothing to shuffle in the umbrella"
        for i, ln in zip(slots, reversed([lines[i] for i in slots])):
            lines[i] = ln
        _textio.write_text(umbrella, "".join(lines))

    monkeypatch.setattr(_apply, "replay_project", shuffled)
    _ok(root, "apply")
    assert _aggregates(root) == before, (
        "apply wrote the replay's order, not the sort's"
    )
