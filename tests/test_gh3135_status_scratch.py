"""gh-3135: the temporary copies `jm status` and `jm apply` work in.

`status` copied the whole project twice, a run that was stopped left both
copies in the temporary directory, and once that was full the next run
failed in a way that read as drift. Each part of the fix is held here:

* a large file jm never reads is empty in both copies, still counts as
  there, and every file jm renders is copied whole;
* ``SIGTERM`` during the replay leaves nothing behind, and the process
  still dies of ``SIGTERM``;
* the next run removes what ``SIGKILL`` left, and nothing that is in use,
  unmarked, or a link;
* a full disk is one ``error:`` line naming the directory, whichever step
  met it.

GATE: `jm status` leaves nothing in the temporary directory when stopped,
and calls a full disk a full disk.
"""

from __future__ import annotations

import errno
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from _jmrun import run_cli
from just_makeit import _scratch, _status

_BIG = b"0" * (_scratch._SMALL + 1)

posix = pytest.mark.skipif(
    os.name != "posix", reason="signals and the lock are POSIX's"
)


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    assert run_cli("new", "demo", cwd=tmp_path).returncode == 0
    root = tmp_path / "demo"
    r = run_cli("object", "fir", cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return root


@pytest.fixture
def temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty temporary directory, for this process and its children."""
    d = tmp_path / "temp"
    d.mkdir()
    monkeypatch.setenv("TMPDIR", str(d))
    monkeypatch.setattr(tempfile, "tempdir", str(d))
    return d


def test_a_large_file_jm_never_reads_is_copied_empty(proj, monkeypatch):
    (proj / "site").mkdir()
    (proj / "site" / "index.html").write_bytes(_BIG)
    (proj / "notes.md").write_bytes(_BIG)
    sizes: dict = {}
    real = _status._apply.run

    def look(scratch, *args, **kwargs):
        snap = scratch.parent.parent / "snapshot" / scratch.name
        for tree in (snap, scratch):
            for rel in ("site/index.html", "notes.md"):
                sizes.setdefault(rel, []).append((tree / rel).stat().st_size)
        return real(scratch, *args, **kwargs)

    monkeypatch.setattr(_status._apply, "run", look)
    r = run_cli("status", "--check", "--allow", "site/index.html", cwd=proj)
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    # The file is there, so an allow entry that names it matches something.
    assert "site/index.html" not in out, out
    assert sizes == {
        "site/index.html": [0, 0],
        "notes.md": [len(_BIG), len(_BIG)],
    }


def test_every_file_jm_renders_is_copied_whole(proj):
    """A name jm writes and `is_read` does not know would be compared with
    an empty file once an author's version of it grew large."""
    r = run_cli("module", "dsp", cwd=proj)
    assert r.returncode == 0, r.stdout + r.stderr
    rendered = [p for p in proj.rglob("*") if p.is_file()]
    assert len(rendered) > 20
    unknown = {p.name for p in rendered if not _scratch.is_read(p.name)}
    # Empty markers: there is nothing in them to read.
    assert unknown <= {"py.typed", ".gitkeep"}, unknown


_STOP_IN_REPLAY = """
import os, sys, time
from pathlib import Path
from just_makeit import _apply, _cli
def wait(*a, **k):
    Path(os.environ["READY"]).touch()
    time.sleep(120)
_apply.replay_project = wait
sys.argv = ["jm", *sys.argv[1:]]
_cli.main()
"""


def _stop(root: Path, ready: Path, verb: str, sig: int) -> int:
    """Run ``jm <verb>``, send *sig* mid-replay, return the exit status."""
    env = {**os.environ, "READY": str(ready)}
    p = subprocess.Popen(
        [sys.executable, "-c", _STOP_IN_REPLAY, verb], cwd=root, env=env
    )
    try:
        end = time.monotonic() + 60
        while not ready.exists():
            assert p.poll() is None and time.monotonic() < end
            time.sleep(0.02)
        p.send_signal(sig)
        return p.wait(60)
    finally:
        p.kill()
        p.wait()


@posix
@pytest.mark.parametrize("verb", ["status", "apply"])
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_a_stopped_command_leaves_nothing(proj, temp, tmp_path, verb, name):
    sig = getattr(signal, name)
    assert _stop(proj, tmp_path / "ready", verb, sig) == -sig
    assert list(temp.iterdir()) == []


@posix
def test_the_next_run_removes_what_a_killed_one_left(proj, temp, tmp_path):
    kill = signal.SIGKILL
    assert _stop(proj, tmp_path / "ready", "status", kill) == -kill
    left = {p.name.rsplit("-", 1)[0] + "-" for p in temp.iterdir()}
    assert left == {_scratch.STATUS, _scratch.APPLY}
    r = run_cli("status", "--check", cwd=proj)
    assert r.returncode == 0, r.stdout + r.stderr
    assert list(temp.iterdir()) == []


@posix
def test_the_sweep_takes_only_what_is_shown_to_be_left_over(temp, tmp_path):
    unmarked = temp / "jm-status-unmarked"
    unmarked.mkdir()
    other = temp / "someone-elses"
    other.mkdir()
    (other / _scratch._MARK).touch()
    target = tmp_path / "target"
    target.mkdir()
    (target / _scratch._MARK).touch()
    link = temp / "jm-status-link"
    link.symlink_to(target)
    left = temp / "jm-apply-left"
    left.mkdir()
    (left / _scratch._MARK).touch()
    with _scratch.directory(_scratch.STATUS) as in_use:
        # A second command starts while the first is running.
        with _scratch.directory(_scratch.APPLY):
            assert in_use.is_dir()
        assert not left.exists()
    assert set(temp.iterdir()) == {unmarked, other, link}
    assert (target / _scratch._MARK).exists()


def _no_room(*_args, **_kwargs):
    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


def _says_full(root: Path, temp: Path) -> None:
    r = run_cli("status", "--check", cwd=root)
    assert r.returncode == 1
    errors = r.stderr.strip().splitlines()
    assert len(errors) == 1, r.stderr
    assert errors[0].startswith(f"error: {temp} is full"), r.stderr
    assert "nothing was compared" in errors[0]
    assert "TMPDIR" in errors[0]
    assert "STALE" not in r.stdout and "MISSING" not in r.stdout, r.stdout
    assert list(temp.iterdir()) == []


def test_a_disk_full_while_copying(proj, temp, monkeypatch):
    """`copytree` gathers these into one ``shutil.Error`` of strings."""
    monkeypatch.setattr(shutil, "copy2", _no_room)
    _says_full(proj, temp)


def test_a_disk_full_while_replaying(proj, temp, monkeypatch):
    monkeypatch.setattr(_status._apply, "run", _no_room)
    _says_full(proj, temp)


@pytest.mark.parametrize("refuses", [False, True])
def test_a_disk_full_that_the_replay_did_not_raise(
    proj, temp, monkeypatch, refuses
):
    """A formatter that could not write says so in words, or not at all."""

    def replay(*_args, **_kwargs):
        monkeypatch.setattr(_scratch.Path, "write_bytes", _no_room)
        if refuses:
            raise SystemExit(1)

    monkeypatch.setattr(_status._apply, "run", replay)
    _says_full(proj, temp)
