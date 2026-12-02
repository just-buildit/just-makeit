"""
_regenerate.py — `just-makeit regenerate <component>`.

The deliberate-refresh half of the sacred/glue contract. ``jm apply``
never overwrites a component's sacred ``_core.c`` (and preserves the inline
``step()`` body inside ``_core.h``), so to get a clean, fresh scaffold the
user removes the component's files and lets apply recreate them. This verb
does exactly that — ``rm`` every file the component owns, then ``jm apply``
— behind a single confirmation (skippable with ``--force``).

Unlike ``jm remove``, the manifest is left untouched: the component stays
declared, only its generated source is rebuilt.

By default, hand-written bodies in ``_core.c``/``_core.h`` (create/destroy/
reset, ``step()``, getters/setters, method implementations — anything past
the boilerplate ``*_steps`` dispatch loop) are lifted before the sacred files
are deleted and spliced back into the freshly regenerated ones (gh-267),
reusing the same by-name extract/restore machinery ``jm apply`` already uses
to preserve hand-patched module ``_ext.c`` glue. A body comes back only
where the rebuilt file defines the same function with the same signature;
everything else in the two files -- an ``#include``, ``#define``, typedef,
struct member, global, helper or comment the author added -- is the fresh
render's (gh-3019), except the collocated object's module code (gh-2843).
Pass ``--discard`` to restore nothing (:func:`discard_loss` says what that
destroys, gh-3026). Always ``git stash`` (or commit) first.

An object in a ``no_generate`` module is refused, before anything is
deleted: ``jm apply`` writes none of that module, so nothing would rebuild
what this deletes (:func:`refuse_hand_written`, gh-2087).
"""

from __future__ import annotations

from . import _textio

import sysconfig
import sys
from pathlib import Path

from . import _config as C
from . import _incpath as INC
from ._docstring import max_out_prototypes, restore_max_out_prototypes
from ._keys import METHOD_KEYS, OBJECT_KEYS
from ._linkcheck import binding_sources
from ._object import (
    _extract_c_function_bodies,
    _restore_c_function_bodies,
    carry_module_core,
    lost_conditionals,
    merge_core,
    stale_items,
)
from ._remove import _confirm, _object_paths, _rm
from ._report import Refusal


def deleted_impl_sources(
    root: Path, cfg: dict, component: str, paths: "list[Path]"
) -> "list[str]":
    """Each ``*_impl_file`` of *component* that names a file in *paths*.

    gh-1867. A rebuild deletes *paths* and has `apply` write the component
    again, and `apply` lifts a body from every ``*_impl_file`` as it does
    -- from a file the delete has just removed, when one names a file
    inside the component. That refusal came after the delete, which lost
    the component; `_undo` now puts it back, but the refusal would still
    say "file not found" of a file that is there. Asked here, before
    anything is deleted, it can say what is wrong.

    The keys are read from `_keys`: every ``*impl_file`` key an object
    table or one of its methods may carry, so a new one is covered.

    Returns
    -------
    list of str
        ``<table>.<key> = '<value>'`` for each: the object's own keys,
        then each method's, in the order the manifest lists the methods.

    Examples
    --------
    >>> root = Path("/p")
    >>> cfg = {"o": {"impl_file": "native/src/o/o_core.c::o_step",
    ...              "methods": [{"name": "m", "impl_file": "ref.c::k"}]}}
    >>> deleted_impl_sources(root, cfg, "o", [root / "native/src/o"])
    ["o.impl_file = 'native/src/o/o_core.c::o_step'"]
    >>> deleted_impl_sources(root, cfg, "o", [root / "ref.c"])
    ["o.methods.m.impl_file = 'ref.c::k'"]
    """
    doomed = [p.resolve() for p in paths]
    tables = [(component, cfg.get(component) or {}, OBJECT_KEYS)] + [
        (f"{component}.methods.{m.get('name', '?')}", m, METHOD_KEYS)
        for m in C.methods(cfg, component)
    ]
    found = []
    for label, table, keys in tables:
        for key in sorted(k for k in keys if k.endswith("impl_file")):
            ref = table.get(key)
            if not isinstance(ref, str):
                continue
            src = (root / ref.partition("::")[0]).resolve()
            if any(src == d or d in src.parents for d in doomed):
                found.append(f"{label}.{key} = {ref!r}")
    return found


