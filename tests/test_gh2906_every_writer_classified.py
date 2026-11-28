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
      ``guarded`` row's function asks the guard itself; a ``caller:`` row
      names callers that each call it inside the guard, or are themselves
      ``caller:`` rows.
"""

from __future__ import annotations

import ast
from pathlib import Path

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

#: Spellings of "asked the one write guard".
GUARD = ("may_write_module_file", "holding(", "held_writes(", "write_held(")

_CORE = "sacred: the author's _core.h/_core.c, where jm adds the declaration or definition a member needs (#2906 ruling: held against re-render, not against these additive splices)"
_NEW = "creates: writes only a file that does not exist yet, which is nobody's"
_SCRATCH = "scratch: writes into apply's replay tree or status's copy, never the project"
_MANIFEST = "manifest: the manifest (just-makeit.toml and its fragments), which the command exists to edit"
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
    "_apply.py:holding": "guarded",
    "_apply.py:reconcile_backend_makefile": (
        "caller:_apply.py:_apply_manifest._switch_backend"
    ),
    "_bench.py:_save_snapshot": _NEW + " (a dated benchmark snapshot)",
    "_bind.py:run": "no manifest: `jm bind` refuses a component the manifest"
    " declares (gh-2072), so there is no status_allow to read",
    "_build.py:run_generated_pytest": "not-a-write: `os.environ.copy()`",
    "_builtins.py:withdraw_overridden_builtin": _CORE,
    "_capsule.py:materialize": _SCRATCH,
    "_ci.py:run": "guarded",
    "_composer.py:materialize": _SCRATCH,
    "_config.py:_set_table_key": _MANIFEST,
    "_config.py:_write_doc": _MANIFEST,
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
    "_init.py:run": "guarded; otherwise " + _NEW,
    "_init.py:settle_aggregate_order": "guarded",
    "_invariants.py:write": (
        "caller:_apply.py:_apply_manifest|_invariants.py:sync"
    ),
    "_libwiring.py:splice_cmake_component": (
        "caller:_init.py:run|_object.py:run|_object.py:_regenerate_module_now"
        "|_remove.py:_rewire_dependents"
    ),
    "_linkcheck.py:write": "caller:_apply.py:_apply_manifest"
    "|_linkcheck.py:write_held|_regenerate.py:run",
    "_method.py:_append_to_core_c": _CORE,
    "_method.py:_splice_varargs_source": "caller:_method.py:run",
    "_method.py:_write_varargs_core_c": _NEW + " (the varargs body's .c)",
    "_method.py:run": "guarded",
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
    "_object.py:run": "guarded; otherwise " + _NEW + " or " + _CORE,
    "_perf.py:_patch_core_h": _CORE,
    "_perf.py:run": _NEW + " (jm_perf.h / jm_simd.h)",
    "_projversion.py:sync": "guarded",
    "_pythons.py:sync_ci": "caller:_apply.py:_apply_manifest",
    "_regenerate.py:run": _CORE + "; and the held files it puts back",
    "_remove.py:_rewire_dependents": "caller:_remove.py:_remove_object",
    "_remove.py:_strip_cmake_object": "guarded",
    "_remove.py:_strip_decl_from_header": _CORE,
    "_remove.py:_strip_pkg_init": "caller:_remove.py:_remove_object_files",
    "_remove.py:_strip_umbrella": "guarded",
    "_split_objects.py:run": _MANIFEST
    + "; its reorder is settle_aggregate_order",
    "_status.py:run": _SCRATCH,
    "_undo.py:rollback": "undo: puts back the tree it recorded",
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


def _functions() -> "dict[str, tuple[str, set[str]]]":
    """``"<file>:<qualname>"`` -> (its source, the functions it calls, as
    ``"<file>:<name>"`` where each is defined)."""
    reexports = _reexports()
    out: "dict[str, tuple[str, set[str]]]" = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel.startswith(("examples/", "templates/")):
            continue
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        resolve = _resolver(tree, rel)

        def visit(node: ast.AST, stack: "list[str]") -> None:
            for ch in ast.iter_child_nodes(node):
                if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    q = [*stack, ch.name]
                    src = ast.get_source_segment(text, ch) or ""
                    calls = {
                        _origin(r, reexports)
                        for n in _own_nodes(ch)
                        if isinstance(n, ast.Call) and (r := resolve(n))
                    }
                    out[f"{rel}:{'.'.join(q)}"] = (src, calls)
                    visit(ch, q)
                else:
                    visit(ch, stack)

        visit(tree, [])
    return out


def _writers(funcs: "dict[str, tuple[str, set[str]]]") -> "set[str]":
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
    funcs = _functions()
    assert _writers(funcs) == set(WRITERS)


def test_a_guarded_row_asks_the_guard():
    funcs = _functions()
    bad = [
        k
        for k, why in WRITERS.items()
        if why.startswith("guarded")
        and not any(g in funcs[k][0] for g in GUARD)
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


def _callers(funcs: "dict[str, tuple[str, set[str]]]", key: str) -> "set[str]":
    file, qual = key.rsplit(":", 1)
    target = f"{file}:{qual.rsplit('.', 1)[-1]}"
    return {
        f for f, (_s, calls) in funcs.items() if f != key and target in calls
    }


def _guarded(funcs, key: str, seen: "frozenset[str]" = frozenset()) -> bool:
    """*key* asks the guard itself; or is a nested def of one that does
    (it is handed to `held_writes`); or every one of its callers is
    guarded, or is an :data:`UNGUARDED_CALLERS` entry."""
    if key in seen:
        return False
    src = funcs[key][0]
    if any(g in src for g in GUARD):
        return True
    file, qual = key.rsplit(":", 1)
    if "." in qual and _guarded(
        funcs, f"{file}:{qual.rsplit('.', 1)[0]}", seen | {key}
    ):
        return True
    callers = _callers(funcs, key) - set(UNGUARDED_CALLERS)
    return bool(callers) and all(
        _guarded(funcs, c, seen | {key}) for c in callers
    )


def test_a_caller_row_names_every_caller_and_each_guards_it():
    """Both ways: the row names exactly the functions that call the writer
    (derived, so a new caller fails here), and each is guarded
    (:func:`_guarded`)."""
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
        bad += [
            f"{c} calls {k} outside the guard"
            for c in named & actual
            if not _guarded(funcs, c)
        ]
    assert not bad, bad
