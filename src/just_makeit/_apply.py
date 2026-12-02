"""
_apply.py — `just-makeit apply` command.

Materialize a project from its `just-makeit.toml`: generate every file each
object / module / method / property / function in the manifest implies.

`apply` is **add only** — it creates files that are missing and never
overwrites or deletes anything (deletion is `jm remove`'s job). It is safe
to run repeatedly; on a fully materialized project it is a no-op.

Implementation: replay the project's full scaffold into a throwaway temp
directory — reusing every generator command — then copy across only the
files the real project does not already have. A project is thus
reproducible from `just-makeit.toml` (plus any hand-written `*_core.c` /
`*_core.h`) alone.
"""

from __future__ import annotations

from . import _textio

import contextlib
import hashlib
import io
import os
import re
import textwrap
import shutil
import sys
import tempfile
import time

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib
from collections.abc import Callable, Iterator
from pathlib import Path

from . import _config as C
from . import _context as Ctx
from . import _modplatforms
from . import _procglobal
from . import _createonly
from . import _libwiring
from . import _report
from . import _stubs as S
from . import _incpath as INC
from . import _csym as CSYM
from . import _enumc
from . import _extrahook
from ._init import _to_title
from ._keys import truthy
from . import _links as LK


# `{identifier}` placeholders only — anything else passes through untouched.
# In particular, bare C braces (`{ … }`, `{0}`) are NOT consumed.
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _interpolate(body: str, ctx: dict) -> str:
    """Replace `{name}` placeholders with ctx[name]; unknown names are
    left in place so literal `{0}` / `{ static int x; }` C code survives."""
    return _PLACEHOLDER_RE.sub(
        lambda m: str(ctx.get(m.group(1), m.group(0))), body
    )


def _resolve_impl(
    section: dict,
    ctx: dict,
    root: Path,
    label: str,
    impl_key: str = "impl",
    impl_file_key: str = "impl_file",
) -> str | None:
    """Honour `<impl_key>` / `<impl_file_key>` / `replace` on a TOML section.

    Returns the resolved body (interpolated + substituted) or None when
    neither key is set. Both set is refused before the replay reaches here,
    by `_config.impl_key_errors` (gh-1906), the one copy of that rule.
    The *replace* dict is only honoured for the default impl/impl_file pair."""
    inline = section.get(impl_key)
    file_ref = section.get(impl_file_key)
    if not inline and not file_ref:
        return None

    if file_ref:
        from . import _impl as I

        path_part, _, ref = file_ref.partition("::")
        if not ref:
            raise ValueError(
                f"{label}: {impl_file_key} must be 'path::funcname' or "
                f"'path::N:M', got {file_ref!r}."
            )
        body = I.extract(root / path_part, ref)
    else:
        body = inline

    body = _interpolate(body, ctx)

    if impl_key == "impl":
        replace = section.get("replace") or {}
        if replace:
            from . import _impl as I

            body = I.apply_replacements(body, list(replace.items()))

    return body


# Directory names and filenames never copied from the replay.
#
# `.coverage` (and coverage's per-process `.coverage.<host>.<pid>.<rand>`
# siblings) are tool output landing in the project root, exactly like the
# `__pycache__` and `.so` entries beside them. Without this, running a
# generated project's own suite under coverage leaves a file `apply` never
# writes, and `jm status` reports it as STALE — drift a user cannot act on,
# in the count whose whole value is that everything in it is actionable.
#
# Found via the c_style convergence tests, which had never run in CI because
# clang-format was not installed there: `status --check` returned 1 with
# `~ .coverage` as the sole finding.
_SKIP_DIRS = {"build", ".venv", ".git", "dist", "__pycache__"}
_SKIP_FILES = {C.FILENAME, "compile_commands.json", ".coverage"}
_SKIP_SUFFIXES = {".pyc", ".pyo", ".so", ".pyd"}
# Prefixes, for tool output whose suffix is a random per-process token rather
# than a fixed extension — `.coverage.runner.4711.981234`.
_SKIP_PREFIXES = (".coverage.",)


def is_build_tree(path: Path) -> bool:
    """True when *path* is a CMake binary directory, whatever its name.

    gh-1473. ``_SKIP_DIRS`` knew the name ``build`` and nothing else, so
    every other build tree inside a project was walked, copied into the
    status scratch and counted as manifest-owned -- 35 files became 116 with
    one ``cmake -B build-rel`` -- and CLion's default ``cmake-build-debug``
    is the same -- by a count that was the toolchain's rather than jm's.
    (jm's own presets build into ``out/build/<preset>``, which was covered
    only because one path component happens to be spelled ``build``:
    coverage by coincidence, not by rule.)

    Recognised by what it IS rather than what it is called: CMake writes
    ``CMakeCache.txt`` at the top of every binary directory it configures,
    and nothing else does. No list of names to keep current, and a name a
    project picks tomorrow is covered today.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> is_build_tree(d)
    False
    >>> _ = (d / "CMakeCache.txt").write_text("")
    >>> is_build_tree(d)
    True
    """
    return LK.is_file(path / "CMakeCache.txt", _PROBE)


def is_nested_checkout(path: Path) -> bool:
    """True when *path* is the root of a git checkout of its own.

    gh-1713. A git worktree, a clone or a submodule placed inside a project
    is a different working tree -- usually another branch -- and none of its
    files is this checkout's. Claude Code puts agent worktrees at
    ``<repo>/.claude/worktrees/agent-*``; in doppler one held 3414 of the
    41870 paths `status` walked, every one counted as manifest-owned, and a
    file edited in that other checkout read as STALE in this one, with
    `jm apply` -- which would write into the other branch's tree -- as the
    advice.

    Recognised by what it IS, as :func:`is_build_tree` recognises a build
    tree: git marks the top of every working tree with ``.git``, a
    directory for a clone and a FILE for a linked worktree or a submodule.
    It needs no git, so it holds outside a repository too. Callers ask it
    of a directory BELOW the project root, never of the root itself, whose
    own ``.git`` is what makes it a checkout.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> is_nested_checkout(d)
    False
    >>> _ = (d / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\\n")
    >>> is_nested_checkout(d)
    True
    """
    return LK.exists(path / ".git", _PROBE)


def is_other_checkout(path: Path, root: Path) -> bool:
    """:func:`is_nested_checkout`, except of a link under a directory jm
    writes (gh-2947).

    A component directory linked to a checkout kept beside the project is
    where the project's component lives: jm writes there, so a walk that
    passed it by would leave a failed command's writes behind.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> (d / "native").mkdir()
    >>> (d / "repo").mkdir()
    >>> _ = (d / "repo" / ".git").write_text("gitdir: x\\n")
    >>> (d / "native" / "eng").symlink_to(d / "repo")
    >>> is_other_checkout(d / "repo", d)
    True
    >>> is_other_checkout(d / "native" / "eng", d)
    False
    """
    if (
        LK.is_symlink(path, _PROBE)
        and path.relative_to(root).parts[0] in LK.JM_DIRS
    ):
        return False
    return is_nested_checkout(path)


#: What `walk` asks of a directory below the root before it descends: is it
#: a build tree, another checkout. A directory it cannot reach is answered
#: by `_links.unreadable` as the walk's own `why` would.
_PROBE = LK.check("whether a directory is a build tree or a checkout")


def walk(root: Path, *, why: "LK.Why"):
    """Each directory of the project's own tree, with the files in it.

    Yields ``(directory, file names)``, *root* first, top down. A linked
    directory is one of the names, and is walked too where `_links` says it
    is part of the project (gh-2947). Never
    descended into: a skipped name (``_SKIP_DIRS``), a build tree
    (:func:`is_build_tree`, gh-1473) and another checkout
    (:func:`is_nested_checkout`, gh-1713). Every file name in a directory
    it yields is listed, whatever :func:`is_skipped` says of it -- that is
    the caller's question.

    The one reading of "the project's tree": :func:`_tree_digests` (what
    `apply` reports) and `_undo` (what a failed command puts back,
    gh-1867) both walk it through here, so the two cannot disagree about
    which files a command might have changed.

    *why* says what the walk is for (`_links.record`, or `_links.rollback`
    when a failed command is being put back), and `_links` answers a
    directory that cannot be read: a disposable one is left out silently,
    one jm writes in or the manifest names stops the command, and any other
    is left out and named once. What is left out is not in the record, so
    the write hook refuses jm any change in it (`_links.UnrecordedWrite`).

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> (d / "build").mkdir()
    >>> _ = (d / "build" / "x.o").write_bytes(b"")
    >>> _ = (d / "a.c").write_bytes(b"")
    >>> got = walk(d, why=LK.record("a doctest"))
    >>> [(p.relative_to(d).as_posix(), names) for p, names in got]
    [('.', ['a.c'])]
    """
    for base, dirnames, others in LK.walk(root, why=why):
        dirnames[:] = [
            d
            for d in dirnames
            if d not in _SKIP_DIRS
            and not is_build_tree(base / d)
            and not is_other_checkout(base / d, root)
            # gh-2947: what a link takes out of the project is not part of
            # its tree: jm may not write it, so no record holds it.
            and LK.escapes(base / d, root) is None
        ]
        yield base, others


def _tree_digests(root: Path) -> dict:
    """Digest of every project file, keyed by POSIX path relative to *root*.

    gh-1474: what `apply` reports is decided by comparing these with the
    same files after it has finished -- formatter included -- rather than by
    each write site's own idea of whether it changed something. Those ideas
    were right about their write and wrong about the file: the gh-917
    formatter pass rewrites a render back to the project's style, so on a
    ``c_format_command`` project a second `apply` announced nine `update`s
    and changed no bytes; and two modules sharing one package merged its
    ``__init__.py`` in turn, so it was announced twice.

    Taken once, before anything is written, over :func:`walk`: the same walk
    rules `status` uses, so skipped names, build trees and nested checkouts
    (gh-1713) are never descended into.

    Each value is a pair, the digest of the bytes and of the bytes through
    :func:`_textio.lf` (gh-1641), so :func:`_changed_report` can tell a
    rewrite that only turned CRLF into LF from one that changed content --
    :func:`_textio.eol_only`, asked of digests because the bytes are gone by
    the time it is asked.
    """
    out: dict = {}
    why = LK.record("what apply reports it changed")
    for base, filenames in walk(root, why=why):
        for name in filenames:
            p = base / name
            rel = p.relative_to(root)
            if is_skipped(rel):
                continue
            # gh-2947: a link to anything but a file has no bytes of the
            # project's; a device or a pipe behind one is never opened.
            if not LK.is_file(p, why) or LK.escapes(p, root) is not None:
                continue
            try:
                out[rel.as_posix()] = _digests(p.read_bytes())
            except OSError:
                continue
    return out


def _digests(data: bytes) -> "tuple[bytes, bytes]":
    """``(raw, line-endings-normalised)`` digests of *data* (gh-1641)."""
    return (
        hashlib.sha1(data).digest(),
        hashlib.sha1(_textio.lf(data)).digest(),
    )


def _project_rel(root: Path, path) -> str:
    """*path* as a POSIX path relative to *root*.

    The write sites hand back both forms: `_sync_missing` its relative
    paths, the rest ``root / rel``.
    """
    p = Path(path)
    try:
        p = p.relative_to(root)
    except ValueError:
        pass  # already project-relative
    return p.as_posix()


def _changed_report(
    root: Path, before: dict, candidates: list
) -> "list[tuple[str, str]]":
    """``(verb, rel)`` for each candidate whose bytes this run changed.

    *candidates* are the paths the write sites say they touched, relative or
    under *root*, in the order they were written. Each is reported at most
    once, project-relative: ``create`` if it did not exist before the run,
    ``update`` if its bytes differ from *before*, ``eol`` if they differ only
    in line endings (gh-1641: a CRLF checkout rewritten as jm's LF, which is
    not a change to anything the build reads), and nothing if the run ended
    where it started -- which is what a second `apply` must print.

    A candidate :func:`is_skipped` excludes is never reported: *before* has no
    digest for it, so it would read as ``create`` on every run. The manifest
    is the one a write site hands back (gh-1477: the app replay saves it).
    """
    out: list = []
    seen: set = set()
    for cand in candidates:
        rel = _project_rel(root, cand)
        if rel in seen or is_skipped(Path(rel)):
            continue
        seen.add(rel)
        real = root / rel
        if not LK.is_file(
            real,
            LK.check("whether a path _changed_report asks about is there"),
        ):
            continue
        now = _digests(real.read_bytes())
        if rel not in before:
            out.append(("create", rel))
        elif before[rel][1] != now[1]:
            out.append(("update", rel))
        elif before[rel][0] != now[0]:
            out.append(("eol", rel))
    return out


def superseded_advice(root: Path, old: str, new: str) -> str:
    """What to do about a file jm has renamed (gh-1472), for apply and status.

    One sentence for both commands: `upgrade` does the rename while only the
    old file exists; once both do, jm cannot tell which holds the author's
    edits, so merging them is the author's.
    """
    if LK.is_file(
        root / new,
        LK.check("whether a path superseded_advice asks about is there"),
    ):
        return (
            f"{old} is superseded by {new}, which is the file jm maintains."
            f" Merge anything you added to {old} into {new}, then delete"
            f" {old}."
        )
    # gh-2429: a native layout move is one `apply` makes (the build names
    # the new place), so naming `upgrade` sent the reader to the wrong
    # command.
    command = (
        "apply" if (old, new) in _createonly.relocating(root) else "upgrade"
    )
    return (
        f"{old} is now called {new}; jm will not create {new} beside it."
        f" Run `just-makeit {command}` to rename it -- your edits come"
        " along."
    )


def is_skipped(rel: Path) -> bool:
    """True when *rel* is not manifest-owned and must never be compared.

    One predicate rather than the condition written out at each walk. It was
    duplicated in :func:`_sync_missing` and :func:`_status._walk_managed`, and
    a rule expressed twice is the peer pair this codebase keeps rediscovering
    — the `.coverage` case had to be fixed in both to fix it at all.

    *rel* is a path relative to the project root.
    """
    if set(rel.parts) & _SKIP_DIRS or rel.name in _SKIP_FILES:
        return True
    if rel.suffix in _SKIP_SUFFIXES:
        return True
    return rel.name.startswith(_SKIP_PREFIXES)


def _object_kwargs(cfg: dict, comp: str) -> dict:
    """CLI-equivalent kwargs for re-running `object` generation for *comp*."""
    return {
        "state_vars": C.state_vars(cfg, comp),
        "perf": C.is_perf(cfg),
        "arg_type": C.arg_type(cfg, comp),
        "return_type": C.return_type(cfg, comp),
        "array_args": C.array_args(cfg, comp),
        "no_state": C.is_no_state(cfg, comp),
        "no_step": C.is_no_step(cfg, comp),
        # gh-1311: replayed for the sharpest version of gh-542's reason --
        # dropping it here puts back both the `_core.c` and the OBJECT core
        # library, and an OBJECT library with no sources fails CONFIGURE, so
        # the project does not build at all rather than merely regenerating
        # something the manifest asked to remove.
        "header_only": C.is_header_only(cfg, comp),
        # gh-1310: and a family member's header without it renders jm's own
        # `static inline` bodies, each a second definition of a function the
        # family macro defines.
        "core_family": C.core_family(cfg, comp),
        # gh-542: replayed like every other shape key — a manifest key that
        # apply drops regenerates the very method it asked to remove.
        "no_reset": C.is_no_reset(cfg, comp),
        # gh-1117: manifest-only (no CLI flag), so the replay has to carry it
        # explicitly. Without this the temp scaffold's manifest has no
        # `process_global` at all, every module's rendezvous renders empty,
        # and `jm apply` writes a binding with none of it -- while every unit
        # test passes, because they call the emitters with a cfg that HAS the
        # key. Same shape as `destroy` below and gh-542's `no_reset`.
        "process_global": _procglobal.is_process_global(cfg, comp),
        # gh-2316: manifest-only too. Dropped here, the replay scaffolds the
        # `bench_<obj>.py` the object declined, `status` reports it MISSING
        # and `apply` writes it back.
        "no_python_bench": C.is_no_python_bench(cfg, comp),
        # gh-1448: manifest-only, for the reason every key above is. Dropped
        # here, the replayed tree renders every owned fragment SACRED -- the
        # "Hand-patches are preserved" banner and no ownership token -- and
        # `_sync_missing` copies that over the owned file. Both sides of a
        # `status` diff replay the same way, so nothing reported it; the
        # first version of the flip shipped exactly that, under a test that
        # checked the body and not the banner.
        "fragment": C.fragment_kind(cfg, comp),
        "mutable": C.is_mutable(cfg, comp),
        # gh-2215: neither was named here, so the scratch manifest every
        # later replayed render reads said the object did neither. No file
        # measured differently -- both shape only the `_core.h`, which is
        # the author's -- which is why only the signature gate saw it.
        "step_delegates": C.step_delegates(cfg, comp),
        "opaque_state": C.is_opaque_state(cfg, comp),
        "serializable": C.is_serializable(cfg, comp),
        # gh-2470: manifest-and-flag, and the replay names each key -- an
        # unnamed one is silently absent from the scratch manifest.
        "set_state_status_errors": C.set_state_status_errors(cfg, comp),
        "streamable": C.is_streamable(cfg, comp),
        "async_stream": C.is_async_stream(cfg, comp),
        "stream_block_default": (
            C.stream_block_default(cfg, comp)
            if C.is_streamable(cfg, comp)
            else None
        ),
        "init_params": C.init_params(cfg, comp),
        "init_post_parse_impl": C.init_post_parse(cfg, comp),
        "class_name": C.class_name(cfg, comp),
        # gh-509: replay the object-level C constructor override so the
        # regenerated tp_init calls it, not the default <comp>_create.
        "create_fn": C.object_create_fn(cfg, comp),
        # gh-2552: manifest-only. The scaffold's create() takes the trailing
        # `const char **why` from its first render, so a fresh checkout's
        # header, stub and binding agree; `_error.run` below writes the key.
        "create_why": C.object_create_why(cfg, comp),
        # gh-225: pass the RAW depends_on (preserving `{name, link}` tables) so
        # the replayed scaffold re-persists the link flag and the consuming
        # target's link line is regenerated; render paths flatten to names.
        "depends_on": C.depends_on_raw(cfg, comp),
        "opaque_fields": C.opaque_fields(cfg, comp),
        "no_ctor_names": C.no_ctor_names(cfg, comp),
        "controllable_names": C.controllable_names(cfg, comp),
        # gh-1761: manifest-only, like every key above that has no flag.
        "state_str_hints": C.state_str_hints(cfg, comp),
        # gh-2401: manifest-only too; a module's `.pyi` renders from the
        # replayed manifest, which had no state doc without it.
        "state_docs": C.state_docs(cfg, comp),
        "extra_link_libs": C.component_link_entries(cfg, comp),
        "extra_include_dirs": C.component_extra_include_dirs(cfg, comp),
        # gh-541/gh-544: the destructor contract is manifest-only (no CLI
        # flag), so the replay has to carry it explicitly — without this the
        # temp scaffold renders a `void` destructor and the declared
        # name/aliases/error vanish on a fresh checkout.
        "destroy": C.destroy_spec(cfg, comp),
        # gh-1172: the authored class docstring, manifest-only for the same
        # reason `process_global` and `destroy` above are — `jm object` has no
        # `--doc`, so nothing in the reconstructed CLI history carries it and
        # the temp manifest had none. Every module artefact renders from THAT
        # manifest, so the module `.pyi` kept the generic seed and
        # `_sync_aggregates` copied the seed over the real file.
        #
        # And the half that made it survive: `status` copies the project,
        # runs this same replay on the copy, and diffs. A key the replay
        # drops is dropped identically on both sides, so the two agree and
        # `status --check` exits 0 — the checker cannot see a difference it
        # also makes. That is why the fix belongs HERE, in the replay, and
        # not in a post-replay re-render of the one file that showed it.
        "doc": (cfg.get(comp) or {}).get("doc", ""),
        # gh-1997: manifest-only, as `destroy` is -- a repeatable multi-key
        # row has no CLI spelling. Dropped here, the replayed binding has no
        # row for a method the author wrote, and `status` diffs against that.
        "extra_methods": C.extra_methods(cfg, comp),
        # gh-1882: the body itself reaches `_object.run` as `reset_impl_body`,
        # resolved -- but only for the one render that splices it. Every
        # later one (a method's `.pyi`, the module aggregate) asks the
        # SCRATCH manifest whether reset() is the author's, and without the
        # declaration there it answered no and demonstrated a reset the
        # author's body does not do: a doctest that fails. gh-2959: the
        # same for `create_impl` and what a field holds after construction.
        "impl_decl": {
            **Ctx.declared_create_impl(cfg, comp),
            **Ctx.declared_reset_impl(cfg, comp),
        },
        # gh-2215: `jm object --variable-output` adds a method AS it creates
        # the object, and the manifest holds that method as a
        # `[[<obj>.methods]]` row like any other, which `_replay_method`
        # replays. So the shorthand is off here, or the method is added
        # twice; named so the wiring gate reads it as decided.
        "variable_output": False,
        "multi_output": [],
        "method_name": "run",
        "max_out": 0,
        "_hint": True,
        # The replay creates a module's objects in its `objects` order, so
        # appending each one rebuilds that list as declared.
        "before": "",
    }


def _object_ctx(cfg: dict, comp: str, module: str | None) -> dict:
    """Interpolation context for an object's impl body."""
    return {
        "component": comp,
        "Component": _to_title(comp),
        "module": module or "",
        "Module": _to_title(module) if module else "",
        "arg_type": C.arg_type(cfg, comp),
        "return_type": C.return_type(cfg, comp),
    }


def replay_project(
    cfg: dict, temp_root: Path, project_root: Path, *, prefix_checks=True
) -> None:
    """Replay *cfg* into *temp_root* the one way `apply` does -- for anyone.

    The replay is not :func:`_replay` alone: it runs inside the scopes that
    make it correct and affordable, and a caller that skips one gets a
    different tree, or none. #1596's `adopt --packaging` called `_replay`
    bare and could not replay doppler at all: without
    `deferred_module_regen` a module regenerates mid-replay, before a
    component it references has had its capsule property replayed, and
    `resolve_object_ref` refuses ("publishes no capsule"). So every caller
    replays through here, and a test refuses a direct `_replay` call
    anywhere else.

    The scopes, each with its reason at its definition:

    - ``_REPLAYED_CFG`` (gh-2948): the project's manifest, for what jm
      may write in the real tree.
    - ``_DOC_ROOT_OVERRIDE``: docstrings derive from the REAL project's
      sacred ``_core.h`` (its hand-written Doxygen), not the template
      headers scaffolded into the temp tree.
    - ``scratch_writes`` / ``deferred_save`` (gh-698, gh-764): the plain
      dumper and one deferred save for a manifest nobody reads back.
    - the progress output, which names temp paths, is swallowed.
    - ``deferred_module_regen``: one regeneration per module, after every
      member of it -- and everything it references -- is replayed.
    - ``replay_dependency_graph`` (gh-1549): link closures follow the
      complete ``depends_on`` graph, not the part replayed so far.
    """
    from . import _object as _obj_mod

    _obj_mod._DOC_ROOT_OVERRIDE = project_root
    _obj_mod._REPLAYED_CFG = cfg
    try:
        # gh-698: the replay runs one mutating command per method, and each
        # rewrites the whole manifest through tomlkit's comment-preserving
        # path — O(methods x manifest size), which is why doppler's 67 KB
        # manifest never finished. The temp tree has no authored comments
        # to preserve (the replay just dumped it) and its manifest is never
        # copied back (`_SKIP_FILES`), so the plain dumper is correct here.
        # ...and the second quadratic term: every mutating command
        # regenerates its whole module, so replaying N methods regenerated
        # all M objects N times. Coalesced to one flush per module.
        # Order matters: `deferred_module_regen` flushes on exit, and a
        # `with` unwinds in reverse — so it must be entered *after* the
        # redirect, or the flush's progress output (naming temp paths)
        # escapes to the user's terminal, which is exactly what the
        # redirect above exists to prevent.
        # gh-764: `deferred_save` sits *outside* `deferred_module_regen`
        # so it exits later — the module-regen flush itself saves, and
        # those writes must fold into the one deferred flush rather than
        # escaping it. It stays inside `scratch_writes` and the redirect
        # for the same reason `deferred_module_regen` does: its flush
        # writes a manifest and must use the cheap dumper and stay quiet.
        with (
            C.scratch_writes(),
            contextlib.redirect_stdout(io.StringIO()),
            C.deferred_save(),
            _obj_mod.deferred_module_regen(),
            C.replay_dependency_graph(cfg),
        ):
            _replay(cfg, temp_root, project_root)
    finally:
        _obj_mod._DOC_ROOT_OVERRIDE = None
        _obj_mod._REPLAYED_CFG = None
    if prefix_checks:
        prefix_errors(cfg, temp_root, project_root)
    enum_hook_errors(cfg, temp_root, project_root)
    enum_fragment_errors(cfg, project_root)


def prefix_errors(cfg: dict, temp_root: Path, project_root: Path) -> None:
    """Refuse what `[project] c_prefix` cannot render into (gh-1591).

    Asked of the render :func:`replay_project` just made, so `apply` refuses
    before it writes anything and `status` reports the same refusal:

    - a prefix CHANGED or REMOVED after the tree was prefixed -- not migrated;
    - two names deriving one symbol, which cannot both exist;
    - the author's C still spelling the unprefixed names, which would not
      link against the render: `jm upgrade` respells those.
    """
    errors = []
    for comp, had in sorted(CSYM.stray_prefixes(project_root, cfg).items()):
        now = CSYM.prefix(cfg)
        errors.append(
            f"`{comp}`'s C symbols already carry the prefix `{had}`, but "
            + (
                f"[project] c_prefix is now {now!r}"
                if now
                else "[project] c_prefix is no longer set"
            )
            + " -- changing or removing a prefix is not migrated (gh-1650);"
            f" restore c_prefix = {had!r}"
        )
    # Asked of every project: whether a name collides is the detector's
    # answer alone -- with no prefix nothing is renamed, so nothing can
    # (gh-1661), and a gate can prove it rather than this caller assume it.
    # gh-2681: a view constructor stranded in its parent's core by a later
    # `create_core`. Before the collision check, whose advice for it
    # (rename yours) would point at the wrong copy.
    from ._view import stranded_ctors

    errors += stranded_ctors(project_root, cfg)
    clash = [] if errors else CSYM.collisions(project_root, temp_root, cfg)
    if CSYM.prefix(cfg) is not None and not errors:
        errors += CSYM.duplicates(temp_root, cfg)
        # gh-1671: an author-named key naming a symbol the prefix renames --
        # `jm upgrade` will not respell it, so the author must.
        errors += CSYM.author_named(project_root, cfg, temp_root)
        # A collision alone, without the unrenamed list: `jm upgrade` is what
        # that message points to, and on a colliding tree it must not run.
        # Otherwise gh-1653's list: the same strings `jm upgrade` respells --
        # manifest `*_impl` / `type` values and `JM_DEFINE_STEPS` stems too.
        stale = (
            {} if clash else CSYM.unrenamed_all(project_root, cfg, temp_root)
        )
        for rel, names in stale.items():
            errors.append(
                f"{rel} still spells the unprefixed "
                + ", ".join(f"`{n}`" for n in names)
                + f" -- [project] c_prefix = {CSYM.prefix(cfg)!r} renames"
                " every C symbol jm derives, and the C you wrote has to"
                " follow: run `jm upgrade`, which respells it"
            )
    # gh-2459 (gh-2463): a collision with a component's own C found where
    # jm has no record of putting it -- moved by hand, or by a jm older than
    # the record -- says so, rather than naming each symbol twice.
    if clash:
        clash = misplaced_advice(project_root, cfg) or clash
    errors += clash
    if errors:
        C._refuse(errors)


def enum_hook_errors(cfg: dict, temp_root: Path, project_root: Path) -> None:
    """Refuse a hand-written hook spelling an enum name jm renamed (gh-2948).

    Asked of the render :func:`replay_project` just made, as
    :func:`prefix_errors` is, of every directory that has a generated
    binding -- a standalone object's, a module's, a handle's or a
    composer's.
    """
    errors: "list[str]" = []
    for made in INC.src_dirs(temp_root, cfg):
        unit = "\n".join(
            p.read_text(encoding="utf-8")
            for p in LK.files(
                made,
                f"{made.name}_ext*.c",
                why=LK.check("a hook that defines an enum table"),
            )
            if not p.name.endswith(_extrahook.HOOK_SUFFIXES)
        )
        errors += _enumc.hook_errors(
            project_root,
            cfg,
            project_root / made.relative_to(temp_root),
            unit,
        )
    if errors:
        C._refuse(errors)


def refuse_stale_hooks(root: Path) -> None:
    """Refuse the tree a command left if a hook no longer compiles in it.

    gh-2948. `_cli.main` asks this after every command that changes the
    project, whatever it regenerated -- a module's binding or a standalone
    object's -- and `_undo` puts the tree back on the refusal.
    """
    # gh-2947: a hook behind a link is still a hook; a link with nothing
    # to read behind it is not one.
    hooks = [
        p
        for p in LK.rglob(
            INC.src_root(root),
            "*.c",
            why=LK.check("a hook that defines an enum table"),
        )
        if p.name.endswith(_extrahook.HOOK_SUFFIXES)
        and LK.is_file(
            p,
            LK.check("whether a path refuse_stale_hooks asks about is there"),
        )
    ]
    if any(
        "_enum" in p.read_text(encoding="utf-8", errors="replace")
        for p in hooks
    ):
        enum_hook_errors(C.load(root), root, root)


