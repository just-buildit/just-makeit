"""
_remove.py — `just-makeit remove` command.

The explicit, destructive counterpart to the additive commands. Removes a
scaffolded object, module, method, property, or function: deletes the
generated files, strips the CMakeLists / umbrella-header / package
`__init__.py` wiring, and drops the entry from `just-makeit.toml`.

Kept separate from `apply` so deletion is always a deliberate act, never an
inferred side effect of a reconcile. Prompts for confirmation unless
`--force` is given.
"""

from __future__ import annotations

import copy
import os

from . import _textio

import re
import shutil
import sys
from pathlib import Path

from . import _config as C
from . import _csym as CSYM
from . import _fncontract
from ._extrahook import KEPT_SUFFIXES as _HOOK_SUFFIXES
from . import _glue
from . import _incpath as INC
from . import _includes as INCS
from . import _record
from ._init import _to_title, settle_umbrella
from . import _keys as K
from ._object import _regenerate_module
from ._report import Refusal
from ._keys import truthy
from ._builtins import absorbable_members
from . import _links as LK
from . import _upgrade


_STUB_MARKER = "/* TODO: implement"
_CORE_C_STUB_MARKER = "/* <<IMPLEMENT:"


def _is_implemented(path: Path) -> bool:
    """Return True if path exists and its TODO stub placeholder has been replaced.

    The inline ``step()`` function in a freshly scaffolded ``_core.h``
    contains either ``/* TODO: implement */`` (stateless objects) or
    ``/* TODO: implement using state variables */`` (stateful objects).
    Both share the prefix ``/* TODO: implement``.  Once the user writes their
    algorithm that prefix disappears, making its absence a reliable signal
    that the file holds hand-written code that ``jm remove`` would
    permanently destroy.
    """
    return path.exists() and _STUB_MARKER not in path.read_text(
        encoding="utf-8"
    )


def _core_c_is_implemented(
    path: Path, is_no_state: bool, has_methods: bool
) -> bool:
    """Return True if a ``no_step`` object's ``_core.c`` likely holds user code.

    A freshly scaffolded ``_core.c`` for a ``no_step`` object contains
    ``/* <<IMPLEMENT: ... >> */`` placeholders in:

    - Lifecycle stubs (``create``/``destroy``/``reset``) for ``no_state``
      objects — the struct and its lifecycle are left for the user to fill in.
    - Method bodies added via ``jm method`` — each method stub carries an
      ``/* <<IMPLEMENT: name >> */`` comment.

    Once the user replaces every placeholder, the marker disappears.  Its
    absence is therefore a reliable signal that the file contains hand-written
    code that ``jm remove`` would permanently destroy.

    The exception is a ``no_step + has_state + no methods`` object: its
    generated ``_core.c`` never contains the marker even on a fresh scaffold
    (the lifecycle is fully emitted from the TOML state variables), so the
    heuristic cannot distinguish "untouched" from "modified".  In that case
    the function returns ``False`` to avoid spurious warnings.

    Parameters
    ----------
    path : Path
        Absolute path to ``{obj}_core.c``.
    is_no_state : bool
        True when the object was scaffolded with ``--no-state``.
    has_methods : bool
        True when the TOML lists at least one named extra method.
    """
    if not path.exists():
        return False
    # For has_state + no methods: the generated file never contains the
    # <<IMPLEMENT marker, so we cannot tell fresh from modified.  Skip.
    if not is_no_state and not has_methods:
        return False
    return _CORE_C_STUB_MARKER not in path.read_text(encoding="utf-8")


def _confirm(prompt: str, force: bool) -> bool:
    """Ask the user to confirm a destructive action; --force skips the prompt."""
    if force:
        return True
    try:
        answer = input(f"{prompt} [y/N] ").strip().lower()
    except EOFError:
        answer = ""
    return answer in ("y", "yes")


def _rm_tree_keeping_hooks(path: Path) -> "list[Path]":
    """Delete *path* recursively, preserving hand-written hooks.

    Returns the hooks kept (empty when the tree is gone entirely). A directory
    that still holds one is kept too — it has to be, since the file lives in
    it.
    """
    kept: list[Path] = []
    for child in sorted(path.iterdir()):
        # gh-2947: asked first, so a linked directory found in here is never
        # gone into -- what it holds is not this component's to delete.
        if child.is_symlink() or child.name.endswith(_HOOK_SUFFIXES):
            kept += _behind(child)
        elif child.is_dir():
            kept += _rm_tree_keeping_hooks(child)
        else:
            child.unlink()
    # gh-2947: a component directory that is itself a link is emptied
    # through it, and stays: `rmtree` removes nothing for a link.
    if not kept:
        shutil.rmtree(path, ignore_errors=True)
    return kept


def _behind(path: Path) -> "list[Path]":
    """*path*, and every file behind it when it is a linked directory: what
    keeping it keeps (gh-2947)."""
    if not (path.is_symlink() and path.is_dir()):
        return [path]
    return [path] + sorted(
        base / name
        for base, _dirs, names in LK.walk(
            path, why=LK.writes("the files behind a link remove keeps")
        )
        for name in names
        if (base / name).is_file()
    )


def _why_kept(path: Path) -> str:
    """Why `_rm` leaves *path* where it is, as it prints it."""
    if path.is_symlink():
        return "a symlink; jm never deletes one"
    link = LK.linked_on(path)
    if link is not None:
        return f"behind the symlink {link}; jm never deletes through a link"
    return "hand-written; jm never deletes one"


def _rm(path: Path, *, rebuild: bool = False) -> None:
    """Delete a file or directory tree if it exists, logging what was removed.

    **A hand-written hook is never deleted** (gh-1216). ``*_extra.c``,
    ``*_prologue.c`` and ``*_extra.cmake`` (gh-1351) are the files jm documents as "jm never creates or
    modifies" — the escape hatch for a hand-written CPython type or a property
    ``value_fn`` returning ``PyObject *`` (gh-543), i.e. exactly the code that
    cannot be reproduced from the manifest. Removing the component directory
    took them with it, so ``jm regenerate`` — the one operation they exist to
    survive — destroyed them silently.

    jm does not own those files, so it has no basis for deleting them. A
    directory holding one is emptied of everything jm did write and then kept,
    rather than removed. On ``regenerate`` the directory is rebuilt around the
    survivor immediately; on ``remove`` it is left behind holding only the
    author's file, which is the safe direction — an orphan is recoverable and
    a deletion is not.
    """
    # gh-2947: a removal deletes nothing that is, or is reached through, a
    # link. A rebuild writes the files again, so it goes through one: the
    # write hook refuses where that would leave the project.
    if not rebuild and LK.linked_on(path) is not None:
        if path.is_symlink() or path.exists():
            files = _behind(path) if path.is_symlink() else [path]
            if path.is_dir() and not path.is_symlink():
                files = sorted(
                    p
                    for p in LK.rglob(
                        path, "*", why=LK.writes("the files remove deletes")
                    )
                    if p.is_file()
                )
            for k in files:
                print(f"  keep    {k}  ({_why_kept(k)})")
        return
    if path.is_dir():
        kept = _rm_tree_keeping_hooks(path)
        if kept or path.is_symlink():
            print(f"  remove  {path}/  (contents; jm-generated files only)")
            for k in kept:
                print(f"  keep    {k}  ({_why_kept(k)})")
            if path.is_symlink():
                print(f"  keep    {path}  ({_why_kept(path)})")
        else:
            print(f"  remove  {path}/")
    elif path.is_symlink() or path.exists():
        # A rebuild's own links are set aside before it gets here.
        if path.is_symlink() or path.name.endswith(_HOOK_SUFFIXES):
            print(f"  keep    {path}  ({_why_kept(path)})")
            return
        path.unlink()
        print(f"  remove  {path}")


def _header_dir_paths(root: Path, cfg: dict, name: str) -> "list[Path]":
    """What removing *name* deletes of its header directory.

    The directory whole, as jm always has -- unless another component's
    directory lies below it, which the nested layout allows (gh-2427): an
    object of ``[module.radio] package = "front"`` has ``front/fir/``, and
    an object of a module packaged ``front/fir`` has ``front/fir/tap/``; a
    standalone ``rx`` sits above every member of ``[module."rx.ss"]``. Then
    only *name*'s own part goes: each file directly in the directory, and
    each subdirectory that neither is nor holds another component's. The
    same unit :func:`_incpath.relocations` moves -- files, never a directory
    that holds someone else's.
    """
    return _own_part(
        INC.path(root, INC.core_dir(name, cfg)),
        [
            INC.path(root, INC.core_dir(n, cfg))
            for n in INC.native_names(cfg)
            if n != name
        ],
    )


def _src_dir_paths(root: Path, cfg: dict, name: str) -> "list[Path]":
    """What removing *name* deletes of its source directory: the same unit
    as :func:`_header_dir_paths` (gh-2459) -- the directory whole, unless
    the nested layout puts another component's source directory below it
    (a standalone ``rx`` above every member of ``[module."rx.ss"]``)."""
    return _own_part(
        INC.src_path(root, name, cfg),
        [
            INC.src_path(root, n, cfg)
            for n in INC.native_names(cfg)
            if n != name
        ],
    )


def _own_part(d: Path, others: "list[Path]") -> "list[Path]":
    """*d* whole, or -- when one of *others* lies below it -- each file
    directly in it and each subdirectory that neither is nor holds one."""
    if not d.is_dir() or not any(d in o.parents for o in others):
        return [d]
    return [
        child
        for child in sorted(d.iterdir())
        if not any(child == o or child in o.parents for o in others)
    ]


