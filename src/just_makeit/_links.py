"""_links.py -- a symlink in a project is the author's (gh-2947).

jm never makes a symlink, so every one in a project was put there by its
author: doppler's ``compile_commands.json -> build/compile_commands.json``,
dangling until the first configure; a header shared with a sibling
checkout; a directory of sources kept somewhere else. Before gh-2947 each
reader met one on its own terms: `jm apply` read a dangling link and
crashed, `jm status` crashed copying it, `jm remove` went through a linked
directory and deleted the files on the other side, and a rebuild replaced
a link with a regular file.

The rules, and this module holds what they are asked through:

- **A link is named by where it is, not by where it points.** A file the
  project has at ``native/src/o/o_core.c`` is that file to ``status_allow``
  and to every report, wherever its bytes live (:func:`name_in`).
- **A link whose target is missing reads as no file** (:func:`rglob`,
  :func:`files`).
- **A linked directory is part of the project under the directories jm
  writes** (:data:`JM_DIRS`), and nowhere else: a ``data -> /datasets`` at
  the top is not read into a command's undo record, and `jm upgrade` does
  not respell the C of a linked vendor tree. A link back to a directory
  above it is never followed (:func:`loops`). Writing goes through a link.
- **A link is never deleted** (:func:`remove`), and a move keeps it
  pointing where it did (:func:`move`).
- A command that fails puts every link back as the link it was (`_undo`).
- **jm never writes through a link to change content it does not own**
  (:func:`escapes`, the one predicate), and `_undo` restores every change a
  refused command had made inside. A link the user put in place of a
  disposable output directory (:data:`DISPOSABLE`) is followed: what is
  behind it is regenerated, never authored. Any other link that leads out of
  the project is not written through. This is enforced where jm's own writes
  end up, not at each writer: while a command runs (:func:`confined`) a
  Python audit hook sees each open-for-write, delete, rename and mkdir, and
  raises :class:`OutsideProject` instead of letting that operation happen. A
  program jm starts is another process the hook cannot see, so what it will
  write is asked first: a formatter's files (:func:`refuse_outside`), and
  the places a build, test run or benchmark is known to write
  (:func:`ready_toolchain`). Reads are not asked, theirs included.
- **A directory that cannot be read is not an empty one, and not always a
  reason to stop** (:func:`verdict`, decided once; a caller says only why it
  reads, :func:`writes`, :func:`absent`, :func:`whole`, :func:`needs`,
  :func:`compare`, :func:`check`, :func:`record`). It is refused when what is inside could
  change something jm is about to do or promise, skipped silently when it is
  a top-level :data:`DISPOSABLE` directory, and otherwise warned about once
  and left out (:func:`unreadable`, :func:`report_unchecked`). Listings
  (:func:`files`, :func:`walk`, :func:`rglob`, :func:`glob`,
  :func:`copytree`, :func:`move`) and probes (:func:`is_file`, :func:`exists`, :func:`stat`...)
  answer it the same way; a directory the undo record left out is one jm
  then changes nothing in (:class:`UnrecordedWrite`).

``tests/test_gh2947_symlinks.py`` runs every mutating command and `status`
over projects holding each kind of link, and refuses a directory listing
(``glob``, ``iterdir``, a tree walk, ``copytree``) that does not come
through here and is not named there with its reason.
``tests/test_gh2947_callers.py`` holds each listing's kind, reason and rule;
``tests/test_gh2947_unlistable.py`` and ``tests/test_gh2947_blind.py`` meet
primitives and every command with a directory that cannot be read.
"""

from __future__ import annotations

import contextlib
import errno
import fnmatch
import os
import shutil
import stat as _stat
import sys
from pathlib import Path
from typing import Callable, Iterator, NamedTuple, Optional

from ._perprocess import per_process

#: The top-level directories of a project that jm writes in, so the ones a
#: linked directory is followed under. Held to what jm creates by
#: ``tests/test_gh2947_symlinks.py``.
JM_DIRS = frozenset(
    {
        ".devcontainer",
        ".github",
        "benchmarks",
        "cmake",
        "docs",
        "modules",
        "native",
        "objects",
        "src",
    }
)


#: Those of :data:`JM_DIRS` that jm generates FROM: the author's C, headers,
#: Python and manifest fragments. Every command that changes a project may
#: read one, so a check that cannot see into it cannot be passed. The rest
#: (``docs``, ``cmake``, ``.github``...) matter only to a command that
#: compares or writes them.
SOURCE_DIRS = frozenset({"modules", "native", "objects", "src"})


#: The output directories a user may put elsewhere by linking them: jm and
#: its tools regenerate everything in them and nothing there is authored.
#: Only the project's own top-level entry counts (``<root>/build``). The one
#: declaration: :func:`escapes` reads it, and the documented list is held to
#: it.
DISPOSABLE = ("build", "dist", ".pytest_cache", ".benchmarks")


class OutsideProject(BaseException):
    """A write or a delete that a link would take outside the project.

    A ``BaseException``: the ``except OSError`` and ``except ValueError``
    around jm's reads and writes must not take it for their own failure and
    carry on. `_cli.main` prints it as one ``error:`` line.
    """

    def __init__(self, path: Path, link: Path, target: Path) -> None:
        self.path, self.link, self.target = path, link, target
        if path == link:
            what = f"is a symlink to {target}"
        else:
            what = f"is reached through the symlink {link}, at {target}"
        super().__init__(
            f"{path} {what}, outside the project; jm does not write or"
            " delete outside the project because a link points there. Move"
            " it into the project, or make the change by hand."
        )


class Unlistable(BaseException):
    """A directory jm needed the contents of and could not list.

    A directory that is not there lists as empty; one that is there and
    cannot be read is not empty, and treating it so is how a command goes on
    to write over what it could not see (`jm object` into a directory it
    could not list overwrote the author's files). jm refuses instead, naming
    the directory, at the listing -- before the write that depended on it.

    A ``BaseException`` for the reason :class:`OutsideProject` is one: the
    ``except OSError`` and ``except ValueError`` around jm's reads would take
    it for their own and carry on as if the directory were empty. `_cli.main`
    prints it as one ``error:`` line.
    """

    def __init__(self, directory: "str | os.PathLike", error: OSError) -> None:
        self.directory, self.error = Path(os.fspath(directory)), error
        super().__init__(
            f"{self.directory} cannot be listed ({error.strerror or error});"
            " jm will not go on as if it held no files. Make it readable, or"
            " move what is in it out."
        )


class UnrecordedWrite(Unlistable):
    """A write, delete, rename or move that would change a directory the
    undo record could not read.

    The record skips a directory it cannot list, and that is safe only while
    jm changes nothing in it: a failed command could not put back what was
    never recorded. So the write hook refuses it first, before anything is
    done, whatever the directory's mode (a mode 0o300 directory can be
    written to and not listed).
    """

    def __init__(self, path: Path, directory: Path) -> None:
        BaseException.__init__(
            self,
            f"{path} is in, or is, {directory}, which jm could not read and so"
            " could not record for undo; it will not change it. Make"
            f" {directory} readable, or leave it out of the command.",
        )
        self.directory, self.error = directory, OSError(0, "not recorded")
        self.path = path


#: What `_links` raises as a ``BaseException``, so the ``except OSError`` and
#: ``except ValueError`` around jm's reads do not take it for their own: what
#: `_cli.main` and the console scripts print as one ``error:`` line, and what
#: `_undo.guard` must not let skip a rollback.
REFUSALS = (OutsideProject, Unlistable)