def enum_fragment_errors(cfg: dict, project_root: Path) -> None:
    """Refuse a kept fragment whose enum bodies cannot follow (gh-2948).

    `_docsync.enum_blockers`, asked before `apply` writes anything and so
    that `status` reports the same refusal. A member verb meets it in
    `_docsync.reconcile_fragment`.
    """
    from . import _docsync
    from . import _object as O
    from . import _render as R

    # `status` replays over a copy with the fragments deleted; the user's
    # are where it says.
    kept = Path(O._FRAGMENT_ROOT_OVERRIDE or project_root)
    errors: "list[str]" = []
    for mod in C.modules(cfg):
        if C.is_no_generate_module(cfg, mod):
            continue
        cname = C.module_paths(mod).cname
        ext_dir = INC.src_path(kept, cname, cfg)
        if not any(
            "_enum" in p.read_text(encoding="utf-8", errors="replace")
            for p in LK.files(
                ext_dir,
                f"{cname}_ext_*.c",
                why=LK.check("a fragment that defines an enum table"),
            )
        ):
            continue
        ctxs = O.build_component_ctxs(
            project_root, cfg, mod, C.project_name(cfg)
        )
        unit = O.module_enum_c(ctxs)
        for ctx in ctxs:
            name = INC.fragment_name(
                cname, ctx.get("frag_id", ctx["component"])
            )
            frag = ext_dir / name
            if not LK.is_file(
                frag,
                LK.absent(
                    "whether a path enum_fragment_errors writes or reads is there"
                ),
            ) or (ctx.get("fragment_kind") == C.FRAGMENT_GENERATED):
                continue
            if not C.may_write_module_file(cfg, mod, kept, frag):
                continue
            have, _ = _enumc.migrate(frag.read_text(encoding="utf-8"), unit)
            errors += [
                f"{frag.relative_to(kept).as_posix()}: {why}"
                for why in _docsync.enum_blockers(
                    have, R.render_module_ext_fragment(ctx)
                )
            ]
    if errors:
        C._refuse(errors + [_docsync.ENUM_KEPT_FIX])


def _cmake_is_jms(real: str, rendered: str, comp: str, cfg: dict) -> bool:
    """Whether *real* is the CMakeLists jm renders as *rendered* for *comp*:
    byte for byte, or -- where `apply` reconciles the file (gh-271) -- that
    render with only the riders jm itself keeps put back. A hand-owned file
    (gh-275) is not shown to be jm's by this (gh-2459)."""
    if real == rendered:
        return True
    if comp not in _reconciled_cmake_dirs(cfg) or _is_hand_owned_object_cmake(
        real, comp, rendered=rendered
    ):
        return False
    include_dirs = list(C.component_extra_include_dirs(cfg, comp))
    return _reconciled_object_core_cmake(
        real, rendered, comp, include_dirs
    ) == (real)


def _refuse_unverified_moves(
    root: Path, cfg: dict, only: "str | None"
) -> None:
    """Refuse a move jm cannot show is out of its own directory (gh-2459).

    A former place is computed from jm's record of what it last applied
    (`_incpath.applied`); before anything moves out of one, the record is
    checked against the tree. The component's CMakeLists at the recorded
    place must be the one jm renders there for it (:func:`_cmake_is_jms`,
    against a replay of the recorded manifest, and of the current one) --
    a vendored directory, or another project's copy, is not, and neither is
    a place a hand-edited or stale record names. Then the author's files
    beside the verified core move with it.

    Also refused here: ``--only`` with a move pending -- moving is a
    whole-project step, recorded by a full `apply`. `jm upgrade`, which
    makes the same moves, asks this too.
    """
    by_name = INC.relocations_by_name(root)
    pending = {
        n: [
            p
            for p in pairs
            if LK.is_file(
                root / p[0],
                LK.absent(
                    "whether a path _refuse_unverified_moves writes or reads is there"
                ),
            )
        ]
        for n, pairs in by_name.items()
    }
    pending = {n: v for n, v in pending.items() if v}
    if only is not None and pending:
        C._refuse(
            [
                f"`--only {only}` cannot run while files are waiting to move"
                f" ({', '.join(sorted(pending))}): moving is a whole-project"
                " step, recorded by a full apply. Run `jm apply` (gh-2459)"
            ]
        )
    errors: "list[str]" = []
    unplaced = INC.unplaced(cfg)
    hand = {
        C.module_paths(m).cname
        for m in C.modules(cfg)
        if C.is_no_generate_module(cfg, m)
    }
    applied_cfg = INC.applied(cfg)
    # Every component whose source directory the record puts elsewhere, and
    # whose recorded directory holds anything: jm moves out of it only when
    # it can show the files there are its own.
    suspect = [
        n
        for n in INC.native_names(cfg)
        if n not in unplaced
        and n not in hand
        and INC.src_dir(n, applied_cfg) != INC.src_dir(n, cfg)
        and LK.is_dir(
            d := INC.src_path(root, n, applied_cfg),
            LK.absent(
                "whether a path _refuse_unverified_moves writes or reads is there"
            ),
        )
        and LK.files(
            d,
            "*",
            why=LK.writes("the files a layout move takes from a directory"),
        )
    ]
    if suspect and C.build_system(cfg) == "cmake":
        renders: "dict[str, list[str]]" = {n: [] for n in suspect}
        # What jm renders for each at its recorded place, under the recorded
        # manifest -- and under the current one, whose CMakeLists text a
        # project placed by a jm older than the record carries (0.119 nested
        # its headers and tests, not its C).
        for owner in (applied_cfg, cfg):
            with tempfile.TemporaryDirectory(prefix="jm-placed-") as tmp:
                t2 = Path(tmp) / C.project_name(cfg)
                replay_project(owner, t2, root, prefix_checks=False)
                for name in suspect:
                    rel = INC.src_rel(name, "CMakeLists.txt", owner)
                    if LK.is_file(
                        t2 / rel,
                        LK.absent(
                            "whether a path _refuse_unverified_moves writes or reads is there"
                        ),
                    ):
                        renders[name].append(
                            (t2 / rel).read_text(encoding="utf-8")
                        )
        recorded = INC.APPLIED_LAYOUT in (cfg.get("project") or {})
        for name in suspect:
            rel = INC.src_rel(name, "CMakeLists.txt", applied_cfg)
            real = root / rel
            text = (
                real.read_text(encoding="utf-8")
                if LK.is_file(
                    real,
                    LK.absent(
                        "whether a path _refuse_unverified_moves writes or reads is there"
                    ),
                )
                else ""
            )
            if any(
                _cmake_is_jms(text, r, name, applied_cfg)
                for r in renders[name]
            ):
                continue
            where = (
                f"jm's record says it last placed `{name}` at"
                f" {INC.src_dir(name, applied_cfg)}/"
                if recorded
                else f"jm has no record of placing `{name}` (the project was"
                " last applied by a jm before the record), so it reads"
                f" {INC.src_dir(name, applied_cfg)}/ as its last place"
            )
            fix = (
                "The record may be stale: correct or delete `[project]"
                " applied_layout` / `[module.X] applied_package`, or move"
                " the files yourself. If it is only out of date, restore the"
                " layout or package it records, run `jm apply`, then change"
                " it again"
                if recorded and _placement_changed(applied_cfg, cfg, name)
                # No record, or one the layout and package still match: the
                # CMakeLists differs from the render through some other
                # edit (a `depends_on`, say), which is what to undo.
                else "Undo the manifest edits made since the last apply, run"
                " `jm apply` once on this version, then redo them; or move"
                " the files yourself"
            )
            errors.append(
                f"{where}, and the manifest puts it at"
                f" {INC.src_dir(name, cfg)}/ -- but {rel} is not the"
                " CMakeLists jm renders there, so jm cannot show those files"
                f" are its own and moves none of them. {fix} (gh-2459)"
            )
    if errors:
        C._refuse(errors)


def _placement_changed(applied_cfg: dict, cfg: dict, name: str) -> bool:
    """Whether *name*'s layout or module ``package`` differs between the
    recorded manifest *applied_cfg* and *cfg* (gh-2459): the edit a move
    refusal tells the author to restore, when it is the one made."""
    if INC.layout(applied_cfg) != INC.layout(cfg):
        return True
    module = C.component_module(cfg, name) or next(
        (m for m in C.modules(cfg) if C.module_paths(m).cname == name), None
    )
    return module is not None and C.module_package_resolved(
        applied_cfg, module
    ) != C.module_package_resolved(cfg, module)


def _kind_cnames(cfg: dict) -> "set[str]":
    """The cnames of the ``kind`` modules (handle, capsule, composer): their
    ``<cname>_core.h`` is their backing's, the author's by design."""
    return {
        C.module_paths(m).cname
        for m in C.modules(cfg)
        if (cfg.get("module", {}).get(m) or {}).get("kind")
    }


def _never_placed(
    root: Path, cfg: dict, name: str, kinds: "set[str]"
) -> "bool | None":
    """Whether jm has never put *name* where *cfg* puts it (gh-2459).

    Where that is its module's package -- its source directory is not the
    flat ``native/src/<name>`` -- jm's record decides, which nothing in the
    tree can fool (`_incpath.placed`): a member is placed when its module's
    ``applied_objects`` names it. ``None`` when the module's record predates
    that key: unknown, so :func:`_refuse_unowned_new_places` asks the tree
    to show it -- the CMakeLists there must be jm's render.

    At the flat place (every component in the flat and mirrored layouts, a
    standalone one under nested) there is no record to read, and it is the
    tree: the file jm writes there first and keeps -- the sacred
    ``<name>_core.c`` (a header-only component's ``<name>_core.h``; a kind
    module's binding, which owns no core) -- is absent, and the root
    ``CMakeLists.txt`` does not wire that directory in jm's own blocks. A
    component whose core was deleted to be rendered again (`jm
    regenerate`, a deleted directory) is still wired there: that is jm's
    place, put back. Read only to decide what is asked before writing;
    nothing is moved on it. The `make` backend has no wiring to read, and
    is never asked."""
    if not INC.at_flat_place(name, cfg):
        known = INC.placed(cfg, name)
        return None if known is None else not known
    if C.build_system(cfg) != "cmake":
        return False
    if name in kinds:
        first = INC.src_path(root, name, cfg) / f"{name}_ext.c"
    elif name in C.components(cfg) and C.is_header_only(cfg, name):
        first = INC.core_h(root, name, cfg)
    else:
        first = INC.src_path(root, name, cfg) / f"{name}_core.c"
    if LK.is_file(
        first, LK.check("whether a path _never_placed asks about is there")
    ):
        return False
    top = root / "CMakeLists.txt"
    if not LK.is_file(
        top, LK.check("whether a path _never_placed asks about is there")
    ):
        return True
    line = INC.subdir_line(name, cfg).rstrip("\n")
    # jm's own wiring is the run under its sentinels; the same line the
    # author appends elsewhere (wiring a vendored directory) is theirs.
    text = top.read_text(encoding="utf-8")
    for sentinel in (_COMPONENTS_ANCHOR, _MODULES_ANCHOR):
        at = text.find(sentinel)
        if at < 0:
            continue
        start = text.index("\n", at) + 1
        end = text.find("\n# ──", start)
        run = text[start : end if end >= 0 else len(text)]
        if re.search(rf"^[ \t]*{re.escape(line)}[ \t]*$", run, re.M):
            return False
    return True


def _new_places(
    root: Path, cfg: dict
) -> "dict[str, tuple[list[tuple[str, bytes]], bool]]":
    """What already sits at each component's NEW place, before anything
    moves (gh-2459): per component with a move pending, or one jm has never
    put where the manifest puts it (:func:`_never_placed`), the files
    directly in its source and header directories -- project-relative path
    and bytes -- and whether its placement is unknown and must be shown
    (:func:`_never_placed` returning ``None``)."""
    by_name = INC.relocations_by_name(root)
    # Per component, the directories its waiting moves land in.
    landing: "dict[str, set[Path]]" = {}
    for n, pairs in by_name.items():
        for o, dest in pairs:
            if LK.is_file(
                root / o,
                LK.absent(
                    "whether a path _new_places writes or reads is there"
                ),
            ):
                landing.setdefault(n, set()).add((root / dest).parent)
    hand = {
        C.module_paths(m).cname
        for m in C.modules(cfg)
        if C.is_no_generate_module(cfg, m)
    }
    kinds = _kind_cnames(cfg)
    out: "dict[str, list[tuple[str, bytes]]]" = {}
    for name in INC.native_names(cfg):
        if name in hand:
            continue
        # A component with moves waiting is new where they land (a switch
        # can move its tests alone, and a project placed before the record
        # already has its headers here); one jm never put here is new in
        # both its directories.
        own = {
            INC.src_path(root, name, cfg),
            INC.path(root, INC.core_dir(name, cfg), cfg),
        }
        if name in landing:
            dirs = sorted(own & landing[name])
        else:
            never = _never_placed(root, cfg, name, kinds)
            if never is False:
                continue
            dirs = sorted(own)
        files: "list[tuple[str, bytes]]" = []
        for d in dirs:
            if LK.is_dir(
                d,
                LK.absent(
                    "whether a path _new_places writes or reads is there"
                ),
            ):
                files += [
                    (f.relative_to(root).as_posix(), f.read_bytes())
                    for f in LK.files(
                        d,
                        "*",
                        why=LK.writes(
                            "the files a layout move brings to a directory"
                        ),
                    )
                ]
        out[name] = (files, name not in landing and never is None)
    return out


def _refuse_unowned_new_places(
    root: Path,
    temp_root: "Path | None",
    cfg: dict,
    new: "dict[str, tuple[list[tuple[str, bytes]], bool]]",
) -> None:
    """Refuse to write a component into a new place that already held files
    jm cannot show are its own (gh-2459).

    A new source directory (:func:`_new_places`) must have been empty, or
    every file in it one jm's replay renders there for the component, byte
    for byte. A sacred ``<name>_core.c`` / ``<name>_core.h`` already sitting
    at a new place is always someone else's: jm writes it once, when it
    creates the component, and never into a directory that has one. Nothing
    is matched by name or pattern: a vendored ``native/src/third_party/fir``
    -- whatever its CMakeLists says -- is not what jm renders, so it is
    never written into. In a header directory jm writes only the headers it
    names, never building the directory, so there the sacred core header and
    each header jm renders are asked, and an author's other headers are
    left as they are (a kind module's core header is its backing's).

    With *temp_root* None (before the render), only the sacred cores are
    asked: they need no render to be someone else's.

    A member whose module's record predates ``applied_objects`` (placement
    unknown, :func:`_never_placed`) is shown to be jm's by its CMakeLists
    instead -- jm's render there (:func:`_cmake_is_jms`) -- and is recorded
    by this apply; anything else is refused with what to do.
    """
    kinds = _kind_cnames(cfg)
    errors: "list[str]" = []
    for name, (files, unknown) in new.items():
        rel = INC.src_rel(name, "CMakeLists.txt", cfg)
        # Unknown placement with a CMakeLists there: it must be jm's
        # render. With none, nothing of jm's is there to show, and the
        # place is asked as a new one, below.
        if unknown and LK.is_file(
            root / rel,
            LK.check(
                "whether a path _refuse_unowned_new_places asks about is there"
            ),
        ):
            if temp_root is None:
                continue
            real, mine = root / rel, temp_root / rel
            if (
                LK.is_file(
                    real,
                    LK.check(
                        "whether a path _refuse_unowned_new_places asks about is there"
                    ),
                )
                and LK.is_file(
                    mine,
                    LK.check(
                        "whether a path _refuse_unowned_new_places asks about is there"
                    ),
                )
                and _cmake_is_jms(
                    real.read_text(encoding="utf-8"),
                    mine.read_text(encoding="utf-8"),
                    name,
                    cfg,
                )
            ):
                continue
            errors.append(
                f"jm has no record of placing `{name}` in"
                f" {INC.src_dir(name, cfg)}/ (the project, or its module, was"
                " last applied before jm recorded what it placed), and"
                f" {rel} is not the CMakeLists jm renders there, so it cannot"
                " show the directory is its own. If it is jm's, restore the"
                " layout and package you last applied, run `jm apply` once"
                " on this version, then change them again; if it is not,"
                " move it, or choose another name or module package"
                " (gh-2459)"
            )
            continue
        headers = INC.rel(INC.core_dir(name, cfg), cfg) + "/"
        sacred = {
            INC.src_rel(name, f"{name}_core.c", cfg),
            INC.core_rel(name, cfg),
        }
        bad = []
        for rel, data in files:
            # jm's own contract with the author: the hooks it includes by
            # name and never writes (`_extrahook.KEPT_SUFFIXES`) may be
            # staged before the component exists.
            if rel.endswith(_extrahook.KEPT_SUFFIXES):
                continue
            if temp_root is None:
                # Before the render: only a sacred core is asked.
                if rel in sacred and name not in kinds:
                    bad.append(rel)
                continue
            mine = temp_root / rel
            # In a header directory jm writes only the headers it names; a
            # header of the author's beside them (a foreign type's, or one
            # a move from an ancestor directory left where its include finds
            # it) is never written over and never built, so only a sacred
            # core header, or one jm renders there, is asked of it.
            # A kind module's directories hold the author's backing beside
            # jm's binding by design: only what jm renders there is asked.
            if name in kinds and not LK.is_file(
                mine,
                LK.check(
                    "whether a path _refuse_unowned_new_places asks about is there"
                ),
            ):
                continue
            if (
                rel.startswith(headers)
                and not LK.is_file(
                    mine,
                    LK.check(
                        "whether a path _refuse_unowned_new_places asks about is there"
                    ),
                )
                and rel not in sacred
            ):
                continue
            if (
                (rel in sacred and name not in kinds)
                or not LK.is_file(
                    mine,
                    LK.check(
                        "whether a path _refuse_unowned_new_places asks about is there"
                    ),
                )
                or mine.read_bytes() != data
            ):
                bad.append(rel)
        if bad:
            errors.append(
                f"`{name}` goes in {INC.src_dir(name, cfg)}/ and {headers},"
                f" which already hold {', '.join(bad)} -- files jm does not"
                " render there for it, so it cannot show they are its own"
                " and writes nothing into them. Move them, or choose another"
                " name or module package (gh-2459)"
            )
    if errors:
        # A component jm finds elsewhere -- moved by hand, or by a jm older
        # than the record -- is named as that, which is what to fix.
        C._refuse(misplaced_advice(root, cfg) or errors)


def misplaced_advice(root: Path, cfg: dict) -> "list[str]":
    """One sentence per file at a place jm has no record of putting it
    (`_incpath.misplaced`): where it is, where the manifest puts it, what
    to do. Empty when there is none."""
    return [
        f"{found} belongs to `{name}`, but jm has no record of placing it"
        f" there, and the manifest puts it at {want}: move it there, with"
        " the files beside it, or declare the layout or package it was"
        " placed under (gh-2459)"
        for name, found, want in INC.misplaced(root, cfg)
    ]


