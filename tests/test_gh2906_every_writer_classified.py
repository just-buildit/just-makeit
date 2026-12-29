"""gh-2906: every function in jm that writes a file is accounted for.

The rule (#2906): `[project] status_allow` holds every EXISTING file it
names against re-render, whatever marker it carries, through the one write
guard `_config.may_write_module_file` (`_apply.holding` for a writer that
answers only "did I change it"). "Every writer" is a claim about the whole
source, so it is checked by a search rather than recalled: this file finds
each function that calls a file writer (``write_text``, ``write_bytes``,
``copy``/``copy2``/``copytree``, the ``_write`` helpers) and holds it to a
row of :data:`WRITERS` saying why it may write, both ways -- a new writer
fails here until it is classified, and a row whose function no longer
writes fails until it is dropped.

GATE: :data:`WRITERS` is exactly the set of writing functions in
      ``src/just_makeit`` (bundled examples and templates aside); a
      every writer call in a ``guarded`` row's function is lexically inside
      the guard -- a ``with holding(...)``, a branch on
      `may_write_module_file`, or a lambda handed to ``held_writes`` -- and
      a ``caller:`` row names exactly the functions that call it, each call
      site inside the guard or reached only from inside it.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import NamedTuple

SRC = Path(__file__).resolve().parents[1] / "src" / "just_makeit"

#: The calls that write a file. ``copy`` is dict/list ``.copy()`` too, so a
#: function that only copies a mapping is a ``not-a-write`` row.
WRITE_CALLS = {
    "write_text",
    "write_bytes",
    "copy",
    "copy2",
    "copytree",
    "_write",
}

_CORE = "sacred: the author's _core.h/_core.c, where jm adds the declaration or definition a member needs (#2906 ruling: held against re-render, not against these additive splices)"
_NEW = "creates: writes only a file that does not exist yet, which is nobody's"
_SCRATCH = "scratch: writes into apply's replay tree or status's copy, never the project"
_MANIFEST = "manifest: the manifest (just-makeit.toml and its fragments), which the command exists to edit"
_SCAFFOLD = "scaffold: writes the component it is adding -- its own files, after `refuse_occupied` / `refuse_stale_fragment`, and the sacred core; every shared file it touches goes through a `caller:` row, checked per call"
_UPGRADE = "migration: `jm upgrade` moves the whole project between schemas; holding one file back would leave it half on each"

#: ``"<file>:<function>"`` -> why it may write. A ``caller:`` row names the
#: functions that call it inside the guard, ``|``-separated.
WRITERS = {
    "_adopt.py:adopt_packaging": "guarded",
    "_app.py:_drop_pyproject_script": "caller:_app.py:remove",
    "_app.py:_splice_cmake": "guarded",
    "_app.py:_update_pyproject_scripts": "caller:_app.py:_run_console",
    "_apply.py:_add_cmake_block_for": "caller:_apply.py:_sync_aggregates",
    "_apply.py:_apply_manifest": _SCRATCH
    + " (.clang-format into the replay, the replay out for status)",
    "_apply.py:_compose_fragment": _MANIFEST,
    "_apply.py:_merge_module_init_file": "caller:_apply.py:_sync_aggregates",
    "_apply.py:_merge_pkg_init": "caller:_apply.py:_sync_aggregates",
    "_apply.py:_overwrite_if_changed": "guarded",
    "_apply.py:_patch_destroy_signatures": _CORE,
    "_apply.py:_patch_step_impls": _CORE,
    "_apply.py:_reconcile_bench_cmake": "caller:_apply.py:_apply_manifest",
    "_apply.py:_reconcile_object_core_cmake": (
        "caller:_apply.py:_sync_aggregates"
    ),
    "_apply.py:_refresh_family_invocation": _CORE,
    "_apply.py:_relocate_native": "migration: a `[project] layout` change"
    " moves every native file at once; a held one would be stranded in the"
    " old layout",
    "_apply.py:_replay": _SCRATCH,
    "_apply.py:_splice_cmake_components": (
        "caller:_apply.py:_sync_aggregates|_init.py:settle_aggregate_order"
    ),
    "_apply.py:_splice_cmake_external_deps": (
        "caller:_apply.py:_sync_aggregates"
    ),
    "_apply.py:_splice_missing_core_definitions": _CORE,
    "_apply.py:_splice_root_install": "caller:_apply.py:_sync_aggregates",
    "_apply.py:_sync_aggregates": _SCRATCH
    + " (the replay's umbrella order and standalone renders)",
    "_apply.py:_sync_missing": "guarded",
    "_apply.py:ask_before_rewriting_cmake": _SCRATCH,
    "_apply.py:holding": "guard: the guard itself, putting back what it held",
    "_apply.py:reconcile_backend_makefile": (
        "caller:_apply.py:_apply_manifest._switch_backend"
    ),
    "_bench.py:_bench_only_listing": _NEW
    + " (the listing's pytest plugin, in a temporary directory outside the"
    " project, removed when the listing returns; gh-3044)",
    "_bench.py:_save_snapshot": _NEW + " (a dated benchmark snapshot)",
    "_bind.py:run": "no manifest: `jm bind` refuses a component the manifest"
    " declares (gh-2072), so there is no status_allow to read",
    "_build.py:run_generated_pytest": "not-a-write: `os.environ.copy()`",
    "_builtins.py:withdraw_overridden_builtin": _CORE,
    "_builtins.py:_refresh_c_test": "guarded",
    "_capsule.py:materialize": _SCRATCH,
    "_ci.py:run": "guarded",
    "_composer.py:materialize": _SCRATCH,
    "_config.py:_drop_empty_table": _MANIFEST,
    "_config.py:_set_table_key": _MANIFEST,
    "_config.py:_write_doc": _MANIFEST,
    "_config.py:save": _MANIFEST + " (a linked fragment, emptied)",
    "_config.py:stamp_jm_version": _MANIFEST,
    "_docsync.py:refresh_module_fragment_docs": (
        "caller:_apply.py:_apply_manifest"
    ),
    "_fncontract.py:sync": "guarded",
    "_function.py:_inject_inline_into_core_h": _CORE,
    "_function.py:_inject_into_core_h": _CORE,
    "_function.py:_write_function_c": _NEW + " (the function's own .c)",
    "_function.py:run": _CORE,
    "_glue.py:regenerate_standalone": "guarded",
    "_handle.py:materialize": _SCRATCH,
    "_init.py:_inject_decls_into_core_h": _CORE,
    "_init.py:_inject_includes_into_core_h": _CORE,
    "_init.py:_inject_struct_field": _CORE,
    "_init.py:_splice_init_py": (
        "caller:_init.py:run|_apply.py:_merge_pkg_init"
    ),
    "_init.py:_write": "helper: the low-level writer; each caller is a row",
    "_init.py:append_component_body": _CORE,
    "_init.py:ensure_parent_packages": _NEW + " (a missing __init__.py)",
    "_init.py:insert_umbrella_include": (
        "caller:_init.py:run|_object.py:run|_apply.py:_add_umbrella_include"
    ),
    "_init.py:run": _SCAFFOLD,
    "_init.py:_write_held": "guarded",
    "_init.py:settle_aggregate_order": "guarded",
    "_init.py:settle_umbrella": "guarded",
    "_invariants.py:write": (
        "caller:_apply.py:_apply_manifest|_invariants.py:sync"
    ),
    "_libwiring.py:splice_cmake_component": (
        "caller:_init.py:run|_object.py:run|_object.py:_regenerate_module_now"
        "|_remove.py:_rewire_dependents"
    ),
    "_links.py:copytree": _SCRATCH
    + " (the snapshot `status` takes; the links it keeps point inside the copy)",
    "_links.py:put_back": "restores: writes through a link the bytes another writer just put at its name; whether to write there was that writer's question",
    "_linkcheck.py:write": "caller:_apply.py:_apply_manifest"
    "|_linkcheck.py:write_held|_regenerate.py:run",
    "_method.py:_append_to_core_c": _CORE,
    "_method.py:_splice_varargs_source": "caller:_method.py:run",
    "_method.py:_write_varargs_core_c": _CORE
    + " (the varargs body's .c, sacred too: created, or appended to)",
    "_method.py:run": "guarded",
    "_method.py:_rerender_replay_bench": _SCRATCH + " (only `from_apply`)",
    "_migrate.py:run": _MANIFEST + "; its reorder is settle_aggregate_order",
    "_module.py:run": _NEW + " (`refuse_occupied` first)",
    "_new.py:_write": "helper: the low-level writer of `jm new`",
    "_new.py:run": _NEW + " (`jm new` into a new directory)",
    "_object.py:_carry": _CORE,
    "_object.py:_copy_external_cmake_blocks": _NEW
    + " (into the new object's CMakeLists, written just before)",
    "_object.py:_keep_module_core_c": _CORE,
    "_object.py:_regenerate_module_now._put": "guarded",
    "_object.py:_write_module_test_and_bench": _NEW,
    "_object.py:run": _SCAFFOLD,
    "_perf.py:_patch_core_h": _CORE,
    "_perf.py:run": _NEW + " (jm_perf.h / jm_simd.h)",
    "_projversion.py:sync": "guarded",
    "_pythons.py:sync_ci": "guarded",
    "_regenerate.py:run": _CORE + "; and the held files it puts back",
    "_remove.py:_rewire_dependents": "caller:_remove.py:_remove_object",
    "_remove.py:_strip_cmake_object": "guarded",
    "_remove.py:_strip_decl_from_header": _CORE,
    "_remove.py:_strip_pkg_init": "caller:_remove.py:_remove_object_files",
    "_remove.py:_strip_umbrella": "guarded",
    "_remove.py:_unlist_varargs_source": "guarded",
    "_scratch.py:copy": _SCRATCH,
    "_scratch.py:room": _SCRATCH + " (a probe, removed at once)",
    "_split_objects.py:run": _MANIFEST
    + "; its reorder is settle_aggregate_order",
    "_status.py:run": _SCRATCH,
    "_undo.py:rollback.rewrite": "undo: puts back the tree it recorded",
    "_upgrade.py:_app_rows": _UPGRADE,
    "_upgrade.py:_apply_step": _UPGRADE,
    "_upgrade.py:_prefix_headers": _UPGRADE,
    "_upgrade.py:_rename_superseded": _UPGRADE,
    "_upgrade.py:_repair_complex_spelling": _UPGRADE,
    "_upgrade.py:_respell_c_prefix": _UPGRADE,
    "_upgrade.py:_respell_flags": _UPGRADE,
    "_upgrade.py:respell_includes": _UPGRADE,
    "_vsexample.py:_link_numpy": "not a project: the Visual Studio examples'"
    " runner links numpy into its own venv",
}


def _resolver(tree: ast.Module, rel: str) -> "callable":
    """Resolve a call in *rel* to ``"<file>:<name>"`` through its imports:
    a bare name it imports from a sibling module, ``mod.name`` on a sibling
    module it imports, or a bare name it defines itself."""
    names: "dict[str, str]" = {}  # local name -> "<file>:<orig>"
    mods: "dict[str, str]" = {}  # local alias -> "<file>"
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.level == 1:
            for a in n.names:
                if n.module is None:
                    mods[a.asname or a.name] = f"{a.name}.py"
                else:
                    names[a.asname or a.name] = f"{n.module}.py:{a.name}"

    def resolve(call: ast.Call) -> "str | None":
        f = call.func
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            if f.value.id in mods:
                return f"{mods[f.value.id]}:{f.attr}"
            return None
        if isinstance(f, ast.Name):
            return names.get(f.id, f"{rel}:{f.id}")
        return None

    return resolve


def _own_nodes(fn: ast.AST) -> "list[ast.AST]":
    """*fn*'s body, less any function defined inside it (a row of its own)."""
    out: "list[ast.AST]" = []
    todo = list(ast.iter_child_nodes(fn))
    while todo:
        n = todo.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        out.append(n)
        todo.extend(ast.iter_child_nodes(n))
    return out