#: ``Why.kind``: what jm lists a directory FOR, which is what decides how
#: much an unreadable one matters (:func:`verdict`).
WRITES = "writes"  # jm writes, creates, moves or deletes there
ABSENT = "absent"  # jm must show something is NOT there before it writes
WHOLE = "whole"  # every file of the project, rewritten or asked about
NEEDS = "needs"  # the command's work is reading it (a build, a bench)
COMPARE = "compare"  # what jm owns, compared with what it renders
CHECK = "check"  # a check or report on what is there
RECORD = "record"  # the undo record of what a command may change
ROLLBACK = "rollback"  # putting the record back, after a command failed


class Why(NamedTuple):
    """Why a caller reads a directory: the *kind* (the rules ask only
    that) and a *reason*, the words a warning uses to say what was not
    checked. Made through :func:`writes`, :func:`absent`, :func:`whole`,
    :func:`needs`, :func:`compare`, :func:`check`, :func:`record` and
    :func:`rollback`, so a
    call reads ``LK.rglob(src, "*.c", why=LK.check("every C file's name"))``
    and the source gate can read the kind and the reason from it.
    """

    kind: str
    reason: str


def writes(reason: str) -> Why:
    """jm writes, creates, moves or deletes in the directory, or inside or
    above it: not knowing what is there is refused."""
    return Why(WRITES, reason)


def absent(reason: str) -> Why:
    """jm must show that something is not there before it changes files."""
    return Why(ABSENT, reason)


def whole(reason: str) -> Why:
    """Part of a rewrite of the whole project, or of a question about all
    of it that a command must answer before it changes anything (what still
    names a file `jm remove` deletes): missing one file would leave the
    project half changed, or broken."""
    return Why(WHOLE, reason)


def needs(reason: str) -> Why:
    """The command, or a tool it starts, needs what is in the directory."""
    return Why(NEEDS, reason)


def compare(reason: str) -> Why:
    """What jm owns, compared with what it renders: left out, a file would
    be reported missing. Any directory jm writes in is used, so is refused;
    another is named and left out."""
    return Why(COMPARE, reason)


def check(reason: str) -> Why:
    """A check or a report: what is not looked at is named, and the command
    goes on, unless the directory is one jm generates from
    (:data:`SOURCE_DIRS`) or the manifest names."""
    return Why(CHECK, reason)


def record(reason: str) -> Why:
    """The undo record: a directory it cannot read is left out of it, and
    jm then changes nothing in it (:class:`UnrecordedWrite`). Recording is
    not using: only a source directory that cannot be entered is refused."""
    return Why(RECORD, reason)


def rollback(reason: str) -> Why:
    """Putting a command's changes back. The command is over, so there is
    nothing left to refuse: what cannot be read is not put back."""
    return Why(ROLLBACK, reason)


#: How an unreadable directory (or file) is answered, from :func:`verdict`.
REFUSE = "refuse"  # one `error:` line, nothing changed
SKIP = "skip"  # a disposable directory: left out, silently
WARN = "warn"  # left out, and said once what was not checked there

#: The errors that mean "this cannot be read" rather than "this is not
#: there": a missing file or directory is empty, as it always was.
_ABSENT_ERRNOS = (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP)

#: What `_cli.main` answers with one line, wherever it comes from.
UNREADABLE_ERRNOS = frozenset(
    {
        errno.EACCES,
        errno.EPERM,
        errno.EIO,
        errno.EMFILE,
        errno.ENFILE,
        getattr(errno, "ESTALE", errno.EIO),
    }
)

#: What the command did not look at, by directory: ``path -> (why it could
#: not be read, [what was not checked there])``. Said once, at the end of
#: the command (:func:`report_unchecked`).
_unchecked: "dict[str, tuple[str, list[str]]]" = per_process({})

#: Where each of those is on disk (``path -> absolute``), for the warning:
#: it names the directory by the path the author can open, the JSON by its
#: place in the project.
_where: "dict[str, str]" = per_process({})

#: The directories the undo record could not read, by resolved path. Nothing
#: is written, deleted or moved in or above one (:func:`_refuse_unrecorded`).
_unrecorded: "set[str]" = per_process(set())

#: The paths the manifest names, as the project's relative POSIX paths, read
#: once per project: ``root -> names``.
_manifest_cache: "dict[str, frozenset[str]]" = per_process({})


def _project_root() -> str:
    """The project of the running command: where the paths below are
    counted from."""
    return _root or os.getcwd()


def _glob_free(text: str) -> str:
    """The leading components of *text* that hold no glob character."""
    keep = []
    for part in text.split("/"):
        if any(c in part for c in "*?["):
            break
        keep.append(part)
    return "/".join(keep)


def _manifest_names(root: str) -> "frozenset[str]":
    """Every path-like string of the manifest at *root*, as a relative POSIX
    path: ``include``, ``extra_include_dirs``, a source or header, an
    ``*_impl_file`` (its ``::function`` dropped) -- whatever the manifest
    names. A value that is not a path names a directory that is not there.

    Read from the file itself, once, before the first directory is listed,
    so the question "does the manifest name it" has an answer where the first
    unreadable directory is met. A manifest that cannot be read names nothing:
    the command's own load refuses it.
    """
    if root in _manifest_cache:
        return _manifest_cache[root]
    names: "set[str]" = set()
    try:
        import tomllib
    except ModuleNotFoundError:  # Python < 3.11
        import tomli as tomllib
    try:
        with open(os.path.join(root, "just-makeit.toml"), "rb") as fh:
            data = tomllib.load(fh)
    except (OSError, ValueError):
        data = {}

    def visit(value: object) -> None:
        if isinstance(value, dict):
            for v in value.values():
                visit(v)
        elif isinstance(value, list):
            for v in value:
                visit(v)
        elif isinstance(value, str) and ("/" in value or "." in value):
            text = value.split("::", 1)[0].replace("\\", "/")
            while text.startswith("./"):
                text = text[2:]
            text = _glob_free(text)
            if (
                text
                and not os.path.isabs(text)
                and ".." not in text.split("/")
            ):
                names.add(text.rstrip("/"))

    visit(data)
    _manifest_cache[root] = frozenset(names)
    return _manifest_cache[root]


def _is_named(rel: str) -> bool:
    """Whether the manifest names *rel* (a project-relative POSIX path), a
    place inside it, or a place it is inside."""
    for name in _manifest_names(_project_root()):
        if (
            name == rel
            or name.startswith(rel + "/")
            or rel.startswith(name + "/")
        ):
            return True
    return False


def verdict(path: "str | os.PathLike", why: Why) -> str:
    """How an unreadable *path* is answered for a caller that lists it for
    *why*: :data:`REFUSE`, :data:`SKIP` or :data:`WARN`. The ONE decision;
    callers say why they ask and never decide it themselves.

    1. **Refuse** when what is inside could change something jm is about to
       do or promise: jm writes, creates, moves or deletes there, inside or
       above it (:func:`writes`); it must show something is absent
       (:func:`absent`); the command's work is reading it (:func:`needs`);
       it is part of something asked or done to the whole project
       (:func:`whole`); the command uses it, and it is a directory jm
       generates from (:data:`SOURCE_DIRS`) or the manifest names, or, for a
       comparison (:func:`compare`), any jm writes in (:data:`JM_DIRS`); or
       it is not the project's at all (jm's own scratch tree).
       The undo record alone does not use a directory. It leaves one out
       that can be entered, where every file is still found by its name;
       below one that cannot, a file that is there looks like one that is
       not, and a command would generate without it.
    2. **Skip**, silently, a top-level :data:`DISPOSABLE` directory and
       everything in it, when only a check or the record would look: what is
       there is regenerated, never authored. A caller that needs it is
       refused above, with one clear line.
    3. **Warn** about anything else, once, naming what was not checked.

    Examples
    --------
    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> with confined(d):
    ...     verdict(d / "build" / "x", check("a name check"))
    ...     verdict(d / "build", needs("a build"))
    ...     verdict(d / "native" / "src", check("a name check"))
    ...     verdict(d / "docs", check("a name check"))
    ...     verdict(d / "docs", compare("a comparison"))
    ...     verdict(d / "data", check("a name check"))
    ...     verdict(d / "data", writes("a move"))
    'skip'
    'refuse'
    'refuse'
    'warn'
    'refuse'
    'warn'
    'refuse'
    """
    if why.kind == ROLLBACK:
        return SKIP
    rel = name_in(Path(os.fspath(path)), Path(_project_root()))
    if rel is None:
        return REFUSE
    top = "" if rel == "." else rel.split("/", 1)[0]
    if top in DISPOSABLE:
        return REFUSE if why.kind in (WRITES, ABSENT, NEEDS) else SKIP
    if why.kind in (WRITES, ABSENT, NEEDS, WHOLE) or not top:
        return REFUSE
    if why.kind == COMPARE and top in JM_DIRS:
        return REFUSE
    if not (top in SOURCE_DIRS or _is_named(rel)):
        return WARN
    if why.kind == RECORD and os.access(path, os.X_OK):
        return WARN
    return REFUSE