def _replay(cfg: dict, temp_root: Path, project_root: Path) -> None:
    """Re-run the full scaffold for *cfg* into the pristine *temp_root*.

    *project_root* is the source project (not the temp) — `impl_file`
    paths in the TOML are resolved relative to it."""
    from . import (
        _capsule,
        _composer,
        _function,
        _handle,
        _method,
        _module,
        _new,
        _object,
        _property,
        _view,
        _warning,
        _error,
    )

    project = C.project_name(cfg)
    mods = C.modules(cfg)
    module_owned = {o for m in mods for o in C.module_objects(cfg, m)}
    standalone = [c for c in C.components(cfg) if c not in module_owned]

    _new.run(
        project,
        temp_root,
        [],
        [],
        # gh-2215: every parameter `_new.run` takes is named in this call,
        # and `tests/test_manifest_wiring_gate.py` refuses one that is not --
        # derived from the signature, so a key added there is a decision
        # here, never a silent default. These seven are the CLI's shorthand
        # for objects and modules created WITH the project; the replay
        # creates none here (each is replayed below through its own
        # command), so they are inert, and named as such.
        modules=[],
        mutable=False,
        no_step=False,
        no_reset=False,
        no_state=False,
        arg_type="float _Complex",
        return_type=None,
        # gh-2215: the `[project]` dependency keys, as declared, so the
        # replay's manifest is the project's own.
        find_packages=cfg.get("project", {}).get("find_packages"),
        pkg_modules=cfg.get("project", {}).get("pkg_modules"),
        # ...except `c_deps`: each is one `add_subdirectory` line, and its
        # one writer on `apply` is `_splice_cmake_components`, which
        # prepends it from the SOURCE manifest. Rendered into the replay as
        # well, the line would sit wherever `_new.run` put it and be kept
        # there instead -- two writers of one block (gh-1985's order test
        # measures it).
        c_deps=None,
        platforms=cfg.get("project", {}).get("platforms"),
        # The replay writes one manifest whatever layout the project uses:
        # it is scratch, never read back (`_SKIP_FILES`), and its writers
        # take the plain single-file path (gh-698).
        fragments=False,
        build_system=C.build_system(cfg),
        perf=C.is_perf(cfg),
        pytest_=C.is_pytest(cfg),
        pytest_benchmark_=C.is_pytest_benchmark(cfg),
        # gh-1368: `platforms` (above) no longer changes what is rendered.
        # gh-960: and the same C-formatting opt-in, so the replay renders its
        # own `.clang-format`. Without it the replay had none, `run` copied
        # the real one in, and the file `status` compared was therefore the
        # project's own — equal by construction, so an out-of-date style file
        # could never be reported. Both keys, not just the opt-in: `_new.run`
        # would otherwise fill in the default command for a project that
        # declares its own.
        c_style=C.c_style(cfg),
        c_format_command=cfg.get("project", {}).get("c_format_command"),
        # gh-1583: the schema decides the header layout; a replay in any
        # other layout would put every header somewhere the project has none.
        schema=C.schema_version(cfg),
        # gh-1591: and the C symbol prefix, for the same reason: a replay that
        # renders bare names makes the real project's prefixed ones "missing".
        c_prefix=C.c_prefix(cfg),
        # gh-2083: and the real version, for the same reason. Rendered at the
        # `new` default, the replay's Doxyfile and bootstrap.toml read as
        # `0.1.0` and disagree with an in-sync project, and `apply` materialised
        # a missing copy at `0.1.0`. The stamp below only reached the manifest.
        version=C.project_version(cfg),
        # gh-2423: and the native layout, for the same reason: a replay that
        # renders the tests flat makes a mirrored project's "missing".
        layout=(cfg.get("project") or {}).get("layout"),
    )
    # Stamp the real project's version so generated files (pyproject, .pyi)
    # carry it rather than the `new` default.
    tcfg = C.load(temp_root)
    tcfg["project"]["version"] = C.project_version(cfg)
    # gh-353: carry the top-level [[enum]] SSOT into the temp manifest so a
    # replayed `jm function` with an enum param validates the name (and renders
    # the enum tables) against the same declared enums as the real project.
    if cfg.get("enum"):
        tcfg["enum"] = cfg["enum"]
    # gh-554: likewise carry the [codec.X] SSOT so a replayed codec-pack method
    # resolves its `codec` against the same declared table as the real project.
    if cfg.get("codec"):
        tcfg["codec"] = cfg["codec"]
    # gh-393: carry [project.bench] so the replayed scaffold honours the
    # project's configured benchmark block_sizes (#390) — otherwise a new
    # object materialised by `jm apply` reintroduces the default _1k suite.
    bench = cfg.get("project", {}).get("bench")
    if bench:
        tcfg["project"]["bench"] = bench
    C.save(temp_root, tcfg)

    # `new` with no objects writes the minimal package __init__.py; the
    # first standalone object is what generates the full one (DLL-dir
    # preamble included). Drop the placeholder so that object regenerates
    # it exactly as a normal scaffold would.
    if standalone:
        (temp_root / "src" / project / "__init__.py").unlink(missing_ok=True)

    for mod in mods:
        if C.is_no_generate_module(cfg, mod):
            continue
        # gh-286: a capsule module has no object-group scaffold — generate its
        # binding / CMake / .pyi directly from the manifest instead.
        if C.is_capsule_module(cfg, mod):
            _capsule.materialize(cfg, temp_root, mod)
            continue
        # gh-287: a composer module emits its OO-type binding / CMake / .pyi
        # directly from the manifest (no object-group scaffold).
        if C.is_composer_module(cfg, mod):
            _composer.materialize(
                cfg, temp_root, mod, project_root=project_root
            )
            continue
        # gh-306: a handle module emits its typed-class binding / CMake / .pyi
        # directly from the manifest (no object-group scaffold).
        if C.is_handle_module(cfg, mod):
            _handle.materialize(cfg, temp_root, mod, project_root=project_root)
            continue
        # gh-523: `package` must reach the temp scaffold *at module-creation
        # time* -- it decides where every Python artifact is written.
        # gh-645: `doc` is read at module-creation time too (it renders the
        # re-export __init__.py's docstring). This is the gh-663 shape: a
        # new manifest key silently dropped by the replay.
        #
        # gh-2215: and every other key `_module.run` takes, named here. The
        # `extra_*` keys and `functions_in_core` used to be copied into the
        # temp manifest after this call, by a second writer of the same
        # table; `_module.run` persists each exactly as `jm module` does, so
        # the one call is the one writer. gh-247: `functions_in_core` must
        # be in the temp manifest before the function replay below, which it
        # now is from the module's first save.
        _module.run(
            temp_root,
            mod,
            extra_include_dirs=C.extra_include_dirs(cfg, mod),
            extra_link_libs=C.module_link_entries(cfg, mod),
            extra_types=C.extra_types(cfg, mod),
            functions_in_core=C.functions_in_core(cfg, mod),
            package=C.module_package(cfg, mod),
            doc=C.module_doc(cfg, mod),
            # gh-1463: at creation too, so a module with no members yet still
            # renders its CMake guard in the temp tree.
            platforms=cfg.get("module", {}).get(mod, {}).get("platforms"),
        )

    # Seed _extra.c files from the real project so _regenerate_module()
    # detects and re-includes them in the temp aggregator.
    # gh-543: standalone objects gained the same hook, so seed them too --
    # otherwise the temp render drops the #include and apply reports the real
    # project's correctly-wired _ext.c as drift.
    for cname in [C.module_paths(m).cname for m in mods] + list(standalone):
        src_dir = INC.src_path(project_root, cname, cfg)
        dst_dir = INC.src_path(temp_root, cname, cfg)
        if LK.is_dir(
            src_dir,
            LK.absent("whether a path _replay writes or reads is there"),
        ):
            dst_dir.mkdir(parents=True, exist_ok=True)
            for extra in LK.files(
                src_dir,
                "*_extra.c",
                why=LK.check("a hand-written hook the replay carries"),
            ):
                shutil.copy2(extra, dst_dir / extra.name)

    for comp in standalone:
        octx = _object_ctx(cfg, comp, None)
        sec = cfg.get(comp, {})
        impl = _resolve_impl(sec, octx, project_root, f"object {comp}")
        create_impl = _resolve_impl(
            sec,
            octx,
            project_root,
            f"object {comp} create",
            impl_key="create_impl",
            impl_file_key="create_impl_file",
        )
        reset_impl = _resolve_impl(
            sec,
            octx,
            project_root,
            f"object {comp} reset",
            impl_key="reset_impl",
            impl_file_key="reset_impl_file",
        )
        destroy_impl = _resolve_impl(
            sec,
            octx,
            project_root,
            f"object {comp} destroy",
            impl_key="destroy_impl",
            impl_file_key="destroy_impl_file",
        )
        _object.run(
            temp_root,
            comp,
            None,
            # gh-856: the SOURCE manifest's methods. The temp tree has not
            # replayed them yet, so `exit` cannot resolve against it.
            declared_methods=C.methods(cfg, comp),
            impl_body=impl,
            create_impl_body=create_impl,
            reset_impl_body=reset_impl,
            destroy_impl_body=destroy_impl,
            **_object_kwargs(cfg, comp),
        )
    for mod in mods:
        if C.is_no_generate_module(cfg, mod):
            continue
        for comp in C.module_objects(cfg, mod):
            octx = _object_ctx(cfg, comp, mod)
            sec = cfg.get(comp, {})
            impl = _resolve_impl(sec, octx, project_root, f"object {comp}")
            create_impl = _resolve_impl(
                sec,
                octx,
                project_root,
                f"object {comp} create",
                impl_key="create_impl",
                impl_file_key="create_impl_file",
            )
            reset_impl = _resolve_impl(
                sec,
                octx,
                project_root,
                f"object {comp} reset",
                impl_key="reset_impl",
                impl_file_key="reset_impl_file",
            )
            destroy_impl = _resolve_impl(
                sec,
                octx,
                project_root,
                f"object {comp} destroy",
                impl_key="destroy_impl",
                impl_file_key="destroy_impl_file",
            )
            _object.run(
                temp_root,
                comp,
                mod,
                impl_body=impl,
                create_impl_body=create_impl,
                reset_impl_body=reset_impl,
                destroy_impl_body=destroy_impl,
                # gh-860: the module-object replay, the sibling of the
                # standalone site above. Same reason, same source: the temp
                # tree has not replayed this object's methods yet. Set at
                # the CALL SITE rather than in _object_kwargs, which is
                # shared with callers that do not want it.
                declared_methods=C.methods(cfg, comp),
                **_object_kwargs(cfg, comp),
            )

    # gh-2116: the objects the replay scaffolded above -- a `no_generate`
    # module's are not among them, so none of their members is replayed.
    all_comps = C.object_order(cfg)

    # gh-504: one replay per member, reused for both an object's members and a
    # view's own (via view=). `view` routes _property.run/_method.run onto the
    # named view; "" is the object itself.
    def _replay_method(comp, mod, m, view=""):
        mctx = _object_ctx(cfg, comp, mod) | {"method": m["name"]}
        m_impl = _resolve_impl(m, mctx, project_root, f"{comp}.{m['name']}")
        _method.run(
            temp_root,
            comp,
            m["name"],
            mod,
            m.get("arg_type", "void"),
            m.get("return_type", "float _Complex"),
            truthy(m.get("variable_output")),
            list(m.get("multi_output", [])),
            # gh-432: pass params through as full dicts — the old
            # (name, type, default) tuple flattening silently dropped every
            # other per-param key (capsule, header, out) on the replay path.
            # gh-2208: `C.load` has already read `extra_args` as `params`.
            params=[dict(p) for p in m.get("params", [])],
            out_type=m.get("out_type"),
            out_divisor=int(m.get("out_divisor", 1)),
            batch=truthy(m.get("batch")),
            # gh-2215: `jm method --no-bench` writes `bench = false`.
            no_bench=not C._truthy(m.get("bench", True)),
            impl_body=m_impl,
            none_on_empty=truthy(m.get("none_on_empty")),
            strict=truthy(m.get("strict")),  # gh-1426 B
            error_on_empty=truthy(m.get("error_on_empty")),
            # gh-2012: named one by one like every key here, or the replay
            # declares a `size_t` kernel over a signed `_core.c` and drops
            # the refusal the binding raises.
            count_type=m.get("count_type", ""),
            error_sentinel=m.get("error_sentinel", ""),
            result_fields=list(m.get("result_fields", [])),
            max_results=int(m.get("max_results", 64)),
            single=truthy(m.get("single")),
            record_name=m.get("record_name", ""),
            record_module=m.get("record_module", ""),
            record_doc=m.get("record_doc", ""),
            # gh-788: dropping this made the replay disagree with the manifest
            # about the method's very SHAPE, not just a detail — without it
            # `result_fields` reads as the list-of-records form and apply
            # rewrote the header prototype to `(state, size_t *result, size_t
            # max_results)`, over a `_core.c` definition still using the
            # record one. gh-632's replace-by-name warning is what surfaced
            # it; before that it would have landed silently.
            record_dtype=m.get("record_dtype", ""),
            consumed_fn=m.get("consumed_fn", ""),  # gh-2204
            # gh-1312: forwarded EXPLICITLY, like record_dtype above and
            # for the same reason -- this loop names keys one by one, so
            # an unnamed one is silently absent and the replayed method
            # loses its shape.
            borrow=truthy(m.get("borrow")),
            borrow_count=m.get("borrow_count", ""),
            borrow_writeable=truthy(m.get("borrow_writeable")),
            # gh-1418: same rule, same reason. Dropped here, `apply` would
            # rebuild a borrow whose NULL raises one blanket ValueError
            # again -- exit 0, and end-of-stream back to being an error.
            status_fn=m.get("status_fn", ""),
            releases=m.get("releases") or None,  # gh-1426 A
            release_count=m.get("release_count", ""),
            status_errors=m.get("status_errors") or None,
            py_return_type=m.get("py_return_type", ""),
            max_out=int(m.get("max_out", 0)),
            varargs=truthy(m.get("varargs")),
            manual_stub=truthy(m.get("manual_stub")),
            pass_capacity=truthy(m.get("pass_capacity")),
            exact_max_out=truthy(m.get("exact_max_out")),
            count_default=m.get("count_default", ""),
            count_name=m.get("count_name", ""),
            no_count=truthy(m.get("no_count")),  # gh-2233
            out_cols=str(m.get("out_cols", "") or ""),
            short_out=truthy(m.get("short_out")),
            nogil=truthy(m.get("nogil")),
            status_return=truthy(m.get("status_return")),
            # gh-805 §A2/§B. `apply` enumerates method keys ONE BY ONE, so a
            # key not named here is silently absent from the replay — which
            # is how a previous key made `apply` rewrite the sacred _core.h
            # prototype to the wrong shape.
            fn=m.get("fn", ""),
            max_out_fn=m.get("max_out_fn", ""),  # gh-2680
            error_negative=truthy(m.get("error_negative")),
            # gh-2574: named here like every key, or the replay declares
            # the kernel without its trailing `const char **why`.
            why=C._truthy(m.get("why")),
            # gh-2584: likewise, or the replay drops `int *status`.
            status_out=C._truthy(m.get("status_out")),
            error=m.get("error", ""),
            error_message=m.get("error_message", ""),
            doc=m.get("doc", ""),
            from_apply=True,
            author_root=project_root,  # gh-1951
            view=view,
            codec=m.get("codec", ""),
            sink_fn=m.get("sink_fn", ""),
            # gh-1011: every argument above turned an absent manifest key
            # into a default, so `run` can no longer see what the entry
            # actually said. The entry's own keys ARE that fact, and this is
            # the only place still holding them.
            declared=frozenset(m),
        )

    def _replay_property(comp, mod, p, view=""):
        _property.run(
            temp_root,
            comp,
            p["name"],
            mod,
            p.get("type") or p.get("ctype", "size_t"),
            C._truthy(p.get("writable")),
            field=truthy(p.get("field")),
            buf_field=p.get("buf_field", ""),
            len_field=p.get("len_field", "n"),
            valid_field=p.get("valid_field", ""),
            expr=p.get("expr", ""),
            doc=p.get("doc", ""),
            view=view,
            enum=p.get("enum", ""),  # gh-519
            value_type=p.get("value_type", ""),  # gh-543
            count_fn=p.get("count_fn", ""),
            key_fn=p.get("key_fn", ""),
            value_fn=p.get("value_fn", ""),
            codec=p.get("codec", ""),  # gh-554
            entry_fn=p.get("entry_fn", ""),
            capsule=p.get("capsule", ""),  # gh-788
            # gh-2215: what the published pointer IS (gh-1235). Dropped, the
            # replay's producer publishes over `expr` with no declared type,
            # and a consumer's `object` reference refuses it.
            capsule_type=p.get("capsule_type", ""),
            py_type=p.get("py_type", ""),  # gh-2347
            entry_type=p.get("entry_type", ""),
            type_field=p.get("type_field", ""),
            count_field=p.get("count_field", ""),
            value_field=p.get("value_field", ""),
            # gh-2182: a refusing setter. Keys are forwarded one by one, so
            # one not named here is silently absent from the replay.
            error=p.get("error", ""),
            error_message=p.get("error_message", ""),
            # gh-2538: a getter that can fail.
            getter_status=truthy(p.get("getter_status")),
            # gh-2543: a writable property's getter failure.
            getter_error=p.get("getter_error", ""),
            getter_error_message=p.get("getter_error_message", ""),
        )

    # gh-1411: the record declarations FIRST, and into the temp manifest
    # rather than through a command. Every member that references one
    # resolves it by reading the manifest it is being replayed into, so
    # a method replayed before its record sees no declaration at all and
    # the renderer dies on `_CTYPE_META['iq16_t']`.
    #
    # That is what shipped in 0.79.0: `jm method` wrote `arg_type =
    # "iq16_t[]"` happily and `jm apply` on the same manifest refused it,
    # so gh-1405's feature never worked on the manifest-first path its
    # adopter uses. Same ordering rule `jm script` needed in gh-1407.
    #
    # gh-2889: EVERY component's, before any member: a `single` method may
    # return another component's declared struct (`C.record_scope`), and
    # the standalone objects replay before the module ones.
    _with_records = [c for c in all_comps if C.records(cfg, c)]
    if _with_records:
        _temp_cfg = C.load(temp_root)
        for comp in _with_records:
            _temp_cfg.setdefault(comp, {})["records"] = [
                dict(r) for r in C.records(cfg, comp)
            ]
        C.save(temp_root, _temp_cfg)
    for comp in all_comps:
        mod = C.component_module(cfg, comp)
        # gh-1426 C: properties FIRST. A method may now reference a
        # property in a status message (`{capacity}`), and a property
        # never references a method -- so this is the dependency
        # order, not a preference. Replayed the other way round the
        # declaration is refused as out of scope in the scratch tree,
        # while the same command succeeds against the real project.
        for p in C.properties(cfg, comp):
            _replay_property(comp, mod, p)
        for m in C.methods(cfg, comp):
            _replay_method(comp, mod, m)
        # gh-481. Without this replay a declared warning never reaches a fresh
        # checkout: the object is scaffolded with no warnings and nothing puts
        # them back. That is the exact failure this feature exists to fix —
        # delete-the-fragment-and-apply is jm's own sanctioned migration
        # mechanic, so the manifest has to be able to rebuild the glue alone.
        for w in C.warnings(cfg, comp):
            _warning.run(
                temp_root,
                comp,
                w["condition"],
                w["message"],
                module=mod,
                category=w.get("category", "UserWarning"),
                after=w.get("after", "__init__"),
                stacklevel=int(w.get("stacklevel", 1) or 1),
                view="",  # the object's own; a view's are replayed below
            )
        # gh-482: same reasoning as the warnings replay above — a declared
        # create_error must reach a fresh checkout from the manifest alone.
        if C.create_error(cfg, comp):
            _error.run(
                temp_root,
                comp,
                C.create_error(cfg, comp),
                C.create_error_message(cfg, comp),
                module=mod,
                view="",  # the object's own; a view's rides `_view.run`
                # gh-2552: written with the create_error it needs, so the
                # scratch manifest never holds one without the other.
                why=C.object_create_why(cfg, comp),
            )
        # gh-504: same reasoning — a declared view (a second class over this
        # object's core) must rebuild from the manifest alone, or a fresh
        # checkout (and every `jm status`/`jm apply`) would drop it.
        for v in C.views(cfg, comp):
            _view.run(
                temp_root,
                comp,
                v["class_name"],
                # gh-2516: the module the view's class lives in, which is
                # what `jm view --module` names.
                C.view_module(cfg, comp, v),
                v["create_fn"],
                init_params=[dict(p) for p in v.get("init_params", [])],
                exclude_properties=list(v.get("exclude_properties", [])),
                exclude_methods=list(v.get("exclude_methods", [])),
                doc=v.get("doc", ""),
                # gh-1017: the view's own create-failure translation (gh-580).
                # `.get` yields None when the key is absent, which is what
                # keeps "undeclared, inherit the parent's" distinct from the
                # explicit `create_error = ""` opt-out. Forwarded here rather
                # than replayed through `_error.run` afterwards because only a
                # verbatim copy can carry that third state.
                create_error=v.get("create_error"),
                create_error_message=v.get("create_error_message"),
                create_why=C.view_create_why(v),  # gh-2552
                create_core=v.get("create_core", ""),  # gh-2681
                # gh-2401: the view's own snippet; the parent's is inherited
                # at render time, never copied onto the row.
                init_post_parse=v.get("init_post_parse", ""),
                from_apply=True,
            )
            # gh-504: the view's OWN added/overriding members, materialized
            # after the view exists (methods before properties so an override
            # method's shared C symbol is present).
            cls = v["class_name"]
            for m in C.view_methods(v):
                _replay_method(comp, mod, m, view=cls)
            for p in C.view_properties(v):
                _replay_property(comp, mod, p, view=cls)
            # gh-509: a view's OWN warnings, same replay reasoning as the
            # object's above — the manifest must rebuild the view's
            # PyErr_WarnEx block from a fresh checkout alone.
            for w in C.view_warnings(v):
                _warning.run(
                    temp_root,
                    comp,
                    w["condition"],
                    w["message"],
                    module=mod,
                    category=w.get("category", "UserWarning"),
                    after=w.get("after", "__init__"),
                    stacklevel=int(w.get("stacklevel", 1) or 1),
                    view=cls,
                )

    for mod in mods:
        if C.is_no_generate_module(cfg, mod):
            continue
        for fn in C.module_functions(cfg, mod):
            fctx = {
                "function": fn["name"],
                "module": mod,
                "Module": _to_title(mod),
                "return_type": fn.get("return_type", "void"),
            }
            f_impl = _resolve_impl(
                fn, fctx, project_root, f"function {fn['name']}"
            )
            _function.run(
                temp_root,
                fn["name"],
                mod,
                doc=fn.get("doc", ""),
                # gh-1760: each param's manifest row, WHOLE -- as gh-432 did
                # for method params. A tuple rebuilt here named its keys one
                # by one (gh-353 `default`/`enum`, gh-1493 `doc`, gh-1756
                # `str_hint`), and `rank` / `elements_per_sample` were never
                # named: the binding lost its rank guard and its interleave
                # divisor, and `apply` reported success.
                params=[dict(p) for p in fn.get("params", [])],
                return_type=fn.get("return_type", "void"),
                impl_body=f_impl,
                # An inline function lives as a `static inline` body in the
                # module header with no `.c` file. Without replaying the flag
                # the replay treats it as a regular function and materializes
                # a `<name>.c` that redefines the header body — a double
                # definition the linker rejects. Peer to out_type/enum/default
                # below: the replay must preserve every shape-bearing key.
                inline=truthy(fn.get("inline")),
                out_type=fn.get("out_type", ""),
                result_fields=fn.get("result_fields", []),
                max_results_param=fn.get("max_results_param", ""),
                max_results=int(fn.get("max_results", 64)),
                # gh-335: self-sizing output for module functions. Without
                # these the replayed temp manifest loses them and the rendered
                # _ext.c under-allocates (out first, _dim = 1 / first array
                # length) → heap overrun in the C kernel.
                variable_output=truthy(fn.get("variable_output")),
                out_size=fn.get("out_size", ""),
                check_return=truthy(fn.get("check_return")),
                # gh-1706: the trailing `const char **why`. Unforwarded, the
                # replay rendered a prototype without it and a binding that
                # dropped the reason again.
                why=C._truthy(fn.get("why")),
                # gh-1614: replayed as declared, or the rows are dropped
                # from the replay's manifest and the binding raises the
                # check_return error for every status again.
                status_errors=fn.get("status_errors") or None,
                # gh-2755: ONE record by value. Unforwarded, the replay
                # rendered the list-of-records prototype and binding.
                single=truthy(fn.get("single")),
                record_name=fn.get("record_name", ""),
                record_module=fn.get("record_module", ""),
                record_doc=fn.get("record_doc", ""),
            )


#: DOTALL because the marker WRAPS now (gh-1219): without it `.` stops at the
#: newline and a two-line marker is never stripped, so the drift comparison
#: below would read jm's own comment as author code that changed.
_MARKER_LINE_RE = re.compile(
    # `in\s` not `in ` -- the wrap can break the line exactly there, and a
    # literal space then fails to match the very form this must strip.
    r"[ \t]*/\* jm: body sourced from \[[^\]]*\] impl/impl_file in\s.*?\*/\n?",
    re.DOTALL,
)


def _impl_owner_rel(comp: str, root: Path) -> Path:
    """The project-relative path of the file that owns ``[comp]``.

    gh-609 review: a split-layout project (`jm split-objects`) moves a
    component's TOML section into ``objects/<comp>.toml`` — the top-level
    manifest no longer has the ``impl``/``impl_file`` key at all. `_impl_marker`
    and the overwrite warning both need to point a reader at whichever file
    actually holds the key, so both funnel through `C._provenance`, the same
    owner-tracking `save()` uses to route writes back to the right file."""
    owners, _module_owners, _includes = C._provenance(root)
    owner = owners.get(comp, root / C.FILENAME)
    try:
        return owner.relative_to(root)
    except ValueError:
        return owner


#: Columns the wrapped marker fits in, INCLUDING the four spaces `_indent4`
#: adds. 76 clears the common `ColumnLimit` floor of 79/80 with room to spare;
#: anything above that leaves the comment alone, and clang-format never JOINS a
#: wrapped block comment (measured across `ReflowComments` true/Always/false at
#: limits 80/100/120/0), so the wrapped form is a fixed point rather than one
#: end of a cycle.
_MARKER_COLS = 76


def _wrap_c_comment(text: str, indent: int = 4) -> str:
    """*text* as a C block comment, pre-wrapped so a formatter leaves it alone.

    gh-1219. The marker used to be emitted as one 132-plus-character line into
    `<comp>_core.h`, and `native/inc/**` is deliberately excluded from
    `c_format_command` (splice-patching is whitespace-sensitive, gh-493). So a
    project whose `.clang-format` sets a `ColumnLimit` below that wrapped the
    comment, `jm apply` wrote the long line back, and the two alternated
    forever — a permanently STALE header, in the count `--check` gates on.

    Wrapping here rather than running the formatter over the header is the
    smaller fix and the only one compatible with that exclusion: the text is a
    fixed string plus a short relative path, so the result is deterministic and
    needs no formatter at all.
    """
    width = max(_MARKER_COLS - indent, 20)
    lines = textwrap.wrap(
        text,
        width=width - 3,  # "/* " on the first line, " * " on the rest
        break_long_words=False,
        break_on_hyphens=False,
    ) or [""]
    out = [f"/* {lines[0]}"]
    out += [f" * {ln}" for ln in lines[1:]]
    out[-1] += " */"
    return "\n".join(out)


def _impl_marker(comp: str, root: Path) -> str:
    """gh-609: one-line provenance comment for a manifest-``impl``-sourced body.

    `_patch_step_impls` re-injects this component's ``_step`` body from
    ``[comp].impl``/``impl_file`` on every apply — the generated header
    otherwise gives no hint that the function body is a build product rather
    than hand-written C, which is exactly what let a hand-edit to the header
    look like ordinary DSP code worth keeping, right up until `apply` silently
    reverted it. The comment is regenerated fresh from ``impl_body`` on every
    write, so it never drifts out of sync with which manifest key is the
    actual source.

    gh-609 review: naming a hardcoded "the project manifest" was itself the
    discoverability problem the issue was filed over — see `_impl_owner_rel`."""
    rel = _impl_owner_rel(comp, root)
    return _wrap_c_comment(
        f"jm: body sourced from [{comp}] impl/impl_file in {rel}"
        f" — edit there, not here; `jm apply` overwrites this."
    )


def _patch_step_impls(root: Path, cfg: dict) -> list[Path]:
    """Inject ``impl``/``impl_file`` bodies from the manifest into headers.

    ``_sync_missing`` only creates files that are absent in the project tree;
    existing ``_core.h`` files are left untouched even when the user has since
    added an ``impl`` key to the TOML.  This function runs afterwards and
    patches every component that carries an ``impl`` or ``impl_file`` key,
    using ``patch_function_body()`` which is safe to run on both newly-created
    and pre-existing headers (it replaces only the matching function body).

    gh-609: the injected body always carries `_impl_marker()` as its first
    line, so a hand-editor sees at a glance that a "real C" function is
    actually a build product. And if the underlying CODE of the ON-DISK body
    (before this patch, marker line stripped) neither matches what the
    manifest currently says NOR still carries the fresh-scaffold TODO stub
    (`_remove._STUB_MARKER`), something changed it since the last apply —
    most likely a hand-edit of the generated header instead of the manifest
    `impl`. That divergence is about to be silently overwritten, which is
    exactly what cost the gh-609 reporter an afternoon; a warning at the
    point of the overwrite is the cheap fix for it.

    gh-609 review: the WARN decision is deliberately based on stripped-marker
    *content*, not on whether the marker-prefixed text changed. Comparing the
    marked text would fire on every pre-existing `impl` component the first
    time a project adopts this feature (and again any time `_impl_marker`'s
    own wording shifts, e.g. after `split-objects` moves the owning file) —
    the marker line itself is new/changed text, even when the code beneath it
    never diverged. The write still always happens so the marker gets
    added/refreshed; only the warning is gated on real content drift."""
    from . import _impl as I
    from ._remove import _STUB_MARKER

    # gh-2116: the objects `apply` writes -- none of a `no_generate`
    # module's, whose C is the author's.
    all_comps = C.object_order(cfg)

    patched: list[Path] = []
    for comp in all_comps:
        if C.is_no_step(cfg, comp):
            continue
        csym = CSYM.stem(cfg, comp)
        sec = cfg.get(comp, {})
        if not sec.get("impl") and not sec.get("impl_file"):
            continue
        octx = _object_ctx(cfg, comp, C.component_module(cfg, comp))
        impl_body = _resolve_impl(sec, octx, root, f"object {comp}")
        if impl_body is None:
            continue
        h_path = INC.core_h(root, comp, cfg)
        if not LK.exists(
            h_path,
            LK.absent(
                "whether a path _patch_step_impls writes or reads is there"
            ),
        ):
            continue
        original = h_path.read_text(encoding="utf-8")
        marker = _impl_marker(comp, root)
        marked_body = f"{marker}\n{impl_body}"
        updated = I.patch_function_body(original, f"{csym}_step", marked_body)
        if updated != original:
            # Strip any existing marker line (whatever it said, however
            # stale) before comparing, so the warning tracks real code drift
            # rather than the marker's own (possibly first-time, possibly
            # reworded) text.
            original_unmarked = _MARKER_LINE_RE.sub("", original, count=1)
            updated_unmarked = I.patch_function_body(
                original_unmarked, f"{csym}_step", impl_body
            )
            content_changed = updated_unmarked != original_unmarked
            if content_changed and _STUB_MARKER not in original:
                rel = h_path.relative_to(root)
                owner_rel = _impl_owner_rel(comp, root)
                _report.warn(
                    f"{rel}: {csym}_step body differs from the"
                    f" [{comp}] impl/impl_file in {owner_rel}; the"
                    " manifest is the source of truth — overwriting"
                    " the header from it. If you meant to change the"
                    f" body, edit {comp}'s impl/impl_file in {owner_rel}"
                    " instead.",
                    # Advisory: apply resolves it in the same breath by
                    # writing the header from the manifest.
                    gates=False,
                )
            _textio.write_text(h_path, updated)
            patched.append(h_path)
    return patched


def _patch_destroy_signatures(root: Path, cfg: dict) -> list[Path]:
    """Promote an existing component's destructor to ``int`` (gh-541).

    ``returns = "int"`` is the one thing in ``[<comp>.destroy]`` that reaches
    the *sacred* files: the glue calls ``int rc = <comp>_destroy(...)``, so the
    declaration in ``_core.h`` and the definition in ``_core.c`` have to agree.
    A freshly scaffolded component gets that for free — the templates carry the
    slot. An *already scaffolded* one does not: ``_core.c`` is never
    re-rendered and ``_core.h`` only ever gains missing declarations, so
    without this the first build after declaring the table fails with a
    conflicting-types error.

    The patch is deliberately narrow and idempotent:

    - ``void <comp>_destroy`` becomes ``int <comp>_destroy`` (both files);
      anything already ``int`` is left alone.
    - ``return 0;`` is appended to the ``_core.c`` body only when that body
      contains no ``return`` at all, i.e. it is still the generated
      ``free(state);`` stub. A body the user has already given a return path
      is never touched — jm has no basis for guessing which branch should
      report success.

    Only the ``int`` direction is handled. Dropping the table back to ``void``
    leaves a wider C signature whose status the glue simply ignores, which
    still compiles — so there is nothing to undo, and undoing it would mean
    deleting return statements the user wrote.

    Returns
    -------
    list of Path
        The files actually changed.
    """
    from ._init import _matching_brace

    patched: list[Path] = []
    # gh-2116: the objects `apply` writes -- none of a `no_generate`
    # module's, whose C is the author's.
    all_comps = C.object_order(cfg)

    for comp in all_comps:
        if not C.destroy_returns_int(cfg, comp):
            continue
        csym = CSYM.stem(cfg, comp)
        void_decl = re.compile(rf"\bvoid(\s+){csym}_destroy\b")

        h_path = INC.core_h(root, comp, cfg)
        if LK.exists(
            h_path,
            LK.absent(
                "whether a path _patch_destroy_signatures writes or reads is there"
            ),
        ):
            text = h_path.read_text(encoding="utf-8")
            new = void_decl.sub(rf"int\g<1>{csym}_destroy", text)
            if new != text:
                _textio.write_text(h_path, new)
                patched.append(h_path)

        c_path = INC.src_path(root, comp, cfg) / f"{comp}_core.c"
        if not LK.exists(
            c_path,
            LK.absent(
                "whether a path _patch_destroy_signatures writes or reads is there"
            ),
        ):
            continue
        text = c_path.read_text(encoding="utf-8")
        new = void_decl.sub(rf"int\g<1>{csym}_destroy", text)
        # Give the stub a success path. Located by the definition's own
        # opening brace so a `<comp>_destroy` mentioned in a comment or a
        # sibling function cannot be mistaken for it.
        idx = new.find(f"{csym}_destroy")
        while idx != -1:
            brace = new.find("{", idx)
            paren = new.find("(", idx)
            if brace != -1 and paren != -1 and paren < brace:
                end = _matching_brace(new, brace)
                body = new[brace + 1 : end - 1]
                if "return" not in body:
                    new = (
                        new[: end - 1].rstrip("\n")
                        + "\n    return 0;\n"
                        + new[end - 1 :]
                    )
                break
            idx = new.find(f"{csym}_destroy", idx + 1)
        if new != text:
            _textio.write_text(c_path, new)
            patched.append(c_path)
    return patched


def _owned_fragments(root: Path, cfg: dict) -> set:
    """Relative paths of the fragments the manifest declares as jm's.

    `fragment = "generated"` on an object makes `<mod>_ext_<obj>.c` glue
    like `<comp>_ext.c` already is for a standalone object -- rendered
    whole here, drift-gated by `status --check`. A view has no manifest
    table, so the key on its PARENT governs its fragment too; the id list
    is the one `_status` already builds (gh-1448).
    """
    from ._object import module_fragments

    out: set = set()
    for mod in C.modules(cfg):
        if C.is_no_generate_module(cfg, mod):
            continue
        cname = C.module_paths(mod).cname
        # gh-2516: through the one enumeration, so a view registered in
        # another module is found in that module's directory.
        for obj, fid in module_fragments(cfg, mod):
            if C.fragment_kind(cfg, obj) != C.FRAGMENT_GENERATED:
                continue
            out.add(
                Path(INC.src_rel(cname, INC.fragment_name(cname, fid), cfg))
            )
    return out


def _refuse_owned_that_would_lose(
    temp_root: Path, root: Path, owned: set
) -> None:
    """Guard the FIRST whole render of an owned fragment (gh-1448).

    The key is a TOML line anyone can write, and on its own it cannot tell
    "about to be adopted" from "adopted last month". The file can: an owned
    render writes `_render.owned_token`, naming the file.

    * **Token present** -- steady state. The file came from an owned
      render, so any difference is jm's own drift (a later release changing
      a wrapper) and is overwritten. That is what ownership is FOR; a guard
      here would make an owned fragment un-upgradable, which is the review's
      first rule as written, and mine too until it was checked against a
      release that changes a wrapper.
    * **Token absent** -- first adoption. The body predates the key and may
      be hand-written, so it is judged by `_adopt.flip_verdict`, THE
      predicate `adopt --check` uses. Two of them had already drifted:
      this guard refused only a unit that existed on disk alone, so a
      hand-keyed `wfm_writer` was rewritten with rc 0 and lost five
      accepted `sample_type` strings.

    Anything short of `clean` refuses and nothing is written -- one refusal
    aborts the apply, so a parent and its views are refused as a set.
    Until `--accept` exists, only a `would flip` fragment can be adopted,
    which on doppler is 44 of 87 with no way to lose anything.

    The reference is the file already rendered into *temp_root*: a read,
    not a second render.
    """
    from . import _adopt
    from ._render import is_owned_render

    blocked: list = []
    for rel in sorted(owned):
        dst, src = root / rel, temp_root / rel
        if not (
            LK.is_file(
                dst,
                LK.check(
                    "whether a path _refuse_owned_that_would_lose asks about is there"
                ),
            )
            and LK.is_file(
                src,
                LK.check(
                    "whether a path _refuse_owned_that_would_lose asks about is there"
                ),
            )
        ):
            continue
        existing = dst.read_text(encoding="utf-8")
        if is_owned_render(existing, dst.name):
            continue
        v = _adopt.flip_verdict(
            rel.as_posix(),
            "",
            existing,
            src.read_text(encoding="utf-8"),
        )
        if v.state != "clean":
            blocked.append(v)
    if not blocked:
        return
    lines = [
        'error: `fragment = "generated"` on a fragment jm has never '
        "rendered whole,",
        "  and rendering it now would lose what is below.",
    ]
    for v in blocked:
        lines.append(f"  {v.frag}")
        for u in v.only_here:
            lines.append(f"    only here: {u}")
        for u in v.ahead:
            lines.append(f"    binding ahead: {u}")
        for u in v.differing:
            lines.append(f"    differs:   {u}")
    lines += [
        "",
        "  A unit only here, or a binding ahead of the manifest, would be",
        "  deleted outright. A unit that DIFFERS may be hand-written: jm",
        "  cannot tell that from its own older render, so it will not",
        "  guess. Move hand-written code to the `_extra.c` beside the",
        "  fragment, or drop the key.",
        "  `just-makeit adopt --check` reports this without writing.",
    ]
    raise SystemExit("\n".join(lines))


#: The scaffolded files born carrying jm's ownership token: the test
#: (gh-1489) and the benchmark (gh-1528), which both construct the object and
#: so follow its constructor while the token is there; and the two packaging
#: templates (gh-1589), which hold no authored content, so a fix to either
#: reaches every project. One list, so a file that gains the token gains the
#: whole mechanism.
OWNED_SCAFFOLDS = (
    "src/**/tests/test_*.py",
    "src/**/benchmarks/bench_*.py",
    "cmake/*.pc.in",
    "cmake/*-config.cmake.in",
)


def _owned_scaffolds(temp_root: Path, root: Path) -> set:
    """Scaffolded Python files that still carry jm's ownership token.

    gh-1489. `jm new` / `jm object` write ``tests/test_<comp>.py`` against
    the constructor as it is then. It was create-only, so a later init
    param left it calling the old signature -- 5 of 5 tests failing -- and
    `status` could not say so, because a file the author owns is expected
    to differ from its render.

    The file is now born with `_render.owned_token`, the gh-1448 mechanism
    rather than a second one: while the token names the file, the file is
    jm's and `apply` renders it whole. Deleting the token makes it the
    author's, and this never selects it again. A project scaffolded before
    the token existed has none, so nothing here touches its tests.

    No guard beside it, deliberately, and for gh-1448's reason: a token
    present is steady state, and any difference is jm's own drift. A
    refusal to delete a test the render no longer produces was tried and
    measured -- declaring `no_reset` removes the `test_reset` jm itself
    rendered, and the refusal made that manifest change un-appliable.
    `status --check` reports an edit to an owned test before `apply`
    overwrites it, and the file's header says jm regenerates it.

    Read from the REAL tree: the token records the file's state, and the
    render always carries one.
    """
    from ._render import is_owned_render

    out: set = set()
    for pattern in OWNED_SCAFFOLDS:
        for src in temp_root.glob(pattern):
            rel = src.relative_to(temp_root)
            dst = root / rel
            if LK.is_file(
                dst,
                LK.check(
                    "whether a path _owned_scaffolds asks about is there"
                ),
            ) and is_owned_render(dst.read_text(encoding="utf-8"), dst.name):
                out.add(rel)
    return out