def _reexports() -> "dict[str, str]":
    """``"<file>:<name>"`` a module imports and so re-exports -> where it
    is imported from (``_object`` takes ``splice_cmake_component`` from
    ``_init``, which takes it from ``_libwiring``)."""
    out: "dict[str, str]" = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel.startswith(("examples/", "templates/")):
            continue
        for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(n, ast.ImportFrom) and n.level == 1 and n.module:
                for a in n.names:
                    out.setdefault(
                        f"{rel}:{a.asname or a.name}",
                        f"{n.module}.py:{a.name}",
                    )
    return out


def _origin(ref: str, reexports: "dict[str, str]") -> str:
    seen = set()
    while ref in reexports and ref not in seen:
        seen.add(ref)
        ref = reexports[ref]
    return ref


class Fn(NamedTuple):
    """One function: its node, its own calls resolved, and where it is."""

    node: ast.AST
    calls: "dict[str, list[ast.Call]]"  # "<file>:<name>" -> its call sites
    parents: "dict[ast.AST, ast.AST]"
    text: str


def _functions() -> "dict[str, Fn]":
    """``"<file>:<qualname>"`` -> :class:`Fn`, each call resolved to
    ``"<file>:<name>"`` where the callee is defined."""
    reexports = _reexports()
    out: "dict[str, Fn]" = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel.startswith(("examples/", "templates/")):
            continue
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        resolve = _resolver(tree, rel)
        parents = {
            c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)
        }

        def visit(node: ast.AST, stack: "list[str]") -> None:
            for ch in ast.iter_child_nodes(node):
                if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    q = [*stack, ch.name]
                    calls: "dict[str, list[ast.Call]]" = {}
                    for n in _own_nodes(ch):
                        if isinstance(n, ast.Call) and (r := resolve(n)):
                            calls.setdefault(_origin(r, reexports), []).append(
                                n
                            )
                    out[f"{rel}:{'.'.join(q)}"] = Fn(ch, calls, parents, text)
                    visit(ch, q)
                else:
                    visit(ch, stack)

        visit(tree, [])
    return out