def _shown(path: "str | os.PathLike") -> str:
    """*path* as the project spells it, or as given when it is not in it."""
    rel = name_in(Path(os.fspath(path)), Path(_project_root()))
    return os.fspath(path) if rel is None else rel


def _refused_at(path: "str | os.PathLike") -> None:
    """A refusal names *path*, so no directory holding it is warned about
    as well: the command did not go on without it."""
    at = os.path.realpath(path)
    for shown in [p for p, where in _where.items() if _within(at, where)]:
        _unchecked.pop(shown, None)


def unreadable(path: "str | os.PathLike", error: OSError, why: Why) -> None:
    """The one answer to *path* being unreadable, for a caller that reads it
    for *why*: raise :class:`Unlistable` when :func:`verdict` says refuse;
    otherwise return, and the caller goes on without it.

    A warned directory is remembered, with what could not be checked in it
    (:func:`report_unchecked`); for the undo record it is also remembered as
    unrecorded, which the write hook then holds jm out of.
    """
    how = verdict(path, why)
    if how == REFUSE:
        _refused_at(path)
        raise Unlistable(path, error) from error
    if why.kind == RECORD:
        _unrecorded.add(os.path.realpath(path))
    if how == WARN:
        seen = _unchecked.setdefault(
            _shown(path), (error.strerror or str(error), [])
        )
        _where.setdefault(_shown(path), _absolute(path))
        if why.reason not in seen[1]:
            seen[1].append(why.reason)


def unchecked() -> "list[dict]":
    """What the running command did not look at, one row per path: the
    path, why it could not be read, and what was not checked there. What
    `status --json` lists."""
    return [
        {"path": path, "error": why, "not_checked": list(what)}
        for path, (why, what) in sorted(_unchecked.items())
    ]


def report_unchecked(stream=None) -> None:
    """Say, once each, what the command did not look at, and forget it.

    A warning that does not gate (`jm status --check` does not count it): jm
    did not claim to have checked the directory, and does not now.
    """
    from . import _report

    for row in unchecked():
        _report.warn(
            f"{_where.get(row['path'], row['path'])} cannot be read ({row['error']}); jm went on"
            " without it. Not checked there: "
            + "; ".join(row["not_checked"])
            + ".",
            stream=stream,
        )
    _unchecked.clear()
    _where.clear()


def enterable(
    path: "str | os.PathLike", why: Why, listed: bool = True
) -> bool:
    """Whether this process can list *path* and reach what is in it (read
    and search permission); only reach it with *listed* False. A directory it cannot is answered by
    :func:`unreadable`, and False is returned when that lets the caller go
    on. Asked of every directory a walk is about to yield, so that what a
    caller probes below it (``CMakeCache.txt``, ``.git``) is not met as a
    ``PermissionError``.
    """
    if os.access(path, os.X_OK | (os.R_OK if listed else 0)):
        return True
    if not os.path.isdir(path):
        return True  # not a directory: the caller's own question
    unreadable(
        path,
        PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path)),
        why,
    )
    return False


def _probe(path: Path, call, why: Why, default):
    """*call* on *path*, answered as `pathlib` did through Python 3.13,
    except that an error that says it could not be read (not that it is not
    there) is :func:`unreadable`'s to answer: raised for a refusal,
    *default* for the rest.

    *call* is built on ``os.stat``/``os.lstat`` itself, never on
    ``Path.is_file``/``exists``: from Python 3.14 those answer False for
    EVERY ``OSError``, which would hide exactly the error asked about.
    """
    try:
        return call(path)
    except OSError as error:
        if error.errno in _ABSENT_ERRNOS or isinstance(
            error, (FileNotFoundError, NotADirectoryError)
        ):
            return default
        unreadable(path, error, why)
        return default


def is_file(path: Path, why: Why) -> bool:
    """`Path.is_file` that answers an unreadable path through
    :func:`unreadable`: ``False`` where the caller may go on.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> is_file(d, check("x")), is_file(d / "gone", check("x"))
    (False, False)
    """
    return _probe(
        path, lambda p: _stat.S_ISREG(os.stat(p).st_mode), why, False
    )


def is_dir(path: Path, why: Why) -> bool:
    """`Path.is_dir`, as :func:`is_file`."""
    return _probe(
        path, lambda p: _stat.S_ISDIR(os.stat(p).st_mode), why, False
    )


def exists(path: Path, why: Why) -> bool:
    """`Path.exists`, as :func:`is_file`."""
    return _probe(path, lambda p: bool(os.stat(p)), why, False)


def is_symlink(path: Path, why: Why) -> bool:
    """`Path.is_symlink`, as :func:`is_file`."""
    return _probe(
        path, lambda p: _stat.S_ISLNK(os.lstat(p).st_mode), why, False
    )


def stat(path: Path, why: Why) -> "Optional[os.stat_result]":
    """`Path.stat`, as :func:`is_file`; None for a path that is not there or
    is left out."""
    return _probe(path, os.stat, why, None)


def lstat(path: Path, why: Why) -> "Optional[os.stat_result]":
    """`Path.lstat`, as :func:`is_file`."""
    return _probe(path, os.lstat, why, None)


def explain(error: OSError) -> "Optional[str]":
    """One sentence for an ``OSError`` that no listing or probe of `_links`
    met, when it is one that says a path could not be reached: what
    `_cli.main` prints instead of a traceback. None for any other.

    This is the net under :func:`unreadable`, not a second decision: a path
    the command itself names (a file it reads, one it writes, one under a
    directory it cannot enter) is refused, because a wrong answer there is
    work lost or a project left inconsistent. A directory above it that the
    command had gone on without is named by this, so not warned about too.
    """
    if error.errno not in UNREADABLE_ERRNOS or not error.filename:
        return None
    _refused_at(os.fsdecode(error.filename))
    return (
        f"{error.filename} cannot be reached ({error.strerror}); jm needs it"
        " and will not go on without it. Make it readable (and the"
        " directories above it searchable), or move it out of the project."
    )


def refuse_unlisted(error: OSError) -> None:
    """`os.walk`'s ``onerror`` for a listing that must stop at a directory
    that cannot be listed: a move, or a rebuild's links.

    One that is not there (a directory removed while the walk ran, or a path
    that never existed) is the empty listing it always was.
    """
    if isinstance(error, (FileNotFoundError, NotADirectoryError)):
        return
    raise Unlistable(error.filename or "<unknown>", error) from error


def _absolute(path: "str | os.PathLike") -> str:
    """*path* made absolute with nothing folded: ``..`` is left where it is,
    to be taken after whatever link precedes it."""
    p = os.fspath(path)
    return p if os.path.isabs(p) else os.path.join(os.getcwd(), p)