def _object_paths(
    root: Path,
    cfg: dict,
    pkg: str,
    obj: str,
    module: str | None,
    removing: bool = False,
) -> list[Path]:
    """Return every generated path that belongs to object *obj*.

    gh-2141: the collocated object -- the one named for its module's cname
    (:func:`_config.collocated_object`) -- shares the module's own native
    directories: ``native/src/<cname>/`` holds the module's CMakeLists and
    aggregator, and ``<cname>_core.h`` / ``<cname>_core.c`` are the
    module's core as much as the object's. None of that is the object's to
    take, so neither directory is listed: the core stays where it is, for
    the module to build, and its declarations are the author's to delete
    (sacred, never spliced; the caller says so). Its binding fragment goes
    through ``binding_sources`` like any member's. The C test and bench are
    the module core's too while the module has functions (gh-1479's keep,
    from the other side), and go with the object otherwise. The link table
    (gh-1361) is the object's alone -- a functions-only module has none --
    so it always goes.

    The shared directories are kept out for every caller. `jm regenerate`
    (and `jm add --force`, `jm remove state`, which go through it) lists
    these paths to delete and rebuild, and it deleted the module's whole
    ``native/src/<cname>/`` too: a module function's ``<fn>.c`` and the
    author's own C in the core were gone, on exit 0 (gh-2843). It rebuilds
    the collocated object's share of the core itself
    (`_object.carry_module_core`). *removing* is `jm remove object`: only
    a removal keeps the C test and bench for the module's functions.
    """
    from . import _invariants

    shared = module is not None and C.collocated_object(cfg, module) == obj
    harness = not (
        removing and shared and module and C.module_functions(cfg, module)
    )
    paths = [
        # Its header directory, wherever the layout puts it (gh-2427), and
        # never another component's below it.
        *([] if shared else _header_dir_paths(root, cfg, obj)),
        # ...and its source directory, by the same rule (gh-2459).
        *([] if shared else _src_dir_paths(root, cfg, obj)),
        # The C test, the gh-1361 link table and the C bench, where the
        # project's layout puts them (gh-2423).
        *(
            INC.native_path(root, kind, obj, cfg)
            for kind in INC.NATIVE_FILES
            if harness or kind == "symbols"
        ),
        # gh-1978: jm's element contract (gh-1404). Left behind, it imported
        # the removed class, and the project's Python tests failed to
        # collect on a tree `status --check` called clean.
        _invariants.file_for(root, cfg, obj, module or ""),
        C.python_bench_file(root, cfg, obj, module or ""),
    ]
    if module:
        # gh-523: the module's Python artifacts may live in a `package`
        # override rather than a directory named after the module.
        sub = root / "src" / pkg / C.module_package_resolved(cfg, module)
        paths += [
            sub / C.PY_TESTS_DIR / f"test_{obj}.py",
        ]
    else:
        paths += [
            root / "src" / pkg / f"{obj}.pyi",
            root / "src" / pkg / C.PY_TESTS_DIR / f"test_{obj}.py",
        ]
    return paths


def _strip_cmake_object(root: Path, obj: str, cfg: dict) -> None:
    """Drop the add_subdirectory + target_sources lines for *obj* from the top
    CMakeLists.txt.

    *cfg* is the manifest still holding *obj*: under ``nested`` its line
    names its module's path, which a manifest it was already dropped from
    cannot say (gh-2459)."""
    cmake = root / "CMakeLists.txt"
    if not cmake.exists():
        return
    lines = cmake.read_text(encoding="utf-8").splitlines(keepends=True)
    kept = [
        ln
        for ln in lines
        if ln.strip() != INC.subdir_line(obj, cfg).rstrip("\n")
        and f"$<TARGET_OBJECTS:{obj}_core>" not in ln
    ]
    if len(kept) != len(lines):
        # gh-2906: a root CMakeLists `status_allow` names is the author's.
        if not C.may_write_module_file(cfg, None, root, cmake):
            from ._object import kept as _keep

            _keep(cmake)
            return
        _textio.write_text(cmake, "".join(kept))
        print(f"  update  {cmake}")


def _strip_cmake_module(root: Path, module: str, cfg: dict) -> None:
    """Drop the module's add_subdirectory + target_sources lines from the top
    CMakeLists.txt.

    Identical to :func:`_strip_cmake_object` since gh-981 gave a module's own
    OBJECT library the same combined-library wiring a component has always
    had. Left as a separate name because the two call sites remove different
    things and read better saying so; the shared body is what keeps them from
    drifting back apart. Stripping only the ``add_subdirectory`` would leave
    `target_sources(... $<TARGET_OBJECTS:<mod>_core>)` naming a target the
    removal just deleted, which fails at configure time, not at build time.
    """
    _strip_cmake_object(root, module, cfg)


def _strip_umbrella(root: Path, cfg: dict, pkg: str, obj: str) -> None:
    """Drop the object's #include line from the umbrella header."""
    umbrella = INC.path(root, f"{pkg}.h")
    if not umbrella.exists():
        return
    include = f'#include "{INC.core_include(obj, cfg)}"\n'
    text = umbrella.read_text(encoding="utf-8")
    # `_init.insert_umbrella_include` writes the line AND a blank one after
    # it; take both back, or the blank one is left over and the next `apply`
    # rewrites the umbrella (gh-1443 Gate A).
    if include + "\n" in text:
        include += "\n"
    if include in text:
        # gh-2906: an umbrella `status_allow` names is the author's.
        if not C.may_write_module_file(cfg, None, root, umbrella):
            from ._object import kept

            kept(umbrella)
            return
        _textio.write_text(umbrella, text.replace(include, "", 1))
        print(f"  update  {umbrella}")


def _strip_pkg_init(root: Path, pkg: str, obj: str, Component: str) -> None:
    """Remove a standalone object's import + __all__ entry from the package
    __init__.py (the reverse of _splice_init_py)."""
    init = root / "src" / pkg / "__init__.py"
    if not init.exists():
        return
    from ._object import (
        _PLAIN_ALL_RE,
        _fmt_all,
        _import_re,
        _parse_all_names,
        _parse_import_names,
    )

    orig = init.read_text(encoding="utf-8")
    text = orig
    # The import statement in either form: gh-2514 writes a long one
    # wrapped, and a formatter may have wrapped it. Dropping only its first
    # line would orphan the rest.
    m = _import_re(obj).search(text)
    if m and Component in _parse_import_names(m.group(0)):
        end = m.end() + (1 if text.startswith("\n", m.end()) else 0)
        text = text[: m.start()] + text[end:]
    # Drop the name from __all__ = [...]: jm's own shape is re-emitted, so a
    # wrapped one stays well formed; any other has the token cut, handling
    # both quote styles.
    am = _PLAIN_ALL_RE.search(text)
    if am:
        kept = [n for n in _parse_all_names(am.group(1)) if n != Component]
        text = text[: am.start()] + _fmt_all(kept) + text[am.end() :]
    for token in (f'"{Component}"', f"'{Component}'"):
        text = (
            text.replace(f"[{token}, ", "[")
            .replace(f", {token}]", "]")
            .replace(f"[{token}]", "[]")
        )
    if text != orig:
        _textio.write_text(init, text)
        print(f"  update  {init}")


def _prune_native_dirs(root: Path, cfg: dict, name: str) -> None:
    """Remove *name*'s mirrored native directories once they are empty.

    gh-2423: in the mirrored layout a component's C test and bench sit in a
    directory of their own; with them gone, an empty one is clutter jm
    made. One still holding anything -- the author's own test beside jm's
    -- stays, and a tree's root (the flat layout's directory) is never one.

    gh-2427: in the nested layout that directory, and the header's, sit
    below the module's path; each ancestor left empty goes too, up to the
    tree's root.
    """
    dirs = [
        (root / INC.native_dir(tree, name, cfg), root / tree)
        for tree in INC.HARNESS
    ]
    dirs.append(
        (INC.path(root, INC.core_dir(name, cfg)), INC.header_root(root, cfg))
    )
    # gh-2459: and its source directory, below its module's path.
    dirs.append((INC.src_path(root, name, cfg), INC.src_root(root)))
    for d, top in dirs:
        while d != top and top in d.parents:
            # Already gone (`_rm` took the header directory whole): its
            # parent may still be left empty.
            if d.exists():
                if (
                    LK.linked_on(d) is not None
                    or not d.is_dir()
                    or any(d.iterdir())
                ):
                    break
                d.rmdir()
                print(f"  remove  {d}/")
            d = d.parent


def _remove_object_files(
    root: Path, cfg: dict, pkg: str, obj: str, module: str | None
) -> None:
    """Delete every generated file/dir for *obj* and strip its build wiring."""
    for path in _object_paths(root, cfg, pkg, obj, module, removing=True):
        _rm(path)
    _prune_native_dirs(root, cfg, obj)
    _strip_cmake_object(root, obj, cfg)
    _strip_umbrella(root, cfg, pkg, obj)
    if module is None:
        # gh-2906: through the one write guard, as `apply` merges it.
        from ._apply import holding

        with holding(cfg, root, [root / "src" / pkg / "__init__.py"]):
            _strip_pkg_init(root, pkg, obj, _to_title(obj))


def _warn_if_implemented(core_h: Path) -> bool:
    """Print a stderr warning when *core_h* has hand-written code; return True
    if implemented."""
    if _is_implemented(core_h):
        print(
            f"  warning: {core_h} contains hand-written code"
            " that will be permanently deleted (no recovery without git).",
            file=sys.stderr,
        )
        return True
    return False


def _core_c_warn_if_implemented(
    core_c: Path, is_no_state: bool, has_methods: bool
) -> bool:
    """Print a stderr warning when a ``no_step`` *core_c* has user code; return
    True if implemented."""
    if _core_c_is_implemented(core_c, is_no_state, has_methods):
        print(
            f"  warning: {core_c} contains hand-written code"
            " that will be permanently deleted (no recovery without git).",
            file=sys.stderr,
        )
        return True
    return False