def _name(call: ast.Call) -> str:
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")


def _src(fn: Fn, node: "ast.AST | None") -> str:
    return (ast.get_source_segment(fn.text, node) or "") if node else ""


def target(fn: Fn, call: ast.Call) -> str:
    """The source of the path *call* writes: ``p.write_bytes(...)``'s
    receiver, ``shutil.copy2(src, dst)``'s destination, else the first
    argument (``write_text(path, ...)``, ``_write(path, ...)``)."""
    name = _name(call)
    if name in ("write_bytes",) or (
        name == "write_text"
        and isinstance(call.func, ast.Attribute)
        and not (
            isinstance(call.func.value, ast.Name)
            and call.func.value.id == "_textio"
        )
    ):
        return _src(fn, call.func.value)
    if name in ("copy", "copy2", "copytree"):
        return _src(fn, call.args[1]) if len(call.args) > 1 else ""
    return _src(fn, call.args[0]) if call.args else ""


def _asks(fn: Fn, node: ast.AST, path: "str | None") -> bool:
    """*node* calls the one write guard -- about *path*, when given."""
    return any(
        isinstance(n, ast.Call)
        and _name(n) == "may_write_module_file"
        and (path is None or (n.args and _src(fn, n.args[-1]) == path))
        for n in ast.walk(node)
    )


