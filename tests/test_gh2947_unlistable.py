"""gh-2947: a directory jm cannot read is not an empty one, and not always
a reason to stop.

``Path.glob`` answers ``[]`` for a directory that exists and cannot be read,
and ``os.walk`` skips it, on every supported Python. jm used both to answer
"what is in this directory" before it wrote there, moved out of it, or passed
a check. On a directory whose files it could not see, `jm object zed` then
wrote over the author's ``zed_core.c`` and exited 0, and a layout change moved
nothing and built a stub beside the author's kernel. Main raised
``PermissionError`` for the same directory and kept every file.

Stopping at every directory that cannot be read goes too far, though: a
``data/`` that is root's, or private, has nothing to do with most commands,
and a closed ``build/`` is disposable. The rule (`_links.verdict`, decided
once, each caller saying only why it reads):

1. **Refuse** when what is inside could change something jm is about to do
   or promise: it writes, creates, moves or deletes there, inside or above
   it; it must show something absent before it changes files; the command
   uses it, and it is a directory jm generates from (`_links.SOURCE_DIRS`)
   or the manifest names; `status` compares what jm owns there
   (`_links.JM_DIRS`); it is part of something asked or done to the whole
   project (`upgrade`, the references `remove` looks for).
2. **Skip**, silently, a top-level disposable directory and what is in it;
   a command that needs it is refused.
3. **Warn** once about any other, saying what was not checked, and go on.

GATES, each against every way a directory can be unreadable (`_unlistable`:
the real modes 000, 100, 200, 300, 400 and, as the control, 500; and the
listing error, the ``stat`` error and both injected -- as root the modes are
injected, never skipped):

1. The primitives answer each (place, reason) by its rule.
2. A file whose ``stat`` fails in a directory that lists is answered the
   same way.
3. `jm object` into a directory holding the author's files stops, names the
   directory, and leaves every byte of the project as it was; so does the
   `apply` of a layout change that must move files out of one.
4. The undo record may leave a directory out, because jm then changes
   nothing in it: the write hook refuses a write, delete, rename or move in
   or above it before it happens.
5. A refusal raised while a command is being put back, or anywhere in it,
   skips no cleanup and no rollback.
"""

from __future__ import annotations

import errno
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

import _unlistable
from _jmrun import run_cli
from just_makeit import _incpath as INC
from just_makeit import _links as LK
from just_makeit import _undo
from test_gh2427_nested_layout import _declare, _jm, _scaffold

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="mode bits and symlinks: not asked on Windows",
)


@pytest.fixture(params=_unlistable.BLINDING)
def blind(request, monkeypatch):
    """A directory that cannot be read, every way `_unlistable` makes one."""
    yield from _unlistable.blind_fixture(request.param, monkeypatch)


@pytest.fixture
def control(monkeypatch):
    """The readable control: mode 500 changes nothing."""
    yield from _unlistable.blind_fixture("500", monkeypatch)


_snapshot = _unlistable.snapshot