def _traverse(
    path: "str | os.PathLike", root: "str | os.PathLike", entry: bool
) -> "tuple[list[tuple[str, str]], str, str]":
    """Walk *path* one component at a time, as the kernel resolves it.

    Returns the links of the project at *root* met on the way, each as
    ``(as spelled in path, where it is)``, then where the walk ends, then
    the project's resolved root. A link counts from the first one that sits
    inside the project, however the path or the root was spelled. ``..`` is
    the parent of where the walk has got to, so after a link it is the
    parent of what the link names; folding it as text would drop the link
    from the path altogether. With *entry* a final link is not followed.
    """
    top = os.path.realpath(root)
    drive, tail = os.path.splitdrive(_absolute(path))
    if os.altsep:
        tail = tail.replace(os.altsep, os.sep)
    parts = [p for p in tail.split(os.sep) if p not in ("", ".")]
    real = spelled = drive + os.sep
    links: "list[tuple[str, str]]" = []
    for i, part in enumerate(parts):
        spelled = os.path.join(spelled, part)
        if part == "..":
            real = os.path.dirname(real)
            continue
        here = os.path.join(real, part)
        if os.path.islink(here) and not (entry and i == len(parts) - 1):
            if links or here.startswith(os.path.join(top, "")):
                links.append((spelled, here))
            real = os.path.realpath(here)
        else:
            real = here
    return links, real, top


def escapes(
    path: Path, root: Path, *, entry: bool = False
) -> "Optional[tuple[Path, Path]]":
    """``(link, target)`` when writing *path* would go through a link of
    the project at *root* to somewhere outside it; else None.

    The one predicate. Allowed through a link: a path that resolves inside
    the project, or inside the target of a :data:`DISPOSABLE` directory the
    user linked, when the way there is that link. A link deeper inside such a
    directory that leaves both is not followed, and neither is a link
    anywhere else that leads out.

    A path that goes through no link of the project's -- a scratch tree, or
    a place the user named outright -- is not asked about. The path is
    walked as the kernel walks it (:func:`_traverse`): every link on the way
    is resolved, chains and targets that do not exist yet included, and
    ``..`` is applied after the link before it. With *entry* the question is
    about the directory entry itself (a delete or a rename takes the name,
    not what it points at), so a final link is not followed.

    Examples
    --------
    >>> import tempfile
    >>> base = Path(tempfile.mkdtemp())
    >>> (base / "p").mkdir()
    >>> (base / "p" / "out").symlink_to("../later")
    >>> link, target = escapes(base / "p" / "out" / "x.c", base / "p")
    >>> link.name, target.parts[-2:]
    ('out', ('later', 'x.c'))
    >>> escapes(base / "p" / "out", base / "p", entry=True) is None
    True
    >>> link, target = escapes(base / "p" / "out" / ".." / "x.c", base / "p")
    >>> target == base.resolve() / "x.c"
    True
    >>> (base / "p" / "in").symlink_to("build/db.json")
    >>> escapes(base / "p" / "in", base / "p") is None
    True
    """
    links, real, top = _traverse(path, root, entry)
    if not links or _within(real, top):
        return None
    spelled, here = links[0]
    name = _disposable_through(here, top)
    if name is not None:
        followed = os.path.join(top, name)
        if _within(real, followed):
            return None
        # The followed link is not the one to name: the one below it that
        # leaves both is.
        for below, at in links[1:]:
            there = os.path.realpath(at)
            if not (_within(there, top) or _within(there, followed)):
                return Path(below), Path(real)
    return Path(spelled), Path(real)


def _within(real: str, top: str) -> bool:
    """Whether the resolved *real* is *top*'s target or below it, compared
    by whole components."""
    top = os.path.realpath(top)
    return real == top or real.startswith(os.path.join(top, ""))


def _disposable_through(link: str, root: str) -> "Optional[str]":
    """The :data:`DISPOSABLE` directory the user linked that the top-level
    *link* is, or whose own text starts inside; None when it is neither.

    The second is ``compile_commands.json -> build/compile_commands.json``.
    This only says which followed directory the link may use: whether the
    path ends there is :func:`escapes`'s to find by resolving it.
    """
    if os.path.dirname(link) != root:
        return None
    name = os.path.basename(link)
    if name not in DISPOSABLE:
        text = os.readlink(link)
        if os.path.isabs(text):
            below = os.path.join(root, "")
            if not text.startswith(below):
                return None
            text = text[len(below) :]
        if os.altsep:
            text = text.replace(os.altsep, os.sep)
        name = next((p for p in text.split(os.sep) if p not in ("", ".")), "")
    if name in DISPOSABLE and os.path.islink(os.path.join(root, name)):
        return name
    return None


#: The project of the command now running, while :func:`confined` holds one.
_root: "Optional[str]" = None
#: The audit hook is installed once and stays for the life of the process:
#: CPython has no way to remove one (``sys.addaudithook`` has no inverse), so
#: it is installed on first use rather than at import, and it does nothing
#: while `_root` is None -- `_audit` returns on its first line, so outside a
#: command its cost is one call and one comparison per audited event.
_hooked = False
#: The files the running command was seen to create, by resolved path: the
#: only proof `_undo` has that a file behind a dangling link is jm's.
_made: "set[str]" = set()

#: An open that can change the file.
_WRITING = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

#: audit event -> (index of each path argument, index of each ``dir_fd``,
#: whether the question is about the directory entry).
_EVENTS: "dict[str, tuple[tuple[int, ...], tuple[int, ...], bool]]" = {
    "os.remove": ((0,), (1,), True),
    "os.rmdir": ((0,), (1,), True),
    "os.mkdir": ((0,), (2,), True),
    "os.rename": ((0, 1), (2, 3), True),
    "os.symlink": ((1,), (2,), True),
    "os.link": ((1,), (3,), True),
    "os.utime": ((0,), (3,), False),
    "os.chmod": ((0,), (2,), False),
    "os.truncate": ((0,), (), False),
    "os.chown": ((0,), (3,), False),
    "shutil.rmtree": ((0,), (1,), False),
}


def _refuse_unrecorded(path: str, takes: bool) -> None:
    """Raise :class:`UnrecordedWrite` if changing *path* would change a
    directory the undo record could not read.

    Inside one, always; with *takes* (a delete, a rename, a tree removal)
    also when *path* is a directory above it, whose removal takes it too.
    """
    real = os.path.realpath(path)
    for held in sorted(_unrecorded):
        if _within(real, held) or (takes and _within(held, real)):
            _refused_at(held)
            raise UnrecordedWrite(Path(path), Path(held))


#: The audit events raised by descriptor on the way down a `shutil.rmtree`,
#: and how many `rmtree` calls are under way when one is a step of it. It
#: deletes; and where it may not, `tempfile.TemporaryDirectory` resets the
#: entry's mode from inside it and tries again, with a second `rmtree` for a
#: directory. An `rmtree` raises its own event from inside itself, so it is
#: a step only of another one.
_STEPS = {"os.remove": 1, "os.rmdir": 1, "os.chmod": 1, "shutil.rmtree": 2}

#: The audit events that remove or move what is at the path, and so can
#: take a directory below it as well.
_TAKES = frozenset({"os.remove", "os.rmdir", "os.rename", "shutil.rmtree"})


def _ask(raw: object, entry: bool, event: str = "write") -> None:
    """Raise :class:`OutsideProject` if the write of *raw* escapes, and
    :class:`UnrecordedWrite` if it is in a directory the undo record could
    not read."""
    if _root is None or not isinstance(raw, (str, bytes, os.PathLike)):
        return
    path = Path(_absolute(os.fsdecode(raw)))
    if _unrecorded:
        _refuse_unrecorded(os.fspath(path), event in _TAKES)
    # The interpreter's own writes, not jm's: the directory itself, or a
    # file directly in it. A component further back proves nothing --
    # `__pycache__/../..` leaves it again.
    last = path.parts[-2:]
    if ".." not in last and "__pycache__" in last:
        return
    found = escapes(path, Path(_root), entry=entry)
    if found is not None:
        raise OutsideProject(path, *found)