def _other_backend_makefile(cfg: dict, project_root: Path) -> "str | None":
    """The Makefile this project would have under the OTHER build backend.

    gh-1899. The make Makefile is patched object by object (its TARGETS and
    rules), so it is not a function of the manifest's flags. The reliable
    answer is a replay of the whole manifest with `build` flipped, which is the
    replay `apply` already runs, through :func:`replay_project`, so it is
    silent and in apply's scopes like every other replay.
    """
    import copy
    import tempfile

    from . import _new

    other = _new.other_backend(cfg)
    flipped = copy.deepcopy(cfg)
    flipped["project"]["build"] = other
    with tempfile.TemporaryDirectory(prefix="jm-backend-") as tmp:
        troot = Path(tmp)
        replay_project(flipped, troot, project_root)
        mf = troot / "Makefile"
        return (
            mf.read_text(encoding="utf-8")
            if LK.is_file(
                mf,
                LK.check(
                    "whether a path _other_backend_makefile asks about is there"
                ),
            )
            else None
        )


def reconcile_backend_makefile(
    root: Path, cfg: dict, temp_root: Path
) -> "str | None":
    """Replace a Makefile that is the other backend's render (gh-1899).

    `apply`'s step for a backend switch. The replay has rendered this
    manifest's own Makefile into *temp_root*; a real Makefile equal to the
    other backend's render is replaced with it, and nothing else is touched:
    an author's edit is left, and `status` keeps reporting it. Returns the line
    `apply` prints, or None.
    """
    from . import _new

    mf = temp_root / "Makefile"
    if not LK.is_file(
        mf,
        LK.absent(
            "whether a path reconcile_backend_makefile writes or reads is there"
        ),
    ):
        return None
    current = mf.read_text(encoding="utf-8")
    other = _new.other_backend(cfg)
    if not _new.is_other_backend_makefile(
        root,
        current.replace("\r\n", "\n"),
        other,
        lambda: _other_backend_makefile(cfg, root),
    ):
        return None
    _textio.write_text(root / "Makefile", current)
    return (
        f"  update  {root / 'Makefile'} (build = {C.build_system(cfg)}; "
        "was the other backend's)"
    )


def _relocate_native(root: Path) -> "list[Path]":
    """Move each generated native test, bench and header to *root*'s layout.

    gh-2423. The layout's moves are `_createonly` renames
    (:func:`_incpath.relocations`), and `upgrade` makes every rename; `apply`
    makes these too, because unlike a renamed config file the build names
    the new path -- holding one back would leave a CMakeLists naming a
    source that is not there. Through the same mover as `upgrade`, so a
    file present in both places is left for the author to merge, with the
    same advice.

    Then every remaining reference in a build file jm does not rewrite --
    the root ``CMakeLists.txt``, a hand-owned component one (gh-275), the
    ``<d>_extra.cmake`` hook beside each (gh-1351, gh-2429), the ``make``
    backend's create-only ``Makefile`` -- to an old place whose file is now
    at the new one is respelled, so a target the author registered by hand
    follows the file it builds. Whole path tokens only, so
    ``.../test_fir_core.c`` never matches inside a longer name. In a CMake
    file the target that builds a moved source is also given the directory
    the source left (:func:`_include_left_dirs`), as jm's own test target
    is given ``native/tests``.

    gh-2427: a header moved into or out of the nested layout takes every
    ``#include`` (and manifest string) naming it along, through the one
    respeller of a header move, `_upgrade.respell_includes` -- the sacred
    ``_core.c`` includes its own header, so without it a switched project
    does not compile. Only a spelling that resolves to a moved header is
    touched.

    Returns the files respelled, for the run's change report.
    """
    from . import _upgrade

    moves = INC.relocations(root)
    pending = [
        (o, n)
        for o, n in moves
        if LK.is_file(
            root / o,
            LK.absent(
                "whether a path _relocate_native writes or reads is there"
            ),
        )
    ]
    _upgrade._rename_superseded(root, pending)
    landed = [
        (o, n)
        for o, n in moves
        if LK.is_file(
            root / n,
            LK.absent(
                "whether a path _relocate_native writes or reads is there"
            ),
        )
        and not LK.exists(
            root / o,
            LK.absent(
                "whether a path _relocate_native writes or reads is there"
            ),
        )
    ]
    # Switching back to flat empties the mirrored directories, and a move out
    # of the nested layout the module's directories above them: an empty one
    # is jm's leftover, and a tree's own root is never removed.
    tops = {root / t for t in INC.HARNESS} | {INC.header_root(root)}
    for old, _new in landed:
        d = (root / old).parent
        while d not in tops and root in d.parents:
            if (
                LK.is_symlink(
                    d,
                    LK.absent(
                        "whether a path _relocate_native writes or reads is there"
                    ),
                )
                or not LK.is_dir(
                    d,
                    LK.absent(
                        "whether a path _relocate_native writes or reads is there"
                    ),
                )
                or any(d.iterdir())
            ):
                break
            d.rmdir()
            d = d.parent
    respelled: "list[Path]" = []
    if not landed:
        return respelled
    # The headers THIS run moved: the respell walks every C file of the
    # project (18.7 s on doppler's tree, measured 2026-11-04), so it is paid
    # once, by the run that moves, not by every `apply` of a settled tree.
    inc_head = INC.INC_DIR + "/"
    headers = {
        o[len(inc_head) :]: n[len(inc_head) :]
        for o, n in landed
        if o.startswith(inc_head) and (o, n) in pending
    }
    if headers:
        respelled += [
            root / rel for rel in _upgrade.respell_includes(root, headers)
        ]
    landed = [(o, n) for o, n in landed if not o.startswith(inc_head)]
    if not landed:
        return respelled
    # gh-2429: each component CMakeLists' `<d>_extra.cmake` too, asked of
    # the one reader of "the hook beside it" -- the file jm includes and
    # never writes is where an author's own targets for the directory live.
    build_files = [
        root / "CMakeLists.txt",
        root / "Makefile",
        *_libwiring.with_hooks(INC.src_cmakelists(root, C.load(root))),
    ]
    for path in build_files:
        if not LK.is_file(
            path,
            LK.absent(
                "whether a path _relocate_native writes or reads is there"
            ),
        ):
            continue
        text = path.read_text(encoding="utf-8")
        new = text
        for old, moved in landed:
            new = re.sub(
                rf"(?<![\w./-]){re.escape(old)}(?![\w./-])", moved, new
            )
            new = re.sub(
                rf"(?<=\$\{{CMAKE_SOURCE_DIR\}}/){re.escape(old)}"
                rf"(?![\w./-])",
                moved,
                new,
            )
        if path.name != "Makefile":
            new = _include_left_dirs(root, new, landed)
        if new != text:
            _textio.write_text(path, new)
            respelled.append(path)
    return respelled


#: The CMake commands that give a target a source file: the declaration
#: names the target first, as `target_sources` does.
_SOURCE_COMMANDS = ("add_executable", "add_library", "target_sources")


def _include_left_dirs(
    root: Path, text: str, landed: "list[tuple[str, str]]"
) -> str:
    """*text*, a hand-written CMake file, with each target that builds a
    moved native file given the directory that file left (gh-2429).

    A C file finds a quoted ``#include "x.h"`` beside itself before it
    looks on the include path, so a test moved from ``native/tests/`` to
    ``native/tests/fir/`` loses every header it shared that directory with
    -- jm's ``jm_test.h``, and the author's own. jm's generated target is
    given ``native/tests`` for that reason (`_incpath.native_slots`); a
    target the author wrote, whose source path the respell just changed, is
    given the same, so the build stays green with no step of theirs. The
    edit is one ``target_include_directories`` line after the command that
    names the source, the same class of edit as the path respell itself.

    Both directions from *landed*: switching back to flat gives a target
    the mirrored directory it left only while that directory still exists
    -- an emptied one is removed, and an include of nothing is noise. A
    target already including the directory is left alone, so a second run
    adds nothing.

    Parameters
    ----------
    root : Path
        The project root.
    text : str
        The CMake file's text, already respelled.
    landed : list of (str, str)
        ``(old, new)`` for each native file now at *new*.

    Returns
    -------
    str
        *text* with the include lines added.
    """
    from . import _rootcmake

    spans = _rootcmake.call_spans(text)
    included: "dict[str, set[str]]" = {}
    for call, _s, _e in spans:
        if call.name == "target_include_directories" and call.args:
            included.setdefault(call.args[0], set()).update(
                a.rstrip("/") for a in call.args[1:]
            )
    inserts: "dict[int, list[str]]" = {}
    for old, new in landed:
        left = Path(old).parent.as_posix()
        if not LK.is_dir(
            root / left,
            LK.check("whether a path _include_left_dirs asks about is there"),
        ):
            continue
        want = f"${{CMAKE_SOURCE_DIR}}/{left}"
        for call, _s, end in spans:
            if call.name not in _SOURCE_COMMANDS or not call.args:
                continue
            if not any(a == new or a.endswith(f"/{new}") for a in call.args):
                continue
            target = call.args[0]
            have = included.setdefault(target, set())
            if want in have or left in have:
                continue
            have.add(want)
            cmd = "target_include_directories("
            line = f"{cmd}{target} PRIVATE {want})"
            if len(line) > 79:
                line = f"{cmd}{target}\n{' ' * len(cmd)}PRIVATE {want})"
            inserts.setdefault(end, []).append(f"\n{line}")
    for end in sorted(inserts, reverse=True):
        text = text[:end] + "".join(inserts[end]) + text[end:]
    return text


def _sync_missing(
    temp_root: Path,
    root: Path,
    owned: "set | None" = None,
    cfg: "dict | None" = None,
    honor: bool = False,
) -> list[Path]:
    """Copy every file present in *temp_root* but missing from *root*.

    *owned* is the set of relative paths the manifest declares as jm's
    content (gh-1448). Those are OVERWRITTEN rather than skipped -- the
    one line that made a module fragment sacred and a standalone object's
    `_ext.c` glue, for the same generated wrapper code.

    With *cfg* and *honor* (gh-2906, `apply`'s *honor_status_allow*), an
    owned file `C.may_write_module_file` holds is left as it is, with a
    ``keep`` line when the render differs.

    Returns the created paths, relative to *root*."""
    # Stamp newly-created source files 2 s in the future so GNU Make
    # (1-second timestamp resolution on macOS/Windows) always considers them
    # newer than any pre-existing object files in the build directory.
    _future = time.time() + 2.0
    created: list[Path] = []
    # gh-1472: a file jm now writes under a new name is not created beside
    # the author's copy under the old one -- that default would silently
    # stand in for whatever they had added. `upgrade` renames it instead.
    renamed_to = {Path(new) for _old, new in _createonly.superseded(root)}
    # Ordinal by the POSIX spelling, the same order on every platform (see
    # `_status._walk_managed`).
    for src in sorted(
        LK.rglob(
            temp_root,
            "*",
            why=LK.writes("the files of the render the project may lack"),
        ),
        key=lambda q: q.as_posix(),
    ):
        if not LK.is_file(
            src,
            LK.absent("whether a path _sync_missing writes or reads is there"),
        ):
            continue
        rel = src.relative_to(temp_root)
        if is_skipped(rel) or rel in renamed_to:
            continue
        dst = root / rel
        if LK.exists(
            dst,
            LK.absent("whether a path _sync_missing writes or reads is there"),
        ) and not (owned and rel in owned):
            continue
        if (
            LK.exists(
                dst,
                LK.absent(
                    "whether a path _sync_missing writes or reads is there"
                ),
            )
            and honor
            and cfg is not None
            and not C.may_write_module_file(cfg, None, root, dst)
        ):
            if dst.read_bytes() != src.read_bytes():
                from ._object import kept

                kept(dst)
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
        os.utime(dst, times=(_future, _future))
        created.append(rel)
    return created


_EXTDEPS_BEGIN = "# ── External deps"
_EXTDEPS_END = "# ── End external deps"

# The sentinel lines every cmake splice anchors on, and what each one carries.
#
# Every splice below locates its anchor by string and treats an absent one as
# "nothing to do" (`_splice_cmake_components._insert`, `_add_cmake_block_for`).
# That return value is indistinguishable from "already correct", so a top
# CMakeLists missing an anchor loses the wiring silently — `apply` printed
# nothing, `status --check` exited 0, and the module was never built (gh-975).
#
# One place, read by the splices themselves and by `_createonly.missing_anchors`
# — the check `status` and `apply` both report from. A second copy of these
# strings is exactly the peer pair that goes out of step.
#
# `_EXTDEPS_BEGIN` / `_EXTDEPS_END` are deliberately NOT here. That block is
# *created* on demand (anchored on `# ── Components`) rather than spliced into,
# so its absence from a project that has never declared a dependency is normal
# and `apply` fixes it — reporting it would fire on every such project.
#
# gh-1985: and the strings themselves are `_libwiring`'s, where the writer
# every adder calls reads them -- this had its own copy of both.
_COMPONENTS_ANCHOR = _libwiring.COMPONENTS_SENTINEL
_MODULES_ANCHOR = _libwiring.MODULES_SENTINEL

CMAKE_SPLICE_ANCHORS = {
    _COMPONENTS_ANCHOR: "the add_subdirectory() wiring for standalone objects",
    _MODULES_ANCHOR: "the add_subdirectory() wiring for modules",
}


#: gh-1600: the `[project.libraries]` section inside the managed install block.
_LIBS_BEGIN = re.compile(r"^# ── Libraries: \[project\.libraries\].*\n", re.M)
_LIBS_END = re.compile(r"^# ── End libraries ──.*$", re.M)


def install_block_render(block: str, cfg: dict) -> str:
    """*block*, the template's install block, with the project's
    ``[project.libraries]`` section in it (gh-1600).

    The replay renders the root template before the temp manifest holds the
    project's `[project]` extras, so the section is filled in HERE, from the
    real manifest -- the one place `apply` and `status` (which diffs the
    real tree against an `apply` of a scratch copy) both pass through.
    """
    b, e = _LIBS_BEGIN.search(block), _LIBS_END.search(block)
    if not b or not e or e.start() < b.end():
        # A declared library with nowhere to go would be dropped in silence
        # -- the block would render, install, and ship without it. The
        # markers come from jm's own template, so this is a jm defect (a
        # formatter reflowed them once while this was being written).
        if C.project_libraries(cfg):
            raise RuntimeError(
                "jm's install-block template lost its [project.libraries]"
                " markers; the declared libraries cannot be rendered"
            )
        return block
    return (
        block[: b.end()] + _libwiring.libraries_cmake(cfg) + block[e.start() :]
    )


def _splice_root_install(
    real_path: Path, temp_path: Path, cfg: "dict | None" = None
) -> bool:
    """Render the root CMakeLists's managed install block (gh-1589).

    The block is everything between ``# ── Install`` and ``# ── End install``
    (:func:`_rootcmake.install_block`): the targets' install rules, the
    soname, the package config and version files, the build-tree export and
    the ``.pc``. Every packaging fix of epic gh-1584 lives there, and before
    this the section was create-only, so none reached an existing project.

    The block is replaced only when its CMake COMMANDS differ from the
    render's (:func:`_rootcmake.calls`: comments dropped, layout ignored), so
    a project whose formatter reflowed the block is not rewritten on every
    apply, and a comment-only template change is not worth a rewrite. A file
    without both sentinels is left alone: its install section is the
    author's until `jm adopt --packaging` hands it over, and `status`
    reports it (``ROOT CMAKE install-block``).

    Returns True if the file was modified.
    """
    from . import _rootcmake

    real = real_path.read_text(encoding="utf-8")
    temp = temp_path.read_text(encoding="utf-8")
    rs = _rootcmake.install_block(real)
    ts = _rootcmake.install_block(temp)
    if rs is None or ts is None:
        return False
    old, new = real[rs[0] : rs[1]], temp[ts[0] : ts[1]]
    if cfg is not None:
        new = install_block_render(new, cfg)
    if _rootcmake.calls(old) == _rootcmake.calls(new):
        return False
    _textio.write_text(real_path, real[: rs[0]] + new + real[rs[1] :])
    return True


def _splice_cmake_external_deps(real_path: Path, cfg: dict) -> bool:
    """Insert or replace the managed external-deps block in the top CMakeLists.

    Reads ``[project] find_packages`` and ``[project] pkg_modules`` from
    *cfg*, generates the corresponding ``find_package()`` /
    ``pkg_check_modules()`` lines, and either:

    - Replaces the content between existing ``# ── External deps`` /
      ``# ── End external deps`` sentinel lines, or
    - Inserts the whole block (including sentinels) immediately before the
      ``# ── Components`` sentinel when the block is absent.

    Returns True if the file was modified.  If both sentinel lines are absent
    and there is nothing to write, the file is left untouched."""
    find_pkgs = C.find_packages(cfg)
    pkg_mods = C.pkg_module_entries(cfg)

    real = real_path.read_text(encoding="utf-8")

    lines: list[str] = []
    if find_pkgs:
        for pkg in find_pkgs:
            lines.append(f"find_package({pkg} REQUIRED)\n")
    if pkg_mods:
        lines.append("find_package(PkgConfig REQUIRED)\n")
        # gh-1578: the prefix (and so `PkgConfig::<PREFIX>`) is the module
        # NAME; the quoted spec carries any version bound.
        for mod in pkg_mods:
            lines.append(
                f"pkg_check_modules({mod.prefix} REQUIRED IMPORTED_TARGET"
                f' "{mod.cmake_spec}")\n'
            )
    if lines:
        # gh-1572: the archive's link interface names these packages'
        # targets (``_libwiring.combined_link_c``), so a consumer of the
        # INSTALLED project must find them too. The config template
        # substitutes this where it loads the exported targets -- doppler's
        # `find_dependency(Threads)` for the same reason.
        deps = [f"find_dependency({pkg})" for pkg in find_pkgs]
        if pkg_mods:
            deps.append("find_dependency(PkgConfig)")
            deps += [
                f"pkg_check_modules({m.prefix} REQUIRED IMPORTED_TARGET"
                f' "{m.cmake_spec}")'
                for m in pkg_mods
            ]
        body = "\n".join(["include(CMakeFindDependencyMacro)", *deps])
        lines.append(f"set(JM_FIND_DEPENDENCIES [=[\n{body}\n]=])\n")
        # gh-1573/gh-1576: the `.pc` face of the same fact, per pc(5). A
        # dependency with its own `.pc` goes to `Requires.private`: its Cflags
        # always (a jm header may include the dependency's), its Libs with
        # `--static`. One without goes to `Libs.private`. A `pkg_modules`
        # entry IS a module name; a `find_packages` entry names a CMake
        # package, so the author states its `pkg_config` or `libs_private` --
        # nothing maps one namespace to the other, and a wrong guess would
        # break `pkg-config --cflags` for everyone.
        entries = C.find_package_entries(cfg)
        requires = [e.pkg_config for e in entries if e.pkg_config]
        requires += [m.pc_spec for m in pkg_mods if m.name not in requires]
        if requires:
            lines.append(
                "set(JM_PC_REQUIRES_PRIVATE "
                f'"Requires.private: {", ".join(requires)}")\n'
            )
        libs_private = [e.libs_private for e in entries if e.libs_private]
        if libs_private:
            lines.append(
                "set(JM_PC_LIBS_PRIVATE "
                f'"Libs.private: {" ".join(libs_private)}")\n'
            )
        # gh-1579: the compile half of the no-`.pc` case. pc(5) has no
        # private Cflags -- a header's includes are needed however the
        # consumer links -- so these append to the `.pc`'s own `Cflags`.
        cflags = [e.cflags for e in entries if e.cflags]
        if cflags:
            lines.append(f'set(JM_PC_CFLAGS " {" ".join(cflags)}")\n')

    # gh-1599: what the installed headers need of every consumer -- and of
    # this project's own build first. Placed here, above the components, so
    # `add_compile_definitions` reaches every target in this directory tree
    # (the combined libraries' compile included) and `link_libraries` every
    # target created after it: each core's tests, benchmarks and Python
    # extension. The combined libraries were created above this block, and
    # their PUBLIC face -- what the export and the .pc read -- is set in the
    # managed install block from the two variables.
    pub_defs = C.public_defines(cfg)
    pub_libs = C.public_link_libs(cfg)
    if pub_defs:
        joined = " ".join(pub_defs)
        lines.append(f"add_compile_definitions({joined})\n")
        lines.append(f"set(JM_PUBLIC_DEFINES {joined})\n")
    if pub_libs:
        joined = " ".join(pub_libs)
        lines.append(f"link_libraries({joined})\n")
        lines.append(f"set(JM_PUBLIC_LINK_LIBS {joined})\n")

    has_begin = _EXTDEPS_BEGIN in real
    has_end = _EXTDEPS_END in real

    # Nothing to declare: leave a file without the block alone, but empty an
    # existing one -- a dependency (or a public flag) removed from the
    # manifest must leave the build too, not linger in a stale block.
    if not lines and not (has_begin and has_end):
        return False

    content = "".join(lines)

    if has_begin and has_end:
        begin_idx = real.index(_EXTDEPS_BEGIN)
        begin_line_end = real.index("\n", begin_idx) + 1
        end_idx = real.index(_EXTDEPS_END)
        new_real = real[:begin_line_end] + content + real[end_idx:]
    elif not has_begin and not has_end:
        if _COMPONENTS_ANCHOR not in real:
            return False
        idx = real.index(_COMPONENTS_ANCHOR)
        block = f"{_EXTDEPS_BEGIN}\n{content}{_EXTDEPS_END}\n\n"
        new_real = real[:idx] + block + real[idx:]
    else:
        return False  # mismatched sentinels — leave the file alone

    if new_real != real:
        _textio.write_text(real_path, new_real)
        return True
    return False


_WIRED_CORE = re.compile(
    r"^target_sources\(\w+ PRIVATE \$<TARGET_OBJECTS:(\w+)>\)[ \t]*\n"
)

_SUBDIR_BLOCK = _libwiring.SUBDIR_BLOCK


def _splice_cmake_components(
    real_path: Path, temp_path: Path, cfg: dict
) -> bool:
    """Reconcile the top CMakeLists's component / module wiring.

    Extracts every `add_subdirectory(native/src/X)` block (with adjacent
    `target_sources(... TARGET_OBJECTS:X_core)` lines) from *temp_path*
    wherever they appear, removes any existing blocks from *real_path*,
    and inserts them into the `# ── Components` / `# ── Modules` sentinel
    sections — components in one, modules in the other, so the layout
    matches a freshly-scaffolded project. Content outside those two
    sentinels (e.g. doppler's vendored-libzmq block) is preserved."""
    real = real_path.read_text(encoding="utf-8")
    temp = temp_path.read_text(encoding="utf-8")

    # The regex captures the native-dir path, whose last part for a nested
    # module is its cname (dsp_filters), not the dotted id -- so classify
    # against cnames. gh-2459: in the nested layout the path is the module's
    # package path too; its last part is still the name.
    module_names = C.module_cnames(cfg)
    component_blocks: list[str] = []
    module_blocks: list[str] = []
    for m in _libwiring.jm_blocks(temp, cfg):
        (
            module_blocks
            if INC.subdir_name(m.group(1)) in module_names
            else component_blocks
        ).append(m.group(0))

    # c_deps: pure add_subdirectory, no Python scaffolding.
    # Prepended so their targets exist before any depending component emits
    # target_sources(...TARGET_OBJECTS:dep_core...).
    seen_blocks = {b.split("\n")[0] for b in component_blocks}
    dep_blocks: list[str] = []
    for dep in C.c_deps(cfg):
        line = INC.c_dep_line(dep)
        if line.rstrip("\n") not in seen_blocks:
            dep_blocks.append(line)
    component_blocks = dep_blocks + component_blocks

    # no_generate modules: add_subdirectory only; all source files are hand-written.
    seen_mod_blocks = {b.split("\n")[0] for b in module_blocks}
    for mod in C.modules(cfg):
        if C.is_no_generate_module(cfg, mod):
            line = INC.subdir_line(C.module_paths(mod).cname, cfg)
            if line.rstrip("\n") not in seen_mod_blocks:
                module_blocks.append(line)

    new_real = _libwiring.strip_jm_blocks(real, cfg)

    def _insert(text: str, sentinel: str, content: str) -> str:
        if not content or sentinel not in text:
            return text
        idx = text.index(sentinel)
        idx = text.index("\n", idx) + 1
        return text[:idx] + content + text[idx:]

    new_real = _insert(new_real, _COMPONENTS_ANCHOR, "".join(component_blocks))
    new_real = _insert(new_real, _MODULES_ANCHOR, "".join(module_blocks))

    # gh-984: drop a wiring line naming a `_core` that no longer exists.
    #
    # The reinstatement above only covers lines the block regex lifted, and
    # that regex requires an `add_subdirectory` immediately above — so an
    # orphaned `target_sources` on its own (an interrupted removal, a bad
    # merge) survived every apply. That is not cosmetic: cmake resolves
    # `$<TARGET_OBJECTS:>` at CONFIGURE time, so the project does not build,
    # and `status` reported it with nothing able to clear it.
    #
    # Known = declared in the real tree OR in the replay. The union matters
    # because the two disagree exactly when apply is doing its job: a
    # component the manifest declares but the tree has lost exists only in
    # the replay at this point (`_sync_missing` restores it afterwards), and
    # a hand-written `c_deps` dir exists only in the real tree.
    known = set(_libwiring.declared_cores(real_path.parent)) | set(
        _libwiring.declared_cores(temp_path.parent)
    )
    # gh-1338: drop a re-emitted wiring line for a core the REAL project
    # already folds in from somewhere other than its root.
    #
    # The replay tree is a fresh scaffold, so jm's canonical unguarded pair
    # is always in it -- which is why deleting the pair from the root by hand
    # does not stick, and why guarding it by hand leaves two copies. A
    # component that declares its core inside a platform guard and wires it
    # there (doppler's POSIX-only timing core, kept conditional precisely to
    # stay out of jm's block) then got an UNGUARDED duplicate: redundant
    # where the guard holds, and a CONFIGURE error where it does not, since
    # cmake resolves `$<TARGET_OBJECTS:>` before compiling anything.
    #
    # Read from the real tree, never the replay: the replay has only jm's own
    # root wiring, so asking it would always answer "nothing is external".
    external = _libwiring.externally_wired(real_path.parent)
    new_real = "".join(
        line
        for line in new_real.splitlines(keepends=True)
        if not (
            (m := _WIRED_CORE.match(line))
            and (m.group(1) not in known or m.group(1) in external)
        )
    )
    # gh-1985: in the one order every writer of this file uses, from the
    # REAL manifest -- not whatever order the replay happened to leave, which
    # is what the adders, inserting by history, could not reproduce.
    new_real = _libwiring.order_sections(new_real, cfg)

    if new_real != real:
        _textio.write_text(real_path, new_real)
        return True
    return False


def _merge_pkg_init(real_path: Path, temp_path: Path) -> bool:
    """Splice every missing `from .X import Y` import from *temp_path* into
    *real_path*, preserving user content. Returns True if modified."""
    from ._init import _splice_init_py, ensure_dll_preamble
    from ._object import _import_re, _parse_import_names
    from ._object import _PLAIN_ALL_RE, _fmt_all, _parse_all_names
    from ._object import prune_reexports, sort_reexports, wrap_all

    temp_text = temp_path.read_text(encoding="utf-8")
    # Both sides read in either form: gh-2514 writes a long re-export
    # wrapped, and a formatter may have wrapped one.
    imports = [
        (m.group(0).split()[1][1:], name)
        for m in _import_re(None).finditer(temp_text)
        for name in _parse_import_names(m.group(0))
    ]
    # The replay's render holds exactly jm's lines: these are the only ones
    # the gh-2571 sort may move.
    owned = {comp for comp, _ in imports}
    changed = False
    # gh-2616: and the names each of them imports now. A statement of jm's
    # importing a name it no longer renders (a changed `class_name`), or a
    # name twice, is cut back, and a dropped name leaves a plain `__all__`.
    want: "dict[str, list[str]]" = {}
    for comp, name in imports:
        want.setdefault(comp, []).append(name)
    before = real_path.read_text(encoding="utf-8")
    pruned, dropped = prune_reexports(before, want)
    if dropped:
        am = _PLAIN_ALL_RE.search(pruned)
        if am:
            kept = [
                n for n in _parse_all_names(am.group(1)) if n not in dropped
            ]
            pruned = pruned[: am.start()] + _fmt_all(kept) + pruned[am.end() :]
    if pruned != before:
        _textio.write_text(real_path, pruned)
        changed = True
    for comp, Component in imports:
        # A no-op when the line is there already, in either form.
        changed |= _splice_init_py(real_path, comp, Component, owned)
    # gh-1181: and UNCONDITIONALLY, not only when an import was added. Every
    # project built before this had its imports spliced in already, so gating
    # the preamble on a new one would leave exactly the projects that need it
    # — the ones with a standalone object — permanently without it. `apply`
    # merges this file rather than overwriting it, which is why the omission
    # was invisible to `status`: the difference was never between the two
    # sides it compares.
    # gh-2571: and the re-exports in isort order, on every apply too, so a
    # project scaffolded before this loses ruff's I001 on its next apply.
    cur = real_path.read_text(encoding="utf-8")
    # gh-2514: and a plain `__all__` that grew past the column target,
    # wrapped.
    fixed = wrap_all(sort_reexports(ensure_dll_preamble(cur), owned))
    # gh-2640: and a `__version__`, which the project's smoke test reads.
    # Added only to a file that binds none -- read from its syntax tree, so
    # a docstring mentioning the name is not a binding. A package that
    # computes its own keeps it, and a literal that disagrees is
    # `_projversion`'s to report, never this merge's to rewrite. The
    # replay's line is the one `jm new` writes today.
    from ._projversion import _INIT_PY_RE, version_binding

    want_version = _INIT_PY_RE.search(temp_text)
    if want_version and version_binding(fixed) is None:
        fixed = f"{fixed.rstrip()}\n\n{want_version.group(0)}\n"
    if fixed != cur:
        # Reported once, by `apply`'s summary of the bytes each write
        # leaves (gh-1474), which the caller feeds this file to.
        _textio.write_text(real_path, fixed)
        changed = True
    return changed