def refuse_hand_written(cfg: dict, component: str, action: str) -> None:
    """Refuse to rebuild *component* when `apply` would not write it back.

    A rebuild deletes the component's files -- its ``_core.c``, ``_core.h``,
    CMakeLists, binding fragment, C test and bench -- and has ``jm apply``
    write them again from the manifest. An object in a ``no_generate``
    module is the author's by declaration, and ``apply`` writes none of it,
    so on one the delete was the whole of the rebuild (gh-2087): ``jm add
    --state`` removed ``_core.c`` with the author's edits in it, and the
    rest, and exited 0; ``apply`` then had nothing to do.

    :func:`run` calls this first, so every rebuild passes it before
    anything is deleted -- ``jm regenerate`` with or without ``--discard``,
    and any caller added later. A caller that edits the manifest calls it
    as well, before it asks or saves, so a refusal leaves the tree exactly
    as it found it. ``tests/test_gh2087_no_generate_rebuild_refused.py``
    reads the callers of :func:`run` from the source and holds each to that.

    Parameters
    ----------
    cfg : dict
        The loaded manifest.
    component : str
        The component the command would rebuild.
    action : str
        What the command was asked to do, as the refusal opens with it:
        ``"add state (y) to 'o'"``.

    Raises
    ------
    Refusal
        When *component* belongs to a ``no_generate`` module. It names the
        route instead: edit the C by hand.

    Examples
    --------
    >>> cfg = {"module": {"mod": {"objects": ["o"], "no_generate": True}}}
    >>> try:
    ...     refuse_hand_written(cfg, "o", "regenerate 'o'")
    ... except Refusal as exc:
    ...     print(str(exc).split(":")[0])
    cannot regenerate 'o'

    An object `apply` writes, standalone or in a generated module, passes:

    >>> refuse_hand_written({"o": {}}, "o", "regenerate 'o'")
    >>> cfg = {"module": {"mod": {"objects": ["o"]}}}
    >>> refuse_hand_written(cfg, "o", "regenerate 'o'")
    """
    module = C.hand_written_module(cfg, component)
    if module is None:
        return
    raise Refusal(
        f"cannot {action}: module '{module}' is `no_generate`, so"
        f" '{component}' is yours and `jm apply` writes none of it. A"
        " rebuild deletes its files -- _core.c with your edits, the header,"
        " binding and tests -- and nothing writes them back. Edit the C by"
        " hand instead."
    )


def refuse_hand_written_member(
    cfg: dict, module: "str | None", action: str
) -> None:
    """Refuse to declare a member in *module* when it is ``no_generate``.

    A member verb -- `jm method`, `jm property`, `jm warning`, `jm error`,
    `jm record`, `jm view`, `jm function` -- writes the member's row into
    the manifest and renders it into the component's C, binding fragment,
    ``.pyi`` and tests. A ``no_generate`` module's files are all the
    author's, and `jm apply` writes none of them, so on one of its objects
    the verb rewrote hand-written files and then left a manifest `apply`
    refused, replaying a member into an object it never scaffolded
    (gh-2116). Refused instead, before anything is written: the member is
    the author's to write, in their own C and binding.

    Every member verb asks this first, against the module that owns the
    object (`C.hand_written_module`) or the module it names.
    ``tests/test_gh2116_no_generate_members.py`` runs every member verb on
    an object in a ``no_generate`` module and holds each to this refusal
    with the tree byte-identical.

    Parameters
    ----------
    cfg : dict
        The loaded manifest.
    module : str or None
        The module the member would be declared in; None for a standalone
        object, which always passes.
    action : str
        What the command was asked to do, as the refusal opens with it:
        ``"add method 'm' to 'o'"``.

    Raises
    ------
    Refusal
        When *module* is ``no_generate``. It names the route instead: edit
        the C by hand.

    Examples
    --------
    >>> cfg = {"module": {"mod": {"objects": ["o"], "no_generate": True}}}
    >>> try:
    ...     refuse_hand_written_member(cfg, "mod", "add method 'm' to 'o'")
    ... except Refusal as exc:
    ...     print(str(exc).split(":")[0])
    cannot add method 'm' to 'o'
    >>> refuse_hand_written_member(cfg, None, "add method 'm' to 'o'")
    >>> cfg = {"module": {"mod": {"objects": ["o"]}}}
    >>> refuse_hand_written_member(cfg, "mod", "add method 'm' to 'o'")
    """
    # The one predicate the verb's own writes ask too, file by file.
    if module is None or C.may_write_module_file(cfg, module):
        return
    raise Refusal(
        f"cannot {action}: module '{module}' is `no_generate`, so it is"
        " yours and `jm apply` writes none of it -- not its C, its binding,"
        " its .pyi or its tests -- and a member the manifest declares there"
        " would reach none of them. Edit the C by hand instead."
    )


