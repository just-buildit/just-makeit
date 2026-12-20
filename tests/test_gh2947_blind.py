"""gh-2947: every command, over a directory it cannot read.

`test_gh2947_unlistable` holds the rule on the primitives and
`test_gh2947_callers` on each listing. Here every command `_cli.COMMANDS`
classifies MUTATING or READ_ONLY -- over the gh-2057 case table, as
`test_gh2947_symlinks` runs it -- meets a project with one directory it
cannot read, the way `_unlistable` makes one (the real modes 000, 100, 200,
300, 400, with 500 as the readable control, and the listing error, the
``stat`` error and both injected: as root the modes are injected, never
skipped), or one file in it whose ``stat`` fails, at each kind of place
(`_PLACES`), a directory or a link to one.

What is asked is derived, from what the command does where it can read
everything (`_must`): a command that changes something in the directory, or
asks about the whole project, STOPS; one that cannot be touched by what is
in it GOES ON, says once what it did not look at, and gives the exit code,
the output and every byte it gives without the directory. Whatever stops
does so on one ``error:`` line naming the directory, with every byte of the
project as it was. Never a traceback.

With ``JM_VERB_GATE_FULL=1`` (`test_gh2057`'s switch) every command meets
every place with every way, its cases taking turns.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

import _unlistable
from _jmrun import run_cli
from just_makeit import _cli
from just_makeit import _config as C
from just_makeit import _links as LK
from test_gh2947_symlinks import (
    FULL,
    _MUTATING,
    _READ_ONLY,
    _argv,
    _pairs,
    copy_of_shape,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="mode bits and symlinks: not asked on Windows",
)

#: ``place -> what it is``. ``theirs``: the project owns nothing in it.
#: ``disposable``: regenerated. ``scaffold``: jm writes there, and generates
#: nothing from it. ``source``: jm generates from it, or the manifest names
#: it. ``@component`` is a component's own directory.
_PLACES = {
    "data": "theirs",
    ".cache": "theirs",
    "notebooks/private": "theirs",
    "third_party/vendored": "theirs",
    **{d: "disposable" for d in LK.DISPOSABLE},
    **{d: "scaffold" for d in sorted(LK.JM_DIRS - LK.SOURCE_DIRS)},
    **{d: "source" for d in sorted(LK.SOURCE_DIRS)},
    "native/mine": "source",
    "vendor/inc": "source",
    "@component": "source",
}

#: The commands that rewrite, or ask about, the whole project, so stop at
#: any directory they would have read (rule 1). Said here, not derived: a
#: command added to it needs the reason.
_WHOLE = {
    "upgrade": "respells the C of every file of the project",
    "remove": "must find what still names a file it deletes",
}

#: The default sweep: each command meets each of these once. The rest is the
#: full sweep. ``+link``: the place is a link to a directory held elsewhere.
_DEFAULT = [
    *[f"data@{how}" for how in _unlistable.MODES],
    "data@file",
    "data+link@000",
    ".cache@000",
    "notebooks/private@300",
    "third_party/vendored@io",
    "build@000",
    "build@stat",
    "build+link@000",
    "dist@list",
    ".pytest_cache@300",
    ".benchmarks@100",
    "docs@300",
    "docs@000",
    "cmake@300",
    ".github@list",
    ".github@000",
    ".devcontainer@100",
    "benchmarks@400",
    "native@300",
    "src@000",
    "objects@300",
    "modules@300",
    "native/mine@000",
    "native/mine@300",
    "native/mine@file",
    "native/mine+link@300",
    "vendor/inc@300",
    "vendor/inc@000",
    "@component@300",
    "@component@io",
]
_EVERY = [
    *_DEFAULT,
    *(
        kind
        for place in _PLACES
        for how in _unlistable.MODES
        if (kind := f"{place}@{how}") not in _DEFAULT
    ),
]
_KINDS = tuple(_EVERY if FULL else _DEFAULT)

# Cases take turns even under FULL: what FULL adds is every place with
# every way for each command, not every shape of project with each of them
# (11,541 tests, 5,644 worker-seconds on the verb_gate_full leg's shard).
_SWEEP = list(_pairs([*_MUTATING, *_READ_ONLY], _KINDS, full=False))


def test_every_command_meets_every_place_and_way():
    swept = {(p.values[0], p.values[3]) for p in _SWEEP}
    verbs = {*_MUTATING, *_READ_ONLY}
    assert swept == {(v, k) for v in verbs for k in _KINDS}
    assert set(_WHOLE) <= verbs
    met = [k.rpartition("@") for k in _KINDS]
    assert {how for _p, _, how in met} == {*_unlistable.MODES, "file"}
    assert {p.partition("+")[0] for p, _, _h in met} == set(_PLACES)


@pytest.fixture
def project(tmp_path_factory, tmp_path):
    return lambda sname, at: copy_of_shape(
        tmp_path_factory, tmp_path, sname, at
    )


def _plant(root: Path, place: str) -> None:
    (root / place).mkdir(parents=True, exist_ok=True)
    (root / place / "theirs.txt").write_text("theirs\n", encoding="utf-8")
    # A directory too: deleting a copy of one from a read-only parent takes
    # the standard library another way than deleting a file does.
    (root / place / "inner").mkdir(exist_ok=True)
    (root / place / "inner/theirs.txt").write_text("in\n", encoding="utf-8")


def _tree(root: Path, leave: str = "") -> "dict[str, bytes]":
    """Every file and directory under *root* with its bytes, no link
    followed, but for what is under *leave*."""
    out = {}
    for base, dirs, names in os.walk(root):
        for name in [*dirs, *names]:
            p = Path(base) / name
            rel = p.relative_to(root).as_posix()
            if leave and (
                rel == leave
                or rel.startswith(leave + "/")
                # The directories that hold only it (``notebooks``).
                or leave.startswith(rel + "/")
            ):
                continue
            if p.is_symlink():
                out[rel] = os.readlink(p).encode()
            elif p.is_file():
                out[rel] = p.read_bytes()
            else:
                out[rel] = b"<dir>"
    return out


def _inside(root: Path, place: str) -> "dict[str, bytes]":
    """Only what is under *place*."""
    return {
        k: v
        for k, v in _tree(root).items()
        if k == place or k.startswith(place + "/")
    }


def _stamps(root: Path, place: str) -> "dict[str, tuple]":
    """`_inside`, with when each file was last written: `apply` writes what
    it owns again with the same bytes, and that is writing there."""
    return {
        k: (v, (root / k).lstat().st_mtime_ns if v != b"<dir>" else 0)
        for k, v in _inside(root, place).items()
    }


def _said(text: str, root: Path) -> str:
    """*text* with the project's path (and any scratch path) made one name,
    so two copies of a project read alike."""
    text = text.replace(str(root), "<root>").replace(
        str(root.resolve()), "<root>"
    )
    return re.sub(r"jm-[a-z]+-\w+", "jm-tmp", text)


def _warnings(r) -> "list[str]":
    return [x for x in r.stderr.splitlines() if "cannot be read" in x]


def _named_dir(root: Path, place: str) -> str:
    """*place*, or the directory ``@component`` stands for in *root*: the
    first component's, or where the first one would go."""
    if place != "@component":
        return place
    cores = sorted((root / "native/src").glob("*/*_core.c"))
    if not cores:
        return "native/src"
    return cores[0].parent.relative_to(root).as_posix()