def _merge_module_init_file(
    real_path: Path,
    module: str,
    temp_path: Path,
    reexports: dict[str, list[str]] | None = None,
    siblings: list[str] | None = None,
    platforms: "dict[str, tuple[str, ...] | None] | None" = None,
    stale: "list[str] | None" = None,
) -> bool:
    """Run _merge_module_init against *real_path*, using the export list
    parsed out of *temp_path*'s import line. Preserves any user wrapper
    classes already in the real file. *reexports* (from the manifest) are
    folded into the import block and __all__ so a no_generate sibling's
    re-exported names regenerate cleanly instead of being hand-edited glue.
    *siblings* (gh-523) are the leaf names of other modules sharing this
    package — their exports are protected from the ``__all__`` rewrite.
    *platforms* (gh-1463) guards a platform-restricted leaf's import.
    *stale* (gh-2608) are the reexports whose import jm rendered and the
    manifest dropped, removed from the file."""
    from ._object import (
        _leading_docstring,
        _merge_module_docstring,
        _merge_module_init,
        rewrap_comments,
    )

    temp_text = temp_path.read_text(encoding="utf-8")
    # gh-2514: a header comment an older jm wrote past 79 columns, wrapped
    # as the temp render wraps it -- even in a module with no export yet.
    original = real_path.read_text(encoding="utf-8")
    existing = rewrap_comments(original, temp_text)
    if existing != original:
        _textio.write_text(real_path, existing)
    rewrapped = existing != original
    # Indentation allowed: a platform-restricted module's own line sits
    # inside its gh-1463 guard in the temp render, and the names are the same.
    m = re.search(
        rf"^[ \t]*from \.{re.escape(module)} import[ \t]*"
        r"(\([^)]*\)|[^\n]*)[^\n]*$",
        temp_text,
        re.MULTILINE,
    )
    if not m:
        return rewrapped
    raw = re.sub(r"#[^\n]*", "", m.group(1)).strip().strip("()")
    exports = [n.strip() for n in raw.split(",") if n.strip()]
    if not exports:
        return rewrapped

    merged = _merge_module_init(
        existing,
        module,
        exports,
        reexports,
        siblings=siblings,
        platforms=platforms,
        stale=stale or (),
    )
    # gh-695: carry the module docstring across too. `[module.X] doc` reached
    # this file only via the template, which apply renders into *temp* and
    # then never copies — so a module that gained a `doc` after scaffolding
    # kept a docstring-less shim while the same string did reach the C
    # extension's m_doc. Taken from the temp render rather than re-derived, so
    # there is one place that turns the manifest string into Python source.
    merged = _merge_module_docstring(merged, _leading_docstring(temp_text))
    if merged != existing:
        _textio.write_text(real_path, merged)
        return True
    return rewrapped


class Held:
    """What a :func:`holding` block changed among the files it may write."""

    def __init__(self) -> None:
        self.changed: "list[Path]" = []


@contextlib.contextmanager
def holding(
    cfg: dict,
    root: Path,
    paths: "list[Path]",
    honor: bool = True,
    module: "str | None" = None,
) -> "Iterator[Held]":
    """Keep each of *paths* the one write guard holds, across the block.

    gh-2906. `apply` and the verbs rewrite some files by routes other than
    :func:`_overwrite_if_changed` -- the root CMakeLists splices, the
    package and module ``__init__.py`` merges, a fragment's doc refresh,
    the link-check table, the element contract. Each asks the one question
    a member verb's writes ask, `C.may_write_module_file`, before its block
    runs: a file that question holds is read first and, when the block
    changed it, put back byte for byte, mtime included, with a ``keep``
    line (`_object.kept`); a held file that did not exist (a
    ``no_generate`` module's) is not left created. Read-modify-write
    splices answer only "did I change the file", so restoring after is how
    one guard serves all of them without a second copy of each splice's
    logic. A ``with`` block, not a callback, so the writer is still called
    from its caller's frame, which the gates that trace a writer's callers
    read (gh-1985).

    *honor* is ``apply``'s *honor_status_allow*: `status` replays on a
    scratch copy with it false, because it needs the real diff (gh-441).
    The yielded :class:`Held`'s ``changed`` lists the files of *paths* the
    block changed and may write -- what each caller's ``updated`` list
    wants, so a kept file is never handed to the formatter as written.
    """
    from ._object import kept

    held: "dict[Path, tuple[bytes, os.stat_result] | None]" = {
        p: (
            (p.read_bytes(), p.stat())
            if LK.is_file(
                p, LK.absent("whether a path holding writes or reads is there")
            )
            else None
        )
        for p in paths
        if honor and not C.may_write_module_file(cfg, module, root, p)
    }
    before = {
        p: p.read_bytes()
        for p in paths
        if LK.is_file(
            p, LK.absent("whether a path holding writes or reads is there")
        )
        and p not in held
    }
    out = Held()
    try:
        yield out
    finally:
        for p in paths:
            if p in held:
                snap = held[p]
                if snap is None:
                    if LK.is_file(
                        p,
                        LK.absent(
                            "whether a path holding writes or reads is there"
                        ),
                    ):
                        # gh-2947: through a dangling link, what was
                        # created is its target; the link stays.
                        if not LK.is_symlink(
                            p,
                            LK.absent(
                                "whether a path holding writes or reads is there"
                            ),
                        ):
                            p.unlink()
                        elif LK.created(p):
                            p.resolve().unlink()
                    continue
                data, st = snap
                if (
                    not LK.is_file(
                        p,
                        LK.absent(
                            "whether a path holding writes or reads is there"
                        ),
                    )
                    or p.read_bytes() != data
                ):
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(data)
                    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
                    kept(p)
            elif (
                LK.is_file(
                    p,
                    LK.absent(
                        "whether a path holding writes or reads is there"
                    ),
                )
                and before.get(p) != p.read_bytes()
            ):
                out.changed.append(p)


def held_writes(
    cfg: dict,
    root: Path,
    paths: "list[Path]",
    honor: bool,
    write: "Callable[[], object]",
    module: "str | None" = None,
) -> "list[Path]":
    """:func:`holding` around one call of *write*: the files it changed."""
    with holding(cfg, root, paths, honor, module) as h:
        write()
    return h.changed


def _overwrite_if_changed(
    real: Path,
    temp: Path,
    cfg: dict | None = None,
    rel: str = "",
    honor_status_allow: bool = True,
) -> bool:
    """Overwrite *real* with *temp*'s bytes if they differ.

    For a ``.pyi`` target, *cfg* (if given) is used to splice any
    manual_stub method's hand-written text from *real* back over the
    freshly rendered placeholder in *temp* before comparing (gh-428) —
    without this, this reconcile step is exactly what silently clobbers a
    hand-written manual_stub stub on every plain `jm apply`.

    *rel* — the project-relative posix path of *real* — is checked against
    ``[project] status_allow`` when *honor_status_allow* is true (gh-441): a
    hand-maintained file `jm status --check` already treats as allowed
    drift must never be silently overwritten by apply's reconcile step, so
    a match skips the write entirely rather than only suppressing the
    status warning. `_status.py` sets *honor_status_allow* false for its
    internal throwaway replay, which must keep computing the real diff
    (allowed files still need genuine before/after content to classify as
    ALLOWED rather than OK, and gh-426 dropped-symbol detection must see
    them too) instead of silently matching by never having written it.
    """
    if not LK.exists(
        real,
        LK.absent(
            "whether a path _overwrite_if_changed writes or reads is there"
        ),
    ) or not LK.exists(
        temp,
        LK.absent(
            "whether a path _overwrite_if_changed writes or reads is there"
        ),
    ):
        return False
    # gh-2906: the one question every writer asks (`C.may_write_module_file`).
    # *rel* names *real* from the project root, so the root is that many
    # levels up.
    root = real.parents[len(Path(rel).parts) - 1] if rel else None
    new_bytes = temp.read_bytes()
    if cfg is not None and real.suffix == ".pyi":
        try:
            new_bytes = S._splice_manual_stub_bodies(
                cfg,
                real.read_text(encoding="utf-8"),
                new_bytes.decode("utf-8"),
                path=real,
            ).encode("utf-8")
        except UnicodeDecodeError:
            pass
    if real.read_bytes() == new_bytes:
        return False
    if (
        honor_status_allow
        and cfg is not None
        and root is not None
        and not C.may_write_module_file(cfg, None, root, real)
    ):
        from ._object import kept

        kept(real)
        return False
    if real.name == "CMakeLists.txt" and real.parent.parent.name == "src":
        try:
            _warn_dropped_cmake(
                real,
                real.read_text(encoding="utf-8"),
                new_bytes.decode("utf-8"),
            )
        except UnicodeDecodeError:
            pass
    real.write_bytes(new_bytes)
    return True


def _object_core_extra_sources(text: str, comp: str) -> list:
    """Sources the component's OBJECT lib compiles besides ``<comp>_core.c``.

    gh-275's signal, on its own. :func:`_is_hand_owned_object_cmake` ORs it
    with the presence of `set_source_files_properties` /
    `add_custom_command` / `add_custom_target`, which answers a different
    question — "may jm re-render this file" — and is true for *every*
    scaffolded object, because jm's own template emits a POST_BUILD
    `add_custom_command`. gh-1294 asked the narrow question and reached for
    the composite one, and got "hand-owned" for a plain `jm object`.
    """
    m = re.search(
        rf"add_library\(\s*{re.escape(comp)}_core\s+OBJECT\s+([^)]*)\)",
        text,
    )
    if not m:
        return []
    return [s for s in m.group(1).split() if s != f"{comp}_core.c"]


#: Build statements the manifest has no way to express. A file carrying MORE
#: of one than jm's own render of it was given that rule by hand.
_HAND_OWNED_CMAKE_KEYWORDS = (
    "set_source_files_properties",
    "add_custom_command",
    "add_custom_target",
)


def _is_hand_owned_object_cmake(
    text: str, comp: str, rendered: str = ""
) -> bool:
    r"""True when a component's ``CMakeLists.txt`` carries bespoke build wiring.

    ``jm apply`` re-renders a component's CMakeLists from the manifest — a
    module object's per-object file (gh-271) and a standalone object's own
    (gh-1301). That is safe only while the file stays within the shape jm
    emits; once it gains build rules the manifest cannot express — extra
    ``add_library`` sources (vendored ``.c`` compiled into ``<comp>_core``),
    ``set_source_files_properties``, or a custom build step — re-rendering
    would silently drop them (gh-275: doppler's ``fft_core`` compiles in
    pocketfft / PFFFT, breaking every FFT consumer). Such a file is
    *hand-owned*: jm leaves it untouched and ``status --check`` treats it as
    up to date.

    Detected signals:

    - an ``add_library(<comp>_core OBJECT …)`` source list naming anything
      besides ``<comp>_core.c``;
    - more ``set_source_files_properties`` / ``add_custom_command`` /
      ``add_custom_target`` occurrences than *rendered*, jm's own render of
      the same file.

    The second is a COUNT against the render, not presence, because the
    standalone template emits a POST_BUILD ``add_custom_command`` itself.
    Presence was right for the module-object file only because its template
    happened to emit none; applied to a standalone file it would call every
    plain ``jm object`` hand-owned and freeze its glue forever (gh-1301).

    Examples
    --------
    >>> plain = "add_library(foo_core OBJECT foo_core.c)\n"
    >>> _is_hand_owned_object_cmake(plain, "foo")
    False
    >>> _is_hand_owned_object_cmake(
    ...     "add_library(foo_core OBJECT foo_core.c vendor.c)\n", "foo")
    True
    >>> post = plain + "add_custom_command(TARGET foo POST_BUILD)\n"
    >>> _is_hand_owned_object_cmake(post, "foo", rendered=post)
    False
    >>> _is_hand_owned_object_cmake(post, "foo", rendered=plain)
    True
    """
    if _object_core_extra_sources(text, comp):
        return True
    return any(
        text.count(kw) > rendered.count(kw)
        for kw in _HAND_OWNED_CMAKE_KEYWORDS
    )


#: A CMake command at the start of a line: `name(`.
_CMAKE_CMD_RE = re.compile(r"^[ \t]*([A-Za-z_]\w*)[ \t]*\(", re.M)


def dropped_cmake_commands(original: str, rendered: str) -> "list[str]":
    """Commands *original* uses that jm's *rendered* replacement never does.

    gh-1351, the silent half. When apply re-renders a generated CMakeLists, a
    statement the author added is gone and nothing said so. This names the
    ones it can be sure of: a command whose NAME appears nowhere in jm's own
    render of the file -- ``target_compile_definitions`` in a file jm never
    writes one into is the author's by construction. A changed
    ``target_link_libraries`` is not reported, because jm writes those itself
    and a manifest edit legitimately changes them.

    Comments and string contents are masked first, so a command named in
    jm's own prose -- or the author's -- is not mistaken for a call.

    Examples
    --------
    >>> dropped_cmake_commands(
    ...     "add_library(o_core OBJECT o_core.c)\\n"
    ...     "target_compile_definitions(o_core PRIVATE X=1)\\n",
    ...     "add_library(o_core OBJECT o_core.c)\\n",
    ... )
    ['target_compile_definitions']
    """
    from ._docsync import _code_mask

    def names(text: str) -> "list[str]":
        return _CMAKE_CMD_RE.findall(_code_mask(text.replace("#", "//")))

    have = {n.lower() for n in names(rendered)}
    out: list[str] = []
    for n in names(original):
        if n.lower() not in have and n not in out:
            out.append(n)
    return out


def _warn_dropped_cmake(
    real: Path, original: str, rendered: str, verb: str = "`jm apply`"
) -> None:
    """Say which of the author's CMake statements *verb* is about to drop."""
    dropped = dropped_cmake_commands(original, rendered)
    if not dropped:
        return
    d = real.parent.name
    # The file's own directory: under `nested` it sits below its module's
    # package, so it is read off the path, not rebuilt from its name.
    src = real.parent.as_posix()
    for parent in real.parents:
        if LK.is_file(
            parent / "just-makeit.toml",
            LK.check("whether a path _warn_dropped_cmake asks about is there"),
        ):
            src = real.parent.relative_to(parent).as_posix()
            break
    _report.warn(
        f"{src}/CMakeLists.txt is regenerated, and it carries "
        f"{', '.join(f'{n}()' for n in dropped)} that jm does not write -- "
        f"{verb} drops it. Move it into {src}/{d}_extra.cmake, "
        "which the generated file includes and jm never touches (gh-1351)."
    )


def _reconcile_object_core_cmake(
    real: Path, temp: Path, comp: str, include_dirs: "list[str]"
) -> bool:
    """Reconcile a component's own ``CMakeLists.txt`` (gh-271, gh-1301).

    Serves both a non-collocated module object's per-object file and a
    standalone object's. The standalone path used to overwrite its file
    wholesale, so the protections below existed for one of two peers: a
    vendored source, a per-source property and an ``if(VAR)`` block all
    survived ``jm apply`` in a module and were silently dropped standalone
    (gh-1301). Standalone callers pass no *include_dirs* — their template
    renders ``extra_include_dirs`` itself.

    A module object's per-object ``native/src/<obj>/CMakeLists.txt`` is glue,
    but ``jm apply`` historically only *added* missing link/include lines to it
    (``_inject_object_core_cmake``), so a *change* to the object's ``depends_on``
    never reached the file once its ``target_link_libraries(<obj>_core PUBLIC …)``
    block already existed — the new dep cores were silently dropped from the
    object's own ``_core`` / ``test`` / ``bench`` link lines and the C test
    failed to link. ``jm status --check`` missed the drift because it observes
    the same skipped reconcile.

    The fix overwrites the file from the freshly-replayed canonical render in
    *temp* (which carries the current ``extra_link_libs`` + ``depends_on`` cores
    on every link line), then restores the two things the manifest-driven render
    cannot reproduce:

    1. component-level ``extra_include_dirs`` — the per-object template has no
       slot for them, so they only ever reach the file via this injection
       (mirrors the standalone path's gh-174 behaviour);
    2. user ``if(VAR) … endif()`` external-library blocks (e.g.
       ``if(DOPPLER_C_LIB)``) — hand-added wiring jm cannot re-derive.

    A file that has gone *hand-owned* (bespoke ``add_library`` sources /
    ``set_source_files_properties`` the manifest can't express — gh-275) is left
    untouched, since re-rendering it would drop those rules.

    Returns True if the file changed. What it writes is
    :func:`_reconciled_object_core_cmake`'s, which `apply`'s gh-1840
    refusal reads before anything is written."""
    if not LK.exists(
        real,
        LK.absent(
            "whether a path _reconcile_object_core_cmake writes or reads is there"
        ),
    ) or not LK.exists(
        temp,
        LK.absent(
            "whether a path _reconcile_object_core_cmake writes or reads is there"
        ),
    ):
        return False
    original = real.read_text(encoding="utf-8")
    new = _reconciled_object_core_cmake(
        original, temp.read_text(encoding="utf-8"), comp, include_dirs
    )
    if new == original:
        return False
    _warn_dropped_cmake(real, original, new)
    _textio.write_text(real, new)
    return True


def _reconciled_object_core_cmake(
    original: str, rendered: str, comp: str, include_dirs: "list[str]"
) -> str:
    """The text :func:`_reconcile_object_core_cmake` writes over *original*.

    *rendered* is jm's replay render of the same file. A hand-owned
    *original* (gh-275) comes back unchanged; otherwise *rendered*, with the
    two things the manifest-driven render cannot reproduce put back. Pure,
    so `apply` can ask what a rewrite would leave before it writes anything
    (gh-1840), and the writer cannot drift from the question.
    """
    from ._object import _external_cmake_blocks

    new = rendered
    # gh-275: never re-render a hand-owned file (vendored sources, per-source
    # build properties) — the canonical render cannot reproduce them.
    if _is_hand_owned_object_cmake(original, comp, rendered=new):
        return original
    # (1) re-add component extra_include_dirs as a second PUBLIC include block,
    # just before the test executable (matches _inject_object_core_cmake).
    if include_dirs and include_dirs[0] not in new:
        anchor = f"add_executable(test_{comp}_core"
        # Keep the target's label line with it.
        from ._render import TEST_LABEL

        if TEST_LABEL + anchor in new:
            anchor = TEST_LABEL + anchor
        if anchor in new:
            block = (
                f"target_include_directories({comp}_core PUBLIC\n    "
                + "\n    ".join(include_dirs)
                + ")\n"
            )
            new = new.replace(anchor, f"{block}{anchor}", 1)
    # (2) preserve user external-library blocks the canonical render omits.
    for block in _external_cmake_blocks(original):
        if block not in new:
            new = new.rstrip("\n") + "\n\n" + block + "\n"
    return new


def _reconciled_cmake_dirs(cfg: dict) -> "set[str]":
    """The ``native/src/<d>`` whose CMakeLists `apply` reconciles.

    A standalone component's and a module object's that is not its module's
    own, both through :func:`_reconcile_object_core_cmake` (gh-271,
    gh-1301). Every other directory jm renders -- a module's own, which a
    collocated object shares, and a capsule / handle / composer module's --
    is overwritten whole by :func:`_overwrite_if_changed`. The distinction is
    what `apply` keeps of an author's text, and only gh-1840's refusal asks.
    """
    cnames = {C.module_paths(m).cname for m in C.modules(cfg)}
    return {c for c in C.components(cfg) if c not in cnames}


def _refuse_cmake_that_would_lose(
    temp_root: Path, root: Path, cfg: dict, verb: str = "`jm apply`"
) -> None:
    """Refuse an apply that would erase an author's OBJECT library (gh-1840).

    A ``native/src/<d>/CMakeLists.txt`` jm renders is glue: `apply` rewrites
    it from the replay. An ``add_library(<x> OBJECT ...)`` the author added
    there was erased with it, and nothing said so -- gh-1351's warning names
    a dropped command only when jm never writes that command, and jm writes
    ``add_library`` itself. Whatever the root wired to the library was left
    naming a target that no longer exists, which cmake rejects at configure
    time, and the next apply deleted that wiring too.

    So the rewrite is asked about before the first write: the OBJECT
    libraries the file declares that the text `apply` would write does not.
    That text is the replay's render, put through the same reconcile the
    writer runs (a hand-owned file, an ``if()`` block) where the directory
    is reconciled, so a library `apply` keeps is never refused. A file
    `[project] status_allow` names is one `apply` never writes, so it is
    never asked about -- in the `status` replay too, which writes it anyway
    to classify it.

    The way out is the hook jm already gives a directory's own CMake,
    ``<d>_extra.cmake``: the generated file includes it and jm never writes
    it (gh-1351), and `_libwiring` reads a core declared there (gh-1840).

    Every rendered directory is asked, ``--only`` or not: a library this
    run would not reach is lost by the next one.

    *verb* names the command in the refusal. A verb that rewrites a
    module's own CMakeLists asks this same question through
    :func:`ask_before_rewriting_cmake` (gh-2114).

    Raises
    ------
    _report.Refusal
        Naming each file and library, and the hook to move it to. Nothing
        has been written.
    """
    reconciled = _reconciled_cmake_dirs(cfg)
    lost: "list[tuple[str, list[str]]]" = []
    for temp in INC.src_cmakelists(temp_root, cfg):
        d = temp.parent.name
        rel = temp.relative_to(temp_root).as_posix()
        real = root / rel
        if not LK.is_file(
            real,
            LK.absent(
                "whether a path _refuse_cmake_that_would_lose writes or reads is there"
            ),
        ) or not C.may_write_module_file(cfg, None, root, real):
            continue
        original = real.read_text(encoding="utf-8")
        written = temp.read_text(encoding="utf-8")
        if d in reconciled:
            # No include dirs: the block they add declares no library.
            written = _reconciled_object_core_cmake(original, written, d, [])
        kept = set(_libwiring.object_libraries(written))
        gone = [
            lib
            for lib in _libwiring.object_libraries(original)
            if lib not in kept
        ]
        if gone:
            lost.append((rel, gone))
    if not lost:
        return
    from ._render import extra_cmake_name

    lines = [
        f"{verb} would erase an OBJECT library it does not write, so it"
        " wrote\nnothing:"
    ]
    for rel, gone in lost:
        d = rel.rsplit("/", 2)[-2]
        lines.append(
            f"  {rel}: {', '.join(gone)}"
            f" -> {rel.rsplit('/', 1)[0]}/{extra_cmake_name(d)}"
        )
    lines.append(
        "Each CMakeLists.txt here is regenerated from the manifest, and a"
        " line wiring\nthe library would be left naming a target that is"
        " gone. Move the library,\nwith the statements that configure it,"
        " into the hook named beside it: the\ngenerated file includes it and"
        " jm never writes it (gh-1351). Wire it into the\nC library there or"
        " in the root CMakeLists.txt, then re-run (gh-1840)."
    )
    raise _report.Refusal("\n".join(lines))


def ask_before_rewriting_cmake(
    root: Path, cfg: dict, real: Path, text: str, verb: str
) -> None:
    """Ask `apply`'s questions before a verb rewrites *real* with *text*.

    gh-2114. A verb that adds to a module -- ``jm object x --module m``,
    ``jm method``, ``jm function``, ``jm view``, ``jm remove`` -- rewrites
    the module's own ``native/src/<cname>/CMakeLists.txt`` whole, and that
    write never went through `apply`'s reconcile: an author's OBJECT
    library there was erased with no word, and so was any other statement
    the author added, not even gh-1351's warning. (The module's collocated
    object, ``jm object m --module m``, writes no CMakeLists of its own:
    that file is the module's, and this ask guards its one writer.) This
    asks the same two
    questions `apply` asks of the same file, through the same code: the
    gh-1840 refusal (:func:`_refuse_cmake_that_would_lose`), over a scratch
    tree holding only *text* at *real*'s place, and gh-1351's warning
    (:func:`_warn_dropped_cmake`) for a statement the rewrite drops. The
    refusal runs before *real* is written; the command's `_undo` guard
    (gh-1867) puts back anything it wrote earlier.

    Parameters
    ----------
    root
        The project root.
    cfg
        The manifest the verb renders from.
    real
        The CMakeLists about to be written.
    text
        What the verb is about to write there.
    verb
        The command, as the messages name it: the one the author typed,
        from :func:`_report.running_verb`.

    Raises
    ------
    _report.Refusal
        When *text* would erase an OBJECT library *real* declares.
    """
    if not LK.is_file(
        real,
        LK.absent(
            "whether a path ask_before_rewriting_cmake writes or reads is there"
        ),
    ):
        return
    original = real.read_text(encoding="utf-8")
    if original == text:
        return
    with tempfile.TemporaryDirectory() as scratch:
        temp = Path(scratch) / real.relative_to(root)
        temp.parent.mkdir(parents=True)
        _textio.write_text(temp, text)
        _refuse_cmake_that_would_lose(Path(scratch), root, cfg, verb)
    _warn_dropped_cmake(real, original, text, verb)


def _refresh_core_h_decls(
    real: Path,
    temp: Path,
    comp: str,
    family: "C.CoreFamily | None" = None,
    max_out_fns: "frozenset[str]" = frozenset(),
) -> bool:
    """Bring the real ``_core.h`` up to date with the manifest, splice-free.

    The temp header is freshly rendered from the manifest and carries every
    declaration the spec implies.  We extract those prototypes and reconcile
    them into the user's header — the sacred state struct and inline
    ``step()`` body are never touched.

    gh-632: this used to claim apply "only *adds* decls", while
    :func:`_init._inject_decls_into_core_h`, the function it calls, documented
    the opposite and **replaced by name**. Both docstrings were internally
    coherent and described different behaviours; the code did the second.

    Replace-by-name is the policy, and is deliberate. ``_core.h`` is a hybrid
    — the struct and the inline ``step()`` are sacred, the declarations are
    glue — so a prototype that no longer matches the manifest is stale glue,
    and a purely additive refresh would freeze a changed signature out of the
    header permanently while the generated ``_ext.c`` called the new one.

    What was wrong is that it happened *silently*, so the author learned
    about it from a build failure in `_core.c` or at a call site, one step
    removed from the edit. It now warns, naming the old and new prototypes.
    ``skip_names`` remains the targeted exception, for declarations whose
    author-written form jm reads back as a contract (gh-761's ``*_max_out``
    arity) and would otherwise flip-flop on each apply.

    gh-1310: for a macro-family member (*family*) it also keeps the one
    ``DECLARE_...(...)`` line in sync with the manifest's ``core_args`` --
    here rather than in a writer of its own, because the line is a
    declaration in the same sense the prototypes are: glue the manifest owns,
    inside a header the author owns. See :func:`_refresh_family_invocation`.

    Returns True if the real header changed."""
    if not LK.exists(
        temp,
        LK.check("whether a path _refresh_core_h_decls asks about is there"),
    ):
        return False
    from ._init import _core_h_decl_lines, _inject_decls_into_core_h

    if not LK.exists(
        real,
        LK.check("whether a path _refresh_core_h_decls asks about is there"),
    ):
        # Nothing to merge into — _sync_missing copies the temp header.
        return False
    decls = _core_h_decl_lines(temp.read_text(encoding="utf-8"))
    # gh-761: the author owns every `*_max_out` signature they have already
    # declared. Its arity is a real contract — whether the bound depends on
    # the caller's block or only on the state — and jm now *reads* it to
    # decide the binding and the stub. Re-declaring the count-bearing form
    # over a state-only one would revert that contract and, worse, make the
    # fix unstable: the next apply would read back jm's own rewrite and flip
    # both faces to match it.
    # Only names the header actually declares are protected; a brand-new
    # accessor still gets jm's default, so a fresh project is unchanged.
    from ._docstring import declared_max_outs

    # gh-2680: *max_out_fns* is every capacity function the manifest's
    # methods resolve to (`_config.max_out_symbols`), whatever its spelling.
    skip = declared_max_outs(real.read_text(encoding="utf-8"), max_out_fns)
    changed = _inject_decls_into_core_h(
        real, comp, decls, skip_names=skip, family=family
    )
    if family is not None and _refresh_family_invocation(real, family):
        changed = True
    return changed


def _refresh_family_invocation(path: Path, family: "C.CoreFamily") -> bool:
    """Make *path* invoke ``family.macro`` exactly once, with the manifest's
    arguments (gh-1310).

    The arguments are the manifest's -- the ``instances`` row of a template
    -- so the header must not state them a second time by hand: a changed
    ``scale`` has to reach the C, and a hand edit to the line is a second
    declaration of one value. The line is found on `_docsync`'s code mask, so
    an ``@code`` example that shows the invocation is never taken for it, and
    it may span lines. Absent, it is added where `append_component_body`
    puts a header-only component's definitions: before the ``extern "C"``
    close. Found more than once, nothing is touched and jm says so -- which
    one the author meant is not something to guess.

    Returns True when the file was written.
    """
    text = path.read_text(encoding="utf-8")
    spans, problem = _family_invocations(text, family)
    if problem:
        _report.warn(f"{path.name}{problem}", gates=_report.gates_on("FAMILY"))
        return False
    if spans:
        start, end = spans[0]
        if text[start:end].rstrip() == family.invocation:
            return False
        new = text[:start] + family.invocation + text[end:]
    else:
        cut = text.rfind("#ifdef __cplusplus")
        if cut == -1:
            cut = text.rfind("#endif")
        new = text[:cut] + family.invocation + "\n\n" + text[cut:]
    _textio.write_text(path, new)
    return True


def _family_invocations(
    text: str, family: "C.CoreFamily"
) -> "tuple[list[tuple[int, int]], str]":
    """``(spans, problem)``: each real invocation of ``family.macro`` in
    *text*, start to end, and what keeps jm from syncing it, or ``""``.

    Read on `_docsync`'s code mask, so an ``@code`` example is never one.
    Two problems, each a header that does not compile and each named by
    `apply`'s warning and by `status` (gh-2942): an invocation that never
    closes -- replacing "to the close" would take the rest of the file --
    and more than one, of which jm cannot tell which is meant. *problem*
    reads after the header's name.
    """
    from ._docsync import _code_mask

    mask = _code_mask(text)
    spans: "list[tuple[int, int]]" = []
    for m in re.finditer(
        rf"^[ \t]*({re.escape(family.macro)})\s*\(", mask, re.MULTILINE
    ):
        depth, i = 0, m.end() - 1
        while i < len(mask):
            depth += {"(": 1, ")": -1}.get(mask[i], 0)
            if depth == 0:
                break
            i += 1
        if depth:
            return spans, (
                f": the {family.macro}( invocation never closes;"
                " jm leaves the header alone until it does."
            )
        end = i + 1
        while end < len(mask) and mask[end] in " \t;":
            end += 1
        spans.append((m.start(1), end))
    if len(spans) > 1:
        return spans, (
            f" invokes {family.macro} {len(spans)} times; jm keeps exactly"
            " one in sync with the manifest's core_args and cannot tell"
            " which is meant. Remove the others."
        )
    return spans, ""


