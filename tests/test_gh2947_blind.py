"""gh-2947: every command, over a directory it cannot read.

`test_gh2947_unlistable` holds the rule on the primitives and
`test_gh2947_callers` on each listing. Here every command `_cli.COMMANDS`
classifies MUTATING or READ_ONLY -- over the gh-2057 case table, as
`test_gh2947_symlinks` runs it -- meets a project with one directory it
cannot read, the way `_unlistable` makes one (the real modes 000, 100, 200,
300, 400, with 500 as the readable control, and the listing error, the
``stat`` error and both injected: as root the modes are injected, never
skipped), at each kind of place:

``data``, ``.cache``, ``notebooks/private``, ``third_party/vendored``
    top-level, hidden and nested directories the project owns nothing in:
    a command GOES ON, says once what it did not look at, and does what it
    does without the directory (exit code, output, every byte of the
    project). `upgrade` is a rewrite of the whole project and stops.
``build``, ``dist``
    disposable: the same, with nothing said.
``native/mine``, a component's own directory
    a directory jm writes in: a command that lists it stops, with one
    ``error:`` line naming it and every byte of the project as it was; one
    that never does is as it was without the directory.

Never a traceback. With ``JM_VERB_GATE_FULL=1`` (`test_gh2057`'s switch)
every command meets every place with every way, its cases taking turns.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

import _unlistable
from _jmrun import run_cli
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

#: ``place -> rule`` for a command that lists it.
_PLACES = {
    "data": "warn",
    ".cache": "warn",
    "notebooks/private": "warn",
    "third_party/vendored": "warn",
    "build": "skip",
    "dist": "skip",
    "native/mine": "refuse",
}

#: The commands that rewrite or rely on the whole project, so stop at any
#: directory they cannot read (rule 1: a half-done rewrite). Said here, not
#: derived: a command added to it needs the reason.
_WHOLE = {"upgrade": "respells the C of every file of the project"}

#: The default sweep: each command meets each of these once. The rest, with
#: every case, is the full sweep.
_DEFAULT = [
    *[f"data@{how}" for how in _unlistable.MODES],
    "build@000",
    "build@stat",
    "dist@list",
    ".cache@000",
    "notebooks/private@300",
    "third_party/vendored@io",
    "native/mine@000",
    "native/mine@list",
]
_EVERY = [f"{place}@{how}" for place in _PLACES for how in _unlistable.MODES]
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
    assert {k.partition("@")[2] for k in _KINDS} == set(_unlistable.MODES)


@pytest.fixture
def project(tmp_path_factory, tmp_path):
    return lambda sname, at: copy_of_shape(
        tmp_path_factory, tmp_path, sname, at
    )


def _plant(root: Path, place: str) -> None:
    (root / place).mkdir(parents=True, exist_ok=True)
    (root / place / "theirs.txt").write_text("theirs\n", encoding="utf-8")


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


def _said(text: str, root: Path) -> str:
    """*text* with the project's path (and any scratch path) made one name,
    so two copies of a project read alike."""
    text = text.replace(str(root), "<root>").replace(
        str(root.resolve()), "<root>"
    )
    return re.sub(r"jm-[a-z]+-\w+", "jm-tmp", text)


def _warnings(r) -> "list[str]":
    return [x for x in r.stderr.splitlines() if "cannot be read" in x]


@pytest.mark.parametrize("verb, cname, sname, kind", _SWEEP)
def test_a_command_meets_a_directory_it_cannot_read(
    project, monkeypatch, verb, cname, sname, kind
):
    place, _, how = kind.partition("@")
    rule = _PLACES[place]
    make = next(_unlistable.blind_fixture(how, monkeypatch))
    plain = project(sname, "plain")
    root = project(sname, "blind")
    argv = _argv(verb, cname, sname, root)
    if how == "500":
        # The control is the same project with the directory readable.
        _plant(plain, place)
    control = run_cli(*_argv(verb, cname, sname, plain), cwd=plain)
    _plant(root, place)
    before = _tree(root)
    inside = _inside(root, place)
    make(root / place)

    r = run_cli(*argv, cwd=root)

    make.lift()
    out = (r.stdout + r.stderr)[-3000:]
    assert "Traceback" not in r.stderr, out
    errors = [x for x in r.stderr.splitlines() if x.startswith("error:")]
    # Stopped at this directory, whatever the command would have done
    # (one that fails by design fails here earlier).
    refused = (
        r.returncode == 1
        and errors
        and place in errors[0]
        and "cannot be listed" in errors[0]
    )
    if verb in _WHOLE and how != "500" and rule != "skip":
        # Rule 1: a rewrite of the whole project. Stops or is not asked.
        assert refused or r.returncode == control.returncode, out
    if how != "500" and rule == "refuse" and refused:
        # A directory jm writes in: one line naming it, nothing changed.
        assert len(errors) == 1 and place in errors[0], out
        assert _tree(root) == before, out
        return
    if refused and verb in _WHOLE:
        assert len(errors) == 1 and place in errors[0], out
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
    if rule == "skip":
        assert said == [], out
    else:
        assert len(said) <= 1 and all(place in x for x in said), out
    # Whatever it was told, the unreadable directory itself is as it was.
    assert _inside(root, place) == inside, out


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


@pytest.mark.parametrize("how", _unlistable.BLINDING)
def test_build_tools_are_refused_for_a_directory_they_write_in(
    tmp_path, monkeypatch, how
):
    """A build or a test run writes in `build/`: a tool jm starts that needs
    it is refused with one clear line, where a command that only checks is
    not."""
    make = next(_unlistable.blind_fixture(how, monkeypatch))
    (tmp_path / "just-makeit.toml").write_text(
        '[project]\nname = "p"\n', encoding="utf-8"
    )
    (tmp_path / "build").mkdir()
    make(tmp_path / "build")
    with LK.confined(tmp_path), pytest.raises(LK.Unlistable) as refused:
        LK.refuse_toolchain(tmp_path)
    assert refused.value.directory == tmp_path / "build"
    make.lift()
    with LK.confined(tmp_path):
        LK.refuse_toolchain(tmp_path)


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
                assert _PLACES[place] == "refuse"
    make.lift()
