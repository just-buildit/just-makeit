"""
_add.py — `just-makeit add` command.

Author one or more state variables into an existing object's manifest entry,
then rebuild the object from the manifest.

State is *structural*: a new field changes the sacred ``<obj>_state_t`` struct
and the ``create()`` / ``reset()`` lifecycle.  The object is rebuilt from the
manifest, and the change is merged into the author's ``_core.c`` and
``_core.h`` (gh-3026, :func:`_object.merge_core`): what the author wrote
stays where it is, what jm rendered and the author left follows the change,
and an item both changed is refused, naming it, with the tree as it was.
:data:`_regenerate.MERGE_KEEPS` is the one statement of that. The object
collocated with its module keeps its own route (gh-2843).  The confirmation
comes before anything is written, and declining exits 1 with every file as
it was; ``--force`` skips it.
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path

from . import _config as C
from . import _regenerate
from ._remove import _confirm

#: What each `jm add` flag adds, in the words every message of this command
#: uses for it -- the refusal, the banner and the prompt. ``--param`` is
#: the help's "constructor parameter": the row is a state field all the
#: same, but the author asked for a parameter, and a message calling it
#: "state" named something they did not ask for.
FLAG_NOUNS: "dict[str, str]" = {
    "--state": "state",
    "--param": "constructor parameter",
}


def what_is_added(flags: "list[str] | None") -> str:
    """The noun a message names for rows added by *flags*, read from
    :data:`FLAG_NOUNS` in the order the flags were first given.

    >>> what_is_added(["--param"])
    'constructor parameter'
    >>> what_is_added(["--state", "--param", "--state"])
    'state and constructor parameter'
    >>> what_is_added(None)
    'state'
    """
    return " and ".join(
        dict.fromkeys(FLAG_NOUNS[f] for f in (flags or ["--state"]))
    )


def run(
    root: Path,
    component: str | None,
    new_vars: list[tuple[str, str, str]],
    force: bool = False,
    flags: "list[str] | None" = None,
) -> None:
    """Add *new_vars* to *component*'s state, then rebuild it.

    *flags* are the CLI flags that gave each row (``--state`` /
    ``--param``), which name what the messages say was added
    (:func:`what_is_added`); None reads as ``--state``.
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
    comps = C.components(cfg)
    if not comps:
        print(
            "error: project has no standalone objects yet. "
            "Run 'just-makeit object <name>' first.",
            file=sys.stderr,
        )
        sys.exit(1)

    if component is None:
        if len(comps) == 1:
            component = comps[0]
        else:
            print(
                f"error: project has multiple objects {comps}. "
                "Use --object to specify one.",
                file=sys.stderr,
            )
            sys.exit(1)
    elif component not in comps:
        print(
            f"error: object '{component}' not found. Available: {comps}",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-1890: the rows as the manifest holds them, every key on each. This
    # was `C.state_vars`, whose (name, type, default) triples skip an opaque
    # row by design, and the list was rebuilt from them -- so one `jm add`
    # deleted every opaque field and every `doc`, `no_ctor`, `controllable`
    # and `str_hint` on the rows it kept (the gh-1760 / gh-838 class). The
    # existing rows are never rebuilt now, only appended to, and the name
    # check reads every row: an opaque field's name is taken too.
    rows = cfg[component].get("state", [])
    taken = {row.get("name") for row in rows}
    for name, _, _ in new_vars:
        if name in taken:
            print(
                f"error: state variable '{name}' already exists.",
                file=sys.stderr,
            )
            sys.exit(1)
        taken.add(name)

    names = ", ".join(n for n, _, _ in new_vars)
    what = what_is_added(flags)
    # gh-2087: the rebuild below deletes the object's files for `apply` to
    # write again, and `apply` writes nothing of a `no_generate` module.
    # Refused here, before anything is asked or saved, so the tree is left
    # as it was.
    _regenerate.refuse_hand_written(
        cfg, component, f"add {what} ({names}) to '{component}'"
    )
    print(
        f"just-makeit: add {what} ({names}) to '{component}'. State is "
        f"structural, so '{component}' is rebuilt from the manifest."
    )
    print()
    # gh-1889: ask BEFORE the manifest is written. The prompt used to be
    # regenerate's own, reached after `C.save`, so answering N left the new
    # row on disk with no rebuild behind it: exit 0, `jm status` STALE, and
    # the `jm apply` it advises rewrote create() against a `_core.c` that
    # was never regenerated. The confirmation is the caller's, as for `jm
    # remove` of a state field, and the rebuild below runs forced.
    if not _confirm(
        f"Add {what} ({names}) to '{component}'? This rebuilds "
        f"'{component}' from the manifest. "
        f"{_regenerate.member_rebuild_says(cfg, component)} A module object's "
        "binding fragment is kept: only its constructor is re-rendered "
        "(gh-2910). git stash or commit first.",
        force,
    ):
        print(
            f"error: aborted; nothing was added to '{component}' and no "
            "file was written.",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-3026: the manifest the core was rendered from, for the merge.
    old_cfg = copy.deepcopy(cfg)
    # Author: append the new field(s) to the object's manifest entry.  The
    # struct/lifecycle change is materialized by the regenerate below — never
    # by splicing into the sacred source.
    cfg[component]["state"] = rows + [
        {"name": n, "type": t, "default": d} for n, t, d in new_vars
    ]
    C.save(root, cfg)
    print(f"  update  {cfg_path}")
    print()
    # gh-3026: the edit is merged into the author's core against jm's
    # render of `old_cfg`, so nothing they wrote is lost: what jm rendered
    # and they left follows the change (create() takes the new field, and
    # so does an unedited reset()), and an edit the change rewrites too is
    # refused. `discard=True` was passed here, and deleted every body,
    # include and helper with exit 0. The collocated object keeps its
    # carry (gh-2843), and with it the discard of the object's bodies.
    # keep_bindings=True: a module object's binding fragments are the
    # author's beyond their constructor, so they are reconciled, not
    # rebuilt (gh-2910).
    _regenerate.run(
        root,
        component,
        force=True,
        discard=not _regenerate.member_merges(cfg, component),
        keep_bindings=True,
        old_cfg=old_cfg,
    )