def family_invocation_problems(
    root: Path, cfg: dict
) -> "list[tuple[str, str]]":
    """``(header, problem)`` for each family member's header whose
    invocation jm cannot keep in sync (gh-2942): unclosed, or doubled.

    The question `_refresh_family_invocation` answers before it writes,
    asked of the tree as it stands, so `status` reports what `apply` warns
    about. Each is a header that does not compile.
    """
    out = []
    for comp in C.components(cfg):
        fam = C.core_family(cfg, comp)
        path = INC.core_h(root, comp, cfg)
        if fam is None or not LK.is_file(
            path,
            LK.check(
                "whether a path family_invocation_problems asks about is there"
            ),
        ):
            continue
        _, problem = _family_invocations(path.read_text(encoding="utf-8"), fam)
        if problem:
            out.append((INC.core_rel(comp, cfg), problem))
    return out


def missing_family_headers(root: Path, cfg: dict) -> "list[tuple[str, str]]":
    """``(component, header)`` for each family header that does not exist.

    gh-1310. jm never writes the family header -- it is the one hand-written
    file every member's definitions come from -- so a member declared before
    its header exists would be a tree that does not compile. `apply` refuses
    it, naming the file and the macro to define in it.
    """
    out = []
    for comp in C.components(cfg):
        fam = C.core_family(cfg, comp)
        if fam and not LK.is_file(
            INC.resolve(root, fam.header),
            LK.check(
                "whether a path missing_family_headers asks about is there"
            ),
        ):
            out.append((comp, fam.header))
    return out


def _add_cmake_block_for(
    real_path: Path, temp_path: Path, comp: str, cfg: dict
) -> bool:
    """Insert the `add_subdirectory` block for *comp* into *real_path*.

    Reads the generated cmake from *temp_path*, locates the block that
    matches *comp* via _SUBDIR_BLOCK, and inserts it immediately after the
    sentinel line `# ── Modules` (when *comp* is a module) or
    `# ── Components` (otherwise).  If the block is already present in
    *real_path*, or cannot be found in *temp_path*, returns False.

    This is the narrow-scope variant used by --only: it adds exactly one
    component's wiring instead of re-splicing all components.
    """
    real = real_path.read_text(encoding="utf-8")
    # Guard: block already wired in.
    if INC.subdir_line(comp, cfg).rstrip("\n") in real:
        return False

    temp = temp_path.read_text(encoding="utf-8")
    block: str | None = None
    for m in _SUBDIR_BLOCK.finditer(temp):
        if INC.subdir_name(m.group(1)) == comp:
            block = m.group(0)
            break
    if block is None:
        return False

    module_names = set(C.modules(cfg))
    sentinel = _MODULES_ANCHOR if comp in module_names else _COMPONENTS_ANCHOR
    if sentinel not in real:
        return False

    idx = real.index(sentinel)
    idx = real.index("\n", idx) + 1
    new_real = real[:idx] + block + real[idx:]
    # gh-1985: then where a full `apply` puts it, not at the top.
    _textio.write_text(real_path, _libwiring.order_sections(new_real, cfg))
    return True


def _add_umbrella_include(
    root: Path, real_path: Path, temp_path: Path, comp: str
) -> bool:
    """Insert `#include "comp/comp_core.h"` into the umbrella header.

    Reads *temp_path* to confirm the include line is present in the
    generated output (module objects are NOT in the umbrella, so we skip
    them gracefully).  If the line already exists in *real_path*, or is
    absent from *temp_path*, returns False without touching anything.

    The write is :func:`_init.insert_umbrella_include`'s, the one inserter
    (gh-1985): this kept a copy of it, which inserted before the final
    `#endif` and stopped there -- so `apply --only` put the include last
    wherever a full `apply` would put it.
    """
    from ._init import insert_umbrella_include

    include_line = f'#include "{INC.core_include(comp, real_path)}"'
    real = real_path.read_text(encoding="utf-8")
    if include_line in real:
        return False
    temp = temp_path.read_text(encoding="utf-8")
    if include_line not in temp:
        return False
    return insert_umbrella_include(root, comp)


def _sync_aggregates(
    temp_root: Path,
    root: Path,
    cfg: dict,
    *,
    only_mod: str | None = None,
    only_comp: str | None = None,
    honor_status_allow: bool = True,
) -> list[Path]:
    """Reconcile wiring files that already exist on disk and so are
    skipped by _sync_missing but need to absorb newly-materialized
    components: top CMakeLists, umbrella header, package __init__.py,
    and each module's __init__.py / ext.c / CMakeLists / .pyi.

    When *only_comp* is set (e.g. ``--only fir`` where fir lives in the
    dsp module):

    - Root CMakeLists: only *comp*'s single block is inserted (additive);
      other components are left untouched.
    - Umbrella header: only *comp*'s include line is inserted (additive).
    - Module loop: only the module that owns *comp* is processed.

    When *only_mod* is set but *only_comp* is None (e.g. ``--only dsp``):

    - Root CMakeLists: full splice for all spectral-owned components.
    - Umbrella header: full overwrite.
    - Module loop: only the named module is processed.

    Package __init__.py is always merged (it is already additive and safe
    to run unconditionally).
    """
    pkg = C.project_name(cfg)
    updated: list[Path] = []

    real_cmake = root / "CMakeLists.txt"
    temp_cmake = temp_root / "CMakeLists.txt"

    # gh-2906: every write below asks `C.may_write_module_file` through
    # `held_writes`, as the module loop's glue does through
    # `_overwrite_if_changed`.
    if LK.exists(
        real_cmake,
        LK.absent("whether a path _sync_aggregates writes or reads is there"),
    ) and LK.exists(
        temp_cmake,
        LK.absent("whether a path _sync_aggregates writes or reads is there"),
    ):
        if only_comp is not None:
            if held_writes(
                cfg,
                root,
                [real_cmake],
                honor_status_allow,
                lambda: _add_cmake_block_for(
                    real_cmake, temp_cmake, only_comp, cfg
                ),
            ):
                updated.append(real_cmake)
        else:
            if held_writes(
                cfg,
                root,
                [real_cmake],
                honor_status_allow,
                lambda: _splice_cmake_components(real_cmake, temp_cmake, cfg),
            ):
                updated.append(real_cmake)
    # Maintain the external-deps sentinel block regardless of --only.
    if LK.exists(
        real_cmake,
        LK.absent("whether a path _sync_aggregates writes or reads is there"),
    ):
        if held_writes(
            cfg,
            root,
            [real_cmake],
            honor_status_allow,
            lambda: _splice_cmake_external_deps(real_cmake, cfg),
        ):
            if real_cmake not in updated:
                updated.append(real_cmake)
    # gh-1589: and the managed install block, likewise.
    if LK.exists(
        real_cmake,
        LK.absent("whether a path _sync_aggregates writes or reads is there"),
    ) and LK.exists(
        temp_cmake,
        LK.absent("whether a path _sync_aggregates writes or reads is there"),
    ):
        if held_writes(
            cfg,
            root,
            [real_cmake],
            honor_status_allow,
            lambda: _splice_root_install(real_cmake, temp_cmake, cfg),
        ):
            if real_cmake not in updated:
                updated.append(real_cmake)

    umbrella = INC.path(root, f"{pkg}.h")
    temp_umbrella = INC.path(temp_root, f"{pkg}.h")
    if only_comp is not None:
        if LK.exists(
            umbrella,
            LK.absent(
                "whether a path _sync_aggregates writes or reads is there"
            ),
        ) and LK.exists(
            temp_umbrella,
            LK.absent(
                "whether a path _sync_aggregates writes or reads is there"
            ),
        ):
            if held_writes(
                cfg,
                root,
                [umbrella],
                honor_status_allow,
                lambda: _add_umbrella_include(
                    root, umbrella, temp_umbrella, only_comp
                ),
            ):
                updated.append(umbrella)
    else:
        # gh-1985: the replay's umbrella in the one include order, from the
        # REAL manifest, as `_splice_cmake_components` orders the CMakeLists.
        if LK.exists(
            temp_umbrella,
            LK.absent(
                "whether a path _sync_aggregates writes or reads is there"
            ),
        ):
            from ._init import order_umbrella_includes

            _textio.write_text(
                temp_umbrella,
                order_umbrella_includes(
                    temp_umbrella.read_text(encoding="utf-8"), cfg
                ),
            )
        if _overwrite_if_changed(
            umbrella,
            temp_umbrella,
            cfg,
            rel=umbrella.relative_to(root).as_posix(),
            honor_status_allow=honor_status_allow,
        ):
            updated.append(umbrella)

    pkg_init = root / "src" / pkg / "__init__.py"
    temp_pkg_init = temp_root / "src" / pkg / "__init__.py"
    if LK.exists(
        pkg_init,
        LK.absent("whether a path _sync_aggregates writes or reads is there"),
    ) and LK.exists(
        temp_pkg_init,
        LK.absent("whether a path _sync_aggregates writes or reads is there"),
    ):
        if held_writes(
            cfg,
            root,
            [pkg_init],
            honor_status_allow,
            lambda: _merge_pkg_init(pkg_init, temp_pkg_init),
        ):
            updated.append(pkg_init)

    for mod in C.modules(cfg):
        if C.is_no_generate_module(cfg, mod):
            continue
        if only_mod is not None and mod != only_mod:
            continue
        # gh-286/gh-287/gh-306: a capsule OR composer OR handle module's three
        # glue files (binding, CMake, .pyi) regenerate from the manifest like
        # any other module aggregator. There is no _core.h / object loop /
        # module __init__.py to reconcile — the owning package re-exports the
        # public names via [module.X.reexports]. (Handle uses the same three
        # glue files; the composer's _cli.c is composer-only.)
        if (
            C.is_capsule_module(cfg, mod)
            or C.is_composer_module(cfg, mod)
            or C.is_handle_module(cfg, mod)
        ):
            mp = C.module_paths(mod)
            out_pkg = C.module_package_resolved(cfg, mod)
            glue = [
                INC.src_rel(mp.cname, f"{mp.cname}_ext.c", cfg),
                INC.src_rel(mp.cname, "CMakeLists.txt", cfg),
                f"src/{pkg}/{out_pkg}/{mp.leaf}.pyi",
            ]
            # gh-287: a composer with the optional c-face CLI also regenerates
            # its <cname>_cli.c (glue).
            from . import _composer

            if C.is_composer_module(cfg, mod) and C._truthy(
                _composer.composer_cli(cfg, mod).get("enabled")
            ):
                glue.append(INC.src_rel(mp.cname, f"{mp.cname}_cli.c", cfg))
            # gh-998: and its published straight-C seams. Gated on the same
            # predicate `materialize` writes the file under — a list here that
            # disagreed with what was written into the temp tree is precisely
            # how gh-942's enumerated source shapes went missing, one at a
            # time, with nothing noticing.
            if C.is_composer_module(cfg, mod) and _composer.render_bridge_h(
                cfg, mod
            ):
                glue.append(INC.rel(_composer.bridge_h(mod, cfg), root))
            for rel in glue:
                if _overwrite_if_changed(
                    root / rel,
                    temp_root / rel,
                    cfg,
                    rel=rel,
                    honor_status_allow=honor_status_allow,
                ):
                    updated.append(root / rel)
            continue
        # Nested-module forms: cname (flat native dir), pypath (nested Python
        # dir), leaf (.so basename / import). Flat modules collapse all to mod.
        mp = C.module_paths(mod)
        # gh-523: an object module may declare `package` to land its Python
        # artifacts inside a sibling package; unset it is the module's own
        # pypath, so unpackaged modules reconcile exactly as before.
        out_pkg = C.module_package_resolved(cfg, mod)
        # Re-create any intermediate package markers the user may have deleted
        # (create-only — never clobbers a hand-edited marker).
        from ._init import ensure_parent_packages

        for init in ensure_parent_packages(root, pkg, mp, out_pkg):
            updated.append(init)
        # Module subpackage __init__.py — merged so user wrapper classes
        # below the re-exports survive (the gh#1 contract). The import line is
        # `from .<leaf> import ...`, so merge against the leaf.
        from ._object import package_siblings as _pkg_siblings
        from ._object import stale_reexports as _stale_reexports

        mod_init = root / "src" / pkg / out_pkg / "__init__.py"
        temp_mod_init = temp_root / "src" / pkg / out_pkg / "__init__.py"
        if LK.exists(
            mod_init,
            LK.absent(
                "whether a path _sync_aggregates writes or reads is there"
            ),
        ) and LK.exists(
            temp_mod_init,
            LK.absent(
                "whether a path _sync_aggregates writes or reads is there"
            ),
        ):
            if held_writes(
                cfg,
                root,
                [mod_init],
                honor_status_allow,
                lambda: _merge_module_init_file(
                    mod_init,
                    mp.leaf,
                    temp_mod_init,
                    C.module_reexports(cfg, mod),
                    siblings=_pkg_siblings(cfg, mod),
                    platforms=_modplatforms.init_platforms(cfg, mod),
                    stale=_stale_reexports(cfg, mod),
                ),
                module=mod,
            ):
                updated.append(mod_init)
        # The rest of the module wiring is pure-generated.
        for rel in (
            INC.src_rel(mp.cname, f"{mp.cname}_ext.c", cfg),
            INC.src_rel(mp.cname, "CMakeLists.txt", cfg),
            f"src/{pkg}/{out_pkg}/{mp.leaf}.pyi",
        ):
            if _overwrite_if_changed(
                root / rel,
                temp_root / rel,
                cfg,
                rel=rel,
                honor_status_allow=honor_status_allow,
            ):
                updated.append(root / rel)
        # Module function bodies live in their own sacred <fn>.c (create-only
        # via _sync_missing), so <mod>_core.c is just the include scaffold —
        # also create-only. The module header accumulates function
        # declarations: inject any the manifest implies that are missing,
        # splice-free.
        rel = INC.core_rel(mp.cname, cfg)
        if _refresh_core_h_decls(
            root / rel,
            temp_root / rel,
            mp.cname,
            max_out_fns=C.max_out_symbols(cfg, mp.cname),
        ):
            if root / rel not in updated:
                updated.append(root / rel)
        # gh-170: each module object's own _core.h gains its depends_on
        # includes (the per-object headers are otherwise sacred / never
        # refreshed on apply), and loses jm's for one that no longer ships
        # (gh-2954).
        from ._init import _inject_includes_into_core_h

        for obj in C.module_objects(cfg, mod):
            obj_h = INC.core_h(root, obj, cfg)
            if _inject_includes_into_core_h(
                obj_h,
                obj,
                C.depends_on_raw(cfg, obj),
                extra=C.param_headers(cfg, obj),
                root=root,
            ):
                updated.append(obj_h)
            # gh-271: a non-collocated module object's OBJECT-core CMakeLists is
            # glue, so reconcile it from the canonical replay render — this picks
            # up a *changed* depends_on / extra_link_libs on the object's own
            # _core / test / bench link lines (the old surgical-add path skipped
            # the link block once it already existed, dropping new deps). The
            # reconcile preserves component extra_include_dirs and user external
            # if(VAR) blocks. Collocated objects share the module CMakeLists
            # (handled above); gh-1949: which one that is, the writers' rule.
            #
            # gh-1840: and, like every peer, never a file `status_allow`
            # names (gh-441) -- this one alone was rewritten anyway, so an
            # author keeping their module object's CMakeLists lost it.
            _obj_cml = INC.src_rel(obj, "CMakeLists.txt", cfg)
            if obj != C.collocated_object(cfg, mod):
                obj_cmake = root / _obj_cml
                temp_cmake = temp_root / _obj_cml
                if held_writes(
                    cfg,
                    root,
                    [obj_cmake],
                    honor_status_allow,
                    lambda: _reconcile_object_core_cmake(
                        obj_cmake,
                        temp_cmake,
                        obj,
                        list(C.component_extra_include_dirs(cfg, obj)),
                    ),
                    module=mod,
                ):
                    updated.append(obj_cmake)

    # Standalone components: the sacred/glue split. Glue files (binding,
    # CMake, type stub) regenerate from the manifest on every apply, so a
    # TOML edit — a new method, init param, extra_link_libs — propagates
    # without a re-scaffold. The sacred sources are never re-rendered: _core.c
    # is create-only (_sync_missing), and _core.h only gains missing
    # declarations (struct + step left alone). A new *state field* is
    # structural and reaches the struct via jm regenerate, not apply.
    module_owned = {
        o for m in C.modules(cfg) for o in C.module_objects(cfg, m)
    }
    for comp in C.components(cfg):
        if comp in module_owned:
            continue
        if only_comp is not None and comp != only_comp:
            continue
        # gh-2401: the binding and stub are re-rendered here, for EVERY
        # standalone object, through `_glue.component_ctx` -- the one builder
        # every member verb (`jm property`, `jm warning`, `jm error`, `jm
        # remove` of a member) renders them with. The replay's own render is
        # `_init.run`'s, a second explicit list of the same inputs, and a key
        # one list named and the other did not came back from `apply`
        # different from what the verbs write: `init_post_parse` missing from
        # a re-created `tp_init`, a `[[<obj>.state]] doc` missing from the
        # stub (gh-1493's reader is `_glue`'s alone).
        #
        # This was a re-render on three triggers -- an enriched header
        # (gh-676), a process-global rendezvous (gh-1117), a manifest `doc`
        # (gh-1165) -- each added when one more input turned out to reach
        # only this builder. The hazard that kept it narrow is about *header*
        # doc_blocks, which `jm object` renders without and this renders
        # with: they are seeded only when the header enriches something, so
        # on a fresh scaffold this render IS the verb's, and
        # `tests/test_gh2057_verb_leaves_what_apply_writes.py` holds that.
        # `tests/test_gh2401_apply_rerender_keys.py` holds every manifest
        # key to it.
        from ._object import _load_doc_blocks
        from . import _glue
        from . import _render as _R

        # The temp scaffold was replayed with a trivial header; the real
        # (sacred) header's create() @brief/@param enrich the class doc.
        _real_blocks = _load_doc_blocks(root, comp, cfg)
        if _real_blocks:
            cfg.setdefault(comp, {})["_doc_blocks"] = _real_blocks
        # gh-1117: the rendezvous for a process-global core is a
        # CROSS-COMPONENT fact, unknown while the replay scaffolds components
        # one at a time; the whole manifest first exists here.
        # gh-676/gh-644: BOTH faces, from the one enriched context.
        # gh-994: `temp_root`, not `root` -- this render's output goes into
        # the temp tree below, and the question this answers ("did the
        # built-in or a declared method end up owning `<comp>_reset`") is
        # settled by the `_core.c` the replay just wrote there. The real
        # tree's own `_core.c` is not merged until after this loop.
        _ctx = _glue.component_ctx(cfg, comp, pkg, temp_root)
        _ctx["extra_include"] = _glue.standalone_extra_include(
            root, comp, C.extra_methods(cfg, comp)
        )
        # gh-744: the `.pyi` renders through `render_component_pyi` (which
        # reflows to 79 cols) on this path too. `status --check` compares
        # against what this writes, so rendering it raw here would report
        # every project permanently stale — the gh-635 failure, one file
        # over.
        for _rel, _render in (
            (f"src/{pkg}/{comp}.pyi", _R.render_component_pyi),
            (
                INC.src_rel(comp, f"{comp}_ext.c", cfg),
                lambda c: _R.render(_R.COMPONENT_EXT_C, c),
            ),
        ):
            _dst = temp_root / _rel
            if LK.exists(
                _dst,
                LK.absent(
                    "whether a path _sync_aggregates writes or reads is there"
                ),
            ):
                _textio.write_text(_dst, _render(_ctx))
        # Glue — pure boilerplate, no user content. Overwrite from the
        # freshly-rendered scaffold so manifest edits reach the binding,
        # stub, and build wiring.
        #
        # The CMakeLists is glue with author riders — vendored sources,
        # per-source properties, `if(VAR)` blocks — so it goes through the
        # same reconcile as a module object's (gh-1301), not a blind
        # overwrite.
        _cml = INC.src_rel(comp, "CMakeLists.txt", cfg)
        if held_writes(
            cfg,
            root,
            [root / _cml],
            honor_status_allow,
            lambda: _reconcile_object_core_cmake(
                root / _cml, temp_root / _cml, comp, []
            ),
        ):
            updated.append(root / _cml)
        for rel in (
            INC.src_rel(comp, f"{comp}_ext.c", cfg),
            f"src/{pkg}/{comp}.pyi",
        ):
            if _overwrite_if_changed(
                root / rel,
                temp_root / rel,
                cfg,
                rel=rel,
                honor_status_allow=honor_status_allow,
            ):
                updated.append(root / rel)
        # _core.h is a hybrid: the inline step() body and the state struct
        # are sacred; the function declarations are glue. Apply injects any
        # TOML-declared prototype the header is missing (a new method/property
        # reaches the public API) without ever re-rendering the struct/step.
        # The body is left to the user — a clean link error until written, or
        # `jm regenerate` for a structural change. _core.c is fully sacred:
        # never in any merge loop, created once by _sync_missing.
        if _refresh_component_core_h(root, temp_root, cfg, comp):
            updated.append(root / INC.core_rel(comp, cfg))

    # gh-627: a module object's header needs the accessor prototype for a
    # manifest-declared property, or the freshly spliced binding calls an
    # undeclared function. Deliberately NOT the full `_refresh_core_h_decls`
    # the standalone loop above runs: that reconciles *every* declaration, and
    # a module object's header has never been reconciled, so switching it on
    # would replay years of accumulated drift in one apply — measured on
    # doppler as 44 sacred headers and 125 changed declarations, including a
    # `create()` prototype rewritten to disagree with its own definition and
    # every call site. That is a migration, and it needs to be evaluated as
    # one; this is the narrow slice gh-627 actually needs.
    #
    # Additive only: `skip_names` names every prototype being offered, so an
    # accessor the header already declares (with any signature) is left
    # exactly as written and only a genuinely new one is inserted.
    for comp in sorted(module_owned):
        if only_comp is not None and comp != only_comp:
            continue
        if comp not in cfg:
            continue
        # gh-2116: a `no_generate` module's object keeps its header by
        # hand; jm offers it no declaration.
        if C.hand_written_module(cfg, comp) is not None:
            continue
        core_h = INC.core_h(root, comp, cfg)
        if not LK.exists(
            core_h,
            LK.absent(
                "whether a path _sync_aggregates writes or reads is there"
            ),
        ):
            continue
        # gh-1310: a macro-family member takes the FULL reconcile a standalone
        # header gets. The measured reason the loop below is additive -- years
        # of drift in hand-maintained module headers -- cannot apply to one:
        # its header holds declarations only, jm wrote every one of them, and
        # a template change has to reach them. An additive refresh would keep
        # the `int16_t` prototypes after the family moved to `int32_t`.
        if C.core_family(cfg, comp) is not None:
            if _refresh_component_core_h(root, temp_root, cfg, comp):
                updated.append(core_h)
            continue
        # gh-1302: methods alongside gh-627's accessors. Same loop, same
        # additive rule -- `skip_names` below names every prototype offered,
        # so one the header already declares (with any signature) is left
        # exactly as written and only a genuinely new one is inserted. The
        # measured reason that matters: switching on the full reconcile here
        # would replay 125 changed declarations across doppler's 44 sacred
        # headers, including a `create()` rewritten to disagree with its own
        # definition. Adding a missing declaration is not that.
        decls = _property_accessor_decls(cfg, comp) + _declared_method_decls(
            cfg, comp, temp_root
        )
        if not decls:
            continue
        from ._init import _inject_decls_into_core_h

        names = frozenset(
            re.search(r"(\w+)\s*\(", d).group(1)
            for d in decls
            if re.search(r"(\w+)\s*\(", d)
        )
        # Never a family member: those left the loop above.
        if _inject_decls_into_core_h(
            core_h, comp, decls, skip_names=names, family=None
        ):
            updated.append(core_h)

    updated += _reconcile_procglobal_headers(
        temp_root,
        root,
        cfg,
        only_mod=only_mod,
        only_comp=only_comp,
        honor_status_allow=honor_status_allow,
    )

    return updated


def _reconcile_procglobal_headers(
    temp_root: Path,
    root: Path,
    cfg: dict,
    *,
    only_mod: str | None = None,
    only_comp: str | None = None,
    honor_status_allow: bool = True,
) -> list[Path]:
    """Rewrite each declared ``<comp>_procglobal.h`` from the manifest.

    gh-1140. `_procglobal.render_header` had exactly two callers, both on the
    scaffolding path (`_init.run`, `_object.run`), so the file was written
    once and never maintained. Both of them, and `render_header` itself, said
    in a comment that `apply`'s glue list was gated on the same call — the
    list did not exist. The cost was measured in doppler: gh-1134 corrected
    the import path the rendezvous uses, `apply` carried the fix into every
    generated ``_ext.c``, and the copy of that same path in this header stayed
    as it was. A ``no_generate`` module — the case gh-1128 published the
    header *for* — then adopted through the stale macro and failed at import
    exactly as before, for 100 collection errors under a pin bump whose whole
    subject was that line.

    Reconciled from the replayed tree, like the composer's ``_bridge.h``
    (gh-998) and for the same reason: the two scaffold writers are the one
    place that decides this file's bytes, so a second renderer here is a peer
    implementation waiting to drift from them.

    That the replay's render is the *finished* one is an assumption, and it is
    checked rather than defended against — `TestApplyMaintainsTheHeader`
    compares what `apply` leaves on disk against `render_header` over the
    project's own manifest, so a scaffold-time render that turned out to be
    partial would be named by a failing test instead of quietly papered over
    by a third writer. Measured before relying on it: over every `apply`,
    `status` and process-global test in the suite, the replay's bytes and the
    whole-manifest render were identical every time.

    The file has no hand-owned half to preserve — three ``#define``s and two
    prototypes over names jm invents — so it is overwritten outright, which is
    what makes its ``DO NOT EDIT`` banner true. ``status_allow`` is honoured
    like any other glue: a project that has taken the file over keeps it.

    A component that *stops* declaring ``process_global`` has no header in the
    replayed tree, so this skips it and the one on disk is left untouched — jm
    does not delete files on `apply`, and the stale prototypes still compile
    against the accessors the author wrote. That is gh-1142.
    """
    updated: list[Path] = []
    for comp in C.components(cfg):
        if only_comp is not None:
            if comp != only_comp:
                continue
        elif only_mod is not None:
            if comp not in C.module_objects(cfg, only_mod):
                continue
        rel = INC.rel(_procglobal.header_name(comp, cfg), root)
        if not LK.is_file(
            temp_root / rel,
            LK.absent(
                "whether a path _reconcile_procglobal_headers writes or reads is there"
            ),
        ):
            continue
        if _overwrite_if_changed(
            root / rel,
            temp_root / rel,
            cfg,
            rel=rel,
            honor_status_allow=honor_status_allow,
        ):
            updated.append(root / rel)
    return updated


def _declared_method_decls(cfg: dict, comp: str, temp_root: Path) -> list[str]:
    """Method prototypes for *comp*, read off the temp render.

    gh-1302, the sibling of gh-627's accessor slice. A module object's
    manifest-declared method got a call in the fragment and a prototype in
    **no** header, so the freshly spliced binding called an undeclared
    function and the build failed on implicit declaration — the standalone
    path put the same prototype in `<comp>_core.h` all along.

    The text comes from the temp tree's header rather than from a second call
    to `_build_method_prototype`. That builder takes twenty-odd keys off the
    declaration and `_apply._replay_method` already passes all of them; a
    second call site would be a second place to forget one, which is exactly
    how gh-788 put the wrong `create()` shape into a sacred header.

    Which names to offer comes from the manifest, so an unrelated declaration
    in the temp header is not swept along. `variable_output` methods declare a
    sibling `_max_out`, and it is as undeclared as its method.
    """
    temp_h = INC.core_h(temp_root, comp, cfg)
    if not LK.exists(
        temp_h,
        LK.check("whether a path _declared_method_decls asks about is there"),
    ):
        return []
    from ._init import _core_h_decl_lines

    want: set = set()
    for m in C.methods(cfg, comp):
        stem = CSYM.stem(cfg, comp)
        want.add(C.method_c_symbol(stem, m))
        # gh-2680: the capacity function the binding calls, the NAMED one
        # when the method declares `max_out_fn` -- so a header that already
        # declares it is offered nothing new.
        want.add(C.method_max_out_symbol(stem, m))
    # gh-1509: the binding calls the serializable triplet the same way, and
    # until then no path declared it in any header.
    want |= _serializable_triplet(cfg, comp)
    # gh-2681: and every view constructor this core owns -- its own views'
    # unless they name another `create_core`, and another object's views'
    # that name this one. Only `jm view` declared them, so a view added by
    # editing the manifest got a call and a stub but no prototype: an
    # implicit declaration, an error from gcc 14 / clang 16 on.
    from ._view import ctors_of

    for parent in C.components(cfg):
        for v in C.views(cfg, parent):
            if C.view_create_core(cfg, parent, v) == comp:
                # gh-2951: its dispatch constructors beside it.
                want.update(fn for fn, _ in ctors_of(cfg, parent, v))
    out = []
    for d in _core_h_decl_lines(temp_h.read_text(encoding="utf-8")):
        m = re.search(r"(\w+)\s*\(", d)
        if m and m.group(1) in want:
            out.append(d)
    return out


