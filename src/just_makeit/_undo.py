"""_undo.py -- a mutating command that fails leaves the project as it was.

A verb wrote into the tree before it could fail, so a later failure left a
half-made change (jm#1543, the data-loss tier). `jm regenerate` deleted
the component and only then re-applied it, so a refusal in the re-apply --
an ``impl_file`` inside the deleted files, or another component's broken
row -- lost the component, hand-written ``_core.c`` and all (gh-1867).
`jm method` and `jm property` saved ``_core.c`` and the manifest and only
then rendered the binding, whose refusal left both changed and the binding
not (gh-2040).

`apply` had met the same shape (gh-1660): composing a fragment has to come
before every refusal, because each one reads the manifest WITH it, so it
recorded the files composing would write and put them back on a refusal.
That record is this one, widened from the files one write site names to
the project's whole tree -- the only set that covers a write nobody
listed -- and taken once, by `_cli.main`, around every command
`_cli.COMMANDS` classifies MUTATING. A verb added tomorrow is covered the
day it is classified, with nothing to register.

What a command wrote is kept only when it says it succeeded
(:func:`commit`): `_cli.main` says so when the command returns, and a
command whose exit status reports on a finished write -- `jm adopt`,
where a target that did not flip leaves the ones that did -- says so
before it exits. Every other way out (a refusal, ``sys.exit(1)``, a crash,
an interrupt) puts the tree back byte for byte.

The record is the bytes of every file :func:`_apply.walk` reaches -- the
walk `apply` already reads in full to report what it changed -- and the
target of every symlink it meets, held for the length of one command. A
link is put back as the link it was, and what a command wrote through it
is put back through it (gh-2947). Measured 2026-10-08 on doppler, a large jm
project: 3649 files, 76 MB, read in about 60 ms from a warm cache.

A command that CREATES its project (`jm new`) has no tree to record: its
root is a directory that did not exist, or was empty, before it ran, and
where that is only the command knows, once it has read its argv. So
`_cli.main` opens the guard with no root, and the command names it through
:func:`creating` before it writes there. A root that did not exist is
simpler to put back than a snapshot: everything under it is the command's,
so it is removed, with any parent the command made on the way to it. A
directory that existed is never removed; an empty one is recorded like any
other root, so the files the command wrote into it go and it stays
(gh-2111: a refused `jm new` left 38 files behind, and the next `jm new`
refused the non-empty directory they were in).
"""

from __future__ import annotations

import contextlib
import os
import shutil
from pathlib import Path
from typing import Iterator, Optional
from . import _links as LK