def _directory_of(fd: int) -> "Optional[str]":
    """The path of the directory descriptor *fd*, or None where this system
    cannot say."""
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        pass
    try:
        import fcntl

        held = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
    except (ImportError, AttributeError, OSError):
        return None
    return os.fsdecode(held.split(b"\0", 1)[0])


class DescriptorOutside(OutsideProject):
    """A write named relative to a directory descriptor that cannot be shown
    to land in the project."""

    def __init__(self, name: str, where: str) -> None:
        BaseException.__init__(
            self,
            f"{name!r}, relative to a directory descriptor, is {where}; jm"
            " does not write outside the project that way.",
        )
        self.path = self.link = Path(name)
        self.target = Path(where)


def _lands_inside(real: str) -> bool:
    """Whether the resolved *real* is in the project, or in a disposable
    directory the user linked."""
    assert _root is not None
    if _within(real, _root):
        return True
    return any(
        os.path.islink(os.path.join(_root, d))
        and _within(real, os.path.join(_root, d))
        for d in DISPOSABLE
    )


def _rmtrees_under_way() -> int:
    """How many `shutil.rmtree` calls the write now asked about is inside;
    the outermost was asked about whole."""
    found = 0
    frame = sys._getframe(1)
    while frame is not None:
        code = frame.f_code
        if code.co_filename == shutil.__file__ and code.co_name == "rmtree":
            found += 1
        frame = frame.f_back
    return found


def _named(raw: object, fd: object, *, step: int = 0) -> object:
    """*raw* as the path it is: joined to the directory *fd* holds when it
    is relative to one.

    A descriptor no longer says how its directory was reached, so the
    question is where the write lands: outside the project it is refused, as
    is a descriptor this system cannot place. *step* is the
    event's `_STEPS` entry: a call made inside that many `shutil.rmtree` is
    part of a tree already asked about whole.
    """
    if (
        fd is None
        or fd == -1
        or not isinstance(raw, (str, bytes, os.PathLike))
    ):
        return raw
    name = os.fsdecode(raw)
    if os.path.isabs(name) or _root is None:
        return name
    if step and _rmtrees_under_way() >= step:
        return None
    held = _directory_of(fd)
    if held is None:
        raise DescriptorOutside(name, "somewhere this system cannot say")
    path = os.path.join(held, name)
    head, tail = os.path.split(path)
    real = os.path.join(os.path.realpath(head), tail)
    if not _lands_inside(real):
        raise DescriptorOutside(name, f"at {real}, outside the project")
    return path


def _wrap_unseen() -> None:
    """Ask for the writes the hook cannot: ``os.mkfifo`` and ``os.mknod``
    raise no audit event, and ``os.open``'s does not carry its ``dir_fd``.
    Installed with the hook, and as idle as it is outside a command."""
    real_open = os.open

    def opened(path, flags, mode=0o777, *, dir_fd=None):
        if _root is not None and dir_fd is not None and flags & _WRITING:
            # By its whole path, which the hook is then asked about.
            path, dir_fd = _named(path, dir_fd), None
        return real_open(path, flags, mode, dir_fd=dir_fd)

    def made(real):
        def call(path, *args, dir_fd=None):
            if _root is not None:
                _ask(_named(path, dir_fd), True)
            return real(path, *args, dir_fd=dir_fd)

        return call

    wrapped = {"open": (real_open, opened)}
    for name in ("mkfifo", "mknod"):
        if hasattr(os, name):
            real = getattr(os, name)
            wrapped[name] = (real, made(real))
    for name, (real, new) in wrapped.items():
        setattr(os, name, new)
        # `shutil` and friends ask these sets whether a call takes `dir_fd`.
        for takes in (os.supports_dir_fd, os.supports_follow_symlinks):
            if real in takes:
                takes.add(new)


def _audit(event: str, args: tuple) -> None:
    """The write path: every write of this process, asked :func:`escapes`."""
    if _root is None:
        return
    if event == "open":
        path, mode, flags = args
        if mode is None:
            writes = bool((flags or 0) & _WRITING)
        else:
            writes = any(c in mode for c in "wax+")
        if writes:
            _ask(path, False)
            if isinstance(path, (str, bytes, os.PathLike)):
                target = os.path.realpath(os.fsdecode(path))
                if not os.path.lexists(target):
                    _made.add(target)
        return
    spec = _EVENTS.get(event)
    if spec is None:
        return
    paths, fds, entry = spec
    for k, i in enumerate(paths):
        at = fds[k] if k < len(fds) else None
        fd = args[at] if at is not None and at < len(args) else None
        raw = _named(args[i], fd, step=_STEPS.get(event, 0))
        if not isinstance(raw, (str, bytes, os.PathLike)):
            continue
        # `mkdir(exist_ok=True)` over a directory that is there changes
        # nothing, and `rmtree` removes nothing for a link.
        if event == "os.mkdir" and os.path.isdir(raw):
            continue
        if event == "shutil.rmtree" and os.path.islink(raw):
            continue
        _ask(raw, entry, event)
        # A rename can create too: what it renames ONTO.
        if event == "os.rename" and k == 1:
            head, tail = os.path.split(_absolute(os.fsdecode(raw)))
            onto = os.path.join(os.path.realpath(head), tail)
            if not os.path.lexists(onto):
                _made.add(onto)


@contextlib.contextmanager
def confined(root: "Optional[Path]") -> "Iterator[None]":
    """Run the block as one command on the project at *root*: nothing it
    writes or deletes leaves the project through a link.

    ``None`` is a command with no project yet, so nothing is asked until
    :func:`project_is` names one: a command that creates its project, or one
    run where there is none, whose links are the user's own business.

    >>> import tempfile
    >>> base = Path(tempfile.mkdtemp())
    >>> (base / "p").mkdir()
    >>> (base / "p" / "x").symlink_to("../theirs")
    >>> try:
    ...     with confined(base / "p"):
    ...         _ = (base / "p" / "x").write_bytes(b"jm")
    ... except OutsideProject as exc:
    ...     print(exc.target.name, (base / "theirs").exists())
    theirs False
    """
    global _root, _hooked, _made
    # `ready_toolchain` sets it for this command only.
    bytecode = os.environ.get("PYTHONDONTWRITEBYTECODE")
    if not _hooked:
        sys.addaudithook(_audit)
        _wrap_unseen()
        _hooked = True
    before = _root
    if before is None:
        # A new command: what the last one left out is not this one's.
        _unchecked.clear()
        _where.clear()
        _unrecorded.clear()
        _manifest_cache.clear()
    _root = None if root is None else os.path.realpath(root)
    made, _made = _made, set()
    try:
        yield
    finally:
        _root, _made = before, made
        if bytecode is None:
            os.environ.pop("PYTHONDONTWRITEBYTECODE", None)
        else:
            os.environ["PYTHONDONTWRITEBYTECODE"] = bytecode


def project_is(root: Path) -> None:
    """The running command's project is the directory *root* names,
    resolved: what a creating command is about to make. Nothing above it is
    the project, so a link on the way there is the user's choice of place.
    Only inside :func:`confined`, which puts the old answer back, or
    `_undo.guard`, which does through :func:`project_back`.

    >>> import tempfile
    >>> base = Path(tempfile.mkdtemp())
    >>> (base / "elsewhere").mkdir()
    >>> (base / "way").symlink_to("elsewhere")
    >>> with confined(None):
    ...     project_is(base / "way" / "p")
    ...     outside(base / "way" / "p" / "x") is None
    True
    """
    global _root
    _root = os.path.realpath(root)