def _name_vendor(root: Path) -> None:
    """Have the manifest name ``vendor/inc``."""
    path = root / C.FILENAME
    text = path.read_text(encoding="utf-8")
    line = 'extra_include_dirs = ["vendor/inc"]\n'
    path.write_text(
        text.replace("[project]\n", "[project]\n" + line, 1), encoding="utf-8"
    )


#: The words of a refusal: a listing's, a probe's, the write hook's.
_REFUSAL = ("cannot be listed", "cannot be reached", "which jm could not read")

#: Ways that leave a file findable by its name.
_ENTERED = {
    h for h, (_m, _l, enters, _e) in _unlistable.HOWS.items() if not enters
}


def _must(verb: str, what: str, how: str, wrote: bool) -> "str | None":
    """Whether *verb* must ``stop`` at, or ``go`` on past, a directory that
    is *what*, unreadable *how*; *wrote*: run where it can read everything,
    it changes something there. None where either may be right, because only
    the command knows whether it reads the directory."""
    if what == "disposable":
        return "go"
    if wrote:
        return "stop"
    if verb in _WHOLE:
        return None
    if what == "theirs":
        return "go"
    if verb == "status":
        return "stop"  # it compares everything jm owns
    if what == "source":
        # One it may generate from and cannot even enter.
        stops = verb in _MUTATING and how not in _ENTERED
        return "stop" if stops else None
    return "go" if how in _ENTERED else None