def _remove_object(root: Path, cfg: dict, obj: str, force: bool) -> None:
    pkg = C.project_name(cfg)
    if obj not in C.components(cfg):
        print(f"error: object '{obj}' not found.", file=sys.stderr)
        sys.exit(1)
    _refuse_what_an_app_names(cfg, f"object '{obj}'", objects={obj})
    _refuse_what_reads_its_records(cfg, f"object '{obj}'", [obj])
    # gh-2681: a view another object owns that this object's core constructs
    # (`create_core`) would be left calling a function nothing defines, in a
    # manifest `apply` then refuses. The route is the view's own edit.
    _built = [
        f"{v['class_name']} (a view of '{p}')"
        for p in C.components(cfg)
        if p != obj
        for v in C.views(cfg, p)
        if C.view_create_core(cfg, p, v) == obj
    ]
    if _built:
        print(
            f"error: object '{obj}' is the create_core of "
            f"{', '.join(_built)}. Delete those [[<obj>.views]] entries, or "
            "drop or change their `create_core`, first.",
            file=sys.stderr,
        )
        sys.exit(1)
    module = C.component_module(cfg, obj)
    # gh-2141: the object named for its module shares the module's core.
    shared = module is not None and C.collocated_object(cfg, module) == obj
    after = copy.deepcopy(cfg)
    after.pop(obj)
    if module:
        after["module"][module]["objects"] = [
            o for o in C.module_objects(cfg, module) if o != obj
        ]
    _refuse_dangling(
        cfg,
        after,
        f"object '{obj}'",
        frozenset({obj}) if shared else frozenset(),
    )
    _refuse_what_stays_needing(
        root,
        after,
        f"object '{obj}'",
        _object_plan(root, cfg, pkg, obj, module),
    )

    core_h = INC.core_h(root, obj, cfg)
    if shared:
        # gh-2141: its core is the module's and stays (`_object_paths`), so
        # nothing hand-written in it is deleted -- warning that it is would
        # be false, and so would "cannot be recovered".
        implemented, impl_path = False, core_h
    elif C.is_no_step(cfg, obj):
        core_c = INC.src_path(root, obj, cfg) / f"{obj}_core.c"
        implemented = _core_c_warn_if_implemented(
            core_c,
            C.is_no_state(cfg, obj),
            bool(C.methods(cfg, obj)),
        )
        impl_path = core_c
    else:
        implemented = _warn_if_implemented(core_h)
        impl_path = core_h

    where = f" from module '{module}'" if module else ""
    if shared:
        prompt_note = (
            f"\n  note: {impl_path} and its _core.c are module '{module}''s"
            " core and are kept."
        )
    elif implemented:
        prompt_note = "\n  This cannot be recovered without git."
    elif impl_path.exists():
        prompt_note = (
            f"\n  note: {impl_path} may hold your hand-written implementation."
        )
    else:
        prompt_note = ""
    if not _confirm(
        f"Remove object '{obj}'{where} and all its generated files?{prompt_note}",
        force,
    ):
        print("Aborted.")
        return

    print(f"just-makeit: removing object '{obj}'")
    print()
    # gh-2516: the modules registering one of its views elsewhere, read
    # while the manifest still holds them -- each loses a class below.
    hosts = C.view_host_modules(cfg, module) if module else []
    if module:
        # The binding fragments that call into its core: its own and every
        # view's, wherever the view registers (gh-2516). Left behind, a
        # fragment its aggregator no longer includes is dead code that
        # `status` never reports.
        from ._linkcheck import binding_sources

        for frag in binding_sources(root, cfg, obj):
            _rm(frag)
    _remove_object_files(root, cfg, pkg, obj, module)

    # Drop the TOML section and module membership.
    cfg.pop(obj, None)
    if module:
        objs = cfg["module"][module].get("objects", [])
        if obj in objs:
            objs.remove(obj)
        # gh-2459: and off jm's record of the members it placed there.
        C.forget_placed(cfg, module, obj)
    C.save(root, cfg)
    print(f"  update  {root / C.FILENAME}")
    # gh-3133: a module of the same name may still need the line for its
    # functions.
    settle_umbrella(root, cfg, obj)

    # Refresh the module's shared ext.c / CMakeLists / __init__ for the
    # objects that remain.
    if module:
        _regenerate_module(root, cfg, module, pkg)
    for host in hosts:
        _regenerate_module(root, cfg, host, pkg)
    if shared:
        # gh-2906: the root CMakeLists through the one write guard.
        from ._apply import holding

        with holding(cfg, root, [root / "CMakeLists.txt"]):
            _rewire_dependents(root, cfg, pkg, f"{obj}_core")
    print()
    print(f"Done!  Object '{obj}' removed.")
    if shared:
        print(_collocated_note(root, cfg, obj, module))


def _collocated_note(root: Path, cfg: dict, obj: str, module: str) -> str:
    """What `jm remove object` leaves the author to do after removing
    *module*'s collocated object *obj* (gh-2141).

    Its core is the module's (`_object_paths`), so it stays, still holding
    the object's C -- sacred, never spliced. While the module has functions
    its C test and bench stay too (gh-1479's keep), and both still exercise
    the removed object's ``create()`` and ``step()``: deleting those bodies
    from the core without editing the two of them leaves the C test and the
    bench unbuildable, so the note names them.
    """
    rel = INC.core_h(root, obj, cfg).relative_to(root).as_posix()
    note = (
        f"  note: {rel} and its _core.c are module '{module}''s core and"
        f" stay; delete '{obj}''s declarations and bodies from them by hand."
    )
    if C.module_functions(cfg, module):
        kept = ", ".join(
            INC.native_rel(kind, obj, cfg) for kind in ("test", "bench")
        )
        note += (
            f"\n  note: {kept} stay as the module's C test and bench, and"
            f" still call '{obj}''s create() and step(): edit them when you"
            " delete those bodies."
        )
    return note


def _rewire_dependents(root: Path, cfg: dict, pkg: str, core: str) -> None:
    """Wire *core* where `apply` puts it once its collocated object is gone.

    gh-2141. While a module's collocated object stands, the module's block
    under ``# -- Modules`` folds the module core into the combined
    libraries, and a component that ``depends_on`` it finds the line there
    and adds none of its own. With the object removed, `apply` wires that
    core with the first dependent instead -- under its ``add_subdirectory``,
    before its own core -- and the module's block not at all, so the remove
    left a root CMakeLists `status --check` called STALE. The lines are
    taken out and each dependent is re-spliced through the adder's own
    :func:`splice_cmake_component`, in manifest order: the first takes
    them, the rest find them present. No dependent, no change.
    """
    from ._libwiring import (
        dep_core_libs,
        lib_targets,
        splice_cmake_component,
        wiring_line,
    )

    dependents = [
        c
        for c in C.object_order(cfg)
        if core in dep_core_libs(C.depends_on_raw(cfg, c))
    ]
    if not dependents:
        return
    cmake_path = root / "CMakeLists.txt"
    text = cmake_path.read_text(encoding="utf-8")
    for target in lib_targets(text, pkg):
        text = text.replace(wiring_line(target, core), "")
    _textio.write_text(cmake_path, text)
    for c in dependents:
        own = [] if C.is_header_only(cfg, c) else [f"{c}_core"]
        splice_cmake_component(
            root,
            pkg,
            c,
            dep_core_libs(C.depends_on_raw(cfg, c)) + own,
            owner=cfg,
        )


def _prune_parent_packages(
    root: Path, pkg: str, cfg: dict, mp: "C.ModulePaths"
) -> None:
    """Remove empty intermediate package dirs left by a removed nested module.

    Walks the removed module's parent prefixes deepest-first; deletes each dir
    that now holds nothing but its ``__init__.py`` and is not occupied by any
    remaining module (its own dir or an ancestor of it). Stops at the first
    prefix still in use.
    """
    if not mp.parents:
        return
    base = root / "src" / pkg
    # Every directory prefix occupied by a surviving module.
    needed: set[str] = set()
    for other in C.modules(cfg):
        segs = C.module_package_resolved(cfg, other).split("/")
        for d in range(1, len(segs) + 1):
            needed.add("/".join(segs[:d]))
    for depth in range(len(mp.parents), 0, -1):
        prefix = "/".join(mp.parents[:depth])
        if prefix in needed:
            break
        pkg_dir = base.joinpath(*mp.parents[:depth])
        if not pkg_dir.exists():
            continue
        leftovers = [
            p
            for p in pkg_dir.iterdir()
            if p.name not in ("__init__.py", "__pycache__")
        ]
        if leftovers:
            break
        _rm(pkg_dir)


def _remove_module(root: Path, cfg: dict, module: str, force: bool) -> None:
    pkg = C.project_name(cfg)
    if module not in C.modules(cfg):
        print(f"error: module '{module}' not found.", file=sys.stderr)
        sys.exit(1)

    objects = C.module_objects(cfg, module)
    _refuse_what_an_app_names(
        cfg,
        f"module '{module}'",
        objects=set(objects),
        functions={
            (module, f["name"]) for f in C.module_functions(cfg, module)
        },
    )
    _refuse_what_reads_its_records(
        cfg, f"module '{module}'", list(objects), module
    )
    # gh-2516: a view another module's object registers HERE names this
    # module in its parent's manifest table. Removing the module would leave
    # that entry naming nothing, which `apply` refuses; the route is the
    # view's own edit, so refuse before anything is written.
    _guests = [
        f"{v['class_name']} (a view of '{p}')"
        for p, v in C.module_views(cfg, module)
        if p not in objects
    ]
    if _guests:
        print(
            f"error: module '{module}' registers {', '.join(_guests)}. "
            "Delete those [[<obj>.views]] entries, or point their `module` "
            "elsewhere, first.",
            file=sys.stderr,
        )
        sys.exit(1)
    after = copy.deepcopy(cfg)
    for obj in objects:
        after.pop(obj, None)
    after["module"].pop(module)
    _refuse_dangling(cfg, after, f"module '{module}'")
    _refuse_what_stays_needing(
        root,
        after,
        f"module '{module}'",
        [
            *(
                path
                for obj in objects
                for path in _object_plan(root, cfg, pkg, obj, module)
            ),
            *_module_own_paths(root, cfg, pkg, module),
        ],
    )
    # And the modules registering a view of one of its objects: each loses
    # that class once the object is gone.
    hosts = C.view_host_modules(cfg, module)
    detail = f" and its objects ({', '.join(objects)})" if objects else ""

    def _obj_implemented(obj: str) -> bool:
        if C.is_no_step(cfg, obj):
            core_c = INC.src_path(root, obj, cfg) / f"{obj}_core.c"
            return _core_c_warn_if_implemented(
                core_c,
                C.is_no_state(cfg, obj),
                bool(C.methods(cfg, obj)),
            )
        return _warn_if_implemented(INC.core_h(root, obj, cfg))

    any_implemented = any(_obj_implemented(obj) for obj in objects)
    prompt_note = (
        "\n  This cannot be recovered without git." if any_implemented else ""
    )
    if not _confirm(
        f"Remove module '{module}'{detail} and all generated files?{prompt_note}",
        force,
    ):
        print("Aborted.")
        return

    print(f"just-makeit: removing module '{module}'")
    print()

    # Each object owns its own native/inc, native/src, and build wiring.
    from ._linkcheck import binding_sources

    for obj in objects:
        # gh-2516: a view registered in another module has its fragment
        # there, which the module directory's removal does not reach.
        for frag in binding_sources(root, cfg, obj):
            _rm(frag)
        _remove_object_files(root, cfg, pkg, obj, module)
        cfg.pop(obj, None)

    # The module's own files (cname for the flat native dir, pypath for the
    # nested Python subpackage).
    mp = C.module_paths(module)
    for path in _module_own_paths(root, cfg, pkg, module):
        _rm(path)
    _prune_native_dirs(root, cfg, mp.cname)
    _strip_cmake_module(root, mp.cname, cfg)
    # gh-3133: while the manifest still says where the module's header is.
    _strip_umbrella(root, cfg, pkg, mp.cname)

    cfg.get("module", {}).pop(module, None)
    if cfg.get("module") == {}:
        cfg.pop("module", None)
    # Prune now-empty intermediate package dirs left by a nested module (e.g.
    # src/<pkg>/dsp/ after removing dsp.filters) — unless a sibling still needs
    # them. Runs after the cfg pop so the sibling check sees the new state.
    _prune_parent_packages(root, pkg, cfg, mp)
    C.save(root, cfg)
    print(f"  update  {root / C.FILENAME}")
    for host in hosts:
        _regenerate_module(root, cfg, host, pkg)
    print()
    print(f"Done!  Module '{module}' removed.")


def _object_plan(
    root: Path, cfg: dict, pkg: str, obj: str, module: "str | None"
) -> "list[Path]":
    """Every path `jm remove object` deletes for *obj* (gh-2962): the
    binding fragments and the generated tree, from the helpers that delete
    them (:func:`_remove_object` and :func:`_remove_module`)."""
    from ._linkcheck import binding_sources

    return [
        *binding_sources(root, cfg, obj),
        *_object_paths(root, cfg, pkg, obj, module, removing=True),
    ]