#: What `jm add` and `jm remove state` keep of the author's core, in the
#: words their prompts, the rebuild's listing and the help say it (gh-3026).
MERGE_KEEPS = (
    "everything you wrote there stays where it is -- function bodies,"
    " #include, #define, helpers, comments. What jm rendered and you left"
    " as it was follows the change. Something you edited that the change"
    " rewrites too is refused, naming it, and nothing is changed."
)


def member_merges(cfg: dict, component: str) -> bool:
    """Whether a member verb's rebuild of *component* (`jm add`, `jm remove
    state`) merges its edit into the author's core (gh-3026), rather than
    discarding the core as it did before.

    Every object but the one collocated with its module, whose core is the
    module's and keeps its own route (the carry, gh-2843).

    >>> member_merges({"o": {}}, "o")
    True
    >>> member_merges({"module": {"m": {"objects": ["m"]}}, "m": {}}, "m")
    False
    """
    module = C.component_module(cfg, component)
    return not (module and C.collocated_object(cfg, module) == component)


#: Why the object named for its module still loses its text under `jm
#: add` / `jm remove state`, as their prompt and help say it (gh-3030).
COLLOCATED_DISCARDS = (
    "This object is named for its module (`jm module X; jm object X"
    " --module X`), so `jm add --state/--param` and `jm remove state` still"
    " take the discard path for it, not the merge every other object gets:"
    " the bodies of its own functions (and trailing comment) are lost;"
    " includes, defines and helpers are carried. Its core is the module's"
    " as well, and the merge does not cover a shared core yet (gh-3030)."
)


def member_rebuild_says(cfg: dict, component: str) -> str:
    """What a member verb's rebuild of *component* does to the author's
    core, as its prompt says it: :data:`MERGE_KEEPS`, or for the collocated
    object, :func:`discard_loss` and :data:`COLLOCATED_DISCARDS`.

    >>> "gh-3030" in member_rebuild_says({"o": {}}, "o")
    False
    >>> cfg = {"module": {"m": {"objects": ["m"]}}, "m": {}}
    >>> "gh-3030" in member_rebuild_says(cfg, "m")
    True
    """
    if member_merges(cfg, component):
        return f"{component}_core.c and {component}_core.h: {MERGE_KEEPS}"
    return f"{discard_loss(cfg, component)} {COLLOCATED_DISCARDS}"


def _old_render(
    root: Path, old_cfg: dict, paths: "list[Path]"
) -> "dict[Path, str]":
    """jm's render of *paths* -- files of the project at *root* -- for
    the manifest *old_cfg*, the one before a member verb's edit.

    Rendered through `_apply.replay_project`, the replay `apply` and
    `status` make, into a scratch tree that goes with the call: the tree
    at *root* is not touched. A path the render does not hold is absent.
    """
    import tempfile

    from ._apply import replay_project

    out: "dict[Path, str]" = {}
    with tempfile.TemporaryDirectory(prefix="jm-merge-") as tmp:
        scratch = Path(tmp) / C.project_name(old_cfg)
        replay_project(old_cfg, scratch, root)
        for p in paths:
            q = scratch / p.relative_to(root)
            if q.is_file():
                out[p] = q.read_text(encoding="utf-8")
    return out


def _merge_cores(
    component: str,
    old_render: "dict[Path, str]",
    cores: "tuple[tuple[Path, str | None], ...]",
) -> bool:
    """Merge the author's text back into each rebuilt core file
    (:func:`_object.merge_core`, gh-3026); True when a file changed.

    *cores* pairs each file with what it held before the rebuild. Every
    conflict in either file is refused together, naming each; the
    command's `_undo` record puts the tree back, the rebuild included, so
    a refusal leaves it as it was.
    """
    merged: "list[tuple[Path, str]]" = []
    conflicts: "list[str]" = []
    for path, author in cores:
        if author is None or path not in old_render or not path.exists():
            continue
        new = path.read_text(encoding="utf-8")
        m = merge_core(author, old_render[path], new)
        conflicts += [f"{path.name}: {c}" for c in m.conflicts]
        if m.text != new:
            merged.append((path, m.text))
    if conflicts:
        raise Refusal(
            f"cannot rebuild '{component}' without losing what you wrote:"
            f" {'; '.join(conflicts)}. Put the edit in the manifest"
            " (impl / create_impl / reset_impl / destroy_impl) so jm's"
            " render carries it, or undo it, then run this again. If it is"
            " not yours but jm's render of an earlier manifest (a row added"
            " by hand, then `jm apply`, which never rewrites the core),"
            f" `jm regenerate {component} --discard` rebuilds the core from"
            " the manifest first -- and discards what you wrote in it."
            " Nothing was changed (gh-3026)."
        )
    for path, text in merged:
        _textio.write_text(path, text)
        print(f"  merge   your text into {path}")
    return bool(merged)