class Undo:
    """The project tree at *root* as it was, and how to put it back.

    Parameters
    ----------
    root : Path
        The project root. Every file :func:`_apply.walk` reaches under it
        is read, and every directory it yields recorded, on construction.
        A root that does not exist yet is one the command creates:
        everything it then holds is the command's, and :meth:`rollback`
        removes it, with every parent made on the way to it (gh-2111).

    Examples
    --------
    >>> import tempfile
    >>> root = Path(tempfile.mkdtemp())
    >>> _ = (root / "kept.c").write_bytes(b"/* mine */\\n")
    >>> undo = Undo(root)
    >>> _ = (root / "kept.c").write_bytes(b"/* jm */\\n")
    >>> (root / "new").mkdir()
    >>> _ = (root / "new" / "made.c").write_bytes(b"")
    >>> undo.rollback()
    2
    >>> (root / "kept.c").read_bytes(), (root / "new").exists()
    (b'/* mine */\\n', False)

    A link is put back as a link, with what was written through it, and a
    file made through a dangling one goes:

    >>> (root / "real").write_bytes(b"1")
    1
    >>> (root / "link").symlink_to("real")
    >>> (root / "dangling").symlink_to("later")
    >>> from just_makeit._links import confined
    >>> with confined(root):
    ...     undo = Undo(root)
    ...     _ = (root / "dangling").write_bytes(b"made")
    ...     _ = (root / "link").write_bytes(b"jm")
    ...     (root / "link").unlink()
    ...     _ = (root / "link").write_bytes(b"a regular file")
    ...     _ = undo.rollback()
    >>> (root / "link").is_symlink(), (root / "real").read_bytes()
    (True, b'1')
    >>> (root / "dangling").is_symlink(), (root / "later").exists()
    (True, False)

    A committed record puts nothing back:

    >>> undo = Undo(root)
    >>> (root / "kept.c").unlink()
    >>> undo.commit()
    >>> undo.rollback()
    0

    A root that did not exist goes, with the parents made on the way to
    it:

    >>> made = root / "a" / "b" / "p"
    >>> undo = Undo(made)
    >>> made.mkdir(parents=True)
    >>> _ = (made / "x.c").write_bytes(b"")
    >>> undo.rollback(), (root / "a").exists()
    (1, False)
    """

    def __init__(self, root: Path) -> None:
        from ._apply import walk
        from ._links import escapes, exists, is_dir, is_file, is_symlink
        from ._links import record, unreadable

        self._root = root
        #: When the root is one the command creates, the outermost of it
        #: and its parents that did not exist: every entry under it is the
        #: command's, and it goes whole.
        self._owned: "Optional[Path]" = None
        if not LK.exists(
            root, LK.check("whether a path __init__ asks about is there")
        ):
            self._owned = root
            while not LK.exists(
                self._owned.parent,
                LK.check("whether a path __init__ asks about is there"),
            ):
                self._owned = self._owned.parent
        #: The bytes each path reads as, through a link too.
        self._files: "Optional[dict[Path, bytes]]" = {}
        #: Each link's target as written, and whether it is a directory's.
        self._links: "dict[Path, tuple[str, bool]]" = {}
        #: The links whose target was not there.
        self._dangling: "set[Path]" = set()
        self._dirs: "set[Path]" = set()
        reading = record("the files a failed command puts back")
        for base, names in walk(root, why=reading):
            self._dirs.add(base)
            for name in names:
                path = base / name
                if is_symlink(path, reading):
                    self._links[path] = (
                        os.readlink(path),
                        is_dir(path, reading),
                    )
                    if not exists(path, reading):
                        self._dangling.add(path)
                # Not a file: a dangling link, or one to a directory, a
                # device or a pipe. There are no bytes to hold.
                # Nor of what a link takes out of the project: jm may not
                # write it, so there is nothing to put back, and a link to
                # a dataset is never read.
                if is_file(path, reading) and escapes(path, root) is None:
                    try:
                        self._files[path] = path.read_bytes()
                    except OSError as error:
                        # A file it cannot read is not in the record, so
                        # the write hook holds jm out of it (or refuses).
                        unreadable(path, error, reading)

    def commit(self) -> None:
        """Keep the tree as it is now: :meth:`rollback` becomes a no-op."""
        self._files = None

    def rollback(self) -> int:
        """Put the tree back as it was; return how many files that changed.

        A file or link the command created is deleted; then every link is
        made again where it is gone or points elsewhere, and what a command
        created through a dangling one is deleted; then each file changed
        or deleted is written back, through its link if it is one; and
        last a directory the command created is removed once it is empty,
        deepest first, and one it deleted is made again.
        """
        from ._apply import walk
        from ._links import created, rollback

        if self._files is None:
            return 0
        if self._owned is not None:
            return self._remove_owned()
        dirs: "set[Path]" = set()
        entries: "set[Path]" = set()
        for base, names in walk(
            self._root, why=rollback("the files being put back")
        ):
            dirs.add(base)
            entries.update(base / name for name in names)
        changed = 0
        # What a dangling link was waiting for may be anyone's: an IDE
        # configuring `build/` while the command ran. Kept unless this
        # command was seen to create it.
        awaited = {os.path.realpath(p) for p in self._dangling}
        for path in entries - self._files.keys() - self._links.keys():
            if os.path.realpath(path) in awaited and not created(path):
                continue
            # `unlink` takes a link, never what it points at.
            if LK.is_symlink(
                path,
                LK.absent("whether a path rollback writes or reads is there"),
            ) or LK.is_file(
                path,
                LK.absent("whether a path rollback writes or reads is there"),
            ):
                path.unlink()
                changed += 1
        for path, (target, is_dir) in self._links.items():
            if (
                not LK.is_symlink(
                    path,
                    LK.absent(
                        "whether a path rollback writes or reads is there"
                    ),
                )
                or os.readlink(path) != target
            ):
                if LK.is_dir(
                    path,
                    LK.absent(
                        "whether a path rollback writes or reads is there"
                    ),
                ) and not LK.is_symlink(
                    path,
                    LK.absent(
                        "whether a path rollback writes or reads is there"
                    ),
                ):
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(target, target_is_directory=is_dir)
                changed += 1
            if (
                path in self._dangling
                and LK.is_file(
                    path,
                    LK.absent(
                        "whether a path rollback writes or reads is there"
                    ),
                )
                and created(path)
            ):
                # Dangling when recorded, and this command made the file --
                # so it is somewhere jm may write: the hook refuses before
                # it records.
                path.resolve().unlink()
                changed += 1
        for path, data in self._files.items():
            if (
                LK.is_file(
                    path,
                    LK.absent(
                        "whether a path rollback writes or reads is there"
                    ),
                )
                and path.read_bytes() == data
            ):
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            changed += 1
        for d in sorted(dirs - self._dirs, key=lambda d: -len(d.parts)):
            if (
                LK.is_dir(
                    d,
                    LK.absent(
                        "whether a path rollback writes or reads is there"
                    ),
                )
                and not LK.is_symlink(
                    d,
                    LK.absent(
                        "whether a path rollback writes or reads is there"
                    ),
                )
                and not any(d.iterdir())
            ):
                d.rmdir()
        for d in self._dirs - dirs:
            d.mkdir(parents=True, exist_ok=True)
        self._files = None
        return changed

    @property
    def root(self) -> Path:
        """The root this record was taken of."""
        return self._root

    @property
    def creates(self) -> bool:
        """True when the root is one the command creates (gh-2111)."""
        return self._owned is not None

    def _remove_owned(self) -> int:
        """Remove the root the command created, and every parent it made
        on the way to it; return how many files the command had written.

        Every entry is the command's, build trees and caches included, so
        nothing is walked selectively.
        """
        owned = self._owned
        assert owned is not None
        self._files = None
        # gh-2828: a link is removed, never followed. Something that put a
        # symlink where the command's directory was leaves `rmtree` refusing
        # it, and would otherwise leave the target's contents to a walk.
        if LK.is_symlink(
            owned,
            LK.absent("whether a path _remove_owned writes or reads is there"),
        ):
            owned.unlink()
            return 0
        if not LK.exists(
            owned,
            LK.absent("whether a path _remove_owned writes or reads is there"),
        ):
            return 0
        if not LK.is_dir(
            owned,
            LK.absent("whether a path _remove_owned writes or reads is there"),
        ):
            owned.unlink()
            return 1
        # Not `_links.rglob`: what a link points at is not being removed.
        removed = sum(len(names) for _, _, names in os.walk(owned))
        shutil.rmtree(owned)
        return removed