@pytest.mark.parametrize("verb, cname, sname, kind", _SWEEP)
def test_a_command_meets_a_directory_it_cannot_read(
    project, tmp_path, monkeypatch, verb, cname, sname, kind
):
    spot, _, how = kind.rpartition("@")
    spot, _, linked = spot.partition("+")
    plain = project(sname, "plain")
    root = project(sname, "blind")
    place, what = _named_dir(root, spot), _PLACES[spot]
    make = next(
        _unlistable.blind_fixture("500" if how == "file" else how, monkeypatch)
    )
    if spot == "vendor/inc":
        _name_vendor(plain)
        _name_vendor(root)
    argv = _argv(verb, cname, sname, root)
    if how == "500":
        # The control is the same project with the directory readable.
        _plant(plain, place)
    was = _stamps(plain, place)
    control = run_cli(*_argv(verb, cname, sname, plain), cwd=plain)
    wrote = _stamps(plain, place) != was
    blinded = root / place
    if linked:
        blinded = tmp_path / "held"
        blinded.mkdir()
        blinded.joinpath("theirs.txt").write_text("theirs\n", encoding="utf-8")
        (root / place).parent.mkdir(parents=True, exist_ok=True)
        (root / place).symlink_to(blinded, target_is_directory=True)
    else:
        _plant(root, place)
    before = _tree(root)
    if how == "file":
        make.file(blinded / "theirs.txt")
    else:
        make(blinded)

    r = run_cli(*argv, cwd=root)

    make.lift()
    out = (r.stdout + r.stderr)[-3000:]
    assert "Traceback" not in r.stderr, out
    errors = [x for x in r.stderr.splitlines() if x.startswith("error:")]
    stopped = (
        r.returncode == 1
        and bool(errors)
        and place in errors[0]
        and any(words in errors[0] for words in _REFUSAL)
    )
    must = _must(verb, what, how, wrote)
    if how == "500":
        # Readable, not writable: only what is written there can stop.
        must = None if wrote else "go"
    if control.returncode != 0:
        must = None if must == "stop" else must  # fails, here or there
    assert must != "stop" or stopped, out
    assert must != "go" or not stopped, out
    if linked:
        assert [p.name for p in blinded.iterdir()] == ["theirs.txt"]
    if stopped:
        # One line naming it, nothing changed, and not warned about too.
        assert len(errors) == 1, out
        assert not any(f"/{place} cannot be read" in x for x in _warnings(r))
        assert _tree(root) == before, out
        return
    # Anything else goes on, and does what it does without the directory.
    assert r.returncode == control.returncode, out
    assert _said(r.stdout, root) == _said(control.stdout, plain), out
    if how == "500":
        assert _warnings(r) == [], out
        assert _tree(root) == _tree(plain), out
        return
    assert _tree(root, leave=place) == _tree(plain, leave=place), out
    said = _warnings(r)
    if what == "disposable":
        assert said == [], out
    elif verb in _MUTATING or verb == "status":
        assert len(said) == 1 and place in said[0], out
    else:
        assert len(said) <= 1 and all(place in x for x in said), out
    # Whatever it was told, the unreadable directory itself is as it was.
    assert {
        k: v
        for k, v in before.items()
        if k == place or k.startswith(place + "/")
    } == _inside(root, place), out