def _creates(fn: Fn, test: ast.AST, path: "str | None") -> bool:
    """``if not <path>.exists()`` / ``.is_file()``: the write creates."""
    return (
        path is not None
        and isinstance(test, ast.UnaryOp)
        and isinstance(test.op, ast.Not)
        and isinstance(test.operand, ast.Call)
        and _name(test.operand) in ("exists", "is_file")
        and isinstance(test.operand.func, ast.Attribute)
        and _src(fn, test.operand.func.value) == path
    )


def _exits(stmts: "list[ast.stmt]") -> bool:
    return bool(stmts) and isinstance(
        stmts[-1], (ast.Return, ast.Continue, ast.Raise)
    )


def lexically_guarded(
    call: ast.AST, fn: Fn, path: "str | None" = None
) -> bool:
    """*call* sits inside the guard, by the source alone.

    Within a ``with ...holding(...)``; in a branch of an ``if`` whose test
    asks `may_write_module_file`; after an ``if`` asking it that leaves the
    block; in a lambda handed to ``held_writes``; or, creating, under
    ``if not <path>.exists()``. With *path* (a direct write), the guard
    must be about that path: `may_write_module_file`'s path argument, or
    an entry of the ``holding`` / ``held_writes`` list, spells it."""

    def lists(n: ast.AST) -> bool:
        return path is None or any(
            _src(fn, e) == path
            for a in n.args
            if isinstance(a, ast.List)
            for e in a.elts
        )

    child, node = call, fn.parents.get(call)
    while node is not None and child is not fn.node:
        if isinstance(node, (ast.With, ast.AsyncWith)) and any(
            isinstance(i.context_expr, ast.Call)
            and _name(i.context_expr) == "holding"
            and lists(i.context_expr)
            for i in node.items
        ):
            return True
        if isinstance(node, (ast.If, ast.IfExp)) and child is not node.test:
            if _asks(fn, node.test, path):
                return True
            if child in getattr(node, "body", []) and _creates(
                fn, node.test, path
            ):
                return True
        if (
            isinstance(node, ast.Lambda)
            and isinstance(fn.parents.get(node), ast.Call)
            and _name(fn.parents[node]) == "held_writes"
            and lists(fn.parents[node])
        ):
            return True
        for field in ("body", "orelse", "finalbody"):
            stmts = getattr(node, field, None)
            if isinstance(stmts, list) and child in stmts:
                if any(
                    isinstance(prev, ast.If)
                    and _asks(fn, prev.test, path)
                    and _exits(prev.body)
                    for prev in stmts[: stmts.index(child)]
                ):
                    return True
        child, node = node, fn.parents.get(node)
    return False


def _line(fn: Fn, key: str, call: ast.AST) -> str:
    return (
        f"{key.split(':')[0]}:{call.lineno}: "
        + (ast.get_source_segment(fn.text, call) or "").split("\n")[0][:70]
    )