def project() -> "Optional[str]":
    """The resolved root of the running command's project; None when it has
    none yet (outside :func:`confined`, or a command that creates one).

    >>> project() is None
    True
    """
    return _root


def project_back(was: "Optional[str]") -> None:
    """Put :func:`project`'s answer back to *was*, after :func:`project_is`
    named a project the caller did not open.

    >>> import tempfile
    >>> was = project()
    >>> project_is(Path(tempfile.mkdtemp()))
    >>> project() is None
    False
    >>> project_back(was)
    >>> project() is None
    True
    """
    global _root
    _root = was


def outside(
    path: Path, *, entry: bool = False
) -> "Optional[tuple[Path, Path]]":
    """:func:`escapes` of the running command's project (the working
    directory when none is running)."""
    return escapes(path, Path(_root or os.getcwd()), entry=entry)


class VenvOutside(OutsideProject):
    """A virtualenv behind a link out of the project, about to be written."""

    def __init__(self, path: Path, link: Path, target: Path, why: str):
        BaseException.__init__(
            self,
            f"{link} is a symlink to {target}, outside the project, and"
            f" {why}. Remove the link, or name the directory itself:"
            f" jm install-deps {target}",
        )
        self.path, self.link, self.target = path, link, target


def refuse_venv(venv: Path, why: str) -> None:
    """Refuse before *venv* is written, naming the link, its target and what
    to do instead. A venv is not disposable: it holds what was installed."""
    found = outside(venv)
    if found is not None:
        raise VenvOutside(Path(_absolute(venv)), *found, why)


def created(path: Path) -> bool:
    """Whether the running command was seen to create the file *path* names.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> _ = (d / "theirs").write_bytes(b"")
    >>> with confined(d):
    ...     _ = (d / "mine").write_bytes(b"")
    ...     _ = (d / "theirs").write_bytes(b"changed")
    ...     created(d / "mine"), created(d / "theirs")
    (True, False)
    """
    return os.path.realpath(path) in _made


def refuse_outside(paths: "list[Path]") -> None:
    """Refuse before a program jm starts is handed one of *paths* to write:
    the hook :func:`confined` installs does not see it."""
    for path in paths:
        found = outside(path)
        if found is not None:
            raise OutsideProject(Path(_absolute(path)), *found)


def _caches_outside(root: Path) -> bool:
    """Whether an import a run of *root* makes may be cached outside it: its
    ``.venv``, or a directory of its Python, is behind a link that leaves.
    One that cannot be looked into is taken to hold such a link."""
    why = needs("the packages a run may cache the bytecode of")
    try:
        return outside(root / ".venv") is not None or any(
            outside(base) is not None
            for top in ("src", "tests")
            for base, _, _ in walk(root / top, why=why)
        )
    except Unlistable:
        return True


def ready_toolchain(
    root: Path, writes: "tuple" = (), uses: "tuple" = ()
) -> None:
    """Ready *root* for a build, test run or benchmark, which is started
    next and which the write hook does not see.

    *writes* is every place the run is known to write besides the
    :data:`DISPOSABLE` directories: one a link takes out of the project is
    refused. Whatever the run only reads may lead anywhere. The bytecode of
    a package that is outside is read and not written: the interpreters this
    process starts are told to write none.

    *uses* names the output directories this run cannot do without. Only
    those are asked whether they can be entered: a closed ``dist/`` does not
    stop a test run. One that can be entered and not listed works.

    >>> import tempfile
    >>> base = Path(tempfile.mkdtemp())
    >>> (base / "theirs").mkdir(); (base / "p").mkdir()
    >>> (base / "p" / "build").symlink_to("../theirs")
    >>> (base / "p" / "lib").symlink_to("../theirs")
    >>> with confined(base / "p"):
    ...     ready_toolchain(base / "p", writes=(base / "p" / "build",))
    ...     try:
    ...         ready_toolchain(base / "p", writes=(base / "p" / "lib",))
    ...     except OutsideProject as exc:
    ...         exc.link.name
    'lib'
    """
    # A tool jm starts writes in them and cannot do it where this process
    # cannot even enter: one clear line now, not the tool's own failure.
    for name in uses:
        enterable(
            root / name,
            needs("the directory the toolchain writes in"),
            listed=False,
        )
    refuse_outside([Path(p) for p in writes])
    if _caches_outside(root):
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"


def linked_on(path: Path) -> "Optional[Path]":
    """The first link *path* is or goes through, below the project of the
    running command; None when there is none.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> (d / "a").mkdir()
    >>> (d / "b").symlink_to("a")
    >>> with confined(d):
    ...     linked_on(d / "b" / "x").name, linked_on(d / "a" / "x")
    ('b', None)
    >>> with confined(d):
    ...     linked_on(d / "b" / ".." / "x").name
    'b'
    """
    links, _real, _top = _traverse(path, _root or os.getcwd(), False)
    return Path(links[0][0]) if links else None


def lexical(path: Path) -> Path:
    """*path* absolute, no link followed -- except as far as a ``..`` needs:
    everything up to the last one is resolved, as the kernel takes it, and
    the names after it are kept as written, so a linked file or directory
    there is still named where the project has it.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp()).resolve()
    >>> (d / "a" / "b").mkdir(parents=True)
    >>> (d / "link").symlink_to("a/b")
    >>> lexical(d / "link" / "x").relative_to(d).as_posix()
    'link/x'
    >>> lexical(d / "link" / ".." / "x").relative_to(d).as_posix()
    'a/x'
    >>> (d / "a" / "x").symlink_to("/elsewhere")
    >>> lexical(d / "link" / ".." / "x").relative_to(d).as_posix()
    'a/x'
    """
    parts = Path(_absolute(path)).parts
    if ".." not in parts:
        return Path(os.path.abspath(_absolute(path)))
    last = len(parts) - 1 - parts[::-1].index("..")
    resolved = Path(os.path.realpath(os.path.join(*parts[: last + 1])))
    return resolved.joinpath(*parts[last + 1 :])


def name_in(path: Path, root: Path) -> "Optional[str]":
    """The POSIX name *path* has under *root*, or None when it has none.

    Asked of the spelling first, so a link is named by where it sits. The
    resolved pair is the fallback, for two spellings of one directory (a
    root reached through a link, such as macOS's ``/tmp``).

    Examples
    --------
    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> name_in(d / "a" / "b.c", d)
    'a/b.c'
    >>> name_in(d / "a" / ".." / ".." / "b.c", d) is None
    True
    """
    try:
        return lexical(path).relative_to(lexical(root)).as_posix()
    except ValueError:
        pass
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return None


def dangling(path: Path) -> bool:
    """True when *path* is a link whose target is not there.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> (d / "x").symlink_to("nowhere")
    >>> dangling(d / "x"), dangling(d / "nowhere")
    (True, False)
    """
    try:
        return path.is_symlink() and not path.exists()
    except OSError:
        # Behind a directory this process cannot enter: nothing is known
        # of it, so it is not said to be a link to nowhere.
        return False


def loops(path: Path) -> bool:
    """True when *path* is a linked directory that leads back to one of its
    own parents, so following it never ends.

    Each parent is resolved too, so two links into each other stop as soon
    as the chain comes round.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> (d / "up").symlink_to("..", target_is_directory=True)
    >>> loops(d / "up"), loops(d)
    (True, False)
    """
    if not path.is_symlink():
        return False
    target = os.path.realpath(path)
    below = os.path.join(target, "")
    for parent in lexical(path).parents:
        real = os.path.realpath(parent)
        if real == target or real.startswith(below):
            return True
    return False