@pytest.mark.parametrize("how", _unlistable.BLINDING)
def test_status_leaves_the_directory_out_and_says_so(
    project, monkeypatch, how
):
    """`status` copies the project to compare it: the directory is not in
    the copy, never reported as checked, listed in the JSON, the warning
    does not change `--check`'s exit code, and the report is the one it
    gives without the directory."""
    make = next(_unlistable.blind_fixture(how, monkeypatch))
    plain = project("module", "plain")
    root = project("module", "blind")
    _plant(root, "data")
    make(root / "data")

    r = run_cli("status", "--json", cwd=root)
    c = run_cli("status", "--json", cwd=plain)
    check = run_cli("status", "--check", cwd=root)
    check_plain = run_cli("status", "--check", cwd=plain)
    make.lift()

    import json

    got, want = json.loads(r.stdout), json.loads(c.stdout)
    assert [e["path"] for e in got["unchecked"]] == ["data"], r.stdout
    assert got["unchecked"][0]["not_checked"], got
    got.pop("unchecked")
    assert want.pop("unchecked") == []
    assert got == want
    assert check.returncode == check_plain.returncode
    assert len(_warnings(check)) == 1 and "data" in _warnings(check)[0]
    assert "data" not in check.stdout


@pytest.mark.parametrize("how", ["000", "400", "io"])
@pytest.mark.parametrize("place", ["native", "native/src"])
@pytest.mark.parametrize(
    "argv", [("script",), ("manifest", "--json"), ("dry-run",)]
)
def test_the_answer_does_not_depend_on_the_python(
    project, monkeypatch, argv, place, how
):
    """From Python 3.14 ``Path.is_dir``, ``is_file`` and ``exists`` answer
    False for EVERY ``OSError``, so a raw one read a ``native/`` that cannot
    be entered as no ``native/`` ("native/src/ not found", exit 0) where
    3.13 stopped. They are made to answer so here, on any Python."""

    def hiding(real):
        def ask(self, *a, **k):
            try:
                return real(self, *a, **k)
            except OSError:
                return False

        return ask

    for name in ("is_dir", "is_file", "exists"):
        monkeypatch.setattr(Path, name, hiding(getattr(Path, name)))
    make = next(_unlistable.blind_fixture(how, monkeypatch))
    root = project("module", "blind")
    make(root / place)

    r = run_cli(*argv, cwd=root)

    make.lift()
    errors = [x for x in r.stderr.splitlines() if x.startswith("error:")]
    assert r.returncode == 1 and len(errors) == 1, r.stdout + r.stderr
    assert f"/{place}" in errors[0]


#: Each command the sweep leaves out, because it starts other programs or
#: makes its project elsewhere, and what it is run as.
_OTHERS = {
    "build": ("build",),
    "test": ("test",),
    "bench": ("bench",),
    "install-deps": ("install-deps",),
    "new": ("new", "other"),
    "example": ("example", "fir_filter"),
}


def test_every_command_is_met():
    """The sweep and `_OTHERS` are `_cli.COMMANDS`, with nothing left."""
    assert {*_MUTATING, *_READ_ONLY, *_OTHERS} == set(_cli.COMMANDS)