#: The record the running command keeps, while :func:`guard` holds one.
_active: "Optional[Undo]" = None

#: True while a guard opened for a command that creates its project waits
#: for :func:`creating` to name the root.
_awaiting_root = False


@contextlib.contextmanager
def guard(root: "Optional[Path]", *, creates: bool = False) -> Iterator[None]:
    """Run the block as one change to the project at *root*: kept when the
    block calls :func:`commit`, put back on any other way out.

    ``None`` guards nothing -- a command that does not change the project
    in the working directory, or a directory that holds no project --
    unless *creates*: the command creates its project, at a root it names
    through :func:`creating` once its argv says where (gh-2111).

    When putting it back changed anything, one line on stdout says so,
    under the ``update`` lines it takes back: the refusal may name a file
    the command had deleted, which is back. Not on stderr, whose last line
    stays the refusal for whatever reads it.

    A put-back that itself fails (``OSError``: a link or permission change
    under the tree, gh-2828) says which path it left, on one more line, and
    does not raise: the command's own refusal or crash is the error the user
    sees.

    The project `_links` confines a command to is what it was on entry
    when the guard leaves: :func:`creating` names a new one, and that is
    the guard's to give back, not only the enclosing `confined`'s, since a
    caller that opens no `confined` would leave every later command in the
    process confined to a project that is gone.

    Guards nest: an inner guard puts the outer one's record back when it
    leaves, so the outer still rolls back what it recorded. A put-back that
    fails for ANY reason, not only an ``OSError``, is reported the same way
    and never replaces the error that stopped the command. That includes the
    refusals `_links` raises as a ``BaseException`` (:data:`REFUSALS`): one
    raised while the tree is being put back is a path that could not be put
    back, never a reason to leave the rest where it is.
    """
    global _active, _awaiting_root
    if root is None and not creates:
        yield
        return
    from ._links import REFUSALS, project, project_back

    was = project()
    outer = _active, _awaiting_root
    _active = None if root is None else Undo(root)
    _awaiting_root = root is None
    try:
        yield
    finally:
        undo, _active, _awaiting_root = _active, None, False
        try:
            restored = undo.rollback() if undo is not None else 0
        except (Exception, *REFUSALS) as exc:
            # gh-2828: this runs on the way out of a command that failed, so
            # an error raised here would replace the one the user needs. Say
            # what is left, on a line of its own, and let the command's own
            # error leave. An `OSError` names the path it failed on; any
            # other is a bug in the put-back, and the root it was putting
            # back is what to look at.
            assert undo is not None
            if isinstance(exc, OSError):
                left = Path(exc.filename) if exc.filename else undo.root
                why = exc.strerror or str(exc)
            else:
                left = undo.root
                why = f"{type(exc).__name__}: {exc}"
            print(
                f"just-makeit: could not {'remove' if undo.creates else 'put back'}"
                f" {left}: {why}; it is left behind."
            )
            restored = 0
        finally:
            # After the rollback, whose writes are asked of the new project.
            project_back(was)
            _active, _awaiting_root = outer
        if restored and undo is not None and undo.creates:
            print(
                f"just-makeit: removed {undo.root} and the {restored}"
                " file(s) this command had written there; it did not exist"
                " before it ran."
            )
        elif restored:
            print(
                f"just-makeit: put back the {restored} file(s) this command"
                " had changed; the project is as it was before it ran."
            )


def creating(root: Path) -> None:
    """The running command is about to write its new project at *root*.

    Called by `_new.run` once it has refused a root that is not empty and
    before it writes there. Under the guard `_cli.main` opens for a command
    that creates its project, *root* is recorded: a root that did not exist
    is removed on any way out but :func:`commit`, and one that existed,
    empty, gets the per-file record every root does (gh-2111). Anywhere else -- `apply`'s replay
    into a scratch directory, a caller of the Python API -- it does
    nothing: the guard there, if any, records the project it changes.
    """
    global _active, _awaiting_root
    if _awaiting_root:
        from ._links import project_is

        # gh-2947: from here the new directory is the project.
        project_is(root)
        _active, _awaiting_root = Undo(root), False


def commit() -> None:
    """The running command has succeeded: keep what it wrote.

    Called by `_cli.main` when a command returns, and by a command whose
    exit status reports on a write it finished (`jm adopt`) before it
    exits. Outside :func:`guard` it does nothing.
    """
    if _active is not None:
        _active.commit()