def follows(path: Path, top: Path, why: "Optional[Why]" = None) -> bool:
    """Whether a walk of *top* descends into the directory *path*.

    A real directory, always. A linked one only if it does not loop and,
    when *top* is a project's root, sits under a directory jm writes
    (:data:`JM_DIRS`). *why* is what the walk reads for, which answers a
    path it cannot ask about.
    """
    why = why or check("whether a linked directory is followed")
    if not is_symlink(path, why):
        return True
    if loops(path):
        return False
    if not is_file(top / "just-makeit.toml", why):
        return True
    return path.relative_to(top).parts[0] in JM_DIRS


def walk(
    top: Path, *, why: Why, prune: "Optional[Callable]" = None
) -> "Iterator[tuple[Path, list[str], list[str]]]":
    """`os.walk` of *top* that descends the linked directories it should
    (:func:`follows`).

    Yields ``(directory, subdirectory names, other names)``, top down. A
    linked directory is among the *other* names as well as, when followed,
    among the subdirectories: it is an entry of its own, which a record or
    a delete must see. Prune the subdirectory list in place, as with
    `os.walk`.

    A directory that exists and cannot be entered or listed is not an empty
    one: `os.walk` skips it silently, and a caller that decides, writes or
    deletes on what it saw would go on as if it held nothing. It is
    answered by :func:`unreadable`, for the caller's *why*: refused with
    :class:`Unlistable`, or left out of the walk (named, or not, as
    :func:`verdict` says). A subdirectory is asked BEFORE its parent is
    yielded, so what a caller probes below it is never a ``PermissionError``.
    *prune*, a test of an entry's name, drops what it accepts before anything
    is asked of it.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> (d / "a").mkdir()
    >>> _ = (d / "a" / "x.c").write_bytes(b"")
    >>> (d / "b").symlink_to("a", target_is_directory=True)
    >>> why = check("a doctest")
    >>> sorted((p.name, f) for p, _, f in walk(d, why=why) if p != d)
    [('a', ['x.c']), ('b', ['x.c'])]
    >>> list(walk(d / "missing", why=why))
    []
    """

    def onerror(error: OSError) -> None:
        if not isinstance(error, (FileNotFoundError, NotADirectoryError)):
            unreadable(error.filename or top, error, why)

    for dirpath, dirnames, filenames in os.walk(
        top, followlinks=True, onerror=onerror
    ):
        base = Path(dirpath)
        if not enterable(base, why):
            dirnames[:] = []
            continue
        if prune is not None:
            dirnames[:] = [d for d in dirnames if not prune(d)]
            filenames = [f for f in filenames if not prune(f)]
        dirnames[:] = [d for d in dirnames if enterable(base / d, why)]
        linked = [d for d in dirnames if is_symlink(base / d, why)]
        dirnames[:] = [d for d in dirnames if follows(base / d, top, why)]
        yield base, dirnames, filenames + linked


def rglob(
    top: Path, pattern: str, *, why: Why, prune: "Optional[Callable]" = None
) -> "list[Path]":
    """`Path.rglob` over :func:`walk`: every entry below *top* whose name
    matches *pattern*, a dangling link excepted. A directory that cannot be
    listed is answered by :func:`unreadable` (see :func:`walk`).

    *prune* is a test of a directory's NAME: one it accepts is neither
    entered nor listed, so a caller that discards everything below such a
    directory is not stopped by one it cannot read.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> _ = (d / "x.c").write_bytes(b"")
    >>> (d / "gone.c").symlink_to("nowhere")
    >>> [p.name for p in rglob(d, "*.c", why=check("a doctest"))]
    ['x.c']
    """
    out: "dict[Path, None]" = {}
    for base, dirnames, others in walk(top, why=why, prune=prune):
        for name in [*dirnames, *others]:
            path = base / name
            if (
                fnmatch.fnmatch(name, pattern)
                and exists(path, why)
                and _readable(path, why)
            ):
                out[path] = None
    return list(out)


def _readable(path: Path, why: Why) -> bool:
    """Whether a file a check is about to read can be: one that cannot is
    answered by :func:`unreadable` (named, and left out, or refused), so
    that what a listing returns for a check is what it can open."""
    if why.kind != CHECK or os.access(path, os.R_OK) or not path.is_file():
        return True
    unreadable(
        path,
        PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path)),
        why,
    )
    return False


def files(top: Path, pattern: str, *, why: Why) -> "list[Path]":
    """The files directly in *top* matching *pattern*, sorted: `Path.glob`
    without the dangling links it also lists, and without what it hides.

    A *top* that is not there (or is not a directory) holds no files. One
    that is there and cannot be listed is answered by :func:`unreadable`:
    `Path.glob` answers ``[]`` for it, on every supported Python, and a
    caller that checks a directory is empty before it writes there then
    writes over what it could not see.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> (d / "gone.c").symlink_to("nowhere")
    >>> why = check("a doctest")
    >>> files(d, "*.c", why=why), files(d / "missing", "*", why=why)
    ([], [])
    >>> _ = (d / "x.c").write_bytes(b"")
    >>> [p.name for p in files(d, "*.c", why=why)]
    ['x.c']
    """
    return sorted(
        p
        for p in (
            top / name
            for name in _names_in(top, why)
            if fnmatch.fnmatch(name, pattern)
        )
        if is_file(p, why) and _readable(p, why)
    )


def glob(top: Path, pattern: str, *, why: Why) -> "list[Path]":
    """`Path.glob` of *pattern* below *top*, sorted, that does not hide a
    directory it could not read: each one the pattern goes through is
    answered by :func:`unreadable`.

    Every match is returned, a dangling link and a directory too: what a
    manifest's ``include`` names is the manifest's to judge.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> (d / "a" / "b").mkdir(parents=True)
    >>> _ = (d / "a" / "b" / "x.toml").write_bytes(b"")
    >>> why = needs("a doctest")
    >>> [p.name for p in glob(d, "a/*/*.toml", why=why)]
    ['x.toml']
    >>> [p.name for p in glob(d, "**/*.toml", why=why)]
    ['x.toml']
    >>> glob(d, "gone/*.toml", why=why)
    []
    """
    found = [top]
    for part in Path(pattern).parts:
        if part == "**":
            found = [b for p in found for b, _dirs, _names in walk(p, why=why)]
        elif any(c in part for c in "*?["):
            found = [
                p / name
                for p in found
                for name in _names_in(p, why)
                if fnmatch.fnmatchcase(name, part)
            ]
        else:
            found = [
                p / part
                for p in found
                if is_symlink(p / part, why) or exists(p / part, why)
            ]
    return sorted(set(found))


def _names_in(top: Path, why: Why) -> "list[str]":
    """The names in *top*; none where it is missing, is no directory, or is
    left out by :func:`unreadable`."""
    try:
        names = os.listdir(top)
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as error:
        unreadable(top, error, why)
        return []
    return names if enterable(top, why) else []