def _module_own_paths(
    root: Path, cfg: dict, pkg: str, module: str
) -> "list[Path]":
    """What `jm remove module` deletes of the module itself, besides its
    objects (gh-2962): the one list it deletes from and the refusal reads."""
    mp = C.module_paths(module)
    paths = [
        *_header_dir_paths(root, cfg, mp.cname),
        *_src_dir_paths(root, cfg, mp.cname),
        # A function-bearing module's own C test and bench (gh-1034), as the
        # last function's removal takes them (gh-1479): left behind, they
        # included the header removed above.
        *(
            INC.native_path(root, kind, mp.cname, cfg)
            for kind in INC.NATIVE_FILES
        ),
    ]
    # gh-523: a module that landed inside a *shared* package owns only its own
    # .pyi there -- the package belongs to whoever else lives in it (doppler's
    # `wfm` also holds Synth / Composer). Deleting the directory would take
    # them with it, so only the module's own stub goes.
    out_pkg = C.module_package(cfg, module)
    if out_pkg:
        paths.append(root / "src" / pkg / out_pkg / f"{mp.leaf}.pyi")
    else:
        paths.append(root / "src" / pkg / mp.pypath)
    return paths


def _deleted_files(plan: "list[Path]") -> "set[str]":
    """The name of each file or link *plan* deletes, as :func:`_rm` would:
    every path by its own name. A symlink counts by the link, never
    the file it points to -- that one stays; an include is compared by its own
    name and by where it really is (gh-2962)."""
    gone: "set[str]" = set()

    def add(f: Path) -> None:
        if f.name.endswith(_HOOK_SUFFIXES):
            return  # a hand-written hook is kept (gh-1216)
        gone.add(INCS.norm(f))

    for path in plan:
        if path.is_symlink() or path.is_file():
            add(path)
        elif path.is_dir():
            for here, dirs, files in os.walk(path):
                for name in (*files, *dirs):
                    f = Path(here) / name
                    if f.is_symlink() or f.is_file():
                        add(f)
    return gone


def _refuse_what_stays_needing(
    root: Path, after: dict, what: str, plan: "list[Path]"
) -> None:
    """Refuse a remove while anything that stays still needs a file it
    deletes (gh-2962).

    *plan* is every path the remove deletes and *after* the manifest it
    leaves. Two things are read, and every blocker is listed so the steps
    printed with the refusal leave a tree that removes cleanly:

    - each manifest key that names a file (:data:`_keys.FILE_KEYS`: a
      `header`, a `core_header`, every `*_impl_file`);
    - each ``#include`` in a C file that stays, hand-written ones too,
      found through the one reader, :func:`_includes.scan`, and compared by
      the name it was opened by and by where that really is. A file this
      same command rewrites without it is not one: the umbrella header and
      a module's `_ext.c` aggregator. A dependency's own tagged line is, for
      `remove` does not run `apply`.

    An ``#include MACRO`` cannot be read: it is warned about on stderr, with
    its file and line, and does not refuse. ``--force`` does not override
    this, and nothing is written: it runs first.
    """
    gone = _deleted_files(plan)
    if not gone:
        return

    def hit(f: Path) -> bool:
        return INCS.norm(f) in gone or os.path.realpath(f) in gone

    keyed: "list[str]" = []
    tables = []
    for table, body in after.items():
        if table == "module" and isinstance(body, dict):
            tables += [(f"module.{m}", b) for m, b in body.items()]
        else:
            tables.append((table, body))
    for table, body in tables:
        for where, key, how, value in K.file_refs(table, body):
            cands = (
                [root / value]
                if how == "root"
                else [
                    d / value
                    for d in (
                        *INCS.search_dirs(root, after),
                        INC.header_root(root, after),
                        root,
                    )
                ]
            )
            if any((c.is_file() or c.is_symlink()) and hit(c) for c in cands):
                more = (
                    " (a macro family: drop core_macro and core_args too)"
                    if key == "core_header"
                    else ""
                )
                keyed.append(f"{where}: {key} = '{value}'{more}")
    planned = [INCS.norm(p) for p in plan]

    def kept(f: Path) -> bool:
        """Reached through a link and part of what is removed: remove keeps
        it and names it (gh-2947). A linked file of anything else stays, and
        still needs what it includes."""
        at = INCS.norm(f)
        return LK.linked_on(f) is not None and any(
            at == p or at.startswith(p + os.sep) for p in planned
        )

    files = [
        f
        for f in _upgrade._project_files(
            root,
            lambda p: p.suffix in INCS.C_SUFFIXES,
            why=LK.whole("the files that may still name what is removed"),
        )
        if INCS.norm(f) not in gone and not kept(f)
    ]
    found, unresolved = INCS.scan(root, after, files)
    pkg = C.project_name(after)
    umbrella = INC.path(root, f"{pkg}.h")
    rows: "list[tuple[str, int, str]]" = []
    for inc in found:
        if not hit(inc.target) or inc.file == umbrella:
            continue
        if inc.file.name.endswith("_ext.c"):
            continue  # a binding aggregator: the remove regenerates it
        rel = inc.file.relative_to(root).as_posix()
        rows.append((rel, inc.line, f'#include "{inc.spelled}"'))
    # The last line of a file first, so deleting them in the order printed
    # never moves a line still to be deleted.
    lines = [
        f"{rel}:{ln}: {text}"
        for rel, ln, text in sorted(rows, key=lambda r: (r[0], -r[1]))
    ]
    for f, ln, text in unresolved:
        print(
            f"warning: {f.relative_to(root).as_posix()}:{ln}: `#include "
            f"{text}` cannot be read, so jm cannot tell whether it names a "
            f"file removing {what} deletes (gh-2962).",
            file=sys.stderr,
        )
    if not keyed and not lines:
        return
    steps = []
    if keyed:
        steps.append(
            "delete each key listed under 'manifest' (or the member that "
            "holds it) and run `jm apply`"
        )
    if lines:
        steps.append(
            "delete each line listed under 'C files', in the order printed"
        )
    steps.append("run this remove again")
    raise Refusal(
        f"removing {what} would delete files that something which stays "
        "still names."
        + (
            "\n  manifest:\n    " + "\n    ".join(dict.fromkeys(keyed))
            if keyed
            else ""
        )
        + (
            "\n  C files:\n    " + "\n    ".join(dict.fromkeys(lines))
            if lines
            else ""
        )
        + "\nSteps, in this order: "
        + "; ".join(f"({i}) {t}" for i, t in enumerate(steps, 1))
        + ". --force does not override this; nothing was changed (gh-2962)."
    )


def _refuse_what_an_app_names(
    cfg: dict,
    what: str,
    objects: "set[str] | frozenset[str]" = frozenset(),
    functions: "set[tuple[str, str]] | frozenset[tuple[str, str]]" = (
        frozenset()
    ),
) -> None:
    """Refuse to remove a component that an ``[[app]]`` row names (gh-2075).

    *objects* are the objects the removal takes out, and *functions* the
    ``(module, function)`` pairs. An app is author-facing code, so removing
    its source does not silently delete it -- and leaving its row naming
    nothing left a manifest `status` and `apply` both refused, which no
    command could reconcile. The route is the app's own removal, named per
    app, and the tree is untouched: this runs before anything is written.
    """
    naming = [
        e["name"]
        for e in C.apps(cfg)
        if (
            (e.get("module") or "", e["function"]) in functions
            if e.get("function") is not None
            else e.get("object") in objects
        )
    ]
    if not naming:
        return
    many = len(naming) > 1
    them = "them" if many else "it"
    raise Refusal(
        f"the app{'s' if many else ''} "
        + ", ".join(f"'{n}'" for n in naming)
        + f" {'are' if many else 'is'} built from {what}; removing it would"
        f" leave {them} naming nothing. Remove {them} first: "
        + ", ".join(f"`jm remove app {n}`" for n in naming)
        + "."
    )


def _refuse_what_reads_its_records(
    cfg: dict, what: str, objects: "list[str]", module: str = ""
) -> None:
    """Refuse to remove a struct record another member reads (gh-2889).

    A struct one component declares is in every component's scope
    (`_config.record_scope`), so a ``single`` method, view method or module
    function elsewhere may take its columns from it and state none of its
    own. Removing the declaring *objects* (or *module*, its functions with
    it) would leave each of those a record without columns, which `load`
    refuses -- after the remove had begun. The route is the readers' own
    removal, named per member, and nothing is written: this runs first.
    """
    structs = {
        str(r.get("name") or "")
        for o in objects
        for r in C.records(cfg, o)
        if r.get("fields")
    }
    if not structs:
        return
    routes: "list[str]" = []
    for comp in C.components(cfg):
        if comp in objects:
            continue
        rows = [(m, "") for m in C.methods(cfg, comp)] + [
            (m, str(v.get("class_name") or ""))
            for v in C.views(cfg, comp)
            for m in C.view_methods(v)
        ]
        routes += [
            f"`jm remove method {m['name']} --object {comp}"
            + (f" --view {v}`" if v else "`")
            for m, v in rows
            if not m.get("result_fields") and _record.c_struct(m) in structs
        ]
    for mod in C.modules(cfg):
        if mod == module:
            continue
        routes += [
            f"`jm remove function {f['name']} --module {mod}`"
            for f in C.module_functions(cfg, mod)
            if not f.get("result_fields") and _record.c_struct(f) in structs
        ]
    if routes:
        names = ", ".join(f"'{s}'" for s in sorted(structs))
        raise Refusal(
            f"{what} declares the record {names}, which "
            f"{len(routes)} member(s) elsewhere return and read their "
            "columns from; removing it would leave them none. Remove them "
            f"first: {', '.join(routes)} (gh-2889)."
        )


def _core_stem(item: str) -> str:
    """The component whose OBJECT library *item* names -- ``lo_core`` or
    ``$<TARGET_OBJECTS:lo_core>`` -- or ``""`` for any other link item.

    >>> _core_stem("$<TARGET_OBJECTS:lo_core>"), _core_stem("m")
    ('lo', '')
    """
    name = item.removeprefix("$<TARGET_OBJECTS:").removesuffix(">")
    return name.removesuffix("_core") if name.endswith("_core") else ""