def discard_loss(cfg: dict, component: str) -> str:
    """What a discarding rebuild of *component* destroys, in the words
    every prompt and the help say it (gh-3026).

    A discarding rebuild -- `jm regenerate --discard`, and `jm add` / `jm
    remove state` on the object collocated with its module -- deletes
    ``<comp>_core.c`` and ``<comp>_core.h`` and has `apply` write them
    fresh from the manifest, then restores nothing of the author's in them.
    The prompts used to say it "discards hand-written _core.c bodies",
    which named neither the header nor anything outside a body, and
    ``--force`` skips the prompt. The one exception is the object named
    for its module: its core is the module's too, and the module's own
    items in it are carried (:func:`_object.carry_module_core`, gh-2843).

    ``tests/test_gh3026_discard_says_what_it_loses.py`` runs ``regenerate
    --discard`` on a marked project and holds this wording to what is in
    fact lost.

    Examples
    --------
    >>> print(discard_loss({"o": {}}, "o"))  # doctest: +NORMALIZE_WHITESPACE
    o_core.c and o_core.h are deleted and written fresh from the manifest:
    every function body, #include, #define, typedef, struct member, global,
    helper function and comment you wrote in either file is lost. Only a
    body kept in the manifest's impl/create_impl comes back. --force does
    not ask first.
    """
    text = (
        f"{component}_core.c and {component}_core.h are deleted and written"
        " fresh from the manifest: every function body, #include, #define,"
        " typedef, struct member, global, helper function and comment you"
        " wrote in either file is lost. Only a body kept in the manifest's"
        " impl/create_impl comes back."
    )
    module = C.component_module(cfg, component)
    if module and C.collocated_object(cfg, module) == component:
        text += (
            f" The core is module '{module}''s too, so what it holds"
            f" besides '{component}''s own code is carried over."
        )
    return text + " --force does not ask first."


def rebuild_route(cfg: dict, component: str) -> str:
    """The sentence advice gives for rebuilding *component* from the
    manifest.

    Advice that tells the author to rebuild a component -- a binding `jm
    bind` will not write, a built-in body jm could not withdraw -- names `jm
    regenerate`. On an object in a ``no_generate`` module that command
    refuses (:func:`refuse_hand_written`, gh-2087), so the advice led to a
    refusal and only then to the real route (gh-2117). This is the one
    spelling of that advice: `jm regenerate` for a component `apply`
    writes, editing the C by hand for one it does not.
    ``tests/test_gh2117_regenerate_advice.py`` reads every message that
    names `jm regenerate` from the source and holds each to coming from
    here, or to a reason it cannot reach a ``no_generate`` object.

    Parameters
    ----------
    cfg : dict
        The loaded manifest.
    component : str
        The component the advice is about.

    Returns
    -------
    str
        One sentence, ending in a full stop.

    Examples
    --------
    >>> rebuild_route({"o": {}}, "o")
    "Run `jm regenerate o` to rebuild o's C from the manifest."
    >>> cfg = {"module": {"mod": {"objects": ["o"], "no_generate": True}}}
    >>> route = rebuild_route(cfg, "o")
    >>> route.startswith("Nothing rebuilds 'o' from the manifest")
    True
    >>> "jm regenerate" in route, route.endswith("Edit its C by hand.")
    (False, True)
    """
    module = C.hand_written_module(cfg, component)
    if module is None:
        return (
            f"Run `jm regenerate {component}` to rebuild {component}'s C"
            " from the manifest."
        )
    return (
        f"Nothing rebuilds '{component}' from the manifest: module"
        f" '{module}' is `no_generate`, so `jm apply` writes none of it."
        " Edit its C by hand."
    )