def _property_accessor_decls(cfg: dict, comp: str) -> list[str]:
    """Getter/setter prototypes for *comp*'s plainly-backed properties.

    Only properties with no other backing: a ``field`` lives in the struct, an
    ``expr`` is inline, a ``buf_field`` is a buffer view, and a container /
    codec property's accessors are the user's to declare (see
    ``_property.run``). Those shapes declare nothing here, so offering a
    prototype for them would be wrong rather than merely redundant.
    """
    from . import _types as _T
    from ._context._diagnostics import setter_return_type
    from ._property import buffer_status_decls, plain_accessor_decls

    out: list[str] = []
    for p in C.properties(cfg, comp):
        # gh-2543: a buffer view's status function, the one C call it makes.
        out += buffer_status_decls(p, csym=CSYM.stem(cfg, comp))
        if (
            truthy(p.get("field"))
            or p.get("expr")
            or p.get("buf_field")
            or p.get("codec")
            or p.get("value_fn")
            or p.get("count_fn")
            # gh-788: a capsule property reads a pointer it already has —
            # pure glue, like expr/buf_field, so nothing is declared.
            or p.get("capsule")
        ):
            continue
        ctype = p.get("type", "")
        # gh-2347: a json property's getter is declared like a plain one,
        # returning the `char *` the binding parses and frees.
        if ctype not in _T._CTYPE_META and not _T.is_json_type(ctype):
            continue  # dict/list/tuple and friends are declared by the user
        out += plain_accessor_decls(
            comp,
            p["name"],
            ctype,
            C._truthy(p.get("writable")),
            csym=CSYM.stem(cfg, comp),
            setter_type=setter_return_type(p),  # gh-2182
            getter_status=truthy(p.get("getter_status")),  # gh-2538
        )
    return out


def _refresh_component_core_h(
    root: Path, temp_root: Path, cfg: dict, comp: str
) -> bool:
    """Bring *comp*'s sacred ``_core.h`` up to date with the manifest.

    ``_core.h`` is a hybrid: the inline ``step()`` body and the state struct
    are sacred, the function declarations are glue. This injects any
    TOML-declared prototype the header is missing (so a new method or property
    reaches the public C API) without ever re-rendering the struct or step.
    The *body* stays the user's problem — a clean link error until written, or
    ``jm regenerate`` for a structural change.

    **Standalone components only.** A module object's header gets the narrow,
    additive accessor injection above instead (gh-627): this reconciles every
    declaration, and a module header has never been reconciled, so running it
    there would replay years of accumulated drift as a side effect of a
    property fix. Extending it to module objects is a migration in its own
    right. Returns True when the file changed.
    """
    rel = INC.core_rel(comp, cfg)
    changed = _refresh_core_h_decls(
        root / rel,
        temp_root / rel,
        comp,
        C.core_family(cfg, comp),
        C.max_out_symbols(cfg, comp),
    )
    # gh-170: also inject `#include "<dep>/<dep>_core.h"` for each depends_on
    # entry, so opaque fields of a dependency's types compile; gh-2954: and
    # take jm's back for one that no longer ships.
    from ._init import _inject_includes_into_core_h

    if _inject_includes_into_core_h(
        root / rel,
        comp,
        C.depends_on_raw(cfg, comp),
        extra=C.param_headers(cfg, comp),
        root=root,
    ):
        changed = True
    return changed


def missing_core_definitions(
    rendered: str, existing: str, siblings: "list[str]" = ()
) -> list:
    """Function names *rendered* defines that *existing* and *siblings* do not.

    gh-1294. One comparison with two callers: `apply` splices the bodies in,
    `status` gates on the ones it cannot. Two copies would drift the usual
    way — `apply` taught about a new shape, `status` quietly still wrong —
    and the whole point of the gate is that it agrees with what `apply` does.

    *siblings* are the other ``.c`` files the component owns. gh-275: a
    component's OBJECT lib may compile sources besides ``<comp>_core.c``, so
    a definition can legitimately live next door, and reporting it missing
    would be a false positive on doppler's `fft_core`.
    """
    from ._object import _extract_c_function_bodies

    ref = _extract_c_function_bodies(rendered, require_static=False)
    return [
        n
        for n in ref
        if not any(_defines(src, n) for src in (existing, *siblings))
    ]


def _defines(source: str, name: str) -> bool:
    """Whether *source* defines *name* — read tolerantly of formatting.

    NOT `_extract_c_function_bodies`, which is the obvious reuse and is
    wrong here. That function wants `<returntype>\n<name>(` on adjacent
    lines, so it does not see

        void o_steps(
            o_state_t *state, ...)

    -- jm's own multi-line render. It happens not to matter when both sides
    are read with it, because both are blind identically. The moment they are
    not, the asymmetry appends a SECOND definition of a symbol that was
    already there: measured by reformatting one signature onto a single line,
    after which `apply` wrote a duplicate `o_create` and the project stopped
    linking. Any `c_style` project runs a formatter over this file.

    So the question is asked the way the compiler asks it, on masked source so
    a mention in a comment or a string cannot answer it: the name, an argument
    list, and a body brace rather than a `;`.
    """
    from ._docsync import _code_mask

    mask = _code_mask(source)
    for m in re.finditer(rf"\b{re.escape(name)}\s*\(", mask):
        # The brace must follow THIS argument list. gh-1951: a regex that
        # let any `)` precede it read the call in `if (name(x)) {` as a
        # definition.
        depth = 1
        at = m.end()
        while depth and at < len(mask):
            depth += {"(": 1, ")": -1}.get(mask[at], 0)
            at += 1
        if _BODY_OPENS.match(mask, at):
            return True
    return False


#: What may stand between a definition's argument list and its body.
_BODY_OPENS = re.compile(r"\s*(?:__\w+\s*\(\(.*?\)\)\s*)?\{", re.S)


def component_core_sources(root: Path, comp: str) -> "list[str]":
    """Every source that can DEFINE one of the component's symbols.

    Every ``.c`` the component owns except its own ``_core.c`` (gh-275: an
    OBJECT lib may compile sources besides it, so a definition can legitimately
    live next door) -- **and the sacred ``_core.h``** (gh-1328).

    The header is not an afterthought here, it is the case that bit. A
    function may be defined ``static inline`` in the header and never appear
    in ``_core.c`` at all: `step` is jm's own example, and an author may do the
    same for anything. Asking only the ``.c`` files reports such a symbol
    MISSING, and gh-1294's splice then appends a placeholder definition into a
    file jm's contract says it never writes.

    doppler measured it on 0.76.0: `cic_decimate` (defined inline at
    `cic_core.h:278`) and `dp_tlm_set_now` both got empty placeholder bodies
    appended to their sacred ``_core.c``. A redefinition error was the LUCKY
    outcome -- move the real definition to another TU and the placeholder
    links, and a decimator silently returns 0 forever with nothing in the tree
    pointing at jm.

    `_method.already_provides` has stated this rule since gh-994 -- *"reads the
    header as well as the source"* -- and gh-1294 did not carry it across. It
    is one list now so a third reader cannot get it wrong either.
    """
    d = INC.src_path(root, comp)
    out = [
        p.read_text(encoding="utf-8")
        for p in LK.files(
            d, "*.c", why=LK.check("what a component's own C defines")
        )
        if p.name != f"{comp}_core.c"
    ]
    hdr = INC.core_h(root, comp)
    if LK.is_file(
        hdr,
        LK.check("whether a path component_core_sources asks about is there"),
    ):
        out.append(hdr.read_text(encoding="utf-8"))
    return out


def _serializable_triplet(cfg: dict, comp: str) -> frozenset:
    """The serializable triplet's C names, when *comp* declares one.

    gh-1509 made a fresh scaffold define these three in ``_core.c``. They are
    NOT spliced into an existing one, unlike a declared method's body: before
    gh-1509 the triplet was the author's to write, so every serializable
    object that builds already has one -- and a project may define it where
    no source reader can see a definition. doppler does, in 18 cores, through
    ``DP_DEFINE_POD_STATE(boxcar, ...)``; splicing there appended a second
    definition of each (measured over doppler's tree). A body that really is
    missing still fails loudly: at link, named by gh-1361's link check.
    """
    if not C.is_serializable(cfg, comp):
        return frozenset()
    return frozenset(
        f"{CSYM.stem(cfg, comp)}_{n}"
        for n in ("state_bytes", "get_state", "set_state")
    )


def _undefined(
    root: Path, ref_root: Path, cfg: dict
) -> "list[tuple[str, list[str], list[str]]]":
    """``(component, missing, extra_sources)`` for each component whose
    ``_core.c`` lacks a definition the reference render in *ref_root* has
    and no source the component owns defines (gh-1294).

    *extra_sources* is what its OBJECT library also compiles: when it is
    not empty, the body may live where jm cannot read, so jm does not
    append one -- and the tree does not link until the author writes it.
    One answer for `apply`, which splices or warns, and `status`, which
    reports the warned ones (gh-2942).
    """
    out = []
    mods = C.modules(cfg)
    module_owned = {o for m in mods for o in C.module_objects(cfg, m)}
    comps = [c for c in C.components(cfg) if c not in module_owned]
    comps += [o for m in mods for o in C.module_objects(cfg, m)]
    for comp in comps:
        real_dir = INC.src_path(root, comp, cfg)
        core_c = real_dir / f"{comp}_core.c"
        temp_c = INC.src_path(ref_root, comp, cfg) / f"{comp}_core.c"
        if not LK.exists(
            core_c, LK.check("whether a path _undefined asks about is there")
        ) or not LK.exists(
            temp_c, LK.check("whether a path _undefined asks about is there")
        ):
            continue
        missing = [
            n
            for n in missing_core_definitions(
                temp_c.read_text(encoding="utf-8"),
                core_c.read_text(encoding="utf-8"),
                component_core_sources(root, comp),
            )
            if n not in _serializable_triplet(cfg, comp)
        ]
        if not missing:
            continue
        cmake = real_dir / "CMakeLists.txt"
        listed = (
            _object_core_extra_sources(cmake.read_text(encoding="utf-8"), comp)
            if LK.exists(
                cmake,
                LK.check("whether a path _undefined asks about is there"),
            )
            else []
        )
        # gh-2942: a listed source that is a plain file in the project is
        # READ, wherever it is -- `${CMAKE_SOURCE_DIR}/vendor/...` as much as
        # one beside the core -- so a definition the build compiles is
        # found, not guessed at. Only what jm cannot read stays "extra":
        # a generated file, a variable it cannot resolve, a path outside.
        extra = []
        for src in listed:
            path = _listed_source(root, real_dir, src)
            if path is None:
                extra.append(src)
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            missing = [n for n in missing if not _defines(text, n)]
        if missing:
            out.append((comp, missing, extra))
    return out


def _listed_source(root: Path, comp_dir: Path, src: str) -> "Path | None":
    """The file CMake source *src* names, when jm can read it, else None.

    Relative paths resolve against the component's directory, as CMake
    resolves an ``add_library`` source; ``${CMAKE_SOURCE_DIR}`` and
    ``${PROJECT_SOURCE_DIR}`` against the project root,
    ``${CMAKE_CURRENT_SOURCE_DIR}`` against the component's directory. Any
    other variable, a file that is not there, or one outside the project is
    None: jm cannot say what it defines.

    >>> import tempfile
    >>> root = Path(tempfile.mkdtemp())
    >>> (root / "vendor").mkdir()
    >>> _ = (root / "vendor" / "v.c").write_text("")
    >>> _listed_source(root, root / "c", "${CMAKE_SOURCE_DIR}/vendor/v.c").name
    'v.c'
    >>> _listed_source(root, root / "c", "${GENERATED}/x.c") is None
    True
    """
    for var, base in (
        ("${CMAKE_SOURCE_DIR}", root),
        ("${PROJECT_SOURCE_DIR}", root),
        ("${CMAKE_CURRENT_SOURCE_DIR}", comp_dir),
    ):
        if src.startswith(var):
            src = str(base) + src[len(var) :]
            break
    if "${" in src:
        return None
    path = Path(src) if Path(src).is_absolute() else comp_dir / src
    # gh-2947: named inside the project is enough, so a source linked in
    # from elsewhere is read (reads are allowed). `..` is taken as the
    # kernel takes it.
    try:
        path = LK.lexical(path)
        if LK.name_in(path, root) is None:
            return None
    except OSError:
        return None
    return (
        path
        if LK.is_file(
            path, LK.check("whether a path _listed_source asks about is there")
        )
        else None
    )


def undefined_beside_extra_sources(
    root: Path, ref_root: Path, cfg: dict
) -> "list[tuple[str, list[str], list[str]]]":
    """``(core_c, missing, extra_sources)`` for each core whose missing
    definitions jm will not append because its library also compiles
    sources jm cannot read (gh-2942): a tree that does not link, which
    `apply` warns about and `status` reports."""
    return [
        (INC.src_rel(comp, f"{comp}_core.c", cfg), missing, extra)
        for comp, missing, extra in _undefined(root, ref_root, cfg)
        if extra
    ]


def undefined_message(
    cfg: dict, comp: str, missing: "list[str]", extra: "list[str]"
) -> str:
    """`apply`'s warning for :func:`undefined_beside_extra_sources`."""
    return (
        f"{INC.src_rel(comp, f'{comp}_core.c', cfg)} does not define "
        f"{', '.join(f'{n}()' for n in missing)}, which the manifest "
        "declares and the binding calls — the extension will not "
        f"link. {comp}_core also compiles "
        f"{', '.join(extra)}, so the body may live somewhere jm "
        "cannot enumerate and appending it could define the symbol "
        "twice -- write it yourself, or say where by putting it in "
        f"{INC.src_dir(comp, cfg)}/."
    )


def _splice_missing_core_definitions(
    root: Path, temp_root: Path, cfg: dict
) -> list:
    """Append a declared method's missing ``_core.c`` body (gh-1294).

    A method declared in the manifest gets a prototype in ``_core.h`` and a
    call in the binding. Declared through the CLI it also gets a stub body;
    declared in TOML and materialised by ``apply`` it did not — so the
    extension did not **link**, while ``apply`` printed "Project already
    matches just-makeit.toml — nothing to do" and ``status --check`` returned
    0. TOML is the documented way to declare a multi-method component, so the
    route jm recommends was the one that did not build.

    **Additive, never a re-render**, which is the rule ``_core.c`` has always
    had: gh-541 already patches it in place (``void`` -> ``int`` on a
    ``destroy`` that declares a status) on the same licence, and ``_core.h``
    "only ever gains missing declarations". A body that exists is untouched;
    this only ever appends one that does not.

    **The text is the temp tree's, not a second emitter.** ``apply`` already
    replays every declared method into its throwaway scaffold to build the
    reference, so the stub jm would write is on disk there, produced by the
    same four-way shape dispatch ``jm method`` uses. Re-deriving it here would
    be a fifth copy of that dispatch, which is how the four in
    ``_build_method_prototype`` came about.

    **What stops a duplicate symbol.** gh-275: a component's OBJECT lib may
    compile sources besides ``<comp>_core.c`` (doppler's ``fft_core`` pulls in
    pocketfft), so a definition can legitimately live in a sibling file.
    Every ``.c`` in the component's own directory is read before deciding,
    and a symbol found in any of them is left alone. When the CMake names
    hand-owned sources AND the symbol is nowhere in the directory, jm warns
    instead of appending: the author has put their sources somewhere jm
    cannot enumerate, and a wrong guess here is a duplicate definition, which
    is worse than the missing one.
    """
    from ._object import _extract_c_function_bodies

    changed: list = []
    for comp, missing, _extra in _undefined(root, temp_root, cfg):
        real_dir = INC.src_path(root, comp, cfg)
        core_c = real_dir / f"{comp}_core.c"
        temp_text = (
            INC.src_path(temp_root, comp, cfg) / f"{comp}_core.c"
        ).read_text(encoding="utf-8")
        ref = _extract_c_function_bodies(temp_text, require_static=False)
        if _extra:
            _report.warn(
                undefined_message(cfg, comp, missing, _extra),
                gates=_report.gates_on("UNDEFINED"),
            )
            continue
        # With its `/* <<IMPLEMENT: … >> */` marker, which is load-bearing
        # rather than decorative: `already_provides` reads it through
        # `_is_method_stub` to tell jm's own stub from a built-in body
        # (gh-994), so a body spliced without one would make a later
        # `jm method` of the same name decide a built-in already provides it
        # and skip. `_leading_comment_start` is the primitive `_docsync`
        # already uses for "the comment immediately above this".
        from ._docsync import _leading_comment_start

        bodies = []
        for n in missing:
            at = temp_text.index(ref[n])
            bodies.append(
                temp_text[_leading_comment_start(temp_text, at) : at]
                + ref[n].rstrip("\n")
                + "\n"
            )
        text = core_c.read_text(encoding="utf-8")
        _textio.write_text(
            core_c, text.rstrip("\n") + "\n\n" + "\n".join(bodies)
        )
        changed.append((core_c, missing))
    return changed


def _reconcile_bench_cmake(root: Path, cfg: dict) -> list[Path]:
    """Append a missing bench_*_core CMake target to each component CMakeLists.

    Existing projects that were scaffolded before the bench target was added
    to the template will have the bench source file but no CMake target.  This
    is idempotent: if the target is already present the file is not touched."""
    from . import _render as R

    updated: list[Path] = []
    for comp in C.components(cfg):
        cmake_path = INC.src_path(root, comp, cfg) / "CMakeLists.txt"
        if not LK.exists(
            cmake_path,
            LK.absent(
                "whether a path _reconcile_bench_cmake writes or reads is there"
            ),
        ):
            continue
        text = cmake_path.read_text(encoding="utf-8")
        if f"bench_{comp}_core" in text:
            continue
        # gh-1305: libm by path, never the bare name `m`, which resolves
        # as a CMake TARGET first and so is shadowed by a module named
        # `m`. This file is APPENDED to rather than re-rendered, so it may
        # predate the preamble that declares the variable -- and a
        # reference to an undeclared variable expands to nothing and links
        # no libm at all, which is the same broken build by a quieter
        # route. Seed it here when absent.
        if "JM_MATH_LIBRARY" not in text:
            text = R.LIBM_PREAMBLE + "\n" + text
        bench_block = R.bench_target(comp, f" {comp}_core {R.LIBM_REF}", root)
        _textio.write_text(cmake_path, text.rstrip() + bench_block)
        updated.append(cmake_path)
    return updated


_INCLUDE_LINE = 'include = ["objects/*.toml"]\n'


def _refuse_impl_keys(cfg: dict) -> None:
    """Refuse *cfg* when :func:`_config.impl_key_errors` finds anything.

    gh-1906. Raises a :class:`_report.Refusal` naming every problem; the
    CLI prints each as one ``error:`` line and exits 1.
    """
    errors = C.impl_key_errors(cfg)
    if errors:
        C._refuse(errors)


def _fragment_already_included(root: Path, fragment_path: Path) -> bool:
    """Return True when *fragment_path* is already covered by the manifest's
    ``include`` glob — i.e. the file is in place and the loader already sees
    its objects in the merged config.  This is the normal state after a user
    manually copies a fragment into ``objects/`` before running ``jm apply``."""
    manifest = C.load_manifest(root)
    includes = manifest.get("include")
    if not includes:
        return False
    fragment_resolved = fragment_path.resolve()
    return any(
        p.resolve() == fragment_resolved
        for p in C._resolve_includes(root, includes)
    )


def _compose_fragment(root: Path, fragment_path: Path) -> Path:
    """Validate *fragment_path*, copy it into `objects/`, and ensure the
    manifest's `include` glob covers it. Returns the destination path.

    Errors with the design-specified remedy if the fragment declares an
    object that the project already has.

    If the fragment is already on disk under the existing include glob (e.g.
    the user placed it in ``objects/`` manually before running ``jm apply``),
    the copy and conflict-check steps are skipped and the command proceeds
    directly to materialization — identical to running bare ``jm apply``.

    If a component section carries `module = "X"`, the component is wired
    into `[module.X].objects`, in whichever file declares the module, so
    `_replay` routes it to the
    module directory instead of generating standalone files."""
    if not LK.exists(
        fragment_path,
        LK.absent("whether a path _compose_fragment writes or reads is there"),
    ):
        raise FileNotFoundError(f"fragment not found: {fragment_path}")

    with fragment_path.open("rb") as f:
        fragment = tomllib.load(f)

    already_included = _fragment_already_included(root, fragment_path)

    merged = C.load(root)
    if not already_included:
        # Test-merge against the current resolved cfg to surface conflicts
        # before we touch any files. _merge_fragment raises ValueError naming
        # the conflicting object and the recommended remedy -- and, first,
        # a stray root key, naming this fragment (gh-2974). An included
        # fragment's stray key is refused by `C.load` above, named alike.
        # Skip when already_included: the "conflict" is the glob loading the
        # fragment itself, which is the expected state.
        C._merge_fragment(merged, fragment, fragment_path)
    # gh-1906: the one C-body validator `_apply_manifest` asks too, here of
    # the manifest the fragment would make, so a refused fragment is never
    # copied into `objects/` -- by a library caller too, which has no
    # command undo to put the copy back.
    _refuse_impl_keys(merged)
    # gh-2926: and a name in CPython's namespace, for the same reason.
    CSYM.refuse_reserved(merged)

    # Collect module-routing directives and validate before side-effects.
    module_directives: list[tuple[str, str]] = []
    for key in C.components(fragment):
        value = fragment[key]  # gh-2974: tables only
        mod_name = value.get("module")
        if isinstance(mod_name, str) and mod_name:
            module_directives.append((key, mod_name))
    if module_directives:
        # gh-1677: the MERGED project. A split-layout project (`jm new`'s
        # default) declares `[module.X]` in `modules/X.toml`, which the
        # central manifest alone does not hold.
        known_mods = C.modules(C.load(root))
        for comp, mod_name in module_directives:
            if mod_name not in known_mods:
                raise ValueError(
                    f"object '{comp}' declares module='{mod_name}' but "
                    f"[module.{mod_name}] is not declared in {C.FILENAME} "
                    f"or a file it includes. "
                    f"Defined modules: {known_mods or ['(none)']}."
                )

    objects_dir = root / "objects"
    objects_dir.mkdir(exist_ok=True)
    dest = objects_dir / fragment_path.name
    src_resolved = fragment_path.resolve()
    if dest.resolve() != src_resolved:
        if LK.exists(
            dest,
            LK.absent(
                "whether a path _compose_fragment writes or reads is there"
            ),
        ):
            raise FileExistsError(
                f"{dest} already exists. Move or rename the incoming "
                f"fragment, or `jm remove` the object first."
            )
        shutil.copy2(fragment_path, dest)
        # gh-2095: a fragment the merged manifest reads, written by copy.
        _textio.wrote_toml()
        print(f"  copy    {fragment_path} -> {dest}")

    # Ensure `include = ["objects/*.toml"]` is present at the top of the
    # manifest. Phase 1 does a minimal targeted text edit; the
    # format-preserving multi-file writer arrives with the provenance
    # work in Phase 2.
    manifest = root / C.FILENAME
    text = manifest.read_text(encoding="utf-8")
    if "include" not in C.load_manifest(root):
        _textio.write_text(manifest, _INCLUDE_LINE + "\n" + text)
        print(f'  update  {manifest}  (include = ["objects/*.toml"])')

    # gh-1677: wired through the one reader and writer every verb uses --
    # `jm object --module` adds its object the same way. `save` writes
    # `[module.X]` back to the file that declares it (`modules/X.toml` in
    # the split layout), and spells a dotted id the way the manifest does
    # (`[module."dsp.filters"]`), which the text edit this replaces matched
    # in neither case: it refused the first, and silently left the second
    # unwired, so the object was built as a standalone extension.
    if module_directives:
        cfg = C.load(root)
        for comp, mod_name in module_directives:
            if comp not in C.module_objects(cfg, mod_name):
                C.add_to_module(cfg, mod_name, comp)
                print(f"  update  [module.{mod_name}]  (objects += {comp})")
        C.save(root, cfg)

    return dest


def _dangling_object_fragments(root: Path, cfg: dict) -> list[str]:
    """Objects defined in the manifest, referenced by no module, whose native
    sources are still in *module-object* shape (gh-327).

    An object section listed in no ``[module.X].objects`` is normally a
    standalone object — apply gives it its own ``.so``. But when an object is
    *removed* from its module and its ``objects/<obj>.toml`` fragment is left
    behind, it looks identical to a standalone object, so apply silently
    promotes it: it scaffolds a standalone module *over* the object's existing
    native dir, clobbering any hand-written ``<obj>_core`` lib that lived there
    (doppler's ``ddcr_core`` composed vendored sources — apply overwrote its
    CMakeLists).

    The two are distinguishable on disk: a real standalone object's
    ``native/src/<obj>/CMakeLists.txt`` builds its own extension
    (``Python3_add_library(<obj> MODULE …)``); a module object's carries only
    the ``<obj>_core`` OBJECT lib (its ``.so`` is the module's). So an object
    referenced by no module whose existing CMakeLists lacks that extension
    target is a *dangling* former-module fragment, not a standalone object.

    A brand-new standalone object (no native dir yet) has nothing to clobber and
    is materialized normally — only an existing module-shaped dir trips this.
    """
    module_owned = {
        o for m in C.modules(cfg) for o in C.module_objects(cfg, m)
    }
    dangling: list[str] = []
    for comp in C.components(cfg):
        if comp in module_owned:
            continue
        cml = INC.src_path(root, comp, cfg) / "CMakeLists.txt"
        if not LK.exists(
            cml,
            LK.check(
                "whether a path _dangling_object_fragments asks about is there"
            ),
        ):
            continue
        text = cml.read_text(encoding="utf-8")
        if not re.search(
            rf"Python3_add_library\(\s*{re.escape(comp)}\s+MODULE", text
        ):
            dangling.append(comp)
    return dangling