def _references(cfg: dict) -> "list[tuple[str, tuple]]":
    """``(where, what)`` for every manifest key naming something a remove
    can take away (gh-2962). *what* is what :func:`_resolves` asks about.

    The ``[[app]]`` rows, record readers, ``create_core`` and a module's
    guest views are refused by their own checks, which name a command.
    """
    refs: "list[tuple[str, tuple]]" = []

    def deps(where: str, names: list) -> None:
        for name in names:
            refs.append((where, ("core", str(name).removesuffix("_core"))))

    def links(where: str, names: list) -> None:
        for name in names:
            if stem := _core_stem(str(name)):
                refs.append((where, ("core", stem)))

    def classes(where: str, rows: list) -> None:
        for row in rows:
            if isinstance(row, dict) and row.get("object"):
                at = f"{where} `{row.get('name')}`"
                refs.append((at, ("class", str(row["object"]))))

    def releases(where: str, comp: str, view: str, rows: list) -> None:
        for m in rows:
            for name in m.get("releases") or []:
                at = f"{where} `{m.get('name')}` releases"
                refs.append((at, ("method", comp, name, view)))

    for comp in C.components(cfg):
        deps(
            f"[{comp}] depends_on",
            C.every_link_name(C.depends_on_raw(cfg, comp)),
        )
        links(
            f"[{comp}] extra_link_libs",
            C.every_link_name(C.component_link_entries(cfg, comp)),
        )
        classes(f"[[{comp}.init_params]]", cfg[comp].get("init_params") or [])
        releases(f"[[{comp}.methods]]", comp, "", C.methods(cfg, comp))
        for view in C.views(cfg, comp):
            cls = str(view.get("class_name") or "")
            at = f"view '{cls}' of '{comp}'"
            classes(f"{at} init_params", view.get("init_params") or [])
            releases(f"{at} methods", comp, cls, C.view_methods(view))
            for name in view.get("exclude_methods") or []:
                refs.append(
                    (f"{at} exclude_methods", ("method", comp, name, ""))
                )
            for name in view.get("exclude_properties") or []:
                refs.append(
                    (f"{at} exclude_properties", ("property", comp, name))
                )
    for mod in C.modules(cfg):
        where = f"[module.{mod}]"
        # gh-2955: `test_only` rows are read too: the C test links them.
        links(
            f"{where} extra_link_libs",
            C.every_link_name(C.module_link_entries(cfg, mod)),
        )
        # A plain module's `depends_on` is not read (gh-2954).
        if not C.module_kind(cfg, mod):
            continue
        deps(
            f"{where} depends_on",
            C.every_link_name(C.capsule_depends_on(cfg, mod)),
        )
        if backing := C.capsule_backing(cfg, mod):
            refs.append((f"{where} backing", ("component", backing)))
        if not C.is_composer_module(cfg, mod):
            continue
        src = C.composer_source(cfg, mod)
        classes(f"{where} source field", src.get("fields") or [])
        gen = src.get("generates") or {}
        for key, name in (
            ("source object", src.get("object")),
            ("source.generates generator", gen.get("generator")),
        ):
            if name:
                refs.append((f"{where} {key}", ("component", str(name))))
        for name in gen.get("methods") or []:
            at = f"{where} source.generates methods"
            refs.append((at, ("method", str(gen.get("generator")), name, "")))
    for lib in C.project_libraries(cfg):
        links(f"[project.libraries.{lib.name}] cores", list(lib.cores))
    return refs


def _resolves(cfg: dict, what: tuple, kept: "frozenset[str]") -> bool:
    """Whether *what* (:func:`_references`) names something *cfg* declares.
    *kept* are OBJECT libraries a remove leaves built though no table of
    theirs remains (a module's collocated object, gh-2141)."""
    kind, name = what[0], what[1]
    if kind == "core":
        return (
            name in C.components(cfg)
            or name in kept
            or any(
                C.module_paths(m).cname == name
                and bool(C.module_functions(cfg, m))
                for m in C.modules(cfg)
            )
        )
    if kind == "component":
        return name in C.components(cfg)
    if kind == "class":
        try:
            C.resolve_object_ref(cfg, name)
        except ValueError:
            return False
        return True
    if kind == "property":
        return what[2] in {p.get("name") for p in C.properties(cfg, name)}
    _, comp, member, view_class = what
    have = {m.get("name") for m in C.methods(cfg, comp)}
    view = C._find_view(cfg, comp, view_class) if view_class else None
    if view:
        have -= set(view.get("exclude_methods") or [])
        have |= {m.get("name") for m in C.view_methods(view)}
    return member in have


def _spelled(what: tuple) -> str:
    """*what* (:func:`_references`) as a refusal names it."""
    if what[0] in ("method", "property"):
        return f"{what[1]}.{what[2]}"
    return what[1]


def _refuse_dangling(
    cfg: dict,
    after: dict,
    what: str,
    kept: "frozenset[str]" = frozenset(),
) -> None:
    """Refuse a remove that would leave a manifest reference naming nothing
    (gh-2962).

    *after* is *cfg* as the remove would leave it. Each reference *after*
    still makes that resolved in *cfg* and no longer does is named, and
    nothing is written: this runs first. ``--force`` skips the confirmation
    and no refusal, here as for an app (:func:`_refuse_what_an_app_names`).
    """
    broken = [
        f"{where} names '{_spelled(ref)}'"
        for where, ref in _references(after)
        if _resolves(cfg, ref, kept) and not _resolves(after, ref, kept)
    ]
    if broken:
        raise Refusal(
            f"removing {what} would leave these naming nothing: "
            f"{'; '.join(dict.fromkeys(broken))}. Drop each entry from the "
            "manifest and run `jm apply`, or remove what holds it, first "
            "(--force does not override this; gh-2962)."
        )


def _without_member(
    cfg: dict, obj: str, view_class: str, key: str, name: str
) -> dict:
    """*cfg* as removing *obj*'s (or its view's) member *name* from *key*
    would leave it."""
    after = copy.deepcopy(cfg)
    owner = C._find_view(after, obj, view_class) if view_class else after[obj]
    owner[key] = [e for e in owner.get(key, []) if e.get("name") != name]
    return after


def _remove_app(root: Path, cfg: dict, name: str, force: bool) -> None:
    """Remove the ``[[app]]`` row *name* and its files (gh-2074, gh-2075).

    The app's file goes unless the author edited it -- its bytes are not
    what jm renders for the row -- and then it stays, with a note, as
    `remove method` leaves an authored body in ``_core.c``. Its wiring goes
    either way: a C app's lines in the root CMakeLists App block, a console
    app's ``[project.scripts]`` entry.
    """
    from . import _app

    entry = next((e for e in C.apps(cfg) if e["name"] == name), None)
    if entry is None:
        declared = [e["name"] for e in C.apps(cfg)]
        print(
            f"error: app '{name}' not found."
            + (f" Declared: {declared}" if declared else " None declared."),
            file=sys.stderr,
        )
        sys.exit(1)
    if not _confirm(
        f"Remove the {entry.get('target')} app '{name}' and its files?", force
    ):
        print("Aborted.")
        return

    print(f"just-makeit: removing app '{name}'")
    print()
    kept = _app.remove(root, cfg, entry)
    C.drop_app(cfg, name)
    C.save(root, cfg)
    print(f"  update  {root / C.FILENAME}")
    print()
    note = "".join(
        f"\n  note: {p.relative_to(root).as_posix()} holds your edits, so it"
        " remains — delete it by hand."
        for p in kept
    )
    print(f"Done!  App '{name}' removed.{note}")


def _drop_named_entry(entries: list[dict], name: str) -> bool:
    """Remove the first entry whose 'name' matches; return True if found."""
    for i, entry in enumerate(entries):
        if entry.get("name") == name:
            del entries[i]
            return True
    return False


def _warn_if_state_ref(core_h: Path, core_c: Path, name: str) -> None:
    """Print a stderr warning if state-><name> appears in any core file."""
    for path in (core_h, core_c):
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        if f"state->{name}" in text or f"obj->{name}" in text:
            print(
                f"  warning: '{name}' is referenced in {path}."
                " Update any hand-written code that uses it.",
                file=sys.stderr,
            )