def _stale_ext_modules(
    root: Path, cfg: dict, pkg: str, component: str, module: str | None
) -> list[Path]:
    """Return pre-built extension-module files for *component*.

    When the source is rebuilt from the manifest the compiled .so/.pyd is
    stale.  Deleting it guarantees cmake relinks unconditionally — avoiding
    platform-specific mtime-comparison edge cases (e.g. macOS APFS + GNU Make
    1-second resolution on the build artefact that was produced by an earlier
    cmake run and may be seen as 'newer' than the freshly-regenerated sources
    on some runners).

    gh-983: the module's three names are all different here and this used the
    dotted id for both halves. The directory is the ``pypath`` (``dsp/filters``)
    — or the gh-523 ``package`` override, which aims it at a sibling package
    entirely — and the file is named for the ``leaf`` (``filters``), since
    that is what CMake's ``OUTPUT_NAME`` sets. So the path it built existed for
    no project, it found nothing to delete, and the guarantee this function is
    the whole point of quietly did not hold.
    """
    suffix = sysconfig.get_config_var("EXT_SUFFIX") or ".so"
    if module:
        # Module objects share a single .so named after the module's leaf.
        mp = C.module_paths(module)
        out_pkg = C.module_package_resolved(cfg, module)
        so = root / "src" / pkg / out_pkg / f"{mp.leaf}{suffix}"
    else:
        so = root / "src" / pkg / f"{component}{suffix}"
    return [so] if so.exists() else []