#: What each reason is answered with, at each place. ``(place, why) -> rule``.
#: The places: a top-level directory the project owns nothing in (``data``,
#: hidden or nested too), one jm writes in, a disposable one and a place
#: inside it, a disposable name that is not top-level, and one the manifest
#: names (``frag`` is its ``include``'s directory, ``vendor`` holds
#: ``extra_include_dirs``' ``vendor/inc`` and ``vendor/other`` does not).
_RULES = [
    ("data", LK.check("a check"), LK.WARN),
    (".cache", LK.check("a check"), LK.WARN),
    ("notebooks/private", LK.check("a check"), LK.WARN),
    ("third_party/vendored", LK.check("a check"), LK.WARN),
    ("data", LK.record("the record"), LK.WARN),
    ("vendor/other", LK.check("a check"), LK.WARN),
    ("sub/build", LK.check("a check"), LK.WARN),
    ("data", LK.writes("a move"), LK.REFUSE),
    ("data", LK.absent("an absence"), LK.REFUSE),
    ("data", LK.whole("a rewrite"), LK.REFUSE),
    ("data", LK.needs("a build"), LK.REFUSE),
    ("native/mine", LK.check("a check"), LK.REFUSE),
    # Left out where its files can still be found by name, refused where
    # one that is there would look like one that is not: `_want`.
    ("native/mine", LK.record("the record"), "by entry"),
    ("vendor/inc", LK.record("the record"), "by entry"),
    ("docs", LK.compare("a comparison"), LK.REFUSE),
    ("docs", LK.check("a check"), LK.WARN),
    ("docs", LK.record("the record"), LK.WARN),
    ("data", LK.compare("a comparison"), LK.WARN),
    ("build", LK.compare("a comparison"), LK.SKIP),
    ("frag", LK.check("a check"), LK.REFUSE),
    ("vendor/inc", LK.check("a check"), LK.REFUSE),
    ("vendor", LK.check("a check"), LK.REFUSE),
    ("build", LK.check("a check"), LK.SKIP),
    ("build", LK.record("the record"), LK.SKIP),
    ("build", LK.whole("a rewrite"), LK.SKIP),
    ("dist", LK.check("a check"), LK.SKIP),
    (".pytest_cache", LK.check("a check"), LK.SKIP),
    (".benchmarks", LK.check("a check"), LK.SKIP),
    ("build/deeper", LK.check("a check"), LK.SKIP),
    ("build", LK.needs("a build"), LK.REFUSE),
    ("build", LK.writes("a delete"), LK.REFUSE),
    ("data", LK.rollback("putting back"), LK.SKIP),
    ("native/mine", LK.rollback("putting back"), LK.SKIP),
]


def _project(tmp_path: Path) -> Path:
    """A project root with a manifest naming ``frag`` and ``vendor/inc``,
    and every place `_RULES` asks about."""
    (tmp_path / "just-makeit.toml").write_text(
        '[project]\nname = "p"\ninclude = ["frag/*.toml"]\n'
        'extra_include_dirs = ["vendor/inc"]\n',
        encoding="utf-8",
    )
    for place in {r[0] for r in _RULES}:
        (tmp_path / place).mkdir(parents=True, exist_ok=True)
        (tmp_path / place / "theirs.c").write_text("x\n", encoding="utf-8")
    return tmp_path


def _ids(rule):
    place, why, want = rule
    return f"{place}-{why.kind}-{want}"


# ── 1. The rule, decided once ────────────────────────────────────────────────


@pytest.mark.parametrize("rule", _RULES, ids=_ids)
def test_each_unreadable_place_is_answered_by_its_rule(rule, tmp_path, blind):
    place, why, want = rule
    if want == "by entry":
        want = LK.REFUSE if blind.enters else LK.WARN
    root = _project(tmp_path)
    blind(root / place)
    with LK.confined(root):
        try:
            seen = LK.rglob(root, "*.c", why=why)
        except LK.Unlistable as refused:
            assert want == LK.REFUSE
            assert refused.directory in (root / place, root / place / "x")
            assert "cannot be listed" in str(refused)
            return
        assert want in (LK.WARN, LK.SKIP), f"{place} was passed over"
        # The directory is left out whole, not half listed.
        assert not any(p.is_relative_to(root / place) for p in seen)
        said = {row["path"] for row in LK.unchecked()}
        if want == LK.WARN:
            assert said == {place}, said
            assert LK.unchecked()[0]["not_checked"] == [why.reason]
        else:
            assert said == set(), said


@pytest.mark.parametrize("rule", _RULES, ids=_ids)
def test_the_control_mode_changes_nothing(rule, tmp_path, control):
    place, why, _want = rule
    root = _project(tmp_path)
    control(root / place)
    with LK.confined(root):
        seen = LK.rglob(root, "*.c", why=why)
        assert root / place / "theirs.c" in seen
        assert LK.unchecked() == []


def test_a_directory_that_is_not_there_is_empty(tmp_path):
    (tmp_path / "file").write_bytes(b"")
    (tmp_path / "dangling").symlink_to("nowhere")
    why = LK.writes("a test")
    for gone in (
        tmp_path / "missing",
        tmp_path / "file",
        tmp_path / "dangling",
        tmp_path / "missing" / "deeper",
    ):
        assert LK.files(gone, "*", why=why) == []
        assert LK.rglob(gone, "*", why=why) == []
        assert list(LK.walk(gone, why=why)) == []
        assert not LK.is_dir(gone, why)