def _remove_state(
    root: Path, cfg: dict, obj: str, name: str, force: bool
) -> None:
    if obj not in C.components(cfg):
        print(f"error: object '{obj}' not found.", file=sys.stderr)
        sys.exit(1)
    state = cfg.get(obj, {}).get("state", [])
    if not any(s.get("name") == name for s in state):
        print(
            f"error: state field '{name}' not found on object '{obj}'.",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-2087: the rebuild below deletes the object's files, and `apply`
    # writes nothing of a `no_generate` module back; refused before the
    # manifest is touched. (Imported lazily -- _regenerate imports helpers
    # from this module.)
    from . import _regenerate

    _regenerate.refuse_hand_written(
        cfg, obj, f"remove state field '{name}' from '{obj}'"
    )

    core_h = INC.core_h(root, obj, cfg)
    core_c = INC.src_path(root, obj, cfg) / f"{obj}_core.c"
    _warn_if_state_ref(core_h, core_c, name)

    if not _confirm(
        f"Remove state field '{name}' from '{obj}'? This rebuilds '{obj}' "
        "from the manifest and discards hand-written _core.c bodies "
        "(git stash or keep them in impl/create_impl first).",
        force,
    ):
        print("Aborted.")
        return

    print(f"just-makeit: removing state field '{name}' from '{obj}'")
    print()
    # gh-2918: what the field's binding was -- its accessors -- is what
    # the fragments bind now and will not once the rebuild is done, read
    # off the two renders rather than respelled here. This is the first.
    module = C.component_module(cfg, obj)
    bound_before: dict = {}
    if module:
        from ._object import bound_members

        bound_before = bound_members(
            root, copy.deepcopy(cfg), module, C.project_name(cfg)
        )
    _drop_named_entry(state, name)
    if not state:
        cfg[obj].pop("state", None)
    C.save(root, cfg)
    print(f"  update  {root / C.FILENAME}")
    print()
    # Removing a field is structural (struct + create/reset change): rebuild
    # from the manifest rather than splicing.  The remove was already
    # confirmed above, so skip the regenerate prompt.  discard=True: the old
    # body's signature predates the removed field — see _add.py's identical
    # reasoning for the opposite (add) direction.
    # keep_bindings=True: as for `jm add` (gh-2910), a module object's
    # fragments are the author's beyond their constructor, so they are
    # reconciled in place rather than rebuilt (gh-2918).
    _regenerate.run(
        root,
        obj,
        force=True,
        discard=True,
        keep_bindings=True,
        bound_before=bound_before,
    )
    print()
    print(f"Done!  State field '{name}' removed.")


def _refuse_hand_written(cfg: dict, module: "str | None", action: str) -> None:
    """Refuse a member removal on a ``no_generate`` module, up front.

    gh-2116: such a module's files are all the author's, and `apply` writes
    none of them, so a remove that re-renders the module -- or deletes a
    function's ``.c`` and strips its declaration -- rewrote hand-written
    files. The member verbs' refusal, asked before the manifest is touched;
    every write here asks `C.may_write_module_file` too.
    """
    from . import _regenerate

    _regenerate.refuse_hand_written_member(cfg, module, action)


def _owner(cfg: dict, obj: str, view_class: str) -> "tuple[dict, str]":
    """The manifest table a member of *obj* -- or of its view *view* --
    lives in, and how the messages name it (gh-2066).

    A view's own methods, properties, warnings and create_error sit in its
    ``[[<obj>.views]]`` entry, where `jm method`/`property`/`warning`/
    `error --view` put them; everything else about removing one is the
    object's member removal, so each `_remove_*` reads its list from here.
    Exits 1 naming the declared views when *view* is not one of them.
    """
    if obj not in C.components(cfg):
        print(f"error: object '{obj}' not found.", file=sys.stderr)
        sys.exit(1)
    if not view_class:
        return cfg.setdefault(obj, {}), f"object '{obj}'"
    view_row = C._find_view(cfg, obj, view_class)
    if view_row is None:
        declared = [v.get("class_name") for v in C.views(cfg, obj)]
        print(
            f"error: object '{obj}' has no view '{view_class}'."
            + (f" Declared: {declared}" if declared else " None declared."),
            file=sys.stderr,
        )
        sys.exit(1)
    return view_row, f"view '{view_class}' of '{obj}'"


def _body_home(cfg: dict, comp: str) -> str:
    """The file *comp*'s function bodies are in: its header when the
    component is header-only (gh-1951: the notes named a ``_core.c`` it
    does not have)."""
    ext = "h" if C.is_header_only(cfg, comp) else "c"
    return f"{comp}_core.{ext}"


def _remove_method(
    root: Path,
    cfg: dict,
    obj: str,
    name: str,
    force: bool,
    view_class: str = "",
) -> None:
    # gh-2922: before any edit -- what dropping the member drops.
    _before = _bound_before(root, cfg, obj)
    _named_before = _named_headers(cfg, obj)
    # gh-1591: the C names these messages point at.
    csym = CSYM.stem(cfg, obj)
    pkg = C.project_name(cfg)
    owner, where = _owner(cfg, obj, view_class)
    methods = owner.get("methods", [])
    if not any(m.get("name") == name for m in methods):
        print(
            f"error: method '{name}' not found on {where}.",
            file=sys.stderr,
        )
        sys.exit(1)
    _refuse_hand_written(
        cfg,
        C.component_module(cfg, obj),
        f"remove method '{name}' from {where}",
    )
    _refuse_dangling(
        cfg,
        _without_member(cfg, obj, view_class, "methods", name),
        f"method '{name}' from {where}",
    )
    if not _confirm(f"Remove method '{name}' from {where}?", force):
        print("Aborted.")
        return

    print(f"just-makeit: removing method '{name}' from {where}")
    print()
    entry = next(m for m in methods if m.get("name") == name)
    # The C function the method bound, read before the entry goes. A view's
    # entry reusing a parent method's name without `fn` overrides its doc
    # and binds the parent's, which stays (gh-2498); any other binds its own.
    binds = (
        not view_class
        or bool(entry.get("fn"))
        or name not in {m.get("name") for m in cfg[obj].get("methods", [])}
    )
    sym = C.method_c_symbol(csym, entry)
    _drop_named_entry(methods, name)
    if not methods:
        owner.pop("methods", None)
    C.save(root, cfg)
    print(f"  update  {root / C.FILENAME}")

    # gh-1951: `reset` and `steps` are bound again by the built-in once no
    # method replaces them, so a kept fragment takes the built-in's wrapper
    # and row; left, it still bound the removed method.
    builtin = name in ("reset", "steps") and name in absorbable_members(
        cfg, obj
    )
    if builtin:
        cfg.setdefault(obj, {})["_reglue"] = (name, view_class)
    _regenerate_object_bindings(root, cfg, obj, pkg, _before)
    # gh-2962: a header only this method's params named stays included.
    kept_includes = _kept_header_includes(root, cfg, obj, _named_before)
    # gh-1951: a varargs method's function is in its own file, not _core.c.
    varargs = truthy(entry.get("varargs"))
    home = C.varargs_core_c(obj, name) if varargs else _body_home(cfg, obj)
    if varargs and not C.component_module(cfg, obj):
        _unlist_varargs_source(root, cfg, obj, home)
    # gh-1951: two methods may share one `fn`; deleting it then breaks the
    # other, so say who still calls it instead.
    others = [
        m["name"]
        for m in cfg[obj].get("methods", [])
        if C.method_c_symbol(csym, m) == sym
    ]
    if others:
        note = (
            f"\n  note: {sym}() is in {home} and '{others[0]}' still calls "
            "it — keep its definition"
            + (", in a source the build lists." if varargs else ".")
        )
    elif builtin and sym == C.method_c_symbol(csym, {"name": name}):
        note = (
            f"\n  note: the class binds the built-in {name}() again, which"
            f" calls {sym}() -- keep it in {home}, with the built-in's"
            " signature."
        )
    else:
        note = (
            f"\n  note: {sym}() remains in {home} — delete it by hand."
            + _bench_still_calls(root, obj, sym)
        )
    print()
    print(
        f"Done!  Method '{name}' removed."
        + (note if binds else "")
        + "".join(f"\n{n}" for n in kept_includes)
    )


def _kept_header_includes(
    root: Path, cfg: dict, obj: str, named_before: "set[str]"
) -> "list[str]":
    """A note for each include the removal left in *obj*'s ``_core.h`` that no
    param, view or dependency names any more (gh-2962).

    jm never removes it: the C the remove leaves may spell the header's types,
    and so may other C, and jm cannot prove nothing does. The note names the
    file and line, so the author can delete it once nothing uses the header;
    `status` lists it as UNLINKED INCLUDE. Read by the one reader `status`
    uses (:func:`_init.unneeded_includes`), so an include a dependency still
    needs, one in a comment, or one spelled another way is judged the same.
    """
    from ._init import unneeded_includes

    rel = INC.core_h(root, obj, cfg).relative_to(root).as_posix()
    return [
        f'  note: #include "{inc}" stays in {rel}:{line}: no param, view or '
        "dependency names it now. Delete it once nothing in your C uses "
        "that header."
        for line, inc in unneeded_includes(root, cfg, obj, only=named_before)
    ]


def _named_headers(cfg: dict, comp: str) -> "set[str]":
    """Every header a key of *comp*'s names (gh-2962), and the ones its
    core includes for a view's params, which may sit in the parent's table
    (gh-3001): :func:`_config.param_headers`."""
    return set(K.header_values(cfg.get(comp))) | set(
        C.param_headers(cfg, comp)
    )


def _unlist_varargs_source(
    root: Path, cfg: dict, obj: str, source: str
) -> None:
    """Take a removed varargs method's *source* off a standalone object's
    ``Python3_add_library``, the reverse of `_method._splice_varargs_source`.

    gh-1951. The removal left it listed, so deleting the file as the note
    says failed the configure. A module's CMakeLists is regenerated whole.
    """
    cmake = INC.src_path(root, obj, cfg) / "CMakeLists.txt"
    if cmake.is_file() and C.may_write_module_file(cfg, None, root, cmake):
        text = cmake.read_text(encoding="utf-8")
        new = re.sub(
            r"(Python3_add_library\([^)]*?)\s+"
            + re.escape(source)
            + r"(?=[\s)])",
            r"\1",
            text,
            count=1,
        )
        if new != text:
            _textio.write_text(cmake, new)
            print(f"  update  {cmake}")


def _bench_still_calls(root: Path, obj: str, sym: str) -> str:
    """A note line when *obj*'s C benchmark still calls *sym*, else ``""``.

    The benchmark is the author's (gh-1987), so the remove leaves it alone
    -- and one that times the removed method stops linking the moment the
    author deletes the body as the note above tells them to. Said here,
    where it is actionable, rather than left for the linker. Read through
    `_csym.references`, the one "does this C refer to that name" reader, so
    a comment or string naming the function is not a call.
    """
    bench = INC.native_path(root, "bench", obj)
    if not bench.is_file():
        return ""
    if not CSYM.references(bench.read_text(encoding="utf-8"), {sym}):
        return ""
    rel = bench.relative_to(root).as_posix()
    return (
        f"\n  note: {rel} still calls {sym}() — it is yours, so jm left "
        "it as it is; update it before deleting the body."
    )


def _remove_property(
    root: Path,
    cfg: dict,
    obj: str,
    name: str,
    force: bool,
    view_class: str = "",
) -> None:
    # gh-2922: before any edit -- what dropping the member drops.
    _before = _bound_before(root, cfg, obj)
    # gh-1591: the C names these messages point at.
    csym = CSYM.stem(cfg, obj)
    pkg = C.project_name(cfg)
    owner, where = _owner(cfg, obj, view_class)
    props = owner.get("properties", [])
    entry = next((p for p in props if p.get("name") == name), None)
    if entry is None:
        print(
            f"error: property '{name}' not found on {where}.",
            file=sys.stderr,
        )
        sys.exit(1)
    _refuse_hand_written(
        cfg,
        C.component_module(cfg, obj),
        f"remove property '{name}' from {where}",
    )
    _refuse_dangling(
        cfg,
        _without_member(cfg, obj, view_class, "properties", name),
        f"property '{name}' from {where}",
    )
    if not _confirm(f"Remove property '{name}' from {where}?", force):
        print("Aborted.")
        return

    print(f"just-makeit: removing property '{name}' from {where}")
    print()
    is_field = truthy(entry.get("field"))
    _drop_named_entry(props, name)
    if not props:
        owner.pop("properties", None)
    C.save(root, cfg)
    print(f"  update  {root / C.FILENAME}")

    _regenerate_object_bindings(root, cfg, obj, pkg, _before)
    print()
    # The C the property bound: its getter, and its setter only when it
    # was writable. A view's entry reusing a parent property's name
    # overrides its doc and binds the parent's, which stays (gh-2066).
    fns = [CSYM.property_getter(csym, name)] + (
        [CSYM.property_setter(csym, name)]
        if truthy(entry.get("writable"))
        else []
    )
    overrides = bool(view_class) and name in {
        p.get("name") for p in cfg[obj].get("properties", [])
    }
    if is_field:
        note = (
            f"\n  note: the '{name}' field remains in {csym}_state_t "
            f"({obj}_core.h) — delete it by hand."
        )
    elif overrides:
        note = ""
    else:
        note = (
            f"\n  note: {'()/'.join(fns)}() "
            f"remain{'s' if len(fns) == 1 else ''} in "
            f"{_body_home(cfg, obj)} — "
            f"delete {'it' if len(fns) == 1 else 'them'} by hand."
        )
    print(f"Done!  Property '{name}' removed.{note}")


def _remove_warning(
    root: Path,
    cfg: dict,
    obj: str,
    name: str,
    force: bool,
    view_class: str = "",
) -> None:
    """Drop a declared ``[[<obj>.warnings]]`` entry (gh-490).

    Addressed by its ``condition``, not by a ``name`` — a warning has no name
    of its own, and the condition is what makes it unique on a component (the
    same key ``jm warning`` de-duplicates on).

    Purely a glue removal, the mirror of how it was declared: no sacred file is
    touched, and the condition field on the state struct is left alone — the
    component computes it, and it may well have other readers.
    """
    # gh-2922: before any edit -- what dropping the member drops.
    _before = _bound_before(root, cfg, obj)
    # gh-1591: the C names these messages point at.
    csym = CSYM.stem(cfg, obj)
    pkg = C.project_name(cfg)
    owner, where = _owner(cfg, obj, view_class)
    warnings = owner.get("warnings", [])
    entry = next((w for w in warnings if w.get("condition") == name), None)
    if entry is None:
        declared = [w.get("condition") for w in warnings]
        print(
            f"error: no warning on {where} with condition '{name}'."
            + (f" Declared: {declared}" if declared else " None declared."),
            file=sys.stderr,
        )
        sys.exit(1)
    _refuse_hand_written(
        cfg,
        C.component_module(cfg, obj),
        f"remove the warning on {where} when {name}",
    )
    if not _confirm(
        f"Remove the {entry.get('category', 'UserWarning')} on {where} "
        f"when {name}?",
        force,
    ):
        print("Aborted.")
        return

    print(f"just-makeit: removing warning on {where} when {name}")
    print()
    warnings.remove(entry)
    if not warnings:
        owner.pop("warnings", None)
    C.save(root, cfg)
    print(f"  update  {root / C.FILENAME}")

    _regenerate_object_bindings(
        root, cfg, obj, pkg, _before, released_conditions=frozenset({name})
    )
    print()
    print(
        f"Done!  Warning removed.\n"
        f"\n  note: the '{name}' field remains in {csym}_state_t — it is the "
        f"component's own state, not the warning's."
    )


def _remove_create_error(root: Path, cfg: dict, obj: str, force: bool) -> None:
    """Drop a component's ``create_error`` translation (gh-490).

    Takes no name: ``create()`` has exactly one failure channel, so there is
    exactly one translation to remove — the scalar-vs-table-array asymmetry
    from gh-482 shows up here too. Removing it reverts the glue to the blanket
    ``MemoryError``, which is the pre-gh-482 behaviour rather than a new state.
    """
    # gh-2922: before any edit -- what dropping the member drops.
    _before = _bound_before(root, cfg, obj)
    # gh-1591: the C names these messages point at.
    csym = CSYM.stem(cfg, obj)
    pkg = C.project_name(cfg)
    if obj not in C.components(cfg):
        print(f"error: object '{obj}' not found.", file=sys.stderr)
        sys.exit(1)
    category = C.create_error(cfg, obj)
    if not category:
        print(
            f"error: object '{obj}' declares no create_error.",
            file=sys.stderr,
        )
        sys.exit(1)
    # gh-2552: a `create_why` -- the object's own, or a view's that
    # declares no create_error of its own -- raises through THIS
    # translation, and is refused at load without it. Dropping the switch
    # here instead would change the sacred create() signature behind the
    # author's `_core.c`, so the remove is refused, naming each, before
    # anything is written: `_refuse_what_an_app_names`'s shape for an app.
    stranded = ([f"'{obj}'"] if C.object_create_why(cfg, obj) else []) + [
        f"view '{v['class_name']}'"
        for v in C.views(cfg, obj)
        if C.view_create_why(v) and not v.get("create_error")
    ]
    _refuse_hand_written(
        cfg, C.component_module(cfg, obj), f"remove create_error from '{obj}'"
    )
    if stranded:
        raise Refusal(
            f"{', '.join(stranded)} declare{'s' if len(stranded) == 1 else ''}"
            f" create_why, raised as '{obj}''s create_error. Drop create_why"
            " from the manifest and run `jm apply` first (a view may instead"
            f" declare its own: `jm error {obj} --view <Class> ...`)."
        )
    if not _confirm(
        f"Remove the {category} create() translation on '{obj}'? "
        f"Failures will report MemoryError again.",
        force,
    ):
        print("Aborted.")
        return

    print(f"just-makeit: removing create_error ({category}) from '{obj}'")
    print()
    cfg[obj].pop("create_error", None)
    cfg[obj].pop("create_error_message", None)
    C.save(root, cfg)
    print(f"  update  {root / C.FILENAME}")

    _regenerate_object_bindings(root, cfg, obj, pkg, _before)
    print()
    print(
        f"Done!  create_error removed — {csym}_create() failures now report "
        f"MemoryError."
    )


def _remove_view_create_error(
    root: Path, cfg: dict, obj: str, view_class: str, force: bool
) -> None:
    """Drop a view's OWN ``create_error`` translation (gh-2066).

    The mirror of `jm error --view`, which gives the view one of its own
    (gh-580). A view without one inherits its parent's
    (`_config.view_create_error`), so this reverts the view to the parent's
    translation -- MemoryError only when the parent declares none, where a
    view's own ``create_why`` then has nothing to raise through and is
    refused, as `_remove_create_error` refuses the parent's (gh-2552).
    """
    # gh-2922: before any edit -- what dropping the member drops.
    _before = _bound_before(root, cfg, obj)
    pkg = C.project_name(cfg)
    entry, where = _owner(cfg, obj, view_class)
    if "create_error" not in entry and "create_error_message" not in entry:
        print(
            f"error: {where} declares no create_error of its own (it "
            f"inherits '{obj}''s).",
            file=sys.stderr,
        )
        sys.exit(1)
    inherited = C.create_error(cfg, obj)
    if C.view_create_why(entry) and not inherited:
        raise Refusal(
            f"view '{view_class}' declares create_why, raised as its own "
            f"create_error, and '{obj}' declares none to inherit. Drop "
            "create_why from the manifest and run `jm apply` first."
        )
    _refuse_hand_written(
        cfg, C.component_module(cfg, obj), f"remove create_error from {where}"
    )
    then = f"'{obj}''s {inherited}" if inherited else "MemoryError"
    if not _confirm(
        f"Remove the {entry.get('create_error') or 'create()'} translation "
        f"on {where}? Failures will report {then}.",
        force,
    ):
        print("Aborted.")
        return

    print(f"just-makeit: removing create_error from {where}")
    print()
    entry.pop("create_error", None)
    entry.pop("create_error_message", None)
    C.save(root, cfg)
    print(f"  update  {root / C.FILENAME}")

    _regenerate_object_bindings(root, cfg, obj, pkg, _before)
    print()
    print(
        f"Done!  create_error removed — '{view_class}' failures now report {then}."
    )


def _remove_view(
    root: Path, cfg: dict, obj: str, class_name: str, force: bool
) -> None:
    """Take out the view *class_name* over *obj* (gh-2066).

    The mirror of `jm view`: its ``[[<obj>.views]]`` entry -- with the
    methods, properties, warnings and translation it declares of its own --
    and its binding fragment, which `_linkcheck.binding_sources` names
    wherever the view registers (gh-2516). The modules that render it are
    regenerated, so their aggregator, stub and ``__init__.py`` lose the
    class. Like every remove, the sacred C stays: the view's constructor
    and each function its own methods bind, named in the closing note.
    """
    from ._linkcheck import binding_sources
    from ._view import ctors_of

    pkg = C.project_name(cfg)
    _named_before = set(K.header_values(cfg.get(obj)))
    entry, where = _owner(cfg, obj, class_name)
    views = C.views(cfg, obj)
    frag = binding_sources(root, cfg, obj)[1 + views.index(entry)]
    home = C.view_create_core(cfg, obj, entry)
    csym = CSYM.stem(cfg, obj)
    # Where each lives: the constructor in the core that owns it (gh-2681),
    # a method's `fn` in the parent's.
    left = {home: [fn for fn, _ in ctors_of(cfg, obj, entry)]}
    parents = {m.get("name") for m in cfg[obj].get("methods", [])}
    left.setdefault(obj, []).extend(
        C.method_c_symbol(csym, m)
        for m in C.view_methods(entry)
        if m.get("fn") or m.get("name") not in parents
    )
    _refuse_hand_written(cfg, C.component_module(cfg, obj), f"remove {where}")
    cores = tuple(dict.fromkeys((obj, home)))
    named_before = {core: _named_headers(cfg, core) for core in cores}
    after = copy.deepcopy(cfg)
    after[obj]["views"] = [
        v for v in C.views(after, obj) if v.get("class_name") != class_name
    ]
    _refuse_dangling(cfg, after, where)
    if not _confirm(f"Remove {where} and its binding?", force):
        print("Aborted.")
        return

    print(f"just-makeit: removing {where}")
    print()
    module = C.component_module(cfg, obj)
    hosts = [C.view_module(cfg, obj, entry)]
    _rm(frag)
    cfg[obj]["views"] = [v for v in cfg[obj]["views"] if v is not entry]
    if not cfg[obj]["views"]:
        cfg[obj].pop("views")
    C.save(root, cfg)
    print(f"  update  {root / C.FILENAME}")

    # The parent's module, which regenerates every module still registering
    # one of its views -- and the one that registered this view, which may
    # no longer be among them (gh-2516).
    _regenerate_module(root, cfg, module, pkg)
    for host in hosts:
        if host != module:
            _regenerate_module(root, cfg, host, pkg)
    # gh-2962: a header only this view's params named stays included, in
    # the parent's core and in the one that held the constructor.
    kept_includes = [
        note
        for core in cores
        for note in _kept_header_includes(root, cfg, core, named_before[core])
    ]
    print()
    print(
        f"Done!  View '{class_name}' removed."
        + "".join(
            f"\n{n}"
            for n in _kept_header_includes(root, cfg, obj, _named_before)
        )
        + "".join(
            f"\n  note: {'(), '.join(fns)}() "
            f"remain{'s' if len(fns) == 1 else ''} in "
            f"{_body_home(cfg, core)} — "
            f"delete {'it' if len(fns) == 1 else 'them'} by hand."
            for core, fns in left.items()
            if fns
        )
        + "".join(f"\n{n}" for n in kept_includes)
    )


def _strip_decl_from_header(core_h: Path, name: str) -> bool:
    """Drop the one-line declaration of ``name`` from a module header.

    The declaration was injected as a single ``ret name(params);`` line, so
    we remove the line whose call to ``name(`` ends in a semicolon and
    collapse the blank line it leaves behind.  Returns True if the header
    changed."""
    if not core_h.exists():
        return False
    text = core_h.read_text(encoding="utf-8")
    decl_re = re.compile(
        r"^[^\n]*\b" + re.escape(name) + r"\s*\([^\n]*;[ \t]*\n",
        re.MULTILINE,
    )
    new_text, n = decl_re.subn("", text)
    if not n:
        return False
    # Collapse a run of 3+ newlines left where the decl sat back to 2.
    new_text = re.sub(r"\n{3,}", "\n\n", new_text)
    _textio.write_text(core_h, new_text)
    return True


def _remove_function(
    root: Path, cfg: dict, module: str, name: str, force: bool
) -> None:
    pkg = C.project_name(cfg)
    if module not in C.modules(cfg):
        print(f"error: module '{module}' not found.", file=sys.stderr)
        sys.exit(1)
    fns = cfg.get("module", {}).get(module, {}).get("functions", [])
    entry = next((f for f in fns if f.get("name") == name), None)
    if entry is None:
        print(
            f"error: function '{name}' not found in module '{module}'.",
            file=sys.stderr,
        )
        sys.exit(1)
    _refuse_what_an_app_names(
        cfg, f"function '{name}'", functions={(module, name)}
    )
    _refuse_hand_written(
        cfg, module, f"remove function '{name}' from '{module}'"
    )
    # The last function ends the module's core (gh-1479).
    after = copy.deepcopy(cfg)
    after["module"][module]["functions"] = [
        f for f in C.module_functions(cfg, module) if f.get("name") != name
    ]
    _refuse_dangling(cfg, after, f"function '{name}'")
    if not _confirm(
        f"Remove function '{name}' from module '{module}'?", force
    ):
        print("Aborted.")
        return

    print(f"just-makeit: removing function '{name}' from module '{module}'")
    print()
    _drop_named_entry(fns, name)
    if not fns:
        cfg["module"][module].pop("functions", None)
    C.save(root, cfg)
    print(f"  update  {root / C.FILENAME}")

    # A non-inline function owns its own <fn>.c — delete it and strip its
    # now-orphaned declaration from the shared header.  Inline functions live
    # entirely in <mod>_core.h as a static-inline body, which we leave (the
    # user may have written real code there).
    inline = truthy(entry.get("inline"))
    # gh-983: the cname names the native dir and the header, the dotted id is
    # the manifest key. This read the id for both, so removing a function from
    # a dotted module deleted nothing and stripped nothing — silently, since
    # `fn_c.exists()` is False for a path that was never written and
    # `_strip_decl_from_header` on a missing file is a no-op. The creating side
    # crashed outright, which is the only reason this half was never reached.
    cname = C.module_paths(module).cname
    core_h = INC.core_h(root, cname, cfg)
    if not inline:
        fn_c = INC.src_path(root, cname, cfg) / f"{name}.c"
        # The two files this writes outside the module render, each asking
        # the question that render's writes ask (gh-2116). Both are the
        # author's C, which a verb edits as asked rather than re-renders, so
        # only the module clause applies, not `status_allow` (gh-2843).
        if fn_c.exists() and C.may_write_module_file(cfg, module):
            if LK.linked_on(fn_c) is not None:
                print(f"  keep    {fn_c}  ({_why_kept(fn_c)})")
            else:
                fn_c.unlink()
                print(f"  delete  {fn_c}")
        if C.may_write_module_file(cfg, module) and _strip_decl_from_header(
            core_h, name
        ):
            print(f"  update  {core_h}")

    settle_umbrella(root, cfg, cname)
    _regenerate_module(root, cfg, module, pkg)
    # gh-2127: the contract test lists the functions it calls, so a removed
    # function leaves it stale unless it is rewritten here.
    _fncontract.sync(root, cfg, module)
    if not fns:
        _remove_function_core_harness(root, cfg, module, cname)
    print()
    note = (
        f"\n  note: {name}() remains as a static inline in {cname}_core.h"
        " — delete it by hand."
        if inline
        else ""
    )
    print(f"Done!  Function '{name}' removed.{note}")


def _remove_function_core_harness(
    root: Path, cfg: dict, module: str, cname: str
) -> None:
    """Remove the C test and bench of a module core that no longer exists.

    gh-1479: a module's free functions are its core (gh-1034), and removing
    the LAST one ends it -- the regenerated CMakeLists builds no
    ``<cname>_core`` any more. Its C test, symbols test and bench were left
    behind, compiled by nothing and exercising functions that are gone, so
    `status --check` failed UNBUILT on the tree `jm remove` had just
    produced. They go the way an object's do on ``jm remove object``
    (:func:`_object_paths`): the removal is the author's explicit, confirmed
    act, and a harness for code that no longer exists has nothing left to
    hold.

    Kept when the module has a collocated object, the one named for its
    cname (:func:`_config.collocated_object`): that object's core is
    ``<cname>_core`` too, and these are its files.
    """
    if C.collocated_object(cfg, module):
        return
    for kind in INC.NATIVE_FILES:
        _rm(INC.native_path(root, kind, cname, cfg))
    _prune_native_dirs(root, cfg, cname)


def _bound_before(root: Path, cfg: dict, obj: str) -> "dict[str, frozenset]":
    """What *obj*'s module fragments bind before a remover edits *cfg*
    (`_object.bound_members`), or nothing for a standalone object, whose
    binding is glue rendered whole.

    Every member remover asks this first, so what its edit dropped is the
    exact set of names jm rendered for the member -- satellites like a
    `<m>_max_out` included -- and never a name guessed from it (gh-2922).
    """
    module = C.component_module(cfg, obj)
    if not module:
        return {}
    from ._object import bound_members

    return bound_members(root, copy.deepcopy(cfg), module, C.project_name(cfg))


def _regenerate_object_bindings(
    root: Path,
    cfg: dict,
    obj: str,
    pkg: str,
    bound_before: "dict[str, frozenset] | None" = None,
    released_conditions: "frozenset[str]" = frozenset(),
) -> None:
    """Regenerate the glue after a member entry was dropped from the TOML.

    The binding and the stub, and the two files jm derives from them: the
    gh-1361 link-check table and the gh-1404 element contract. Each through
    the call that writes it on the way in, so a remove leaves exactly the
    tree an add of the remaining members would (gh-1978).

    The C benchmark is not among them: it is the author's (gh-1987).

    The orphaned `_core.c` body and its `_core.h` declaration are left in
    place for the user to delete — they are sacred, so removal never splices
    or re-renders them (the caller prints a 'delete by hand' note).

    *bound_before* is what the module's fragments bound before the edit
    (`_bound_before`), and for a module object it is load-bearing (gh-770).
    A fragment is the author's file, so a binding the fresh render lacks is
    kept, on the assumption it is hand-written -- and the member just
    removed from the manifest looks identical to one. What a fragment bound
    before and does not now is exactly what this command dropped
    (`_object.dropped_members`); naming those is what tells the two apart,
    and only those. A name that merely starts with the member's is the
    author's (gh-2922: `tune_report` beside `tune`)."""
    from ._object import bound_members, dropped_members

    module = C.component_module(cfg, obj)
    # gh-1978: both branches rewrite the element contract (gh-1404) too.
    # Removing a pair's writer or reader ends it, and the writer then
    # deletes the file -- left alone, it went on asserting a member the
    # binding no longer has until the next `apply`. It was written here,
    # after both; gh-1984 moved it into the two re-renders below, because
    # the module one is also how `jm method` adds a member, and it never
    # wrote the contract on the way in.
    if module:
        # The module's shared ext.c / CMakeLists / __init__ / .pyi, and each
        # member's link-check table and element contract.
        _regenerate_module(
            root,
            cfg,
            module,
            pkg,
            dropped_members(
                bound_before or {}, bound_members(root, cfg, module, pkg)
            ),
            released_conditions,
        )
    else:
        # gh-1978: through the ONE standalone re-render the adders use (`jm
        # property`, `jm warning` and `jm error` reach it via
        # `_glue.regenerate`), which writes the binding, the stub, the
        # gh-1361 link-check table and the element contract. This was a
        # copy of it that wrote the binding and the stub only, so the
        # removed member's symbol stayed in `test_<obj>_symbols.c`.
        # gh-1987: and NOT the C benchmark. `bench_<obj>_core.c` is the
        # author's (`_createonly`), which `apply`, the module branch above
        # and every adding verb already honour; this re-rendered it
        # wholesale, discarding their edits. A bench still calling a removed
        # method is theirs to update, which `_bench_still_calls` tells them.
        _glue.regenerate_standalone(root, cfg, obj, pkg)


#: The member kinds a view declares of its own, through the add verbs'
#: `--view` (gh-504, gh-509, gh-580), so `jm remove <kind> --view` takes
#: out (gh-2066). The view itself is `jm remove view`.
VIEW_KINDS = ("method", "property", "warning", "error")


def run(
    root: Path,
    kind: str,
    name: str,
    module: str | None = None,
    object_name: str | None = None,
    force: bool = False,
    view_class: str = "",
) -> None:
    cfg_path = root / C.FILENAME
    if not cfg_path.exists():
        print(
            f"error: no {C.FILENAME} found in {root}.\nRun 'just-makeit new' first.",
            file=sys.stderr,
        )
        sys.exit(1)
    cfg = C.load(root)
    # gh-2066: `--view` addresses a view's own member, as the add verbs'
    # `--view` declared it; only the kinds a view has take it.
    if view_class and kind not in VIEW_KINDS:
        print(
            f"error: --view applies to {', '.join(VIEW_KINDS)}, not '{kind}'.",
            file=sys.stderr,
        )
        sys.exit(1)

    if kind == "state":
        if not object_name:
            print(
                "error: 'remove state' requires --object <obj>.",
                file=sys.stderr,
            )
            sys.exit(1)
        _remove_state(root, cfg, object_name, name, force)
    elif kind == "object":
        _remove_object(root, cfg, name, force)
    elif kind == "module":
        _remove_module(root, cfg, name, force)
    elif kind == "method":
        if not object_name:
            print(
                "error: 'remove method' requires --object <obj>.",
                file=sys.stderr,
            )
            sys.exit(1)
        _remove_method(root, cfg, object_name, name, force, view_class)
    elif kind == "property":
        if not object_name:
            print(
                "error: 'remove property' requires --object <obj>.",
                file=sys.stderr,
            )
            sys.exit(1)
        _remove_property(root, cfg, object_name, name, force, view_class)
    elif kind == "warning":
        if not object_name:
            print(
                "error: 'remove warning' requires --object <obj>.",
                file=sys.stderr,
            )
            sys.exit(1)
        # `name` is the warning's condition — see _remove_warning.
        _remove_warning(root, cfg, object_name, name, force, view_class)
    elif kind == "error":
        if not object_name:
            print(
                "error: 'remove error' requires --object <obj>.",
                file=sys.stderr,
            )
            sys.exit(1)
        if view_class:
            _remove_view_create_error(
                root, cfg, object_name, view_class, force
            )
        else:
            _remove_create_error(root, cfg, object_name, force)
    elif kind == "view":
        # gh-2066: by its class name, as `jm view <obj> <ClassName>` added it.
        if not object_name:
            print(
                "error: 'remove view' requires --object <obj>.",
                file=sys.stderr,
            )
            sys.exit(1)
        _remove_view(root, cfg, object_name, name, force)
    elif kind == "function":
        if not module:
            print(
                "error: 'remove function' requires --module <mod>.",
                file=sys.stderr,
            )
            sys.exit(1)
        _remove_function(root, cfg, module, name, force)
    elif kind == "app":
        _remove_app(root, cfg, name, force)
    else:
        print(f"error: cannot remove '{kind}'.", file=sys.stderr)
        sys.exit(1)