def run(
    root: Path,
    component: str,
    force: bool = False,
    discard: bool = False,
    keep_bindings: bool = False,
    bound_before: "dict[str, frozenset[str]] | None" = None,
    old_cfg: "dict | None" = None,
) -> None:
    """Delete one component's generated files and rebuild them.

    Parameters
    ----------
    root : Path
        The project root.
    component : str
        The component to rebuild.
    force : bool
        Skip the confirmation.
    discard : bool
        Drop the hand-written bodies in ``_core.c`` / ``_core.h`` instead of
        lifting them back in; for a module object, also delete and rebuild
        its binding fragments (gh-965) -- the object's, its views', and a
        collocated object's.
    keep_bindings : bool
        Keep a module object's binding fragments (gh-2910) and update them
        in place, before the rebuild, through the member verbs' one route,
        `_object._regenerate_module` (gh-2918): a constructor whose
        keyword arguments the caller's manifest edit moved is re-rendered
        whole and named, and everything else in the fragment that is not
        jm's stays byte for byte. `jm add` and `jm remove state` pass it.
    bound_before : dict, optional
        Under *keep_bindings*, the members each of the module's fragments bound
        before the caller's manifest edit (`_object.bound_members`). What
        they no longer bind once the old core is gone -- the header the
        render reads would still declare it -- is cut from the kept
        fragments.
    old_cfg : dict, optional
        The manifest before the caller's edit (`jm add`, `jm remove
        state`). With it, and without *discard*, the object's
        ``_core.c`` / ``_core.h`` are not rebuilt and spliced: the edit
        is merged into them (:func:`_object.merge_core`, gh-3026) against
        jm's render of this manifest and the rebuild's. Every item the
        author changed stays in place; one the edit rewrites too is
        refused, naming it, and `_undo` puts the tree back. Not for the
        object collocated with its module, whose core is carried
        (gh-2843).
    """
    cfg_path = root / C.FILENAME
    if not cfg_path.exists():
        print(
            f"error: no {C.FILENAME} found in {root}.\n"
            "Run 'just-makeit new' first.",
            file=sys.stderr,
        )
        sys.exit(1)

    cfg = C.load(root)
    if component not in C.components(cfg):
        known = ", ".join(C.components(cfg)) or "(none)"
        print(
            f"error: '{component}' is not a component in {C.FILENAME}.\n"
            f"Known components: {known}.",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-2087: before the first delete. A caller that edits the manifest
    # asks this itself too, before it saves.
    refuse_hand_written(cfg, component, f"rebuild '{component}'")

    pkg = C.project_name(cfg)
    module = C.component_module(cfg, component)
    paths = [
        p
        for p in _object_paths(root, cfg, pkg, component, module)
        if p.exists()
    ]
    # gh-965: a module object's binding lives in a per-object fragment
    # (`<mod>_ext_<obj>.c`, gh-729), and that fragment was not in the set this
    # command rebuilds. Everything downstream of here is member-level and
    # ADDITIVE — `_docsync` transplants docs and splices in missing bindings —
    # so nothing could rewrite the one function whose text a structural change
    # actually alters: `<Obj>_init`, which carries the constructor's `kwlist`.
    #
    # The result was that `jm add --state` on a module object left the kwlist
    # at its old shape. jm *said so*, loudly and on stderr, and gated
    # `status --check` on it (gh-612) — but the remedy it named ("reconcile the
    # manifest with the binding, or keep the hand-written constructor in an
    # _extra.c") is written for an author who hand-wrote that constructor, and
    # here jm wrote it. Measured: deleting the fragment and re-applying
    # produces the correct `kwlist[] = {"gain", "bias", NULL}`, which is what
    # this now does.
    #
    # `discard` only. That is the flag whose prompt already says "This discards
    # hand-written bodies", so a hand-written binding in the fragment is being
    # given up with the same warning and the same confirmation as a
    # hand-written `_core.c` body. Plain `jm regenerate` preserves, and is
    # unchanged — it does not touch the fragment at all.
    #
    # gh-2073: and every VIEW's fragment over the same core (gh-504). A view
    # without its own `init_params` takes the parent's (`C.view_init_params`),
    # so a state change moves its `kwlist` too, and `apply` re-scaffolds its
    # `create_fn` in the rebuilt core at the new arity. Only the object's
    # fragment was deleted here, so the view's `<View>_init` kept the old
    # kwlist and called the new `create_fn` with the old arguments: KWARGS
    # drift in `status`, and a module that did not compile. The set is
    # `_linkcheck.binding_sources`, the one list of "the fragments that call
    # into this core", as it is for the link-check table.
    if discard and module and not keep_bindings:
        paths += [
            p for p in binding_sources(root, cfg, component) if p.exists()
        ]

    # gh-1867: before anything is deleted. `_undo` would put the files back
    # after `apply`'s "file not found", but this can say why.
    _lost = deleted_impl_sources(root, cfg, component, paths)
    if _lost:
        raise Refusal(
            f"cannot regenerate '{component}': {'; '.join(_lost)} names a"
            " file regenerate deletes, so the rebuild could not read the"
            " body back from it. Point it at a file outside the"
            " component, or remove the key -- without --discard,"
            " regenerate keeps the hand-written bodies in _core.c/_core.h"
            " itself."
        )

    core_h = INC.core_h(root, component, cfg)
    core_c = INC.src_path(root, component, cfg) / f"{component}_core.c"
    # gh-2843: the collocated object's core is its module's -- the module's
    # functions are declared there and the author writes there too. Its
    # directories are not in `paths` (`_object_paths`), so the two core
    # files are, and what else they held is carried into the rebuild
    # (`carry_module_core`) instead of going with the object's share.
    collocated = bool(module) and C.collocated_object(cfg, module) == component
    old_core_h = (
        core_h.read_text(encoding="utf-8") if core_h.exists() else None
    )
    old_core_c = (
        core_c.read_text(encoding="utf-8") if core_c.exists() else None
    )
    # gh-3026: the member verbs' rebuild merges their edit into the
    # author's core rather than deleting it -- three ways, against jm's
    # render of the manifest before the edit (the replay `apply` and
    # `status` make, `_apply.replay_project`) and the rebuild's own.
    merge = old_cfg is not None and not discard and not collocated
    old_render: "dict[Path, str]" = {}
    # The author's bytes as they are, CRLF included: `read_text` would
    # translate line endings, and the merge keeps the author's.
    raw: "dict[Path, str]" = {
        p: p.read_bytes().decode("utf-8")
        for p in (core_h, core_c)
        if merge and p.exists()
    }
    # A manifest the replay refuses (a poisoned row elsewhere) is the
    # rebuild's `apply` to refuse, in its own words, below; the merge only
    # needs to know it has no old render (asked after that apply).
    no_old_render: "BaseException | None" = None
    if merge:
        try:
            old_render = _old_render(root, old_cfg, [core_h, core_c])
        except (ValueError, FileNotFoundError, SystemExit) as exc:
            no_old_render = exc
        stale = [
            f"{path.name} lacks {name}"
            for path, old in ((core_h, old_core_h), (core_c, old_core_c))
            if old is not None and path in old_render
            for name in stale_items(old, old_render[path])
        ]
        if stale:
            raise Refusal(
                f"cannot rebuild '{component}': its core is not what"
                f" {C.FILENAME} renders ({'; '.join(stale)}), so jm cannot"
                " tell your edits from its own. Run `jm status` to see the"
                " difference and `jm apply` to bring the tree to the"
                " manifest, then run this again. `jm apply` never rewrites"
                " the core, so if that does not do it,"
                f" `jm regenerate {component} --discard` rebuilds the core"
                " from the manifest -- and discards what you wrote in it."
                " Nothing was changed (gh-3026)."
            )
    if collocated and not discard:
        # gh-2918: its fragments call the core this rebuilds, so a rebuild
        # that keeps them must bring their constructors to it -- in place,
        # as `jm add` does -- rather than leave them for `apply` to warn on.
        keep_bindings = True
    if collocated:
        paths += [p for p in (core_h, core_c) if p.exists()]
        # Its binding fragments too: they were
        # rebuilt with the module directory before, and a state change
        # moves the constructor's kwlist (gh-965), so a kept fragment calls
        # the rebuilt create() with the old arguments. Only under --discard
        # now, as for any module object (gh-2918): without it a fragment is
        # the author's file, which `apply` reconciles in place -- and a
        # caller that moved the kwlist reconciles it itself first
        # (`keep_bindings`, gh-2910).
        if discard and not keep_bindings:
            paths += [
                p
                for p in binding_sources(root, cfg, component)
                if p.exists() and p not in paths
            ]
    preserved_h: dict[str, str] = {}
    preserved_c: dict[str, str] = {}
    # gh-903: the author owns every `*_max_out` signature (gh-761), and
    # `_apply._refresh_core_h_decls` protects it by reading the declaration
    # off the header. That protection cannot fire here: regenerate DELETES the
    # header first, so apply rebuilds it with jm's default and the contract is
    # gone. A prototype has no body, so the body-preserving machinery below
    # never covered it either — this is its declaration-level peer.
    preserved_max_out: dict[str, str] = {}
    if not discard and not merge:
        if core_h.exists():
            _h_text = core_h.read_text(encoding="utf-8")
            preserved_max_out = max_out_prototypes(
                _h_text, C.max_out_symbols(cfg, component)
            )
            preserved_h = _extract_c_function_bodies(
                _h_text, require_static=False
            )
        if core_c.exists():
            preserved_c = _extract_c_function_bodies(
                core_c.read_text(encoding="utf-8"), require_static=False
            )

    # gh-2843: a file the project names in `status_allow` is the author's,
    # and `apply` never rewrites one -- but this deletes before it applies,
    # so apply's reconcile never sees it. Held here, through the one
    # question every member verb's writes ask, and put back after the
    # rebuild. Not the sacred core, whose bodies are carried above.
    held = {
        f: f.read_bytes()
        for p in paths
        for f in (sorted(p.rglob("*")) if p.is_dir() else [p])
        if f.is_file()
        and f not in (core_h, core_c)
        and not C.may_write_module_file(cfg, module, root, f)
    }
    if paths:
        print(
            f"just-makeit: regenerate '{component}' — the following are "
            f"deleted and rebuilt from {C.FILENAME}:"
        )
        for p in paths:
            print(f"  {p}{'/' if p.is_dir() else ''}")
        print()
        if merge:
            print(
                f"{core_c.name} and {core_h.name} are rebuilt with the"
                f" change merged into what you wrote there (gh-3026):"
                f" {MERGE_KEEPS}"
            )
        elif discard:
            print(
                f"This discards hand-written text: "
                f"{discard_loss(cfg, component)}"
                + (
                    " The binding fragments listed above are rebuilt"
                    " whole, so a hand-written line in them is lost too."
                    if module and not keep_bindings
                    else ""
                )
                + " git stash or commit first."
            )
        else:
            # gh-3026: what is kept, exactly. The bodies come back by name
            # (gh-267); everything else in the two files is the fresh
            # render's, but the collocated object's module code (gh-2843).
            print(
                "Hand-written function bodies in _core.c/_core.h are lifted"
                " and spliced back in afterward, each where the rebuilt"
                " file defines the same function with the same signature"
                " (--discard skips this). Everything else in those two"
                " files is written fresh from the manifest: an #include,"
                " #define, typedef, struct member, global, helper function"
                " or comment you added there is not kept"
                + (
                    ", except the module's own code in a core shared with"
                    " its module"
                    if collocated
                    else ""
                )
                + ". git stash or commit first."
            )
        if not _confirm(f"Regenerate '{component}'?", force):
            print("aborted.")
            return
        for p in paths:
            _rm(p)
        # gh-2910: the fragments are kept, so their constructors still take
        # the old arguments. The member verbs' one in-place reconcile
        # (gh-2918) brings them to the manifest first -- the constructor
        # re-rendered and named when its kwlist moved, the author's text
        # left where it is; a view's fragment in another module too
        # (`view_host_modules`). After the delete: the old header would
        # still declare what the edit took out (a removed field's
        # accessors), and the render reads it. The `apply` below then
        # finds the fragments current, and fills the docs from the new one.
        # gh-3011: and says what a kept fragment still lacks, once, so the
        # regenerate does not say it first (`report=False`).
        if keep_bindings and module:
            from . import _object

            _object._regenerate_module(
                root,
                cfg,
                module,
                pkg,
                drop_members=_object.dropped_members(
                    bound_before or {},
                    _object.bound_members(root, cfg, module, pkg),
                ),
                report=False,
            )
        print()
    else:
        print(
            f"just-makeit: '{component}' has no materialized files; "
            f"applying {C.FILENAME} to create them."
        )

    from . import _apply

    _apply.run(root)
    if merge and no_old_render is not None:
        raise Refusal(
            f"cannot rebuild '{component}': {C.FILENAME} before this change"
            f" does not render ({no_old_render}), so jm cannot tell your"
            " text in its core from its own. Nothing was changed (gh-3026)."
        )
    if merge and _merge_cores(
        component,
        old_render,
        ((core_h, raw.get(core_h)), (core_c, raw.get(core_c))),
    ):
        # What apply derived from the rebuilt header -- the `.pyi`, the
        # runtime `__doc__` -- is derived again from the merged one.
        _apply.run(root)
    if collocated and carry_module_core(
        cfg, component, module, core_h, old_core_h, core_c, old_core_c
    ):
        # What apply derived from the render -- the `.pyi`, the runtime
        # `__doc__` -- reads the header's Doxygen, which the carry just put
        # back; derive it again from the carried header (gh-903's
        # precedent: a second apply when the header changed under it).
        _apply.run(root)

    if preserved_h and core_h.exists():
        restored = _restore_c_function_bodies(
            core_h.read_text(encoding="utf-8"),
            preserved_h,
            require_static=False,
        )
        _textio.write_text(core_h, restored)
        print(f"  restore hand-written bodies in {core_h}")
    if preserved_c and core_c.exists():
        restored = _restore_c_function_bodies(
            core_c.read_text(encoding="utf-8"),
            preserved_c,
            require_static=False,
        )
        _textio.write_text(core_c, restored)
        print(f"  restore hand-written bodies in {core_c}")

    # gh-2843: a conditional block (`#ifdef __SSE2__ ... #endif`) cannot be
    # lifted like a body, and the restore above only puts back the bodies it
    # can name -- so without --discard, a block the rebuild no longer holds
    # is refused rather than dropped with no word; `_undo` puts the tree
    # back. --discard says it discards what the author wrote.
    if not discard:
        lost = [
            f"{path.name}: {line}"
            for path, old in ((core_h, old_core_h), (core_c, old_core_c))
            if old is not None and path.exists()
            for line in lost_conditionals(
                old, path.read_text(encoding="utf-8")
            )
        ]
        if lost:
            raise Refusal(
                f"cannot regenerate '{component}' without losing a"
                f" conditional block: {'; '.join(lost)}. A preprocessor"
                " block guarding definitions cannot be lifted like a body."
                " Move the block, with what it guards, to a file of your own"
                " -- a header you include, or a .c your CMakeLists compiles"
                " -- or pass --discard to drop it (gh-2843)."
            )

    # gh-903: put the author's `*_max_out` declarations back, and re-derive
    # from them. The second apply is not belt-and-braces — the glue above was
    # generated against jm's default arity, so restoring the header alone
    # leaves a binding calling the restored prototype with the wrong number of
    # arguments. It runs only when a declaration actually changed, which is
    # never for a project that has not overridden one.
    if preserved_max_out and core_h.exists():
        restored, changed = restore_max_out_prototypes(
            core_h.read_text(encoding="utf-8"), preserved_max_out
        )
        if changed:
            _textio.write_text(core_h, restored)
            for _name in changed:
                print(f"  keep author-owned prototype {_name}()")
            _apply.run(root)

    if held:
        from . import _linkcheck
        from ._object import kept

        for f, data in held.items():
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(data)
            kept(f)
        # The link-check table is derived from the binding, which may be
        # one of the files just put back -- unless the table is held too
        # (gh-2906: the one wrapper `apply` asks for it).
        _apply.held_writes(
            cfg,
            root,
            [_linkcheck.symbols_file(root, component, cfg)],
            True,
            lambda: _linkcheck.write(root, cfg, component),
        )

    # Delete any pre-built extension module so cmake is forced to relink.
    for so in _stale_ext_modules(root, cfg, pkg, component, module):
        so.unlink()
        print(f"  remove  {so}  (stale build artefact; cmake will rebuild)")
