"""_scratch.py -- the temporary copies `jm status` and `jm apply` work in.

`status` copies the project twice and replays `apply` over one copy
(gh-2488). On a large project that was most of a gigabyte, in memory where
``/tmp`` is a tmpfs, and a run that was stopped left all of it behind until
the disk was full -- which `status` then reported in a way that read as
drift (gh-3135). What this module holds, one rule per failure:

- **A file whose bytes jm never looks at is copied empty** (:func:`copy`).
  It keeps its name and place, so every check that asks what is in the
  project still finds it, and both copies hold the same empty file, so it
  never reads as changed.
- **A command that is stopped still cleans up** (:func:`stoppable`).
  Python ends on ``SIGTERM`` without running a ``finally``; here the signal
  is raised as :class:`Stopped`, so every ``with`` on the way out runs, and
  the process then dies of the signal it was sent.
- **What a killed command left is removed by the next one**
  (:func:`directory`), only when it is shown to be jm's, this user's, and
  no longer in use. Nothing can clean up after ``SIGKILL`` from the inside.
- **A full disk is said to be one** (:func:`or_full`).
"""

from __future__ import annotations

import contextlib
import errno
import os
import shutil
import signal
import stat
import tempfile
import threading
from pathlib import Path
from typing import Any, Iterator, Optional

from ._report import Refusal

try:
    import fcntl as _fcntl
except ImportError:  # Windows
    _fcntl = None  # type: ignore[assignment]

#: The prefixes of the directories :func:`directory` makes, and so the only
#: names :func:`_sweep` looks at.
STATUS = "jm-status-"
APPLY = "jm-apply-"

#: The file that says a directory is one :func:`directory` made. Written
#: after the lock is held, so an unlocked directory that has it is one whose
#: process is gone, never one about to be locked.
_MARK = ".jm-scratch"

#: A file no larger than this is always copied whole. The files jm does not
#: read are few and large; below this there is nothing to save.
_SMALL = 16 * 1024

#: The suffixes jm reads or writes, or an author may name in a manifest: C
#: and what is included into it, Python, manifests, CMake, make, docs text.
_READ_SUFFIXES = frozenset(
    """
    .c .h .inc .inl .def .tbl .cc .cpp .cxx .hh .hpp .hxx .ipp .tcc
    .py .pyi .toml .cfg .ini .cmake .in .mk .sh .ps1 .yml .yaml
    .md .rst .txt
    """.split()
)

#: The names jm reads or writes that no suffix above covers. Held to what
#: jm renders by ``tests/test_gh3135_status_scratch.py``.
_READ_NAMES = frozenset(
    {
        ".clang-format",
        ".clang-tidy",
        ".gitattributes",
        ".gitignore",
        "CMakePresets.json",
        "Doxyfile",
        "LICENSE",
        "Makefile",
        "devcontainer.json",
    }
)


def is_read(name: str) -> bool:
    """Whether jm may look inside a file called *name*.

    By name, because the answer is needed before the file is copied. A name
    this does not know is one no command of jm's opens: a benchmark record,
    an image, a page of a built site, a tool's cache entry.

    >>> is_read("fir_core.c"), is_read("Makefile"), is_read("README.MD")
    (True, True, True)
    >>> is_read("results.json"), is_read("index.html"), is_read("74728873")
    (False, False, False)
    """
    return name in _READ_NAMES or Path(name).suffix.lower() in _READ_SUFFIXES


def copy(src: str, dst: str, *, named: str = "") -> str:
    """`shutil.copytree`'s ``copy_function``: *src* to *dst*, or an empty
    file at *dst* when *src* is large and jm never looks inside it.

    Leaving such a file out would change answers: `status` checks each
    ``status_allow`` entry against the files that are there. Leaving out
    what git ignores would too, since a project may ignore a file jm
    manages. An empty file changes neither.

    Parameters
    ----------
    src, dst : str
        As `shutil.copy2` takes them.
    named : str
        The text of the project's manifest files. A file whose name is in
        it is copied whole, whatever its kind: the author told jm about it.

    >>> d = Path(tempfile.mkdtemp())
    >>> _ = (d / "run.json").write_bytes(b"1" * 20_000)
    >>> _ = (d / "run.c").write_bytes(b"1" * 20_000)
    >>> for args in (("run.json", ""), ("run.c", ""), ("run.json", "run.json")):
    ...     out = copy(str(d / args[0]), str(d / "out"), named=args[1])
    ...     print(args[0], Path(out).stat().st_size)
    run.json 0
    run.c 20000
    run.json 20000
    """
    name = os.path.basename(src)
    if (
        is_read(name)
        or os.stat(src).st_size <= _SMALL
        or (named and name in named)
    ):
        return shutil.copy2(src, dst)
    with open(dst, "wb"):
        return dst


class Stopped(BaseException):
    """The command was sent *signum*, a signal that ends it.

    A ``BaseException``, so no ``except Exception`` between here and
    :func:`stoppable` carries on, and not a ``SystemExit``, which `status`
    reads as its replay refusing the manifest.
    """

    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(f"stopped by signal {signum}")