@pytest.mark.parametrize(
    "code",
    [
        errno.EACCES,
        errno.EIO,
        errno.EMFILE,
        getattr(errno, "ESTALE", errno.EIO),
    ],
    ids=lambda c: errno.errorcode[c],
)
def test_every_error_that_says_it_could_not_be_read_is_not_empty(
    tmp_path, code, monkeypatch
):
    """EIO, ESTALE and EMFILE are what a failing disk or a network mount
    give: a listing that hid them is how a command wrote over what it could
    not see."""
    d = tmp_path / "d"
    (d / "sub").mkdir(parents=True)
    (d / "x.c").write_bytes(b"")
    real = os.listdir

    def failing(arg=".", *a):
        if os.fspath(arg) == str(d):
            raise OSError(code, os.strerror(code), os.fspath(arg))
        return real(arg, *a)

    real_scandir = os.scandir

    def failing_scandir(arg="."):
        if os.fspath(arg) == str(d):
            raise OSError(code, os.strerror(code), os.fspath(arg))
        return real_scandir(arg)

    monkeypatch.setattr(os, "listdir", failing)
    monkeypatch.setattr(os, "scandir", failing_scandir)
    why = LK.writes("a test")
    with pytest.raises(LK.Unlistable) as refused:
        LK.files(d, "*.c", why=why)
    assert refused.value.directory == d
    assert refused.value.error.errno == code


# ── 2. A file whose stat fails in a directory that lists ────────────────────


@pytest.mark.parametrize(
    "place, rule",
    [
        ("data", LK.WARN),
        ("native/src/o", LK.REFUSE),
        ("build", LK.SKIP),
    ],
)
def test_a_file_whose_stat_fails_is_answered_by_its_directorys_rule(
    place, rule, tmp_path, monkeypatch
):
    root = tmp_path
    for name in ("good.c", "bad.c"):
        (root / place).mkdir(parents=True, exist_ok=True)
        (root / place / name).write_text("x\n", encoding="utf-8")
    gen = _unlistable.blind_fixture("500", monkeypatch)
    make = next(gen)
    make.file(root / place / "bad.c")
    why = LK.check("a check")
    with LK.confined(root):
        if rule == LK.REFUSE:
            with pytest.raises(LK.Unlistable) as refused:
                LK.files(root / place, "*.c", why=why)
            assert refused.value.directory == root / place / "bad.c"
            return
        found = LK.files(root / place, "*.c", why=why)
        assert [p.name for p in found] == ["good.c"]
        seen = {r["path"] for r in LK.unchecked()}
        assert seen == ({f"{place}/bad.c"} if rule == LK.WARN else set())
        # And through a walk, an exists, a stat and an lstat, each asked
        # alone: Python 3.14's `Path.exists` answers False for the error
        # and says nothing, which is the answer that must be named.
        bad = root / place / "bad.c"
        want = {f"{place}/bad.c"} if rule == LK.WARN else set()
        for ask in (
            lambda: LK.rglob(root, "*.c", why=why),
            lambda: LK.exists(bad, why),
            lambda: LK.is_file(bad, why),
            lambda: LK.stat(bad, why),
            lambda: LK.lstat(bad, why),
            lambda: LK.is_symlink(bad, why),
        ):
            LK._unchecked.clear()
            ask()
            assert {r["path"] for r in LK.unchecked()} == want
    make.lift()


# ── 3. The two commands that wrote over what they could not see ─────────────


def _refused_naming(r, directory: Path) -> str:
    out = r.stdout + r.stderr
    assert "Traceback" not in out, out[-2000:]
    errors = [x for x in r.stderr.splitlines() if x.startswith("error:")]
    assert r.returncode == 1 and len(errors) == 1, out
    assert f"{directory} cannot be listed" in errors[0], errors[0]
    return errors[0]