@pytest.mark.parametrize("how", ["000", "300", "io"])
@pytest.mark.parametrize(
    "place", ["data", "docs", "dist", "build", "native", "native/mine"]
)
@pytest.mark.parametrize("verb", sorted(_OTHERS))
def test_a_command_that_starts_programs_meets_one_too(
    project, monkeypatch, verb, place, how
):
    """A build, a test run or a benchmark needs its output directories: it
    stops before it starts anything. Any other closed directory does not
    stop it: `test` runs with ``dist/`` closed, and what the tools read is
    theirs to report."""
    import subprocess

    started = []

    def start(cmd, *a, **k):
        started.append(cmd)
        raise RuntimeError("a program was started")

    make = next(_unlistable.blind_fixture(how, monkeypatch))
    root = project("module", "blind")
    _plant(root, place)
    before = _tree(root)
    make(root / place)
    monkeypatch.setattr(subprocess, "run", start)
    monkeypatch.setattr(os, "execlp", lambda *a: start(a))

    r = run_cli(*_OTHERS[verb], cwd=root)

    make.lift()
    out = r.stdout + r.stderr
    errors = [x for x in r.stderr.splitlines() if x.startswith("error:")]
    toolchain = verb in ("build", "test", "bench")
    uses = {"build": ("build", "dist")}.get(verb, ("build",))
    needed = place in uses and how not in _ENTERED
    # jm's own reading, not the tools': every command looks for an unwired
    # `*_extra.c` when it loads the manifest, and `bench` reads each build
    # file for the benchmarks it declares.
    needed |= place == "native" and how not in _ENTERED
    needed |= verb == "bench" and place.startswith("native")
    if toolchain and needed:
        assert started == [] and r.returncode == 1, out
        assert len(errors) == 1 and f"/{place}" in errors[0], out
        assert any(words in errors[0] for words in _REFUSAL), out
        assert _tree(root) == before
        return
    assert errors == [], out
    assert started or (verb == "new" and r.returncode == 0), out


@pytest.mark.parametrize("how", ["000", "300", "io"])
def test_new_does_not_write_into_a_directory_it_cannot_see_into(
    tmp_path, monkeypatch, how
):
    make = next(_unlistable.blind_fixture(how, monkeypatch))
    _plant(tmp_path, "p")
    make(tmp_path / "p")

    r = run_cli("new", "p", cwd=tmp_path)

    make.lift()
    errors = [x for x in r.stderr.splitlines() if x.startswith("error:")]
    assert r.returncode == 1 and len(errors) == 1, r.stdout + r.stderr
    assert "Traceback" not in r.stderr and str(tmp_path / "p") in errors[0]
    assert {x.name for x in (tmp_path / "p").iterdir()} == {
        "inner",
        "theirs.txt",
    }


@pytest.mark.parametrize("how", _unlistable.MODES)
def test_build_tools_are_refused_for_a_directory_they_write_in(
    tmp_path, monkeypatch, how
):
    """A build or a test run writes in `build/`: one that cannot be entered
    is refused with one clear line. One that can be, listed or not, is the
    tool's, and so is a disposable directory this run does not use."""
    make = next(_unlistable.blind_fixture(how, monkeypatch))
    (tmp_path / "just-makeit.toml").write_text(
        '[project]\nname = "p"\n', encoding="utf-8"
    )
    (tmp_path / "build").mkdir()
    make(tmp_path / "build")
    with LK.confined(tmp_path):
        LK.ready_toolchain(tmp_path, uses=("dist",))
        if how in _ENTERED:
            LK.ready_toolchain(tmp_path, uses=("build",))
        else:
            with pytest.raises(LK.Unlistable) as refused:
                LK.ready_toolchain(tmp_path, uses=("build",))
            assert refused.value.directory == tmp_path / "build"
    make.lift()


def test_a_file_that_cannot_be_read_is_left_out_of_a_check(
    tmp_path, monkeypatch
):
    """A file of the author's in a directory that lists, mode 000: a check
    does not read it and says so. As root the mode does not stop the read,
    so the same answer is injected, never skipped."""
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "a.c").write_text("x\n", encoding="utf-8")
    (tmp_path / "data" / "b.c").write_text("y\n", encoding="utf-8")
    (tmp_path / "data" / "b.c").chmod(0o000)
    real = os.access

    def access(path, mode, *a, **k):
        if os.fspath(path).endswith("b.c"):
            return False
        return real(path, mode, *a, **k)

    monkeypatch.setattr(os, "access", access)
    try:
        with LK.confined(tmp_path):
            found = LK.rglob(tmp_path, "*.c", why=LK.check("a check"))
            assert [p.name for p in found] == ["a.c"]
            assert [r["path"] for r in LK.unchecked()] == ["data/b.c"]
            # What only a delete or a move touches is not asked to be
            # readable: that was never a reason to stop.
            moved = LK.rglob(tmp_path, "*.c", why=LK.writes("a move"))
            assert sorted(p.name for p in moved) == ["a.c", "b.c"]
    finally:
        (tmp_path / "data" / "b.c").chmod(0o644)