def copytree(src: Path, dst: Path, *, why: Why, ignore=None, **kwargs) -> Path:
    """`shutil.copytree` of a project's own tree that names the directory
    it could not list.

    `copytree` lists every directory it copies, and gathers an error it
    meets below the top into one ``shutil.Error`` holding strings, raised
    after the rest was copied: a traceback that names no directory to fix.
    Here a directory that exists and cannot be listed or entered is answered
    by :func:`unreadable` for *why*: refused, or left out of the copy
    (never half-copied), and the rest is copied. *ignore* is `copytree`'s.

    A link to a file that is also in the tree stays one file: `copytree`
    reads through links, so the file and its target arrive as two regular
    files, and a check of the copy that asks whether two files declare one
    name finds two where the project has one. The copy of the link is a
    relative link to the copy of its target, which can only point inside
    the copy, so writing to it never reaches the project.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> (d / "a").mkdir()
    >>> _ = (d / "a" / "x").write_bytes(b"1")
    >>> (d / "a" / "y").symlink_to("x")
    >>> out = copytree(d / "a", d / "b", why=check("a doctest"))
    >>> (out / "x").read_bytes(), (out / "y").is_symlink()
    (b'1', True)
    """

    def leave_out(directory: str, names: "list[str]") -> "set[str]":
        # Asked first, so what *ignore* probes below a name is never a
        # directory this process cannot enter.
        here = Path(directory)
        blind = {n for n in names if not enterable(here / n, why)}
        rest = [n for n in names if n not in blind]
        return blind | (set(ignore(directory, rest)) if ignore else set())

    try:
        made = Path(shutil.copytree(src, dst, ignore=leave_out, **kwargs))
    except shutil.Error as exc:
        gone = []
        for source, _dest, _why in exc.args[0]:
            try:
                os.listdir(source)
            except (FileNotFoundError, NotADirectoryError):
                raise exc
            except OSError as error:
                unreadable(source, error, why)
                gone.append((Path(source), Path(_dest)))
            else:
                raise exc
        # What could not be read is not in the copy, not an empty directory
        # of it: the copy says nothing about it.
        for _source, dest in gone:
            if dest.is_dir():
                shutil.rmtree(dest)
        made = Path(dst)
    top = os.path.realpath(src)
    for base, dirs, names in os.walk(src):
        # What the copy left out is not in it to mend.
        dirs[:] = [
            d for d in dirs if os.access(Path(base) / d, os.R_OK | os.X_OK)
        ]
        for name in names:
            link = Path(base) / name
            if not is_symlink(link, why):
                continue
            real = os.path.realpath(link)
            if not (os.path.isfile(real) and _within(real, top)):
                continue
            copy = made / link.relative_to(src)
            aim = made / Path(real).relative_to(top)
            if copy.is_file() and not copy.is_symlink() and aim.is_file():
                copy.unlink()
                copy.symlink_to(os.path.relpath(aim, copy.parent))
    return made


def remove(path: Path) -> bool:
    """Delete the file *path*, unless it is a link: jm made no link, so it
    deletes none. Returns whether it deleted, and says when it did not.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> (d / "x").symlink_to("nowhere")
    >>> remove(d / "x")  # doctest: +ELLIPSIS
      keep    ...x  (a symlink; jm never deletes one)
    False
    """
    if path.is_symlink():
        print(f"  keep    {path}  (a symlink; jm never deletes one)")
        return False
    path.unlink()
    return True


def move(old: Path, new: Path) -> None:
    """Rename *old* to *new*, keeping every relative link it carries
    pointing where it did.

    A relative target is read from the link's own directory, so a plain
    rename into another depth leaves it pointing somewhere else -- usually
    nowhere. A link whose target moves with it is left as written.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> _ = (d / "x").write_bytes(b"1")
    >>> (d / "link").symlink_to("x")
    >>> (d / "sub").mkdir()
    >>> move(d / "link", d / "sub" / "link")
    >>> (d / "sub" / "link").read_bytes()
    b'1'
    """
    old, new = lexical(old), lexical(new)
    if old.is_symlink():
        links = [old]
    else:
        links = [
            Path(base) / n
            for base, dirs, names in os.walk(old, onerror=refuse_unlisted)
            for n in [*dirs, *names]
            if (Path(base) / n).is_symlink()
        ]
    retarget: "list[tuple[Path, str, bool]]" = []
    # Where the thing being moved IS: a link moved is not what it names.
    leaving = os.path.join(os.path.realpath(old.parent), old.name)
    for link in links:
        target = os.readlink(link)
        if os.path.isabs(target):
            continue
        # What it names, its own last component not followed: a chain stays
        # a chain.
        beside = os.path.realpath(link.parent)
        head, tail = os.path.split(target)
        if tail in ("", ".", ".."):
            head, tail = target, ""
        aim = os.path.join(os.path.realpath(os.path.join(beside, head)), tail)
        aim = aim.rstrip(os.sep) or os.sep
        if aim == leaving or aim.startswith(os.path.join(leaving, "")):
            continue
        moved = new / link.relative_to(old) if link != old else new
        retarget.append((moved, aim, link.is_dir()))
    old.rename(new)
    for link, aim, is_dir in retarget:
        text = os.path.relpath(aim, os.path.realpath(link.parent))
        link.unlink()
        link.symlink_to(text, target_is_directory=is_dir)


def recorded(paths: "list[Path]") -> "list[tuple[Path, str]]":
    """Each of *paths* that is a link, with its target as written."""
    return [(p, os.readlink(p)) for p in paths if p.is_symlink()]


#: The links :func:`set_aside` has taken away and :func:`put_back` has not
#: yet given back: link -> where it led, resolved. Emptied between commands
#: (`_perprocess`), and by `put_back`.
_parked: "dict[str, str]" = per_process({})


def parked() -> "frozenset[str]":
    """Where the links now set aside led: files that are not a second file
    while their link is away.

    A rebuild takes a linked file's link away, renders the name afresh, and
    writes through the link again. Between, the file the link led to stands
    alone in the project, and a check that reads every C file (a prefix
    collision, an upgrade's respell) would see it as a second file declaring
    what the first does.

    >>> parked()
    frozenset()
    """
    return frozenset(_parked.values())


def set_aside(paths: "list[Path]") -> "list[tuple[Path, str]]":
    """Record and remove each link among *paths*; :func:`put_back` gives
    them back. What each led to is :func:`parked` meanwhile.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> _ = (d / "real").write_bytes(b"1")
    >>> (d / "x.c").symlink_to("real")
    >>> aside = set_aside([d / "x.c"])
    >>> os.path.realpath(d / "real") in parked(), (d / "x.c").exists()
    (True, False)
    >>> put_back(aside)
    >>> parked(), (d / "x.c").is_symlink()
    (frozenset(), True)
    """
    aside = recorded(paths)
    for link, _target in aside:
        _parked[str(link)] = os.path.realpath(link)
        link.unlink()
    return aside


def put_back(links: "list[tuple[Path, str]]") -> None:
    """Make each of *links* (:func:`recorded`) the link it was, writing
    what now sits at its name through it.

    For a step that cannot write through a link itself: one that took the
    link away, or replaced it with a regular file, as a formatter that
    renames its output over the input does (``clang-format -i``).

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> _ = (d / "real").write_bytes(b"old")
    >>> (d / "x.c").symlink_to("real")
    >>> links = recorded([d / "x.c"])
    >>> (d / "x.c").unlink()
    >>> _ = (d / "x.c").write_bytes(b"new")
    >>> put_back(links)
    >>> (d / "x.c").is_symlink(), (d / "real").read_bytes()
    (True, b'new')
    """
    for link, target in links:
        _parked.pop(str(link), None)
        if link.is_symlink():
            continue
        data = link.read_bytes() if link.is_file() else None
        if data is not None:
            link.unlink()
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
        # Unchanged is no write: a link out of the project that nothing was
        # rendered over does not stop a rebuild.
        if data is not None and not (
            link.is_file() and link.read_bytes() == data
        ):
            link.write_bytes(data)


@contextlib.contextmanager
def keeping(paths: "list[Path]") -> "Iterator[None]":
    """Run the block, then :func:`put_back` every link among *paths*."""
    links = recorded(paths)
    try:
        yield
    finally:
        put_back(links)


def dangling_on(path: Path) -> "Optional[Path]":
    """The dangling link *path* is, or goes through; None when there is
    none. What turns an ``OSError`` about it into a sentence.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> (d / "x").symlink_to("nowhere")
    >>> dangling_on(d / "x" / "y.c") == d / "x"
    True
    """
    # Unfolded: each prefix is what the kernel would have stopped at.
    path = Path(_absolute(path))
    for p in (path, *path.parents):
        if dangling(p):
            return p
    return None