@pytest.mark.parametrize("how", ["300", "000", "list", "io"])
def test_an_object_is_not_written_over_files_jm_could_not_list(
    tmp_path, monkeypatch, how
):
    """The reviewer's trigger: four files of the author's in the directory
    the new component would take, which cannot be listed."""
    (blind,) = (next(_unlistable.blind_fixture(how, monkeypatch)),)
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    zed = root / "native" / "src" / "zed"
    zed.mkdir(parents=True)
    for name in ("zed_core.c", "zed_ext.c", "CMakeLists.txt", "mine.c"):
        (zed / name).write_text("/* AUTHOR'S */\n", encoding="utf-8")
    before = _snapshot(root)
    blind(zed)

    r = run_cli("object", "zed", cwd=root)

    _refused_naming(r, zed)
    blind.lift()
    assert _snapshot(root) == before


@pytest.mark.parametrize("how", ["300", "000", "list", "io"])
def test_a_layout_move_does_not_leave_the_authors_kernel_behind(
    tmp_path, monkeypatch, how
):
    """`apply` moves a component's C when the layout changes. The directory
    it moves from cannot be listed: it stops, rather than build a stub in
    the new place and leave the author's kernel in the old."""
    blind = next(_unlistable.blind_fixture(how, monkeypatch))
    root = _scaffold(tmp_path, "")
    old = INC.src_path(root, "fir")
    (old / "fir_helper.c").write_text("/* AUTHOR'S */\n", encoding="utf-8")
    _declare(root, "nested")
    before = _snapshot(root)
    blind(old)

    r = run_cli("apply", cwd=root)

    _refused_naming(r, old)
    blind.lift()
    assert _snapshot(root) == before
    assert (old / "fir_helper.c").read_text(encoding="utf-8") == (
        "/* AUTHOR'S */\n"
    )


# ── 4. The undo record, and the write hook that makes leaving a directory
#      out of it safe ────────────────────────────────────────────────────────


def _recorded_with(root: Path, blind_dir: Path, make):
    """The undo record of *root* taken with *blind_dir* unreadable."""
    make(blind_dir)
    with LK.confined(root):
        undo = _undo.Undo(root)
    return undo


def _writes(root: Path, inside: Path) -> "list":
    """Every kind of change to *inside* (a directory the record left out)
    or above it, as callables."""
    new = inside / "new.txt"
    return [
        ("open for write", lambda: new.write_text("x", encoding="utf-8")),
        ("open for append", lambda: open(new, "a", encoding="utf-8").close()),
        ("mkdir", lambda: (inside / "sub").mkdir()),
        ("remove", lambda: (inside / "theirs.c").unlink()),
        ("rename away", lambda: (inside / "theirs.c").rename(root / "gone")),
        ("rename in", lambda: (root / "stray").rename(inside / "stray")),
        ("symlink", lambda: (inside / "ln").symlink_to("theirs.c")),
        ("rmtree of it", lambda: shutil.rmtree(inside)),
        ("rmtree above it", lambda: shutil.rmtree(inside.parent)),
        ("rename it", lambda: inside.rename(root / "moved")),
        ("rename above it", lambda: inside.parent.rename(root / "moved")),
        ("chmod", lambda: (inside / "theirs.c").chmod(0o600)),
        ("truncate", lambda: os.truncate(inside / "theirs.c", 0)),
        ("utime", lambda: os.utime(inside / "theirs.c")),
    ]


@pytest.mark.parametrize("how", _unlistable.BLINDING)
def test_nothing_is_changed_in_a_directory_the_record_left_out(
    how, tmp_path, monkeypatch
):
    """The record skips it; so jm may change nothing in it, or above it. The
    refusal comes BEFORE the change, mode 0o300 included (writable, not
    listable)."""
    make = next(_unlistable.blind_fixture(how, monkeypatch))
    root = tmp_path
    inside = root / "a" / "data"
    inside.mkdir(parents=True)
    (inside / "theirs.c").write_text("theirs\n", encoding="utf-8")
    (root / "stray").write_text("s\n", encoding="utf-8")
    _recorded_with(root, inside, make)
    with LK.confined(root):
        # What the record could not read is now left out of it.
        LK.rglob(root, "*", why=LK.record("the record"))
        for what, change in _writes(root, inside):
            with pytest.raises(LK.UnrecordedWrite) as refused:
                change()
            assert "could not read" in str(refused.value), what
    make.lift()
    assert (inside / "theirs.c").read_text(encoding="utf-8") == "theirs\n"
    assert sorted(p.name for p in inside.iterdir()) == ["theirs.c"]
    assert (root / "stray").is_file() and not (root / "moved").exists()