def _writers() -> "set[str]":
    """Each function whose OWN body (not a nested def's) calls a writer."""
    found = set()
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel.startswith(("examples/", "templates/")):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))

        def visit(node: ast.AST, stack: "list[str]") -> None:
            for ch in ast.iter_child_nodes(node):
                if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    visit(ch, [*stack, ch.name])
                    continue
                if isinstance(ch, ast.Call) and stack:
                    f = ch.func
                    name = (
                        f.attr
                        if isinstance(f, ast.Attribute)
                        else getattr(f, "id", "")
                    )
                    if name in WRITE_CALLS:
                        found.add(f"{rel}:{'.'.join(stack)}")
                visit(ch, stack)

        visit(tree, [])
    return found


def test_every_writer_has_a_row():
    assert _writers() == set(WRITERS)


def test_a_guarded_row_guards_every_write():
    """Per call, not per function: each writer call in a ``guarded`` row's
    own body is :func:`lexically_guarded`; one that is not is named by line."""
    funcs = _functions()
    bad = []
    for k, why in WRITERS.items():
        if not why.startswith("guarded"):
            continue
        fn = funcs[k]
        bad += [
            _line(fn, k, n)
            for n in _own_nodes(fn.node)
            if isinstance(n, ast.Call)
            and _name(n) in WRITE_CALLS
            and not lexically_guarded(n, fn, target(fn, n))
        ]
    assert not bad, bad


#: Callers outside the project tree, or writing a file they just
#: created -- not a caller the guard need cover. Each with its reason.
UNGUARDED_CALLERS = {
    "_status.py:run": "status's scratch copy",
    "_capsule.py:materialize": "apply's replay tree",
    "_composer.py:materialize": "apply's replay tree",
    "_handle.py:materialize": "apply's replay tree",
    "_new.py:_write_project_wiring": "`jm new`'s own root CMakeLists, just"
    " written into a new directory",
}


def _callers(funcs: "dict[str, Fn]", key: str) -> "set[str]":
    file, qual = key.rsplit(":", 1)
    target = f"{file}:{qual.rsplit('.', 1)[-1]}"
    return {f for f, fn in funcs.items() if f != key and target in fn.calls}


def _cleared(
    funcs, caller: str, key: str, seen: "frozenset[str]"
) -> "list[str]":
    """The call sites in *caller* that reach *key* outside the guard.

    Every call is :func:`lexically_guarded`, or *caller* itself is reached
    only inside the guard: a ``caller:`` row (checked from its own row), a
    nested function handed to ``held_writes`` by name, or a function every
    one of whose own callers reaches it inside the guard."""
    fn = funcs[caller]
    file, qual = key.rsplit(":", 1)
    target = f"{file}:{qual.rsplit('.', 1)[-1]}"
    loose = [
        n for n in fn.calls.get(target, []) if not lexically_guarded(n, fn)
    ]
    if not loose or WRITERS.get(caller, "").startswith("caller:"):
        return []
    cfile, cqual = caller.rsplit(":", 1)
    if "." in cqual:
        parent = funcs[f"{cfile}:{cqual.rsplit('.', 1)[0]}"]
        name = cqual.rsplit(".", 1)[1]
        if any(
            isinstance(n, ast.Call)
            and _name(n) == "held_writes"
            and any(isinstance(a, ast.Name) and a.id == name for a in n.args)
            for n in _own_nodes(parent.node)
        ):
            return []
    if caller not in WRITERS and caller not in seen:
        up = _callers(funcs, caller) - set(UNGUARDED_CALLERS)
        if up and not any(
            _cleared(funcs, c, caller, seen | {caller}) for c in up
        ):
            return []
    return [_line(fn, caller, n) for n in loose]


def test_a_caller_row_names_every_caller_and_each_guards_it():
    """Both ways: the row names exactly the functions that call the writer
    (derived, so a new caller fails here), and each call site is inside the
    guard (:func:`_cleared`), named by line when it is not."""
    funcs = _functions()
    bad = []
    for k, why in WRITERS.items():
        if not why.startswith("caller:"):
            continue
        named = set(why[len("caller:") :].split("|"))
        actual = _callers(funcs, k) - set(UNGUARDED_CALLERS)
        if named != actual:
            bad.append(
                f"{k}: row names {sorted(named)}, callers are {sorted(actual)}"
            )
        for c in sorted(named & actual):
            bad += [f"{loc} calls {k} outside the guard"
                    for loc in _cleared(funcs, c, k, frozenset())]  # fmt: skip
    assert not bad, bad