def run(
    root: Path,
    fragment: Path | None = None,
    only: str | None = None,
    *,
    honor_status_allow: bool = True,
    replay_out: Path | None = None,
    refuse_order: bool = True,
    renumber: "frozenset[str]" = frozenset(),
    refuse_renumber: bool = True,
) -> None:
    """Reconcile *root* against its manifest.

    ``replay_out`` — gh-949. When given, the manifest replay (jm's current
    render of every file, formatted to the project's own style) is copied
    there before anything in *root* is touched, and survives this call. Only
    `status` uses it, to compare create-only files that `apply` itself will
    never rewrite; passing it does not change what `apply` does.

    ``refuse_order`` -- gh-2465. False only from `status`, whose scratch
    apply must not refuse a definition whose parameter order the manifest
    does not share: `status` reports that itself, as ``ORDER``, beside
    everything else it finds, from the same `_ctorsig.order_drift`.

    ``renumber`` -- gh-2941. The ``[[enum]]`` names a deliberate
    renumbering is accepted for (``jm apply --renumber <enum>``); any other
    renumbered enum (`_config.renumbered`) is refused before a write.
    ``refuse_renumber`` is False only from `status`, which reports it as
    ``RENUMBER``.
    """
    # gh-823: apply is the command where these findings are actionable, so
    # it is the one that counts them and says how many matter. Reset here
    # rather than at import: a process running apply twice (the test suite
    # does, constantly) must not accumulate.
    _report.reset()

    cfg_path = root / C.FILENAME
    if not LK.exists(
        cfg_path, LK.check("whether a path run asks about is there")
    ):
        print(
            f"error: no {C.FILENAME} found in {root}.\n"
            "Run 'just-makeit new' first, or author a manifest to apply.",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-1660: a refused apply writes nothing. A fragment is composed before
    # any refusal can be asked, because every refusal reads the manifest
    # WITH it, and the reconcile's own stub guards follow its first writes
    # (gh-1676): what either wrote is put back by the command's `_undo`
    # record when a refusal follows (gh-1867), which `_cli.main` takes
    # around every mutating command.
    if fragment is not None:
        print(f"just-makeit: composing fragment {fragment}")
        try:
            _compose_fragment(root, fragment)
        except _report.Refusal as e:
            print(e.report(), file=sys.stderr)
            sys.exit(1)
        except (FileNotFoundError, FileExistsError, ValueError) as e:
            print(f"error: {e}", file=sys.stderr)
            sys.exit(1)
        print()
    _apply_manifest(
        root,
        only,
        honor_status_allow=honor_status_allow,
        replay_out=replay_out,
        refuse_order=refuse_order,
        renumber=renumber,
        refuse_renumber=refuse_renumber,
    )


def _refuse_renumbering(cfg: dict, renumber: "frozenset[str]") -> None:
    """gh-2941: a renumbered enum not asked for, and a `--renumber` that
    names no renumbered one, refused before anything is written."""
    found = C.renumbered(cfg)
    named = {r.name for r in found}
    recorded = (cfg.get("project") or {}).get(C.APPLIED_ENUMS) or {}
    stray = sorted(n for n in renumber if n not in named)
    if stray:
        C._refuse(
            [
                f"--renumber {n}: "
                + (
                    "no [[enum]] by that name."
                    if n not in C.enums(cfg)
                    else "jm has no record of its order yet, so there is "
                    "nothing to renumber -- this apply records it."
                    if n not in recorded
                    else "its order is its record's, or an append to it, "
                    "which renumbers nothing."
                )
                for n in stray
            ]
        )
    refused = [r for r in found if r.name not in renumber]
    if refused:
        C._refuse([C.renumber_refusal(refused)])


def _apply_manifest(
    root: Path,
    only: "str | None",
    *,
    honor_status_allow: bool,
    replay_out: "Path | None",
    refuse_order: bool,
    renumber: "frozenset[str]" = frozenset(),
    refuse_renumber: bool = True,
) -> None:
    """The body of :func:`run`, once any fragment is composed.

    Every refusal is asked before the first write into the tree -- except
    the reconcile phase's own stub guards, which follow its first writes
    (gh-1676); the command's `_undo` record puts those writes back
    (gh-1867). The `jm_version` stamp follows even those (gh-1660).
    """
    cfg = C.load(root)
    # gh-2941: before anything is written, like every refusal here.
    if refuse_renumber:
        _refuse_renumbering(cfg, renumber)
    # gh-1906: a C body `apply` could not honour -- an opaque field with no
    # `create_impl`, a body and its `_file` together -- before any write, on
    # a bare apply as on a fragment's.
    _refuse_impl_keys(cfg)
    # gh-1310: a family member whose family header is missing, before anything
    # is written -- jm cannot write that file, and every member would render
    # an `#include` of nothing.
    _missing = missing_family_headers(root, cfg)
    if _missing:
        for _comp, _hdr in _missing:
            _fam = C.core_family(cfg, _comp)
            print(
                f"error: `{_comp}` takes its definitions from"
                f" {_fam.macro}(...), and {INC.INC_DIR}/{_hdr} does not exist."
                f" Write it, defining {_fam.macro} with"
                f" {len(_fam.args)} argument(s) -- jm writes each member's"
                " declarations and the invocation, never the family header.",
                file=sys.stderr,
            )
        sys.exit(1)
    # gh-1117: refuse a `process_global` jm cannot make true, before anything
    # is written. A declaration that generated nothing and said nothing would
    # be gh-1118 in a new place -- a key read, accepted, silently doing
    # nothing -- and the thing it silently fails to do is the one the author
    # declared it for.
    try:
        _procglobal.validate(cfg)
    except _procglobal.ProcGlobalRefusal as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
    # gh-1578: the external-deps readers refuse a malformed entry. Read them
    # here, before any write, so a refusal leaves
    # the tree exactly as it was rather than half-applied.
    C.find_package_entries(cfg)
    C.pkg_module_entries(cfg)
    C.public_link_libs(cfg)
    C.public_defines(cfg)
    # gh-2074: and the apps, which `_app.replay` renders last -- so a
    # schema-8 `[app]` table is refused (naming `jm upgrade`) before the
    # first write, not after the last.
    C.apps(cfg)
    # gh-2423: and an unknown `[project] layout`, which every native path
    # below asks.
    INC.layout(cfg)
    # gh-1600: an additional library the tree cannot build is refused before
    # anything is written -- a missing core is a CMake configure error, and a
    # core also in lib<pkg> puts its objects in a consumer's link twice.
    _lib_errors = _libwiring.library_tree_errors(root, cfg)
    if _lib_errors:
        C._refuse(_lib_errors)
    # gh-1128: an ADOPTER jm cannot generate into is reported, not refused.
    # Every other module still shares one state; this one keeps its own copy
    # until its author adds the adopt to the binding they already write, and
    # `<comp>_procglobal.h` now carries the three names that needs.
    for _comp, _mod in _procglobal.hand_written_adopters(cfg):
        _report.warn(
            f"module '{_mod}' links {_comp}_core and is `no_generate`, so jm"
            f" writes no PyInit_ there: it keeps its OWN copy of {_comp}'s"
            f" process-global state while every other module shares one."
            f" Add the adopt to its hand-written binding —"
            f" {INC.rel(_procglobal.header_name(_comp, cfg), root)} shows it, with the"
            f" owner, attribute and capsule names as #defines.",
            gates=False,
        )
    # gh-595 / gh-598: refuse to generate from a manifest declaring a type no
    # binding can convert. Left unchecked neither failed — an unknown
    # return_type produced a binding that dropped the C result and returned
    # None, and an unmapped result-field type reached Py_BuildValue under an
    # "i" with no cast, truncating wide values. Both compiled cleanly. The CLI
    # front-ends have always rejected the same spellings; this closes the gap
    # on the TOML path, which is the one the manifest-as-SSOT workflow uses.
    type_errors = C.manifest_type_errors(cfg)
    if type_errors:
        print(
            f"error: unsupported type in {C.FILENAME}:\n"
            + "\n".join(type_errors),
            file=sys.stderr,
        )
        sys.exit(1)
    # gh-1997: an object's hand-written method rows, before anything is
    # written -- a row shadowing a generated member, or naming no function,
    # renders a binding that compiles and does not do what it says.
    from . import _extramethods

    _extra_errors = _extramethods.manifest_errors(root, cfg)
    if _extra_errors:
        C._refuse(_extra_errors)
    # gh-2302: a setter whose status the binding would discard. Before
    # anything is written: a standalone header's declaration would be
    # rewritten to `void` below, out of step with its definition.
    from ._property import discarded_setter_status

    # gh-2543: first, because a method that took a property accessor's C
    # name makes every check below read the method's prototype as the
    # accessor's, and name the wrong cause.
    _clashes = [
        msg
        for comp in C.components(cfg)
        for msg in CSYM.member_clashes(cfg, comp)
    ]
    if _clashes:
        C._refuse(_clashes)
    _dropped_status = discarded_setter_status(root, cfg)
    if _dropped_status:
        C._refuse(_dropped_status)
    # gh-2538: and a getter declared in the other shape from the one its
    # binding calls (a property moved to or from `getter_status`).
    from ._property import getter_shape_mismatch

    _getter_shape = getter_shape_mismatch(root, cfg)
    if _getter_shape:
        C._refuse(_getter_shape)

    # gh-327: refuse to silently promote a former module object — whose
    # fragment was left behind after `objects = [...]` dropped it — into a
    # standalone module over its existing (possibly hand-owned) native dir.
    # Scoped to a full apply; `--only X` never touches unrelated objects.
    if only is None:
        dangling = _dangling_object_fragments(root, cfg)
        if dangling:
            lines = [
                f"error: object '{o}' is defined but not listed in any "
                f"[module.X].objects, and {INC.src_dir(o, cfg)}/ already"
                " holds a "
                f"module-style core lib.\n"
                f"  Promoting it to a standalone module would overwrite those "
                f"files. Resolve by either:\n"
                f"    - add '{o}' back to a module's objects list, or\n"
                f"    - remove the objects/{o}.toml fragment (and its "
                f"{INC.src_dir(o, cfg)}/ dir) if the object is gone."
                for o in dangling
            ]
            print("\n".join(lines), file=sys.stderr)
            sys.exit(1)

    # Resolve --only to (only_mod, only_comp).  A module name produces
    # only_mod with only_comp=None (full splice for that module).  A
    # component name produces only_comp plus the owning module (or None for
    # standalone components).
    only_mod: str | None = None
    only_comp: str | None = None
    if only is not None:
        mods = C.modules(cfg)
        comps = C.components(cfg)
        if only in mods:
            only_mod = only
        elif only in comps:
            only_comp = only
            only_mod = C.component_module(cfg, only)
        else:
            print(
                f"error: --only: '{only}' is not a known module or "
                f"component in {C.FILENAME}",
                file=sys.stderr,
            )
            sys.exit(1)

    print(f"just-makeit: applying {C.FILENAME}")
    print()

    # gh-1474: before anything below writes, so the report can be decided by
    # the bytes each file ends with rather than by who wrote to it.
    _before = _tree_digests(root)

    # gh-2423: a native test or bench still where another `[project]
    # layout` puts it moves to where this one does, before anything is
    # materialised -- so no scaffold lands beside the author's copy, and the
    # CMake reconciled below names a file that is there. A move, not a
    # re-render: the bytes are theirs. gh-2427: and a header, before the
    # replay, which reads the real tree's headers (their docs, the author's
    # bodies) from where this layout puts them. Every refusal above has been
    # asked; the command's `_undo` record covers a later one (gh-1867).
    # gh-2459: jm moves out of, or writes into, a directory only where it
    # can show the files there are its own -- asked before the first move.
    _refuse_unverified_moves(root, cfg, only)
    _new_place_files = _new_places(root, cfg)
    # A sacred core already at a new place needs no render to be foreign:
    # refused before anything moves next to it.
    _refuse_unowned_new_places(root, None, cfg, _new_place_files)
    _moves = [
        (o, n)
        for o, n in INC.relocations(root)
        if LK.is_file(
            root / o,
            LK.absent(
                "whether a path _apply_manifest writes or reads is there"
            ),
        )
    ]
    relocated = _relocate_native(root)
    # A moved file is the same file at a new path: it carries its "before"
    # digest along, so the report says what changed in it, not `create`
    # (gh-2427; a rename prints its own `renamed` line).
    for _old, _new in _moves:
        if LK.is_file(
            root / _new,
            LK.absent(
                "whether a path _apply_manifest writes or reads is there"
            ),
        ) and not LK.exists(
            root / _old,
            LK.absent(
                "whether a path _apply_manifest writes or reads is there"
            ),
        ):
            _before.setdefault(_new, _before.get(_old))
            _before.pop(_old, None)
    if any(p.name.endswith(".toml") for p in relocated):
        # A manifest string named a moved header and was respelled.
        cfg = C.load(root)

    from . import _object as _obj_mod

    with tempfile.TemporaryDirectory(prefix="jm-apply-") as tmp:
        temp_root = Path(tmp) / C.project_name(cfg)
        # The generators print progress for the throwaway temp tree; that
        # output names temp paths and would only confuse the user.
        try:
            # The replay's scopes and why each is there: `replay_project`.
            replay_project(cfg, temp_root, root)
        except (ValueError, FileNotFoundError) as e:
            from ._report import error_report

            print(error_report(e), file=sys.stderr)
            sys.exit(1)
        # gh-2459: a component's new place held nothing jm cannot show is
        # its own -- asked of the render just made, before the first write.
        _refuse_unowned_new_places(root, temp_root, cfg, _new_place_files)
        # gh-2465: a declaration rendered into an order the author's
        # definition does not have, with the same types, compiles and swaps
        # the arguments of every caller who follows the header. Asked of the
        # replay just made, before the first write into the tree.
        if refuse_order:
            from . import _ctorsig

            _reorders = _ctorsig.order_drift(root, temp_root, cfg)
            if _reorders:
                C._refuse([d.describe() for d in _reorders])
        # gh-493: reformat the throwaway scaffold to the project's house style
        # *before* it is compared against the real tree, so a c_style project's
        # on-disk (formatted) *_ext.c glue matches the freshly rendered glue
        # instead of reading as perpetual drift on every `apply`/`status`. Only
        # *_ext.c is touched (see _cfmt._generated_c_files); sacred sources are
        # unformatted on both sides and already compare equal. No-op unless
        # c_style is set, and a soft no-op if clang-format is absent (both
        # sides then stay jm-style, still equal). The real project's
        # .clang-format decides the layout on both sides, so it is what the
        # temp tree must hold *for the pass*: a project that has edited its
        # style would otherwise have its glue formatted two ways and read as
        # perpetual drift.
        #
        # gh-960: the replay now renders a `.clang-format` of its own, which
        # is the whole point — it is what makes an out-of-date one visible to
        # `status`. So jm's render is put back afterwards, before the snapshot
        # the create-only comparison is taken from. The pass sees the
        # project's file; the comparison sees jm's.
        #
        # A project that formats its C and ships no style file keeps jm's
        # render for the pass. Its glue reads as stale for exactly one run —
        # `_sync_missing` below writes the style file and `_sync_aggregates`
        # rewrites the glue to match it, so the two converge together rather
        # than the style file landing first and the glue going stale after.
        from . import _cfmt

        real_cf = root / ".clang-format"
        temp_cf = temp_root / ".clang-format"
        rendered_cf = (
            temp_cf.read_bytes()
            if LK.is_file(
                temp_cf,
                LK.absent(
                    "whether a path _apply_manifest writes or reads is there"
                ),
            )
            else None
        )
        if C.c_formatting_on(cfg) and LK.is_file(
            real_cf,
            LK.absent(
                "whether a path _apply_manifest writes or reads is there"
            ),
        ):
            shutil.copy2(real_cf, temp_cf)
        _cfmt.format_project(temp_root, cfg, quiet=True)
        if rendered_cf is not None:
            temp_cf.write_bytes(rendered_cf)
        # gh-746: the same symmetry for generated Python. Formatting the real
        # tree but not the tree it is compared against is what makes a drift
        # gate unclearable (gh-635); both sides run the same command.
        from . import _pyfmt as _pyfmt_mod

        _pyfmt_mod.format_project(temp_root, cfg, quiet=True)
        # gh-949: hand the finished replay back to the caller. It is jm's
        # current render of the whole project — the only tree that knows what
        # a create-only file *would* look like today — and it dies with the
        # `with` block, so `status` cannot compute OUTDATED without it.
        #
        # Snapshotted here, after the formatting passes (so both sides have
        # been through the project's own style) and before `_sync_missing`,
        # which is the first step to touch the real tree. A caller that
        # diffs a post-reconcile snapshot would be comparing against a tree
        # some of whose files it had just written itself.
        if replay_out is not None:
            shutil.copytree(temp_root, replay_out, dirs_exist_ok=True)
        # gh-975: measured against the same snapshot, and before the splices
        # below run — a splice with no anchor writes nothing and reports
        # "unchanged", which is what made the loss silent. Printed after the
        # created/updated lines so it is the last thing on screen.
        unanchored = _createonly.missing_anchors(root, temp_root)
        # gh-1185: the reconcile phase refuses too, and its refusals are
        # manifest questions — the stub splice will not write a file that
        # would lose hand-owned content (gh-765/gh-1092). Only the REPLAY was
        # inside a handler, so those arrived as a stack trace: a traceback for
        # something the author can fix by editing a TOML line, with the
        # diagnostic jm had carefully written buried at the bottom of it.
        try:
            _owned = _owned_fragments(root, cfg)
            _refuse_owned_that_would_lose(temp_root, root, _owned)
            # gh-1840: and an author's OBJECT library in a CMakeLists the
            # reconcile below rewrites.
            _refuse_cmake_that_would_lose(temp_root, root, cfg)
            _scaffolds = _owned_scaffolds(temp_root, root)
            # The first write into the tree: nothing above it has written.
            # gh-1899: a Makefile still rendered for the backend the project
            # no longer uses is replaced, so the switch reaches the build.
            # The command's `_undo` guard (gh-1867) puts it back on failure.
            _backend: "str | None" = None

            def _switch_backend() -> None:
                nonlocal _backend
                _backend = reconcile_backend_makefile(root, cfg, temp_root)

            held_writes(
                cfg,
                root,
                [root / "Makefile"],
                honor_status_allow,
                _switch_backend,
            )
            if _backend:
                print(_backend)
            created = _sync_missing(
                temp_root,
                root,
                _owned | _scaffolds,
                cfg=cfg,
                honor=honor_status_allow,
            )
            impl_patched = _patch_step_impls(root, cfg)
            # gh-541: promote an already-scaffolded component's sacred
            # destructor to `int` when the manifest now declares it fallible.
            # Must run before _sync_aggregates writes the glue that calls it.
            impl_patched += _patch_destroy_signatures(root, cfg)
            updated = _sync_aggregates(
                temp_root,
                root,
                cfg,
                only_mod=only_mod,
                only_comp=only_comp,
                honor_status_allow=honor_status_allow,
            )
        except ValueError as e:
            # Same shape as the replay's handler above: the message is
            # already written for a reader, so print it and stop rather than
            # decorating a stack trace with it.
            from ._report import error_report

            print(error_report(e), file=sys.stderr)
            sys.exit(1)

        # gh-183: record the generating jm version (monotonic; surgical
        # write). gh-1660: after the LAST refusal above, never before it --
        # stamped first, a refused apply still rewrote the manifest to say
        # this jm had generated a project it had just refused to touch.
        _stamped = C.stamp_jm_version(root, cfg)
        if _stamped:
            print(
                f"  stamp   {C.FILENAME}  [project] jm_version = {_stamped}\n"
            )

        # gh-2459: and what this run placed, from which the next run computes
        # every former place -- after the moves (`_relocate_native`) and the
        # renders have landed and the last refusal has passed, and only for
        # a full apply: `--only` places one component, not the project.
        # Never in `status`'s scratch run (`replay_out`): the record is jm's
        # state, not a definition the author's manifest is missing.
        if only is None and replay_out is None:
            for _note in C.record_applied(root, cfg, renumber):
                print(f"  record  {_note}")

        # gh-1294: a declared method with no body in `_core.c`. INSIDE the
        # `with`, because the stub text is the temp tree's and that tree is a
        # TemporaryDirectory -- placed after it, `temp_root` no longer exists
        # and the splice silently found nothing to do, which is the same
        # silence the issue is about.
        core_spliced = _splice_missing_core_definitions(root, temp_root, cfg)
        for _p, _names in core_spliced:
            _rel_c = _p.relative_to(root) if _p.is_absolute() else _p
            print(
                f"  update  {_rel_c}: scaffolded "
                f"{', '.join(f'{n}()' for n in _names)}"
            )

        # gh-2574: a method that newly declares `why` on a module object
        # keeps its old prototype -- that sacred header only gains
        # declarations -- so the binding just written passes `&_why` to a
        # function that does not take it. gh-2588: a standalone object's
        # header is refreshed above, but the author's DEFINITION keeps the
        # old signature, so `why_drift` reads that too. Said here, on the channel gh-632's
        # prototype replacement warns on, since this run wrote the call and
        # the build is where it would surface otherwise. After every write,
        # inside the `with` (the render is the temp tree's); never in
        # `status`'s scratch run, which reports it as `WHY` itself.
        if replay_out is None:
            from . import _ctorsig

            for _d in _ctorsig.why_drift(root, temp_root, cfg):
                _report.warn(
                    f"{_d.rel}: {_d.fn}() and the manifest disagree about"
                    " its trailing `int *status` / `const char **why`, so"
                    " the binding does not compile against it\n"
                    f"    {_d.side + ':':<10}{_d.fn}({_d.declared})\n"
                    f"    manifest: {_d.fn}({_d.rendered})\n"
                    # gh-2584: what differs, in `append_tail`'s order.
                    f"  {_ctorsig.tail_remedy(_d.declared, _d.rendered)}"
                    " the declaration and its _core.c definition (or"
                    " change the manifest key); see `jm status` (WHY).",
                    # `jm status --check` counts it (WHY).
                    gates=_report.gates_on("WHY"),
                )

    # gh-2906: each component CMakeLists the bench target is appended to.
    bench_updated = held_writes(
        cfg,
        root,
        [
            INC.src_path(root, comp, cfg) / "CMakeLists.txt"
            for comp in C.components(cfg)
        ],
        honor_status_allow,
        lambda: _reconcile_bench_cmake(root, cfg),
    )

    # Refresh runtime __doc__ in per-object binding fragments
    # (<mod>_ext_<obj>.c). _sync_aggregates reconciles the module
    # aggregator/.pyi/CMake but not these sacred fragments, so a header Doxygen
    # edit reaches the .pyi while the runtime PyMethodDef / tp_doc / PyGetSetDef
    # docs keep the stale scaffold fallback. _docsync transplants only the
    # doc-string slots into the existing fragment — every function body and
    # every hand-written non-manifest binding is left byte-for-byte identical.
    from . import _docsync

    # gh-2906: every module's per-object fragment it may refresh.
    _frags = [
        f
        for mod in C.modules(cfg)
        for f in LK.files(
            INC.src_path(root, C.module_paths(mod).cname, cfg),
            f"{C.module_paths(mod).cname}_ext_*.c",
            why=LK.writes("the module fragments apply refreshes"),
        )
    ]
    _frag_out: "list[Path]" = []
    _kept_none = {
        f.resolve()
        for f in held_writes(
            cfg,
            root,
            _frags,
            honor_status_allow,
            lambda: _frag_out.extend(
                _docsync.refresh_module_fragment_docs(
                    root, cfg, only_mod=only_mod
                )
            ),
        )
    }
    # What it refreshed, less any fragment put back as the author's.
    frag_doc_updated = [f for f in _frag_out if f.resolve() in _kept_none]

    # gh-917: format what was just written into the REAL tree. The pass above
    # (line ~2120) formats the throwaway scaffold, which is the right thing for
    # the comparison it feeds — but the member-level reconciliation writes
    # here, afterwards, from a fresh render. On a c_style project that left one
    # fragment holding two C styles: jm's for the members it had rewritten, the
    # project's for everything around them, with a `}` in the middle keeping
    # the old indentation.
    #
    # Scoped to the files this run touched, not the whole tree — an unrelated
    # `apply` should not turn a drifted project into a hundred-file diff.
    from . import _cfmt as _cfmt_mod

    _cfmt_mod.format_files(
        root, cfg, [*created, *updated, *frag_doc_updated, *bench_updated]
    )

    # gh-2629: the CI's Pythons are the project's pyproject.toml
    # classifiers, rendered rather than read at run time -- so every apply
    # rewrites that one value (and nothing else in the workflow) to match.
    # `status` replays this, so a list behind its classifiers is STALE; a
    # list jm cannot locate is named here and under `status`'s CI PYTHONS.
    from . import _pythons

    _ci_written, _ci_notes = _pythons.sync_ci(
        root,
        cfg=cfg,
        honor=honor_status_allow,
    )
    updated += [root / rel for rel in _ci_written]
    for _note in _ci_notes:
        print(f"  note: {_note}")

    # gh-975: a splice whose anchor is gone writes nothing and says
    # "unchanged", which reads exactly like "already correct". Name it, with
    # what was not written and where the line belongs — the alternative jm
    # cannot take is putting the anchor back itself, since its position in a
    # file the author owns is a guess, and guessing wrong wires a component in
    # ahead of the targets it needs.
    # gh-1922: `status_allow` exempts several of the findings below from
    # `status --check`, and an exempted one is not marked `!`.
    from ._status import _is_allowed

    _allow = C.status_allow(cfg)
    for rel, anchor in unanchored:
        _report.warn(
            f"{rel} has no `{anchor}` line, so jm did not write "
            f"{CMAKE_SPLICE_ANCHORS[anchor]} into it. "
            "Restore the line (jm's scaffold puts it after "
            "`enable_testing()`), or keep that wiring yourself and name "
            "the file in [project] status_allow.",
            gates=_report.gates_on(
                "UNANCHORED", allowed=_is_allowed(rel, _allow)
            ),
            stream=sys.stdout,
            indent="  ",
        )

    # gh-1472: named on every apply until it is gone -- held back above, so
    # without this line the rename would simply never happen.
    for _old, _new in _createonly.superseded(root):
        _report.warn(superseded_advice(root, _old, _new), gates=False)

    # gh-442: non-fatal — jm has no way to know which side (manifest or
    # hand-written header doc) is the stale one, so it warns rather than
    # failing the apply. `jm status --check` promotes this to a CI-gating
    # DRIFT section for projects that want it enforced.
    # gh-1141: the same shape, one level up — the generated copies of
    # `[project] version` that disagree with it. Non-fatal for the same
    # reason: a release bumps `pyproject.toml` and never the manifest, so jm
    # has no standing to say which side is stale, and `status --check`
    # promotes it to a gating VERSION section for projects that want it.
    from . import _projversion

    for _v in _projversion.drift(root, cfg):
        _report.warn(
            f"{_v.rel} says version {_v.found!r}, manifest says "
            f"{_v.expected!r} — one of these is stale",
            gates=_report.gates_on(
                "VERSION", allowed=_is_allowed(_v.rel, _allow)
            ),
            stream=sys.stdout,
            indent="  ",
        )

    # gh-1142: and the contract header left behind by a component that has
    # stopped declaring `process_global`. Warned HERE, not only in `status`,
    # because this run is what created the orphan — it stripped the rendezvous
    # from every generated PyInit_ moments ago, and the moment that happens is
    # when the author can still remember why.
    for _orphan in _procglobal.orphan_headers(root, cfg):
        _report.warn(
            f"{_orphan} describes a rendezvous that is no longer generated: "
            f"{_orphan.split('/')[2].removesuffix('_procglobal.h')} does not "
            "declare `process_global`. jm does not delete files — remove it, "
            "or re-declare the key",
            gates=_report.gates_on(
                "ORPHAN", allowed=_is_allowed(_orphan, _allow)
            ),
            stream=sys.stdout,
            indent="  ",
        )

    # gh-2316: and a Python benchmark the object declines. Warned on every
    # apply while it is on disk, as gh-1142's orphan header is: apply is
    # what an author runs after changing the manifest, so it is where the
    # disagreement is first seen.
    for _declined in C.declined_python_benches(root, cfg):
        _report.warn(
            f"{_declined} is a Python benchmark for an object that declares "
            "`no_python_bench`, so jm no longer renders or reconciles it. "
            "jm does not delete files — remove it, or drop the key",
            gates=_report.gates_on(
                "DECLINED", allowed=_is_allowed(_declined, _allow)
            ),
            stream=sys.stdout,
            indent="  ",
        )

    # gh-1154: a manifest `doc` carrying more than one paragraph. The
    # renderer drops the rest for a function and reflows it into prose for a
    # method, both silently; this says so and names the header path, which
    # already renders a complete numpy docstring from Doxygen.
    from . import _docstring as _doc_mod

    for _md in _doc_mod.manifest_docs_with_sections(cfg, root):
        _report.warn(
            _doc_mod.manifest_doc_advice(_md),
            gates=_report.gates_on(
                "DOC", allowed=_is_allowed(_md.where, _allow)
            ),
            stream=sys.stdout,
            indent="  ",
        )

    for obj in C.components(cfg):
        for name, m_dflt, h_dflt in _obj_mod.init_param_drift(cfg, root, obj):
            # Gating: `init_param_drift` is exactly what fills `status`'s
            # DRIFT section, which reaches `drift_count` — so leaving this
            # unactioned fails `--check`. Stays on stdout, inside apply's own
            # block, with the mark carrying the weight.
            _report.warn(
                f"{obj}.{name} default mismatch: "
                f"manifest={m_dflt!r} header={h_dflt!r} "
                f"({INC.core_rel(obj, cfg)}) — one of these is stale",
                gates=_report.gates_on("DRIFT"),
                stream=sys.stdout,
                indent="  ",
            )

    # gh-1361: each component's link-check table, from the binding and header
    # as they now stand. From the real tree, so `status` -- which replays this
    # on a copy -- computes the same bytes.
    from . import _linkcheck

    for obj in C.components(cfg):
        # gh-2906: the table is held like any file `status_allow` names.
        updated += held_writes(
            cfg,
            root,
            [_linkcheck.symbols_file(root, obj, cfg)],
            honor_status_allow,
            lambda: _linkcheck.write(root, cfg, obj),  # noqa: B023
        )

    # gh-1404: the element contract between a writer and a reader. Beside
    # the link-check table above and for the same reason -- the scaffolded
    # test is jm's only while it carries `# jm:generated` (gh-1489): the
    # author takes it over by deleting that line, and a project scaffolded
    # before the line has none, so an invariant appended there would never
    # reach either.
    from . import _invariants

    _pkg = C.project_name(cfg)
    for obj in C.components(cfg):
        updated += held_writes(
            cfg,
            root,
            [_invariants.file_for(root, cfg, obj, C.module_of(cfg, obj))],
            honor_status_allow,
            lambda: _invariants.write(root, cfg, obj, _pkg),  # noqa: B023
        )

    # gh-184: re-materialise the recorded app, not a default one.
    #
    # gh-1477: BEFORE the report, with the verb's own progress captured, so
    # its writes are reported by the bytes they leave like every other write
    # here. It ran after the summary and printed its own unconditional
    # `update` lines, so an unchanged app project announced three rewrites on
    # every apply. `_app.replay` is the one call, shared with `jm config
    # version` (gh-2069).
    from . import _app

    app_written = _app.replay(root, cfg)

    # gh-1474: after the LAST write -- the formatter pass, the link-check
    # tables, the invariants file, the app -- each path decided by the bytes
    # it ends with. A write the formatter undid, or a file two modules merged
    # in turn, changed nothing and says nothing; and the summary below counts
    # the same lines it follows, so the two cannot disagree.
    _changed = _changed_report(
        root,
        _before,
        [
            *created,
            *impl_patched,
            *relocated,
            *updated,
            *bench_updated,
            *frag_doc_updated,
            *app_written,
        ],
    )
    for verb in ("create", "update", "eol"):
        for v, rel in _changed:
            if v == verb:
                print(f"  {verb:<6}  {rel}")

    print()
    # gh-2680: an explicit key the tree does not honour yet is said, not
    # left silent -- `status` notes it too.
    from ._object import undeclared_max_out_fn

    for _comp in C.components(cfg):
        for _name, _mo in undeclared_max_out_fn(cfg, root, _comp):
            _report.warn(
                f"{_comp}.{_name} names max_out_fn `{_mo}`, which its header"
                " does not declare: the list of records keeps its fixed"
                " max_results buffer until it is declared and defined."
            )
    _impl_rels = {_project_rel(root, p) for p in impl_patched}
    _n_created = sum(1 for v, _ in _changed if v == "create")
    _n_impl = sum(1 for v, r in _changed if v == "update" and r in _impl_rels)
    # gh-1641: a CRLF file rewritten as LF reconciled nothing.
    _n_eol = sum(1 for v, _ in _changed if v == "eol")
    _reconciled = len(_changed) - _n_created - _n_impl - _n_eol
    if _changed:
        print(
            f"Done!  Materialized {_n_created} new file(s), "
            f"patched {_n_impl} impl(s), and "
            f"reconciled {_reconciled} wiring file(s)"
            f" from {C.FILENAME}."
            + (
                f"  {_n_eol} file(s) differed only in line endings"
                " and are LF again."
                if _n_eol
                else ""
            )
        )
    elif unanchored:
        # gh-975: "already matches — nothing to do" is the sentence that made
        # the loss invisible. jm did nothing here because it could not, which
        # is the opposite claim.
        print(
            f"Done!  No file changed — but {len(unanchored)} splice(s) above "
            f"had nowhere to go, so this run did NOT\n"
            f"       reconcile {C.FILENAME}."
        )
    else:
        print(f"Done!  Project already matches {C.FILENAME} — nothing to do.")

    # gh-752: the stubs have just been written, so this measures them rather
    # than predicting. Reported after the summary because it is a note about
    # the *author's* text, not a result of the apply.
    from . import _codecheck

    _codecheck.report(root, cfg)
    # gh-1493: and a manifest `doc` line, which renders verbatim too.
    _codecheck.report_docs(root, cfg)

    # gh-806: apply is the command that materialises a scaffold over a renamed
    # component's target, so it is the one that must say the previous file is
    # now compiled by nothing. Reported after the summary and on stderr, not
    # inside the create/update block: the finding is about files apply did
    # *not* touch, and the ones it did are already listed above.
    from . import _hollow

    _hollow.report(root, cfg, indent="")

    # gh-823: last, after everything that could warn. A count is what survives
    # a long scroll when individual lines do not — the warning that cost
    # doppler months was correct, printed every run, and indistinguishable
    # from the dozen advisory ones around it.
    _report.trailer()
