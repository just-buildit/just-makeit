"""A directory jm cannot read, for the tests that meet one (gh-2947).

Three test modules need one -- `test_gh2947_unlistable` (the primitives and
whole commands), `test_gh2947_callers` (each listing on its own) and
`test_gh2947_blind` (every command) -- so the ways one is made are written
once. A pytest fixture cannot be imported from another test module without
a lint finding, so each module declares its own thin fixture over
:func:`blind_fixture`.

A directory is unreadable in two independent ways, and the modes differ in
which:

``list``
    its entries cannot be LISTED (no read permission): ``os.listdir`` and
    ``os.scandir`` fail;
``enter``
    what is in it cannot be REACHED (no search permission): a ``stat`` of
    anything inside it fails, and a file cannot be opened there.

========  ======  ========  ==============================================
how       list    enter     what it is
========  ======  ========  ==============================================
``000``   fails   fails     a root-owned or private directory
``100``   fails   ok        search only
``200``   fails   fails     write only
``300``   fails   ok        write and search: files can be NAMED, not found
``400``   ok      fails     read only: names listed, nothing reachable
``500``   ok      ok        the control: readable
``list``  fails   ok        the listing error injected (EIO)
``stat``  ok      fails     the ``stat`` error injected (EIO)
``io``    fails   fails     both injected (EIO): a failing disk
========  ======  ========  ==============================================

The real modes are really applied, and checked: where this process can read
the directory anyway (root, a filesystem that ignores modes) the same
effects are injected into the calls jm's reads end in, so a test is never
skipped for who runs it.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import Callable, Iterator

from just_makeit import _links

#: ``how -> (mode or None, listing fails, entering fails, errno)``.
HOWS = {
    "000": (0o000, True, True, errno.EACCES),
    "100": (0o100, True, False, errno.EACCES),
    "200": (0o200, True, True, errno.EACCES),
    "300": (0o300, True, False, errno.EACCES),
    "400": (0o400, False, True, errno.EACCES),
    "500": (0o500, False, False, errno.EACCES),
    "list": (None, True, False, errno.EIO),
    "stat": (None, False, True, errno.EIO),
    "io": (None, True, True, errno.EIO),
}

#: The ``lift`` of every directory made unreadable and not yet lifted: the
#: autouse fixture in ``conftest.py`` runs them after EVERY test, so a test
#: that fails before it lifts leaves no directory behind that pytest cannot
#: remove (``rm_rf`` warns about each one).
PENDING: "list[Callable]" = []

#: Every way, in the order the table above has them.
MODES = list(HOWS)

#: The ways that really make the directory unreadable (not the control).
BLINDING = [h for h in HOWS if h != "500"]


def _under(path: str, base: str) -> bool:
    return path == base or path.startswith(base + os.sep)


def blind_fixture(how: str, monkeypatch) -> "Iterator[Callable]":
    """``make(path)`` makes the directory *path* unreadable the way *how*
    says; ``make.file(path)`` makes the ``stat`` of one file fail (its
    directory stays listable); ``make.lift()`` makes everything it made
    readable again. ``make.blinds`` says whether *how* blinds a listing
    (False for the control, ``500``).

    The listing calls are ``os.listdir`` and ``os.scandir`` (every listing
    in jm ends in one of them); the reaching calls are ``os.stat`` and
    ``os.lstat``, for a path INSIDE the directory, and ``os.access`` of the
    directory itself.
    """
    mode, lists, enters, code = HOWS[how]
    real_mode: "list[Path]" = []
    #: absolute path -> (listing fails, entering fails, errno)
    injected: "dict[str, tuple[bool, bool, int]]" = {}
    files: "dict[str, int]" = {}
    busy: "list[int]" = []

    def hits(arg) -> "tuple[tuple[bool, bool, int], bool] | None":
        """``(effect, whether arg is the directory itself)`` when *arg* is
        an injected directory or inside one."""
        if not isinstance(arg, (str, bytes, os.PathLike)):
            return None
        if not injected or busy:
            return None
        name = os.fsdecode(arg)
        for base, effect in injected.items():
            if _under(name, base):
                return effect, name == base
        # Spelled through a link: the directory is where it resolves to.
        busy.append(1)
        try:
            real = os.path.realpath(name)
        finally:
            busy.pop()
        for base, effect in injected.items():
            if _under(real, base):
                return effect, real == base
        return None

    def list_guard(real):
        def call(arg=".", *a, **k):
            found = hits(arg)
            if found and found[1] and found[0][0]:
                raise OSError(found[0][2], os.strerror(found[0][2]), arg)
            return real(arg, *a, **k)

        return call

    def stat_guard(real):
        def call(arg, *a, **k):
            found = hits(arg)
            if found and not found[1] and found[0][1]:
                raise OSError(found[0][2], os.strerror(found[0][2]), arg)
            if isinstance(arg, (str, bytes, os.PathLike)):
                name = os.fsdecode(arg)
                if name in files:
                    raise OSError(files[name], os.strerror(files[name]), arg)
            return real(arg, *a, **k)

        return call

    real_access = os.access

    def access(path, mode_, *a, **k):
        found = hits(path)
        if found and found[1]:
            (lists_, enters_, _code), _is_self = found
            if (mode_ & os.R_OK and lists_) or (mode_ & os.X_OK and enters_):
                return False
        return real_access(path, mode_, *a, **k)

    monkeypatch.setattr(os, "listdir", list_guard(os.listdir))
    monkeypatch.setattr(os, "scandir", list_guard(os.scandir))
    monkeypatch.setattr(os, "stat", stat_guard(os.stat))
    monkeypatch.setattr(os, "lstat", stat_guard(os.lstat))
    monkeypatch.setattr(os, "access", access)

    def readable_anyway(path: Path) -> bool:
        """Whether this process can still do what *how* says it cannot
        (root; a filesystem that ignores modes)."""
        if lists:
            try:
                os.listdir(path)
                return True
            except OSError:
                pass
        if enters:
            try:
                os.lstat(path / "probe-for-a-name-that-is-not-there")
            except FileNotFoundError:
                return True
            except OSError:
                pass
        return False

    def make(path: Path) -> str:
        path = Path(os.path.realpath(path))
        if mode is not None:
            path.chmod(mode)
            real_mode.append(path)
            if not readable_anyway(path):
                return "mode"
        # Injected: the effect the mode has, or the one `how` names. The
        # path is spelled as the callers spell it: resolved, and as given.
        injected[str(path)] = (lists, enters, code)
        return "injected"

    def file(path: Path, err: int = errno.EIO) -> None:
        files[os.fspath(path)] = err
        files[os.path.realpath(path)] = err

    def lift() -> None:
        injected.clear()
        files.clear()
        for p in real_mode:
            try:
                p.chmod(0o755)
            except OSError:
                pass  # the test removed it

    PENDING.append(lift)
    make.file = file  # type: ignore[attr-defined]
    make.lift = lift  # type: ignore[attr-defined]
    make.blinds = lists or enters  # type: ignore[attr-defined]
    make.lists = lists  # type: ignore[attr-defined]
    make.enters = enters  # type: ignore[attr-defined]
    yield make
    lift()


def unlistable_fixture(mode: str, monkeypatch) -> "Iterator[Callable]":
    """`blind_fixture`, for a test that asks only for a directory that cannot
    be listed: ``mode`` is the real 0o300, ``injected`` the listing error."""
    yield from blind_fixture(
        {"mode": "300", "injected": "list"}[mode], monkeypatch
    )


def snapshot(root: Path) -> "dict[str, bytes]":
    """Every file under *root* with its bytes, and every directory, no link
    followed. Taken with every directory listable."""
    out = {}
    for base, dirs, names in os.walk(root, onerror=_links.refuse_unlisted):
        for name in [*dirs, *names]:
            p = Path(base) / name
            if p.is_symlink():
                out[p.relative_to(root).as_posix()] = os.readlink(p).encode()
            elif p.is_file():
                out[p.relative_to(root).as_posix()] = p.read_bytes()
            else:
                out[p.relative_to(root).as_posix()] = b"<dir>"
    return out