@contextlib.contextmanager
def stoppable() -> Iterator[None]:
    """Run the block so that ``SIGTERM`` or ``SIGHUP`` unwinds it first.

    ``timeout``, a cancelled CI job and a closed terminal send these, and
    Python's default is to end at once: temporary directories stay, and a
    half-made change to the project stays with them. Raised as
    :class:`Stopped` instead, the signal runs every ``finally`` and the
    process then ends by that same signal, so its caller sees no difference.
    A second signal while that happens is ignored.

    Only a signal still at its default is taken: one that is ignored
    (``nohup``) or already handled stays as it is. Python allows handlers
    only in the main thread, so elsewhere this does nothing.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    taken: "list[int]" = []

    def stop(signum: int, _frame: Any) -> None:
        for each in taken:
            signal.signal(each, lambda *_: None)
        raise Stopped(signum)

    stopped: Optional[int] = None
    try:
        for name in ("SIGTERM", "SIGHUP"):
            num = getattr(signal, name, None)
            if num is not None and signal.getsignal(num) == signal.SIG_DFL:
                taken.append(num)
                signal.signal(num, stop)
        yield
    except Stopped as exc:
        stopped = exc.signum
    finally:
        for num in taken:
            signal.signal(num, signal.SIG_DFL)
    if stopped is not None:
        os.kill(os.getpid(), stopped)
        raise SystemExit(128 + stopped)


@contextlib.contextmanager
def directory(prefix: str) -> Iterator[Path]:
    """A temporary directory for the block, and none left by earlier runs.

    `tempfile.TemporaryDirectory`, held by a lock while the block runs. The
    kernel drops the lock when the process ends, however it ends, so the
    next run can tell a directory in use from one left behind without
    trusting a process id, which is reused, and which means nothing to
    another container sharing the same ``/tmp``.

    >>> with directory(STATUS) as tmp:
    ...     tmp.name.startswith("jm-status-"), tmp.is_dir()
    (True, True)
    >>> tmp.exists()
    False
    """
    _sweep()
    tmp = tempfile.TemporaryDirectory(prefix=prefix)
    held: Optional[int] = None
    try:
        held = _lock(tmp.name)
        if held is not None:
            Path(tmp.name, _MARK).touch()
        yield Path(tmp.name)
    finally:
        try:
            tmp.cleanup()
        except Stopped:
            shutil.rmtree(tmp.name, ignore_errors=True)
            raise
        finally:
            if held is not None:
                os.close(held)


def _lock(path: str) -> Optional[int]:
    """An open descriptor holding the lock on the directory *path*, or
    ``None`` where it is held by another or cannot be locked at all."""
    if _fcntl is None:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _sweep() -> None:
    """Remove the directories killed runs left in the temporary directory.

    Each must carry one of our prefixes, be a real directory of this user's,
    hold the mark, and have a lock nobody holds. Anything else is left
    alone, including what a jm before this one left (it has no mark), and
    everything on Windows, which has no such lock. Nothing here can fail
    the command: a directory that cannot be removed stays.
    """
    if _fcntl is None:
        return
    try:
        found = [
            e.path
            for e in os.scandir(tempfile.gettempdir())
            if e.name.startswith((STATUS, APPLY))
        ]
    except OSError:
        return
    for path in found:
        try:
            info = os.lstat(path)
            marked = stat.S_ISREG(os.lstat(os.path.join(path, _MARK)).st_mode)
        except OSError:
            continue
        if not (
            marked
            and stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.getuid()
        ):
            continue
        held = _lock(path)
        if held is None:
            continue
        try:
            shutil.rmtree(path, ignore_errors=True)
        finally:
            os.close(held)


#: The errors that mean there is no room left, on the disk or in a quota.
_FULL = frozenset({errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)})


def _is_full(exc: BaseException) -> bool:
    """Whether *exc* is a write that found no room.

    `shutil.copytree` gathers what went wrong into one ``shutil.Error`` that
    keeps only the text of each error, so there it is read from the text.

    >>> _is_full(OSError(errno.ENOSPC, "x")), _is_full(OSError(2, "x"))
    (True, False)
    >>> _is_full(shutil.Error([("a", "b", str(OSError(errno.ENOSPC, "x")))]))
    True
    """
    if isinstance(exc, shutil.Error) and exc.args:
        said = str(exc.args[0])
        return any(f"[Errno {n}]" in said for n in _FULL)
    return isinstance(exc, OSError) and exc.errno in _FULL


def room(tmp: Path) -> None:
    """Raise the ``OSError`` of a full disk if nothing more fits in *tmp*.

    Asked after the replay, which runs formatters and reports some failures
    in words: one that could not write leaves a file as it was, and the
    comparison would call the difference drift.
    """
    probe = tmp / ".jm-room"
    probe.write_bytes(b"\0" * 65536)
    probe.unlink()


@contextlib.contextmanager
def or_full(command: str) -> Iterator[None]:
    """Run the block, answering a full disk with one sentence.

    >>> try:
    ...     with or_full("jm status"):
    ...         raise OSError(errno.ENOSPC, "No space left on device")
    ... except Refusal as exc:
    ...     print("nothing was compared" in str(exc))
    True
    """
    try:
        yield
    except OSError as exc:
        if not _is_full(exc):
            raise
        raise Refusal(
            f"{tempfile.gettempdir()} is full, so `{command}` could not"
            " finish its temporary copy of the project and nothing was"
            " compared. This is not drift: free some space there, or set"
            " TMPDIR to a directory that has more."
        ) from exc