def test_a_file_the_record_could_not_read_does_not_stop_a_rollback(
    tmp_path, monkeypatch
):
    """It was there, so it is not one the command created: deleting it was
    refused by the write hook, which left everything else not put back."""
    make = next(_unlistable.blind_fixture("500", monkeypatch))
    (tmp_path / "data").mkdir()
    secret = tmp_path / "data" / "secret"
    secret.write_text("theirs\n", encoding="utf-8")
    (tmp_path / "kept.c").write_text("kept\n", encoding="utf-8")
    real = Path.read_bytes

    def read_bytes(self):
        if self == secret:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real(self)

    for how in ("read", "stat"):
        if how == "stat":
            monkeypatch.undo()
            make = next(_unlistable.blind_fixture("500", monkeypatch))
            make.file(secret)
        else:
            monkeypatch.setattr(Path, "read_bytes", read_bytes)
        with pytest.raises(RuntimeError), LK.confined(tmp_path):
            with _undo.guard(tmp_path):
                (tmp_path / "kept.c").write_text("jm\n", encoding="utf-8")
                (tmp_path / "new.c").write_text("jm\n", encoding="utf-8")
                raise RuntimeError
        assert (tmp_path / "kept.c").read_text(encoding="utf-8") == "kept\n"
        assert not (tmp_path / "new.c").exists(), how
        make.lift()
        assert secret.is_file()


def test_a_directory_the_record_read_is_written_as_before(tmp_path):
    (tmp_path / "data").mkdir()
    with LK.confined(tmp_path):
        LK.rglob(tmp_path, "*", why=LK.record("the record"))
        (tmp_path / "data" / "new.txt").write_text("x", encoding="utf-8")
        (tmp_path / "other").mkdir()
        shutil.rmtree(tmp_path / "other")


def test_a_directory_jm_creates_is_written(tmp_path, monkeypatch):
    """Not one the record left out: it did not exist, so it is not in the
    record's blind spots, and `_undo` knows it as the command's own."""
    make = next(_unlistable.blind_fixture("300", monkeypatch))
    (tmp_path / "data").mkdir()
    make(tmp_path / "data")
    with LK.confined(tmp_path):
        undo = _undo.Undo(tmp_path)
        (tmp_path / "made").mkdir()
        (tmp_path / "made" / "x.txt").write_text("x", encoding="utf-8")
        undo.rollback()
    assert not (tmp_path / "made").exists()
    make.lift()


def test_the_hook_does_not_ask_outside_a_command(tmp_path, monkeypatch):
    make = next(_unlistable.blind_fixture("300", monkeypatch))
    (tmp_path / "data").mkdir()
    with LK.confined(tmp_path):
        _undo.Undo(tmp_path)
    make(tmp_path / "data")
    # Left the command: nothing is held out of anything.
    LK._unrecorded.clear()
    (tmp_path / "data" / "x.txt").write_text("x", encoding="utf-8")
    make.lift()


# ── 5. A BaseException skips no cleanup ─────────────────────────────────────


def test_a_refusal_raised_in_a_command_still_puts_the_tree_back(tmp_path):
    (tmp_path / "kept.c").write_text("kept\n", encoding="utf-8")
    with pytest.raises(LK.Unlistable):
        with LK.confined(tmp_path), _undo.guard(tmp_path):
            (tmp_path / "kept.c").write_text("changed\n", encoding="utf-8")
            (tmp_path / "new.c").write_text("new\n", encoding="utf-8")
            raise LK.Unlistable(tmp_path / "x", OSError(errno.EIO, "io"))
    assert (tmp_path / "kept.c").read_text(encoding="utf-8") == "kept\n"
    assert not (tmp_path / "new.c").exists()
    assert LK.project() is None and _undo._active is None