@pytest.mark.parametrize("how", _unlistable.BLINDING)
@pytest.mark.parametrize(
    "place, stops",
    [("data", True), (".cache", False), ("build", False)],
)
def test_an_upgrade_stops_at_a_directory_it_cannot_read(
    tmp_path, monkeypatch, how, place, stops
):
    """Rule 1, the whole-project rewrite: `upgrade` respells every file of
    the project, so missing one would leave it half changed. It stops before
    it writes, naming the directory -- unless the directory is one it never
    reads (a dot-directory, a build tree), which is not entered, so is not
    asked."""
    make = next(_unlistable.blind_fixture(how, monkeypatch))
    assert run_cli("new", "p", cwd=tmp_path).returncode == 0
    root = tmp_path / "p"
    assert run_cli("object", "eng", cwd=root).returncode == 0
    # One schema behind: there is something to rewrite.
    manifest = root / "just-makeit.toml"
    text = manifest.read_text(encoding="utf-8")
    behind = f'schema = "{C.CURRENT_SCHEMA - 1}"'
    assert f'schema = "{C.CURRENT_SCHEMA}"' in text
    manifest.write_text(
        text.replace(f'schema = "{C.CURRENT_SCHEMA}"', behind),
        encoding="utf-8",
    )
    _plant(root, place)
    before = _tree(root)
    make(root / place)

    r = run_cli("upgrade", cwd=root)

    make.lift()
    assert "Traceback" not in r.stderr
    if not stops:
        assert r.returncode == 0, r.stderr[-2000:]
        assert "project is now at schema" in r.stdout
        return
    errors = [x for x in r.stderr.splitlines() if x.startswith("error:")]
    assert r.returncode == 1 and len(errors) == 1, r.stderr[-2000:]
    assert str(root / place) in errors[0], errors[0]
    assert _tree(root) == before


def test_a_path_the_command_names_is_one_line_not_a_traceback(
    tmp_path, monkeypatch
):
    """The net under the rule: an error that says a path could not be
    reached, from a probe that no listing answers for, ends the command in
    one line (`_links.explain`), with the tree put back."""
    from just_makeit import _cli

    err = PermissionError(13, "Permission denied", str(tmp_path / "x" / "y"))
    assert "cannot be reached" in LK.explain(err)
    assert LK.explain(FileNotFoundError(2, "no", "x")) is None
    assert LK.explain(PermissionError(13, "Permission denied")) is None

    def refuse():
        raise err

    monkeypatch.setattr(_cli, "_main", refuse)
    r = run_cli("version", cwd=tmp_path)
    errors = [x for x in r.stderr.splitlines() if x.startswith("error:")]
    assert r.returncode == 1 and len(errors) == 1, r.stderr
    assert str(tmp_path / "x" / "y") in errors[0]
    assert "Traceback" not in r.stderr


@pytest.mark.parametrize("how", _unlistable.BLINDING)
@pytest.mark.parametrize("place", ["data", ".cache", "build", "native/mine"])
def test_a_check_of_a_directory_never_raises_what_the_os_gave(
    tmp_path, monkeypatch, how, place
):
    """`is_build_tree` asks whether ``CMakeCache.txt`` is in a directory,
    `is_nested_checkout` whether ``.git`` is: on a directory that cannot be
    entered, each answers, or refuses with `Unlistable` for a directory jm
    writes in -- never the ``PermissionError`` (or ``OSError``) a bare
    ``Path.is_file`` raised on Python 3.12 and swallowed on 3.14."""
    from just_makeit import _apply

    make = next(_unlistable.blind_fixture(how, monkeypatch))
    _plant(tmp_path, place)
    make(tmp_path / place)
    with LK.confined(tmp_path):
        for probe in (
            _apply.is_build_tree,
            _apply.is_nested_checkout,
            lambda p: _apply.is_other_checkout(p, tmp_path),
        ):
            try:
                assert probe(tmp_path / place) is False
            except LK.Unlistable:
                assert _PLACES[place] == "source"
    make.lift()