def test_a_refusal_raised_while_putting_back_does_not_replace_the_error(
    tmp_path, monkeypatch, capsys
):
    """The rollback meets one (here from its own listing): the command's own
    error is still what leaves, the line says what was left, and the state
    the guard owns is back."""
    (tmp_path / "kept.c").write_text("kept\n", encoding="utf-8")
    calls = {"n": 0}
    real = LK.walk

    def walk(top, *, why, **k):
        if why.kind == LK.ROLLBACK:
            calls["n"] += 1
            raise LK.Unlistable(top, OSError(errno.EIO, "io"))
        return real(top, why=why, **k)

    monkeypatch.setattr(LK, "walk", walk)
    with pytest.raises(RuntimeError, match="the command's own"):
        with LK.confined(tmp_path), _undo.guard(tmp_path):
            (tmp_path / "kept.c").write_text("changed\n", encoding="utf-8")
            raise RuntimeError("the command's own")
    assert calls["n"] == 1
    out = capsys.readouterr().out
    assert "could not put back" in out and "it is left behind" in out
    assert LK.project() is None and _undo._active is None


def test_the_refusal_is_said_before_what_was_put_back(tmp_path, monkeypatch):
    """On a terminal the two streams are one: the reason comes first."""
    from just_makeit import _cli

    (tmp_path / "just-makeit.toml").write_text("", encoding="utf-8")
    (tmp_path / "kept.c").write_text("kept\n", encoding="utf-8")
    order = []

    def command():
        (tmp_path / "kept.c").write_text("jm\n", encoding="utf-8")
        raise LK.Unlistable(tmp_path / "data", OSError(errno.EIO, "io"))

    def noted(what, real):
        def call(*a):
            order.append(what)
            return real(*a)

        return call

    monkeypatch.setattr(_cli, "_main", command)
    monkeypatch.setattr(_cli, "_stop", noted("said", _cli._stop))
    rollback = noted("put back", _undo.Undo.rollback)
    monkeypatch.setattr(_undo.Undo, "rollback", rollback)

    r = run_cli("apply", cwd=tmp_path)

    assert r.returncode == 1 and r.stderr.startswith("error:"), r.stderr
    assert "put back the 1 file" in r.stdout and order == ["said", "put back"]
    assert (tmp_path / "kept.c").read_text(encoding="utf-8") == "kept\n"


def test_an_outer_guard_still_rolls_back_after_an_inner_one_refuses(tmp_path):
    (tmp_path / "kept.c").write_text("kept\n", encoding="utf-8")
    with pytest.raises(LK.Unlistable):
        with LK.confined(tmp_path), _undo.guard(tmp_path):
            (tmp_path / "kept.c").write_text("outer\n", encoding="utf-8")
            with _undo.guard(tmp_path):
                raise LK.Unlistable(tmp_path, OSError(errno.EIO, "io"))
    assert (tmp_path / "kept.c").read_text(encoding="utf-8") == "kept\n"


@pytest.mark.parametrize("how", ["300", "list"])
def test_a_refused_command_leaves_no_temporary_file_behind(
    how, tmp_path, monkeypatch
):
    """`status` copies the project into a scratch tree before it reads; the
    refusal that stops it passes through the ``with`` that removes it."""
    make = next(_unlistable.blind_fixture(how, monkeypatch))
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    make(root / "native")

    r = run_cli("status", cwd=root)

    _refused_naming(r, root / "native")
    make.lift()
    assert list(scratch.iterdir()) == []


# ── The entry points print it as one line ───────────────────────────────────


def test_the_console_scripts_print_one_error_line(
    tmp_path, monkeypatch, capsys
):
    from just_makeit import _scripts

    make = next(_unlistable.blind_fixture("000", monkeypatch))
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    make(root / "native")
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys, "argv", ["jm-run-tests"])
    with pytest.raises(SystemExit) as stopped:
        _scripts.run_tests()
    err = capsys.readouterr().err
    assert stopped.value.code == 1
    assert [x for x in err.splitlines() if x.startswith("error:")] == [
        err.strip()
    ] and "cannot be listed" in err
    make.lift()
