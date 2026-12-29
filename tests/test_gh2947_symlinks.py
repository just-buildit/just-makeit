"""gh-2947: a symlink in a project is the author's.

doppler has ``compile_commands.json -> build/compile_commands.json``,
dangling until the first configure, and `jm apply` crashed on every fresh
clone: the record `_undo` takes before a command read it and raised
``FileNotFoundError``. It was one case of a class. Measured on main before
the fix, with a link of each kind in the project:

- a dangling link of any name crashed every mutating command, and `status`
  (``shutil.Error`` out of its copy);
- a linked directory inside a component let `remove`, `regenerate` and
  `add` go through it and delete the files on the other side;
- the same commands deleted links lying in a component's directories;
- a component whose files were links raised ``ValueError ... is not in the
  subpath``, and one whose directory was a link was rendered with another
  layout's ``#include``, or not seen by the wiring checks at all;
- a link back to a parent directory made `status` copy until it failed.

The guarantee it is held to: **jm never writes through a link to change
content it does not own, and the undo restores every change inside.** A link
that ends inside the project is written through; one that ends outside is
read, and a write or delete through it is refused -- except a link the user
put in place of a disposable output directory (`_links.DISPOSABLE`), which is
followed.

GATE: every command `_cli.COMMANDS` classifies MUTATING or READ_ONLY meets
      every kind of link at least once -- its cases are those
      `test_gh2057_verb_leaves_what_apply_writes` holds, complete by that
      file's own gate -- and with ``JM_VERB_GATE_FULL=1``, that file's
      switch, every case meets every kind. The kinds:

      - stray links (dangling, to a file outside, to a directory outside,
        back to a parent) of names jm reads, in every directory;
      - its own files, or its component and top directories, as links that
        end INSIDE the project;
      - the same ending OUTSIDE it;
      - its own files as DANGLING links.

      Every link stays the link it was and nothing outside changes. With
      stray and inside links the command exits and writes as it does without
      them; with outside links it does that, or exits 1 with one ``error:``
      line naming the link, and every link and file reads as before. A
      command that FAILS after its last write leaves every link, byte and
      directory as it found them.

jm's own writes are asked at the write, not at each writer: every mutating
filesystem call its source uses is probed against the write path. A program
jm starts is not seen there, so every launch is classified, and each that
writes a project asks first. A walk, a recursive glob and a delete are each
a way to forget the reading rules, so the source is read for those too.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import sys
import sysconfig
import tempfile
from collections import Counter
from pathlib import Path
from unittest import mock

import pytest

import test_gh2057_verb_leaves_what_apply_writes as G
from _jmrun import run_cli, warning_lines
from _norepair import no_repair
from just_makeit import _bench, _cli
from just_makeit import _config as C
from just_makeit import _links


def _can_link() -> bool:
    """Whether this process may make a symlink. Windows needs a privilege
    for it; every other platform CI runs on does not, and there this is not
    asked -- a test that cannot make its link fails."""
    if sys.platform != "win32":
        return True
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        try:
            os.symlink("x", os.path.join(d, "y"))
        except OSError:
            return False
    return True


pytestmark = pytest.mark.skipif(
    not _can_link(), reason="Windows without the symlink privilege"
)


# ── Planting ─────────────────────────────────────────────────────────────────

#: Names a reader of the project's tree goes looking for, so a link under
#: one is met by the reader and not only by the walk.
_NAMES = (
    "zz.c",
    "zz.h",
    "zz.py",
    "zz.pyi",
    "zz.cmake",
    "zz.md",
    "zz_ext_w.c",
    "zz_extra.c",
    "test_zz_invariants.py",
)

_THEIRS = b"/* theirs */\n"


def _dirs(root: Path) -> "list[Path]":
    """*root* and every directory below the ones jm writes."""
    out = [root]
    for top in sorted(_links.JM_DIRS):
        if (root / top).is_dir():
            out.append(root / top)
            out += sorted(
                d
                for d in (root / top).rglob("*")
                if d.is_dir() and d.name != "__pycache__"
            )
    return out


def _stray(root: Path, outside: Path) -> None:
    """Links of the author's own, of every kind, in every directory."""
    (outside / "d").mkdir(parents=True)
    (outside / "f").write_bytes(_THEIRS)
    (outside / "d" / "theirs.h").write_bytes(_THEIRS)
    for d in _dirs(root):
        for name in _NAMES:
            (d / f"gone_{name}").symlink_to("no/such/target")
            (d / f"file_{name}").symlink_to(outside / "f")
        (d / "linked_dir").symlink_to(outside / "d", target_is_directory=True)
        db = d / "compile_commands.json"
        if not db.is_symlink() and not db.exists():
            db.symlink_to("build/compile_commands.json")
    # Back to a parent, and two directories into each other.
    (root / "zz_up").symlink_to("..", target_is_directory=True)
    for a, b in (("zz_a", "zz_b"), ("zz_b", "zz_a")):
        (root / "native" / a).mkdir(parents=True, exist_ok=True)
        (root / "native" / a / "over").symlink_to(
            f"../{b}", target_is_directory=True
        )


def _own_files(root: Path, store: Path, dangling: bool = False) -> None:
    """Every file of the project becomes a link to a file under *store*;
    with *dangling*, the file is not there (and the manifest stays, or there
    is no project to run on)."""
    for p in [p for p in root.rglob("*") if p.is_file()]:
        if "__pycache__" in p.parts or (dangling and p.suffix == ".toml"):
            continue
        if store in p.parents:
            continue
        dst = store / p.relative_to(root)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dangling:
            p.unlink()
        else:
            shutil.move(p, dst)
        p.symlink_to(dst)


def _own_dirs(root: Path, store: Path) -> None:
    """Each component directory, then each top directory, becomes a link."""
    below = [
        d
        for base in ("native/src", "native/inc/p", "src/p")
        if (root / base).is_dir()
        for d in sorted((root / base).iterdir())
        if d.is_dir() and d.name != "__pycache__"
    ]
    tops = [
        root / name
        for name in sorted(_links.JM_DIRS)
        if (root / name).is_dir() and root / name not in store.parents
    ]
    for n, d in enumerate(below + tops):
        dst = store / f"{n}_{d.name}"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(d, dst)
        d.symlink_to(dst, target_is_directory=True)


def _held(root: Path) -> Path:
    """Where an inside link ends: below ``build/``, as doppler's does."""
    return root / "build" / "held"


def _own_dangling(root: Path, outside: Path) -> None:
    outside.mkdir()
    _own_files(root, outside / "never", dangling=True)


#: plant -> how it is made. ``stray`` is the author's own links; the others
#: put the project's own files behind links, ending inside it or outside.
PLANTS = {
    "stray": _stray,
    "files-inside": lambda root, _out: _own_files(root, _held(root)),
    # The same, held in a directory of the project that is no component's
    # and not a build tree: its files are then the project's own, twice.
    "files-held": lambda root, _out: _own_files(root, root / "held"),
    "dirs-inside": lambda root, _out: _own_dirs(root, _held(root)),
    "files-outside": _own_files,
    "dirs-outside": _own_dirs,
}

#: Other places a link's target can sit inside the project, each also asked
#: of the commands that read every C file: not a kind of link, so not swept
#: against every command.
_HELD_AT = {"files-held-data": "data/held", "files-held-native": "native/held"}
_PLANTERS = {
    **PLANTS,
    **{
        kind: (lambda root, _out, at=at: _own_files(root, root / at))
        for kind, at in _HELD_AT.items()
    },
}


# ── Looking ──────────────────────────────────────────────────────────────────


def _links_of(root: Path) -> "dict[str, str]":
    """Every link under *root* and what it says, none followed."""
    out = {}
    for base, dirs, names in os.walk(root):
        for name in dirs + names:
            p = os.path.join(base, name)
            if os.path.islink(p):
                out[Path(p).relative_to(root).as_posix()] = os.readlink(p)
    return out


def _reads(root: Path) -> "dict[str, bytes]":
    """What every path under *root* reads as, through its own links; a
    directory reads as ``<dir>``."""
    out = {}
    for base, dirs, names in _links.walk(root, why=_links.check("a test")):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in names:
            p = base / name
            if p.is_file():
                out[p.relative_to(root).as_posix()] = p.read_bytes()
        out[base.relative_to(root).as_posix()] = b"<dir>"
    return out


def _bytes_of(root: Path, pycache: bool = False) -> "dict[str, bytes]":
    """Every file and directory under *root*, no link followed; the
    interpreter's caches only with *pycache*."""
    out = {}
    for base, dirs, names in os.walk(root):
        for name in dirs + names:
            p = Path(base) / name
            if p.is_symlink() or (not pycache and "__pycache__" in p.parts):
                continue
            rel = p.relative_to(root).as_posix()
            out[rel] = p.read_bytes() if p.is_file() else b"<dir>"
    return out


# ── The cases ────────────────────────────────────────────────────────────────

_MUTATING = sorted(v for v, k in _cli.COMMANDS.items() if k == _cli.MUTATING)
_READ_ONLY = sorted(v for v, k in _cli.COMMANDS.items() if k == _cli.READ_ONLY)


def _cases():
    """Every MUTATING case on one of its home shapes, and each READ_ONLY
    command on the `BASE` placements. ``(verb, case or None, shape)``."""
    for verb in _MUTATING:
        for cname in G.CASES[verb]:
            yield verb, cname, sorted(G._home(verb, cname))[0]
    for verb in _READ_ONLY:
        for sname in G.BASE:
            yield verb, None, sname


#: The whole cross product, by the switch `test_gh2057` runs its own under.
FULL = os.environ.get(G.FULL_ENV) == "1"

#: The kinds of link a command meets.
_KINDS = (*sorted(PLANTS), "dangling")


def _pairs(verbs: "list[str]", kinds: "tuple[str, ...]", full: bool = FULL):
    """``(verb, case, shape, kind)``: each verb with each kind once, its
    cases taking turns; every case with every kind when *full*."""
    by_verb: "dict[str, list]" = {}
    for verb, cname, sname in _cases():
        by_verb.setdefault(verb, []).append((cname, sname))
    for i, verb in enumerate(verbs):
        cases = by_verb[verb]
        for j, kind in enumerate(kinds):
            picked = cases if full else [cases[(i + j) % len(cases)]]
            for cname, sname in picked:
                yield pytest.param(
                    verb,
                    cname,
                    sname,
                    kind,
                    id=f"{verb}-{cname or 'read'}@{sname}-{kind}",
                )


_SWEEP = list(_pairs([*_MUTATING, *_READ_ONLY], _KINDS))
_FAILING = list(_pairs(_MUTATING, tuple(sorted(PLANTS))))


def test_every_command_meets_every_kind_of_link():
    swept = {(p.values[0], p.values[3]) for p in _SWEEP}
    verbs = {*_MUTATING, *_READ_ONLY}
    assert swept == {(v, k) for v in verbs for k in _KINDS}
    assert {"status", "apply"} <= verbs
    failed = {(p.values[0], p.values[3]) for p in _FAILING}
    assert failed == {(v, k) for v in _MUTATING for k in PLANTS}


def copy_of_shape(tmp_path_factory, tmp_path, sname: str, at: str) -> Path:
    """A fresh copy of the gh-2057 shape *sname* at ``<tmp_path>/<at>/p``,
    the shape built once per worker. The one copy of it: the fixture below
    and `test_gh2947_unlistable`'s both call it."""
    if sname not in G._BUILT:
        base = tmp_path_factory.mktemp(f"shape-{sname}")
        G._BUILT[sname] = G._build(base, G.SHAPES[sname])
    dest = tmp_path / at / "p"
    shutil.copytree(G._BUILT[sname], dest, symlinks=True)
    return dest


@pytest.fixture
def project(tmp_path_factory, tmp_path):
    """A fresh copy of a gh-2057 shape, built once per worker."""

    def copy(sname: str, at: str) -> Path:
        return copy_of_shape(tmp_path_factory, tmp_path, sname, at)

    return copy


def _argv(verb: str, cname, sname: str, root: Path) -> "list[str]":
    if cname is None:
        return [verb]
    return G._expand(G.CASES[verb][cname].argv, G.SHAPES[sname], root)


def _state(root: Path, outside: Path) -> tuple:
    """Every link, what every path reads as, and every byte outside."""
    return _links_of(root), _reads(root), _bytes_of(outside)


def _same(before: tuple, after: tuple, out: str) -> None:
    for what, was, now in zip(("links", "reads", "outside"), before, after):
        changed = sorted(
            k for k in was.keys() | now.keys() if was.get(k) != now.get(k)
        )
        assert changed == [], (what, changed, out)


def _as_unlinked(plain: Path, root: Path, links: dict, held: dict, out: str):
    """*root* reads as the unlinked project *plain* does, but for what jm
    would not delete through a link. *held* is what each path read before."""
    want, got = _reads(plain), _reads(root)
    # Where the links end is storage, not the project: `build/` (a build
    # tree) and the places `_HELD_AT` and `files-held` put files.
    stores = ("build", "held", "data/held", "native/held")
    for tree in (want, got):
        for k in [
            k
            for k in tree
            if any(k == s or k.startswith(s + "/") for s in stores)
        ]:
            del tree[k]
    for k in sorted(want.keys() | got.keys()):
        if want.get(k) == got.get(k) or k in want:
            assert want.get(k) == got.get(k), (k, out)
            continue
        # Gone from the unlinked project, still here: a link or something
        # behind one -- untouched, or a fragment emptied through it.
        parts = k.split("/")
        behind = any("/".join(parts[:i]) in links for i in range(1, 9))
        directory = got[k] == b"<dir>"
        assert directory or behind or k in links, (k, out)
        emptied = k.endswith(".toml") and got[k] == b""
        assert directory or emptied or got[k] == held.get(k), (k, out)


@pytest.mark.parametrize("verb, cname, sname, plant", _SWEEP)
def test_a_command_keeps_every_link(
    project, tmp_path, verb, cname, sname, plant
):
    _keeps_every_link(project, tmp_path, verb, cname, sname, plant)


_HELD_SWEEP = list(
    _pairs(
        ["add", "apply", "regenerate", "remove", "status", "upgrade"],
        tuple(_HELD_AT),
    )
)


@pytest.mark.parametrize("verb, cname, sname, plant", _HELD_SWEEP)
def test_a_command_keeps_every_link_held_anywhere_in_the_project(
    project, tmp_path, verb, cname, sname, plant
):
    """A link to a file held in `data/` or in `native/`, outside any
    component's directory: the command does what it does without the link.
    The C scans read the target as well as the link, and two files declaring
    one name was refused as a prefix collision (the target is not a second
    file)."""
    _keeps_every_link(project, tmp_path, verb, cname, sname, plant)


@pytest.mark.parametrize("place", ["held", "data/held", "native/held"])
@pytest.mark.parametrize(
    "argv",
    [
        ("apply",),
        ("add", "--object", "eng", "--state", "y:double:0", "--force"),
        ("status",),
        ("upgrade",),
    ],
    ids=lambda a: a[0],
)
def test_a_file_held_elsewhere_in_the_project_is_not_a_second_file(
    tmp_path, place, argv
):
    """`jm new` gives a project a `c_prefix`, and a prefix check refuses a
    name that two files declare. A component's core linked to a copy held in
    `held/`, `data/held/` or `native/held/` is one file with two names: the
    command does what it does without the link, and the target is not named
    a second declaration of `p_eng_steps`."""
    for name in ("plain", "linked"):
        (tmp_path / name).mkdir()
        _ok(tmp_path / name, "new", "p", "--object", "eng")
    plain, root = tmp_path / "plain" / "p", tmp_path / "linked" / "p"
    core = root / "native/src/eng/eng_core.c"
    (root / place).mkdir(parents=True)
    held = root / place / "eng_core.c"
    shutil.move(core, held)
    core.symlink_to(held)
    control = run_cli(*argv, cwd=plain)

    r = run_cli(*argv, cwd=root)

    out = (r.stdout + r.stderr)[-3000:]
    assert "already declares" not in r.stderr, out
    assert r.returncode == control.returncode, out
    assert core.is_symlink() and held.is_file(), out


def _keeps_every_link(project, tmp_path, verb, cname, sname, plant):
    if plant == "dangling":
        _dangling_where_jm_needs_a_file(project, tmp_path, verb, cname, sname)
        return
    plain = project(sname, "plain")
    root = project(sname, "linked")
    outside = tmp_path / "outside"
    outside.mkdir()
    argv = _argv(verb, cname, sname, root)
    control = run_cli(*argv, cwd=plain)
    _PLANTERS[plant](root, outside)
    before = _state(root, outside)
    links, held, theirs = before

    r = run_cli(*argv, cwd=root)
    out = (r.stdout + r.stderr)[-3000:]
    assert "Traceback" not in r.stderr, out
    # Whatever happens: nothing outside, and every link as it was.
    assert _bytes_of(outside) == theirs, out
    after = _links_of(root)
    assert {k: v for k, v in links.items() if after.get(k) != v} == {}, out
    assert after.keys() == links.keys(), out

    errors = [x for x in r.stderr.splitlines() if x.startswith("error:")]
    if "outside the project" in r.stderr:
        assert plant.endswith("-outside"), out
        assert r.returncode == 1 and len(errors) == 1, out
        assert " symlink " in errors[0], out
        _same(before, _state(root, outside), out)
        return
    assert r.returncode == control.returncode, out
    if plant == "stray":
        return
    _as_unlinked(plain, root, links, held, out)


def test_the_outside_plants_reach_a_refusal_for_every_writing_command(
    project, tmp_path
):
    """Not vacuous: each command whose case rewrites or deletes a file that
    is there is refused when that file is outside. The rest are named, and
    each has its own test below."""
    writes, refused = set(), set()
    for n, (verb, cname, sname) in enumerate(_cases()):
        if cname is None or verb in refused:
            continue
        plain = project(sname, f"w{n}")
        was = _reads(plain)
        run_cli(*_argv(verb, cname, sname, plain), cwd=plain)
        now = _reads(plain)
        if all(now.get(k) == v for k, v in was.items()):
            continue
        writes.add(verb)
        root = project(sname, f"r{n}")
        outside = tmp_path / f"out{n}"
        outside.mkdir()
        argv = _argv(verb, cname, sname, root)
        _own_files(root, outside)
        before = _state(root, outside)
        r = run_cli(*argv, cwd=root)
        if "outside the project" in r.stderr:
            _same(before, _state(root, outside), r.stderr)
            refused.add(verb)
    assert writes - refused == set()
    assert set(_MUTATING) - writes == set(_WRITE_NOTHING_THERE)
    assert set(_WRITE_NOTHING_THERE.values()) <= set(globals())


#: The commands whose cases leave every existing file as it was, and the
#: test that gives each something to rewrite outside the project.
_WRITE_NOTHING_THERE = {
    "apply": "test_apply_does_not_write_outside",
    "bind": "test_bind_does_not_write_outside",
    "ci": "test_ci_does_not_write_outside",
    "regenerate": "test_regenerate_does_not_write_outside",
    "upgrade": "test_upgrade_does_not_write_outside",
}


def _dangling_where_jm_needs_a_file(
    project, tmp_path, verb, cname, sname
) -> None:
    """The project's own files as dangling links: one ``error:`` line where
    jm needs one, and no traceback."""
    root = project(sname, "linked")
    argv = _argv(verb, cname, sname, root)
    outside = tmp_path / "outside"
    _own_dangling(root, outside)
    links, theirs = _links_of(root), _bytes_of(outside)

    r = run_cli(*argv, cwd=root)
    out = (r.stdout + r.stderr)[-3000:]
    assert "Traceback" not in r.stderr, out
    assert _bytes_of(outside) == theirs, out
    after = _links_of(root)
    assert {k: v for k, v in links.items() if after.get(k) != v} == {}, out
    # `status` exits non-zero on its report, which is not an ``error:``.
    if r.returncode and verb != "status":
        errors = [x for x in r.stderr.splitlines() if x.startswith("error:")]
        assert len(errors) == 1, out
        assert after == links, out


@pytest.mark.parametrize("verb, cname, sname, plant", _FAILING)
def test_a_failed_command_puts_every_link_back(
    project, tmp_path, monkeypatch, verb, cname, sname, plant
):
    from just_makeit import _undo
    from just_makeit._report import Refusal

    root = project(sname, "linked")
    outside = tmp_path / "outside"
    outside.mkdir()
    argv = _argv(verb, cname, sname, root)
    PLANTS[plant](root, outside)

    before = _state(root, outside)

    def fail() -> None:
        raise Refusal("injected: the command failed after its last write")

    monkeypatch.setattr(_undo, "commit", fail)
    r = run_cli(*argv, cwd=root)
    _same(before, _state(root, outside), (r.stdout + r.stderr)[-3000:])


# ── The issue's own gate, and the shapes the sweep does not reach ────────────


def _ok(cwd: Path, *argv: str):
    r = run_cli(*argv, cwd=cwd)
    assert r.returncode == 0, (argv, r.stdout + r.stderr)
    return r


@pytest.fixture
def eng(tmp_path) -> Path:
    _ok(tmp_path, "new", "p", "--object", "eng")
    return tmp_path / "p"


@pytest.mark.parametrize("command", ["apply", "status"])
def test_a_dangling_compile_db_reads_as_no_file(eng, command):
    without = run_cli(command, cwd=eng)
    link = eng / "compile_commands.json"
    link.symlink_to("build/compile_commands.json")

    r = run_cli(command, cwd=eng)
    assert (r.returncode, r.stdout, r.stderr) == (
        without.returncode,
        without.stdout,
        without.stderr,
    )
    assert os.readlink(link) == "build/compile_commands.json"
    assert not (eng / "build").exists()


def test_the_refusal_names_the_link_and_its_target(eng):
    core = eng / "native/src/eng/eng_core.c"
    core.unlink()
    core.symlink_to("../../../gone/eng_core.c")

    r = run_cli("method", "eng", "m", cwd=eng)
    assert r.returncode == 1
    assert r.stderr == (
        f"error: {core} is a symlink to ../../../gone/eng_core.c, which does"
        " not exist, and jm needs a file there. Create the target or remove"
        " the link.\n"
    )


def test_a_dangling_fragment_is_not_read_as_no_component(eng):
    """Read as absent, `apply` would unwire the component."""
    frag = eng / "objects/eng.toml"
    frag.unlink()
    frag.symlink_to("../../gone.toml")
    before = _bytes_of(eng)

    r = run_cli("apply", cwd=eng)
    assert r.returncode == 1 and r.stderr.startswith(f"error: {frag} is a ")
    assert _bytes_of(eng) == before


@pytest.mark.parametrize("command", ["status", "apply", "upgrade"])
@pytest.mark.parametrize("what", ["link", "directory"])
def test_an_include_matching_a_directory_is_one_refusal(eng, what, command):
    """`include = ["objects/*.toml"]` matches a name, not a kind: a link to
    a directory (or a directory) named `*.toml` ended in `IsADirectoryError`
    and a traceback."""
    if what == "link":
        theirs = eng.parent / "elsewhere"
        theirs.mkdir()
        (eng / "objects/zz.toml").symlink_to(theirs, target_is_directory=True)
    else:
        (eng / "objects/zz.toml").mkdir()
    before = _bytes_of(eng)

    r = run_cli(command, cwd=eng)

    errors = [x for x in r.stderr.splitlines() if x.startswith("error:")]
    assert "Traceback" not in r.stderr, r.stderr[-1500:]
    assert r.returncode == 1 and len(errors) == 1, r.stdout + r.stderr
    assert str(eng / "objects/zz.toml") in errors[0], errors[0]
    assert "objects/*.toml" in errors[0], errors[0]
    assert _bytes_of(eng) == before


def test_a_linked_directory_jm_does_not_write_is_left_alone(tmp_path):
    """`upgrade` respells the project's C, which a linked vendor tree at the
    top is not; one under ``native/src`` is."""
    _ok(tmp_path, "new", "p", "--object", "eng")
    root = tmp_path / "p"
    old = b"float %s x;\n" % b"complex"  # the pre-gh-1246 spelling
    vendor, shared = tmp_path / "vendor", _held(root) / "shared"
    for target, at in ((vendor, root), (shared, root / "native/src")):
        target.mkdir(parents=True)
        (target / "v.c").write_bytes(old)
        (at / target.name).symlink_to(target, target_is_directory=True)

    _ok(root, "upgrade")
    assert (vendor / "v.c").read_bytes() == old
    assert (shared / "v.c").read_bytes() != old
    assert (root / "vendor").is_symlink() and (
        root / "native/src/shared"
    ).is_symlink()


def test_a_removed_component_leaves_the_linked_directory_inside_it(eng):
    """The data loss: `remove` went through it and deleted what it held."""
    theirs = eng.parent / "theirs"
    theirs.mkdir()
    (theirs / "keep.h").write_bytes(_THEIRS)
    link = eng / "native/src/eng/vendor"
    link.symlink_to(theirs, target_is_directory=True)

    r = _ok(eng, "remove", "object", "eng", "--force")
    assert (theirs / "keep.h").read_bytes() == _THEIRS
    assert link.is_symlink()
    assert f"{link}  (a symlink; jm never deletes one)" in r.stdout


@pytest.mark.parametrize("discard", [False, True], ids=["kept", "discard"])
def test_a_rebuild_writes_through_a_linked_file(eng, tmp_path, discard):
    """`apply` creates a ``_core.h`` once, so a link left in place would keep
    the old declarations; one removed would be a regular file."""
    plain = tmp_path / "plain"
    shutil.copytree(eng, plain)
    shared = _held(eng) / "eng_core.h"
    shared.parent.mkdir(parents=True)
    core_h = eng / "native/inc/p/eng/eng_core.h"
    shutil.move(core_h, shared)
    core_h.symlink_to(shared)

    for root in (plain, eng):
        _ok(root, "add", "--object", "eng", "--state", "a:double:0", "--force")
        if discard:
            _ok(root, "regenerate", "eng", "--force", "--discard")
    assert os.readlink(core_h) == str(shared)
    assert (
        shared.read_bytes() == (plain / core_h.relative_to(eng)).read_bytes()
    )
    _ok(eng, "status", "--check")


def test_a_rebuild_refused_midway_puts_the_link_back(eng, tmp_path):
    """The link is off the tree while `apply` renders; a refusal there is
    `_undo`'s to put back."""
    shared = _held(eng) / "eng_core.h"
    shared.parent.mkdir(parents=True)
    core_h = eng / "native/inc/p/eng/eng_core.h"
    shutil.move(core_h, shared)
    core_h.symlink_to(shared)
    was = shared.read_bytes()
    # Another component's row the re-apply refuses (gh-1884).
    (eng / "objects/pk.toml").write_text(
        '[pk]\narg_type = "const char *"\nreturn_type = "float"\n',
        encoding="utf-8",
    )

    r = run_cli("regenerate", "eng", "--force", cwd=eng)
    assert r.returncode == 1 and "'pk' arg_type" in r.stderr, r.stderr
    assert os.readlink(core_h) == str(shared)
    assert shared.read_bytes() == was


def test_a_file_made_through_a_dangling_link_goes_when_the_command_fails(
    eng, tmp_path, monkeypatch
):
    from just_makeit import _undo
    from just_makeit._report import Refusal

    header = eng / "native/tests/jm_test.h"
    target = _held(eng) / "jm_test.h"
    target.parent.mkdir(parents=True)
    header.unlink()
    header.symlink_to(target)

    def fail() -> None:
        assert target.is_file(), "apply wrote through it"
        raise Refusal("injected: the command failed after its last write")

    monkeypatch.setattr(_undo, "commit", fail)
    r = run_cli("apply", cwd=eng)
    assert r.returncode == 1 and "injected" in r.stderr, r.stderr
    assert header.is_symlink() and not target.exists()


def test_status_does_not_copy_through_a_link_back_to_a_parent(
    eng, monkeypatch
):
    """The OS stops following at its own link limit, some forty copies of
    the tree later."""
    (eng / "up").symlink_to("..", target_is_directory=True)
    real, copied = shutil.copytree, []

    def copytree(src, dst, *a, **k):
        out = real(src, dst, *a, **k)
        # The snapshot: the one copy read from the project itself.
        if Path(src).resolve() == eng.resolve():
            copied.append((Path(dst) / "up").exists())
        return out

    monkeypatch.setattr(shutil, "copytree", copytree)
    _ok(eng, "status")
    assert copied == [False]


def test_status_allow_holds_a_linked_file_by_the_name_it_has_here(eng):
    shared = eng.parent / "eng.pyi"
    stub = eng / "src/p/eng.pyi"
    shutil.move(stub, shared)
    stub.symlink_to(shared)
    shared.write_bytes(b"# mine\n")
    manifest = eng / C.FILENAME
    text = manifest.read_text(encoding="utf-8")
    assert text.count("[project]\n") == 1
    manifest.write_text(
        text.replace(
            "[project]\n",
            f"[project]\nstatus_allow = {json.dumps(['src/p/eng.pyi'])}\n",
        ),
        encoding="utf-8",
    )

    _ok(eng, "apply")
    assert shared.read_bytes() == b"# mine\n" and stub.is_symlink()


def test_a_header_move_keeps_a_relative_link_pointing_where_it_did(tmp_path):
    """gh-1583's move takes every header one directory deeper. It respells
    includes across the whole project, which a linked vendor tree is not."""
    with mock.patch.object(C, "CURRENT_SCHEMA", 7):
        _ok(tmp_path, "new", "p", "--object", "eng")
    root = tmp_path / "p"
    (root / "third").mkdir()
    (root / "third" / "t.h").write_bytes(_THEIRS)
    (root / "native/inc/t.h").symlink_to("../../third/t.h")
    (root / "native/inc/eng/t.h").symlink_to("../../../third/t.h")
    include = b'#include "eng/eng_core.h"\n'
    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor" / "v.c").write_bytes(include)
    (root / "vendor").symlink_to(tmp_path / "vendor", target_is_directory=True)

    _ok(root, "upgrade")
    for moved in ("native/inc/p/t.h", "native/inc/p/eng/t.h"):
        link = root / moved
        assert link.is_symlink() and link.read_bytes() == _THEIRS, moved
    assert (tmp_path / "vendor" / "v.c").read_bytes() == include


def test_a_linked_include_directory_stays_a_link(tmp_path):
    with mock.patch.object(C, "CURRENT_SCHEMA", 7):
        _ok(tmp_path, "new", "p", "--object", "eng")
    root = tmp_path / "p"
    headers = _held(root) / "headers"
    headers.parent.mkdir(parents=True)
    shutil.move(root / "native/inc", headers)
    (root / "native/inc").symlink_to(headers, target_is_directory=True)

    _ok(root, "upgrade")
    assert (root / "native/inc").is_symlink()
    assert (headers / "p/eng/eng_core.h").is_file()


@pytest.mark.skipif(
    not hasattr(os, "mkfifo"), reason="no named pipes on this platform"
)
def test_a_link_to_a_pipe_is_never_opened(eng):
    """Opening a pipe to read blocks until something opens it to write, so a
    reader that forgot it was a pipe hangs the whole run. A writer waits on
    this one instead: if jm opens it, the writer is let through, the read
    ends at once, and the test fails by name rather than by timeout."""
    import threading

    pipe = eng.parent / "pipe"
    os.mkfifo(pipe)
    (eng / "native/pipe.c").symlink_to(pipe)
    # Names the scans of hand-written hooks (`*_extra.c`) and of a binding's
    # fragments (`<name>_ext_*.c`) look for, besides any `*.c` under native.
    (eng / "native/src/eng/pipe_extra.c").symlink_to(pipe)
    (eng / "native/src/eng/eng_ext_pipe.c").symlink_to(pipe)
    opened = threading.Event()
    done = threading.Event()

    def writer() -> None:
        # Every read gets its own writer, so a command that reads the pipe
        # twice (`apply`, then `config version`) is let through twice.
        while not done.is_set():
            fd = os.open(pipe, os.O_WRONLY)  # until a reader opens it
            opened.set()
            os.close(fd)

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        for argv in (("apply",), ("status",), ("config", "version", "9.9.9")):
            _ok(eng, *argv)
        was_opened = opened.is_set()
    finally:
        # Let the writer go if nobody opened the pipe, so the thread ends.
        done.set()
        os.close(os.open(pipe, os.O_RDONLY | os.O_NONBLOCK))
        thread.join(timeout=5)
    assert not was_opened, "jm opened a pipe it was linked to"


# ── Hand-written hooks and the enum checks (gh-2948) ─────────────────────────

#: A hook spelling the enum names an older jm derived for class ``Solo``.
_STALE_HOOK = (
    b"static inline int\nh(const char *s)\n{\n"
    b"    return _enum_index_Solo(_enum_Solo_level, s);\n}\n"
)
#: A hook that mentions an enum and spells nothing jm renamed, so the
#: check after a command goes on to read the binding beside it.
_CURRENT_HOOK = b"/* the _enum tables are jm's */\n"


def _enum_project(tmp_path: Path) -> Path:
    """A standalone object ``solo`` with a property over an ``[[enum]]``."""
    _ok(tmp_path, "new", "p", "--object", "solo")
    root = tmp_path / "p"
    cfg = C.load(root)
    cfg["enum"] = [{"name": "level", "values": ["lo", "hi"]}]
    C.save(root, cfg)
    cfg = C.load(root)
    cfg["solo"]["properties"] = [
        {"name": "p0", "type": "int", "enum": "level", "writable": True}
    ]
    C.save(root, cfg)
    _ok(root, "apply")
    return root


@pytest.mark.parametrize(
    "command",
    # `config version` replays nothing: only the check every command that
    # changes the project ends with reads the hook.
    [("config", "version", "9.9.9"), ("apply",), ("status",)],
    ids=lambda c: c[0],
)
@pytest.mark.parametrize("ends", ["inside", "outside"])
@pytest.mark.parametrize("linked", ["file", "directory"])
def test_a_stale_hook_behind_a_link_is_still_refused(
    tmp_path, linked, ends, command
):
    """Reads are allowed, so a link does not hide a hook that no longer
    compiles: the hook itself, or its component's directory."""
    root = _enum_project(tmp_path)
    hook = "native/src/solo/solo_ext_extra.c"
    (root / hook).write_bytes(_STALE_HOOK)
    rel = hook if linked == "file" else "native/src/solo"
    store = _held(root) if ends == "inside" else tmp_path / "theirs"
    store.mkdir(parents=True)
    target = store / Path(rel).name
    shutil.move(root / rel, target)
    (root / rel).symlink_to(target, target_is_directory=target.is_dir())
    before = _state(root, tmp_path / "theirs")

    r = run_cli(*command, cwd=root)

    said = r.stdout + r.stderr
    assert r.returncode != 0 and "Traceback" not in r.stderr, said
    assert f"{hook} spells" in said, said
    assert "`_enum_Solo_level` (now `_enum_4_Solo_level`)" in said
    _same(before, _state(root, tmp_path / "theirs"), said)


@pytest.mark.parametrize(
    "command",
    [("config", "version", "9.9.9"), ("apply",), ("status",)],
    ids=lambda c: c[0],
)
@pytest.mark.parametrize(
    "name",
    # A hook; a binding of the component's own pattern.
    ["gone_zz_extra.c", "solo_ext_zz.c"],
)
def test_the_hook_check_passes_a_dangling_link_by(tmp_path, name, command):
    """jm does not need the file: the command does what it does without."""
    root = _enum_project(tmp_path)
    (root / "native/src/solo/solo_ext_extra.c").write_bytes(_CURRENT_HOOK)
    plain = tmp_path / "plain"
    shutil.copytree(root, plain)
    without = run_cli(*command, cwd=plain)
    link = root / "native/src/solo" / name
    link.symlink_to("no/such/target")

    r = run_cli(*command, cwd=root)

    said = r.stdout + r.stderr
    assert r.returncode == without.returncode, said
    errors = [x for x in r.stderr.splitlines() if x.startswith("error:")]
    assert not errors and "Traceback" not in r.stderr, said
    assert os.readlink(link) == "no/such/target"


@pytest.mark.parametrize("command", ["apply", "status"])
def test_a_dangling_fragment_of_no_member_is_passed_by(tmp_path, command):
    """The kept-fragment enum check reads every ``<module>_ext_*.c``."""
    _ok(tmp_path, "new", "p")
    root = tmp_path / "p"
    _ok(root, "module", "dsp")
    _ok(root, "object", "gate", "--module", "dsp")
    without = run_cli(command, cwd=root)
    (root / "native/src/dsp/dsp_ext_zz.c").symlink_to("no/such/target")

    r = run_cli(command, cwd=root)

    said = r.stdout + r.stderr
    assert r.returncode == without.returncode, said
    errors = [x for x in r.stderr.splitlines() if x.startswith("error:")]
    assert not errors and "Traceback" not in r.stderr, said


def test_a_linked_directory_named_like_a_hook_is_not_read(tmp_path):
    root = _enum_project(tmp_path)
    (tmp_path / "theirs").mkdir()
    (root / "native/src/solo/zz_extra.c").symlink_to(
        tmp_path / "theirs", target_is_directory=True
    )
    _ok(root, "config", "version", "9.9.9")


#: A formatter that renames its output over the input, as ``clang-format
#: -i`` does: the link at that name becomes a regular file.
_FORMATTER = """\
import os, sys
for name in sys.argv[1:]:
    if name.startswith("-"):
        continue
    # Where a real one looks for its style file: beside the name it is given.
    if "held" in name:
        sys.exit("formatted the target, not the project's file")
    mark = "# fmt\\n" if name.endswith((".py", ".pyi")) else "/* fmt */\\n"
    with open(name, encoding="utf-8") as fh:
        text = fh.read()
    if mark not in text:
        text += mark
    with open(name + ".tmp", "w", encoding="utf-8", newline="\\n") as fh:
        fh.write(text)
    os.replace(name + ".tmp", name)
"""


@pytest.mark.parametrize(
    "argv",
    [("apply",), ("method", "eng", "m"), ("object", "two")],
    ids=["apply", "method", "object"],
)
def test_a_formatter_that_renames_into_place_keeps_every_link(eng, argv):
    script = eng.parent / "fmt.py"
    script.write_text(_FORMATTER, encoding="utf-8")
    command = json.dumps([sys.executable, str(script)])
    manifest = eng / C.FILENAME
    text = manifest.read_text(encoding="utf-8")
    assert text.count("[project]\n") == 1
    manifest.write_text(
        text.replace(
            "[project]\n",
            f"[project]\nc_format_command = {command}\n"
            f"py_format_command = {command}\n",
        ),
        encoding="utf-8",
    )
    _own_files(eng, _held(eng))
    links = _links_of(eng)
    # Drifted, so `apply` has glue to rewrite and then to format.
    for rel in ("native/src/eng/eng_ext.c", "src/p/eng.pyi"):
        (eng / rel).write_bytes(b"stale\n")

    r = _ok(eng, *argv)
    assert warning_lines(r.stderr) == [], r.stderr
    after = _links_of(eng)
    assert {k: v for k, v in links.items() if after.get(k) != v} == {}
    for rel, mark in (
        ("native/src/eng/eng_ext.c", b"/* fmt */"),
        ("src/p/eng.pyi", b"# fmt"),
    ):
        assert mark in (eng / rel).read_bytes(), rel


def test_a_held_writer_undoes_through_a_dangling_link_not_the_link(
    eng, monkeypatch
):
    """A writer held for a ``no_generate`` module removes what it created;
    through a dangling link that is the target."""
    from just_makeit import _apply

    link = eng / "held.txt"
    link.symlink_to("target.txt")
    cfg = {"module": {"hand": {"no_generate": "true"}}}
    monkeypatch.chdir(eng)
    with _links.confined(eng):
        _apply.held_writes(
            cfg, eng, [link], True, lambda: link.write_bytes(b"x"), "hand"
        )
    assert link.is_symlink() and not (eng / "target.txt").exists()


def test_a_member_documented_in_a_linked_header_keeps_its_doc(tmp_path):
    """gh-2779's include walk asked whether the header's TARGET was under
    ``native/inc``, so a linked one documented nothing."""
    from just_makeit import _object

    inc = tmp_path / "native/inc"
    inc.mkdir(parents=True)
    (tmp_path / "shared.h").write_text(
        "typedef struct {\n  int n; ///< How many.\n} s_t;\n",
        encoding="utf-8",
    )
    (inc / "shared.h").symlink_to(tmp_path / "shared.h")

    _docs, structs, _blocks = _object._included_member_docs(
        inc, '#include "shared.h"\n'
    )
    assert structs["s_t"] == {"n": "How many."}


def test_a_header_linked_in_includes_what_sits_beside_the_link(tmp_path):
    """gh-2947: the compiler looks beside the file it opened, the link."""
    from just_makeit import _property

    own = tmp_path / "native/inc/o"
    own.mkdir(parents=True)
    (tmp_path / "a.h").write_text('#include "b.h"\n', encoding="utf-8")
    (own / "a.h").symlink_to(tmp_path / "a.h")
    (own / "b.h").write_text("void beside(void);\n", encoding="utf-8")

    assert "beside" in _property._header_closure(tmp_path, "o/a.h")


@pytest.mark.parametrize("linked", ["core", "includer"])
def test_an_include_cycle_through_a_linked_header_is_found(tmp_path, linked):
    """gh-3001's check follows includes by the names the project has, and
    two names of one file are that file: a cycle through a link held outside
    the project is found, and named by those names."""
    from just_makeit import _incpath, _init

    inc = tmp_path / "p" / _incpath.INC_DIR
    (inc / "o").mkdir(parents=True)
    core, other = inc / "o" / "o_core.h", inc / "o" / "other.h"
    for path, says in ((core, "x.h"), (other, "o_core.h")):
        held = path
        if path is (core if linked == "core" else other):
            held = tmp_path / path.name
            path.symlink_to(held)
        held.write_text(f'#include "{says}"\n', encoding="utf-8")

    root = tmp_path / "p"
    chain = _init._cycle_through(root, core, "o/other.h")
    assert chain is not None
    names = [_links.name_in(c, root) for c in chain]
    assert names == [
        f"{_incpath.INC_DIR}/o/{n}" for n in (other.name, core.name)
    ]


@pytest.mark.parametrize("spelled", ["relative", "absolute", "dotted"])
def test_a_named_benchmark_file_is_named_by_where_it_is(tmp_path, spelled):
    """gh-3047's filter compares with pytest's listing, which names a linked
    file by its place in the project, not by its target."""
    (tmp_path / "held").mkdir()
    (tmp_path / "held" / "bench_x.py").write_text("", encoding="utf-8")
    (tmp_path / "src").mkdir()
    link = tmp_path / "src" / "bench_x.py"
    link.symlink_to("../held/bench_x.py")
    given = {
        "relative": "src/bench_x.py",
        "absolute": str(link),
        "dotted": "src/../src/bench_x.py",
    }[spelled]
    assert _bench._named_files(tmp_path, [given]) == ["src/bench_x.py"]


def test_a_component_linked_to_a_checkout_is_put_back(
    eng, tmp_path, monkeypatch
):
    """A repo of its own beside the project is skipped as another checkout
    (gh-1713), but not when it is where the project's component lives."""
    from just_makeit import _undo
    from just_makeit._report import Refusal

    repo = _held(eng) / "repo"
    repo.parent.mkdir(parents=True)
    shutil.move(eng / "native/src/eng", repo)
    (repo / ".git").mkdir()
    (eng / "native/src/eng").symlink_to(repo, target_is_directory=True)
    was = _bytes_of(repo)

    def fail() -> None:
        assert _bytes_of(repo) != was, "the method wrote through the link"
        raise Refusal("injected: the command failed after its last write")

    monkeypatch.setattr(_undo, "commit", fail)
    r = run_cli("method", "eng", "m", cwd=eng)
    assert r.returncode == 1 and "injected" in r.stderr, r.stderr
    assert _bytes_of(repo) == was


def test_the_walk_never_goes_back_to_a_parent(eng):
    from just_makeit import _apply

    (eng / "native/up").symlink_to("..", target_is_directory=True)
    why = _links.record("a test")
    walked = [base for base, _names in _apply.walk(eng, why=why)]
    assert eng / "native/up" not in walked


# ── Never outside the project ────────────────────────────────────────────────


def _outside(eng: Path, rel: str) -> Path:
    """Move the file at *rel* out of the project and link it back."""
    target = eng.parent / "theirs" / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(eng / rel, target)
    (eng / rel).symlink_to(target)
    return target


def _refused(eng: Path, *argv: str) -> str:
    """*argv* refuses in one line; every link and file reads as before."""
    before = _state(eng, eng.parent / "theirs")
    r = run_cli(*argv, cwd=eng)
    out = r.stdout + r.stderr
    errors = [x for x in r.stderr.splitlines() if x.startswith("error:")]
    assert r.returncode == 1 and len(errors) == 1, out
    assert "outside the project" in errors[0], out
    _same(before, _state(eng, eng.parent / "theirs"), out)
    return errors[0]


def test_the_refusal_names_the_file_and_its_target(eng):
    target = _outside(eng, "native/src/eng/eng_core.c")
    error = _refused(eng, "method", "eng", "m")
    core = eng / "native/src/eng/eng_core.c"
    assert error.startswith(f"error: {core} is a symlink to {target}, ")


def test_apply_does_not_write_outside(eng):
    target = _outside(eng, "native/src/eng/eng_ext.c")
    target.write_bytes(b"stale\n")

    error = _refused(eng, "apply")
    assert str(target) in error


def test_regenerate_does_not_write_outside(eng):
    theirs = eng.parent / "theirs"
    shutil.move(eng / "native/src/eng", theirs)
    (eng / "native/src/eng").symlink_to(theirs, target_is_directory=True)

    error = _refused(eng, "regenerate", "eng", "--force")
    assert str(theirs) in error


def test_a_held_file_outside_that_nothing_changed_does_not_stop_a_rebuild(
    eng,
):
    """Putting back what is already there is no write."""
    target = _outside(eng, "src/p/eng.pyi")
    manifest = eng / C.FILENAME
    text = manifest.read_text(encoding="utf-8")
    allow = json.dumps(["src/p/eng.pyi"])
    manifest.write_text(
        text.replace("[project]\n", f"[project]\nstatus_allow = {allow}\n"),
        encoding="utf-8",
    )
    was = target.read_bytes()

    _ok(eng, "regenerate", "eng", "--force")
    assert target.read_bytes() == was
    assert (eng / "src/p/eng.pyi").is_symlink()


@pytest.mark.parametrize(
    "where, argv",
    [
        ("home", ("new", "foo", "projects/foo")),
        ("home/projects", ("new", "foo")),
        ("home", ("new", "foo", "{abs}")),
    ],
    ids=["relative through the link", "from inside it", "absolute"],
)
def test_new_through_a_linked_directory_on_the_way(tmp_path, where, argv):
    """``~/projects`` kept on another disk: the way there is the user's.
    The project is the directory created, resolved."""
    (tmp_path / "home").mkdir()
    (tmp_path / "data/projects").mkdir(parents=True)
    (tmp_path / "home/projects").symlink_to(
        tmp_path / "data/projects", target_is_directory=True
    )
    named = str(tmp_path / "home/projects/foo")
    argv = [a.replace("{abs}", named) for a in argv]

    _ok(tmp_path / where, *argv, "--object", "o")
    assert (tmp_path / "data/projects/foo" / C.FILENAME).is_file()


def test_new_into_a_directory_that_is_itself_a_link(tmp_path):
    (tmp_path / "here").mkdir()
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "here/p").symlink_to("../elsewhere", target_is_directory=True)

    _ok(tmp_path / "here", "new", "p", "--object", "o")
    assert (tmp_path / "elsewhere" / C.FILENAME).is_file()


def test_new_from_inside_a_project_follows_the_way_it_is_given(eng):
    """The project jm stands in is not the one it is creating."""
    away = eng.parent / "away"
    away.mkdir()
    (eng / "other").symlink_to(away, target_is_directory=True)

    _ok(eng, "new", "q", "other/q")
    assert (away / "q" / C.FILENAME).is_file()


def test_what_each_kind_of_command_is_confined_to(tmp_path, monkeypatch):
    """The ruled definition, asked of the one place that decides it."""
    plain, project = tmp_path / "plain", tmp_path / "project"
    plain.mkdir()
    project.mkdir()
    (project / C.FILENAME).write_text("", encoding="utf-8")
    for where, creating, mutating, other in (
        (plain, None, plain, None),
        (project, None, project, project),
    ):
        monkeypatch.chdir(where)
        assert _cli._confinement(["new", "x"]) == creating
        assert _cli._confinement(["bind", "x"]) == mutating
        assert _cli._confinement(["example"]) == other


def test_inside_the_new_tree_the_rules_apply(tmp_path, monkeypatch):
    """A link that appears in the project being created, leading out of it,
    is not written through."""
    from just_makeit import _textio

    theirs = tmp_path / "theirs"
    theirs.mkdir()
    real, planted = _textio.write_text, []

    def write_text(path, text):
        done = real(path, text)
        root = tmp_path / "p"
        if not planted and (root / "CMakeLists.txt").is_file():
            (root / "native").symlink_to(theirs, target_is_directory=True)
            planted.append(path)
        return done

    monkeypatch.setattr(_textio, "write_text", write_text)
    r = run_cli("new", "p", "--object", "o", cwd=tmp_path)
    assert planted, "the link was planted"
    assert r.returncode == 1 and "outside the project" in r.stderr, r.stderr
    assert list(theirs.iterdir()) == []


@pytest.mark.parametrize("manifest", [True, False], ids=["with", "without"])
def test_bind_is_confined_with_or_without_a_manifest(tmp_path, manifest):
    _ok(tmp_path, "new", "p", "--object", "eng")
    root = tmp_path / "p"
    own = root / "native/inc/p/u"
    own.mkdir()
    header = (root / "native/inc/p/eng/eng_core.h").read_text("utf-8")
    (own / "u_core.h").write_text(
        header.replace("eng", "u").replace("ENG", "U"), encoding="utf-8"
    )
    if not manifest:
        (root / C.FILENAME).unlink()
    theirs = tmp_path / "theirs"
    theirs.mkdir()
    (root / "native/src/u").symlink_to(theirs, target_is_directory=True)

    r = run_cli("bind", "u", cwd=root)
    assert r.returncode == 1 and "outside the project" in r.stderr, r.stderr
    assert list(theirs.iterdir()) == []


@pytest.mark.parametrize("argv", [("install-deps",), ("install-deps", "v/e")])
def test_where_there_is_no_project_the_users_links_are_not_asked(
    tmp_path, monkeypatch, argv
):
    """Run from ``$HOME``: nothing there is a project."""
    from just_makeit import _scripts

    home, data = tmp_path / "home", tmp_path / "data"
    home.mkdir()
    data.mkdir()
    for name in ("v", ".venv"):
        (home / name).symlink_to(data, target_is_directory=True)
    started = []
    monkeypatch.setattr(os, "execlp", lambda *a: started.append(a))
    _ok(home, *argv)
    assert started
    # And the standalone runner of a suite asks nothing there either.
    monkeypatch.chdir(home)
    (home / "src").symlink_to(data, target_is_directory=True)
    ran = []
    monkeypatch.setattr(
        _links, "ready_toolchain", lambda *a, **k: ran.append(a)
    )
    from just_makeit import _testrun

    class Passed:
        passed = True

    monkeypatch.setattr(_testrun, "pytest", lambda *a, **k: Passed())
    monkeypatch.setattr(sys, "argv", ["jm-run-tests"])
    with pytest.raises(SystemExit):
        _scripts.run_tests()
    assert ran == []


def test_writing_what_a_link_outside_already_holds_is_no_write(eng):
    from just_makeit import _textio

    target = _outside(eng, "native/src/eng/eng_core.c")
    core = eng / "native/src/eng/eng_core.c"
    text = target.read_text(encoding="utf-8")
    with _links.confined(eng):
        _textio.write_text(core, text)
        with pytest.raises(_links.OutsideProject):
            _textio.write_text(core, text + "\n")


def test_a_rebuild_that_renders_what_a_link_outside_holds_goes_ahead(eng):
    """The link is set aside and rendered afresh; the same bytes are no
    write to what it names."""
    target = _outside(eng, "native/inc/p/eng/eng_core.h")
    was = target.read_bytes()

    _ok(eng, "regenerate", "eng", "--force")
    assert target.read_bytes() == was
    assert (eng / "native/inc/p/eng/eng_core.h").is_symlink()


@pytest.mark.parametrize("how", ["rollback", "held writer"])
def test_a_file_someone_else_made_outside_is_not_deleted(
    eng, monkeypatch, how
):
    """A dangling link outside that gains a target while a command runs: jm
    cannot have written it, so it does not remove it."""
    from just_makeit import _apply, _undo

    theirs = eng.parent / "theirs.txt"
    link = eng / "held.txt"
    link.symlink_to(theirs)
    monkeypatch.chdir(eng)
    if how == "rollback":
        undo = _undo.Undo(eng)
        theirs.write_bytes(b"theirs")
        undo.rollback()
    else:
        cfg = {"module": {"hand": {"no_generate": "true"}}}
        _apply.held_writes(
            cfg,
            eng,
            [link],
            True,
            lambda: theirs.write_bytes(b"theirs"),
            "hand",
        )
    assert theirs.read_bytes() == b"theirs" and link.is_symlink()


@pytest.mark.parametrize("table", ["objects", "function"])
def test_a_removal_deletes_no_file_through_a_link_inside(tmp_path, table):
    """A fragment, and a module function's own ``.c``."""
    _ok(tmp_path, "new", "p", "--object", "eng")
    root = tmp_path / "p"
    if table == "objects":
        linked, name = "objects", "eng.toml"
        argv = ["remove", "object", "eng", "--force"]
    else:
        _ok(root, "module", "mod")
        _ok(root, "function", "g", "--module", "mod")
        linked, name = "native/src/mod", "g.c"
        argv = ["remove", "function", "g", "--module", "mod", "--force"]
    held = _held(root) / "there"
    held.parent.mkdir(parents=True)
    shutil.move(root / linked, held)
    (root / linked).symlink_to(held, target_is_directory=True)

    _ok(root, *argv)
    assert (held / name).is_file()
    _ok(root, "apply")


def test_a_file_jm_would_delete_is_kept_when_it_is_a_link(tmp_path):
    """The contract test jm writes for a functions-only module, and deletes
    with its last function."""
    _ok(tmp_path, "new", "p")
    root = tmp_path / "p"
    _ok(root, "module", "mod")
    _ok(root, "function", "g", "--module", "mod")
    rel = "src/p/mod/tests/test_mod_functions.py"
    held = _held(root) / "functions.py"
    held.parent.mkdir(parents=True)
    shutil.move(root / rel, held)
    (root / rel).symlink_to(held)

    r = _ok(root, "remove", "function", "g", "--module", "mod", "--force")
    assert (root / rel).is_symlink() and held.is_file(), r.stdout
    assert f"keep    {root / rel}  (a symlink" in r.stdout, r.stdout


def test_an_empty_directory_behind_a_link_is_not_pruned(eng, monkeypatch):
    from just_makeit import _remove

    held = _held(eng) / "src"
    held.parent.mkdir(parents=True)
    shutil.move(eng / "native/src", held)
    (eng / "native/src").symlink_to(held, target_is_directory=True)
    shutil.rmtree(held / "eng")
    (held / "eng").mkdir()
    monkeypatch.chdir(eng)

    _remove._prune_native_dirs(eng, C.load(eng), "eng")
    assert (held / "eng").is_dir()


def test_a_path_under_a_link_outside_is_still_in_this_project(eng):
    """Reading is allowed, and what is read is rendered the way this
    project lays headers out: the manifest above the LINK, not its target."""
    from just_makeit import _incpath as INC

    theirs = eng.parent / "theirs"
    shutil.move(eng / "native/src/eng", theirs)
    (eng / "native/src/eng").symlink_to(theirs, target_is_directory=True)

    assert INC.prefixed(eng / "native/src/eng/eng_core.c")


def test_upgrade_does_not_write_outside(eng):
    shared = eng.parent / "theirs" / "shared"
    shared.mkdir(parents=True)
    (shared / "v.c").write_bytes(b"float %s x;\n" % b"complex")
    (eng / "native/src/shared").symlink_to(shared, target_is_directory=True)

    error = _refused(eng, "upgrade")
    assert str(shared / "v.c") in error


def test_bind_does_not_write_outside(eng):
    own = eng / "native/inc/p/u"
    own.mkdir()
    header = (eng / "native/inc/p/eng/eng_core.h").read_text(encoding="utf-8")
    (own / "u_core.h").write_text(
        header.replace("eng", "u").replace("ENG", "U"), encoding="utf-8"
    )
    theirs = eng.parent / "theirs"
    theirs.mkdir()
    (eng / "native/src/u").symlink_to(theirs, target_is_directory=True)

    error = _refused(eng, "bind", "u")
    assert str(theirs / "u_ext.c") in error


def test_ci_does_not_write_outside(eng):
    _ok(eng, "ci")
    workflow = sorted((eng / ".github").rglob("*.yml"))[0]
    rel = workflow.relative_to(eng).as_posix()
    target = _outside(eng, rel)
    target.write_bytes(b"theirs\n")

    error = _refused(eng, "ci", "--force")
    assert str(target) in error


def test_a_chain_that_ends_outside_is_refused(eng):
    """A link to a link to outside, and a target not there yet."""
    core = eng / "native/src/eng/eng_core.c"
    (eng / "build").mkdir()
    (eng / "build/hop.c").symlink_to(eng.parent / "theirs/not_yet.c")
    core.unlink()
    core.symlink_to("../../../build/hop.c")
    (eng.parent / "theirs").mkdir()

    error = _refused(eng, "apply")
    assert str(eng.parent / "theirs/not_yet.c") in error


def test_a_removal_does_not_empty_a_fragment_outside(eng):
    target = _outside(eng, "objects/eng.toml")
    error = _refused(eng, "remove", "object", "eng", "--force")
    assert str(target) in error and "objects/eng.toml" in error


@pytest.mark.parametrize("linked", ["files", "directory"])
def test_remove_keeps_and_names_each_file_behind_a_link(eng, linked):
    """And `status` afterwards is explained by those names."""
    if linked == "files":
        rels = ["native/src/eng/eng_core.c", "native/inc/p/eng/eng_core.h"]
        targets = [_outside(eng, rel) for rel in rels]
    else:
        theirs = eng.parent / "theirs"
        shutil.move(eng / "native/src/eng", theirs)
        (eng / "native/src/eng").symlink_to(theirs, target_is_directory=True)
        names = sorted(p.name for p in theirs.iterdir())
        rels = [f"native/src/eng/{n}" for n in names]
        targets = [theirs / n for n in names]
    was = [t.read_bytes() for t in targets]

    r = _ok(eng, "remove", "object", "eng", "--force")
    assert [t.read_bytes() for t in targets] == was
    for rel in rels:
        assert f"keep    {eng / rel}  (" in r.stdout, (rel, r.stdout)


def test_remove_deletes_nothing_through_a_link_that_stays_inside(eng):
    held = _held(eng) / "eng"
    held.parent.mkdir(parents=True)
    shutil.move(eng / "native/src/eng", held)
    (eng / "native/src/eng").symlink_to(held, target_is_directory=True)
    was = _bytes_of(held)

    r = _ok(eng, "remove", "object", "eng", "--force")
    assert _bytes_of(held) == was
    assert f"keep    {eng / 'native/src/eng/eng_core.c'}  (" in r.stdout


@pytest.mark.parametrize("force", [(), ("--force",)], ids=["", "force"])
@pytest.mark.parametrize("target", ["outside", "inside"])
def test_remove_refuses_what_a_linked_file_that_stays_includes(
    eng, target, force
):
    """The exemption is for a linked file of what is removed. Another
    object's linked source stays, and includes the header about to go."""
    _ok(eng, "object", "zed")
    source = eng / "native/src/zed/zed_core.c"
    text = source.read_text(encoding="utf-8")
    source.write_text(f'#include "p/eng/eng_core.h"\n{text}', encoding="utf-8")
    there = eng.parent / "shared" if target == "outside" else _held(eng)
    there.mkdir(parents=True)
    shutil.move(source, there / "zed_core.c")
    source.symlink_to(there / "zed_core.c")
    was = _bytes_of(eng.parent)

    r = run_cli("remove", "object", "eng", *force, cwd=eng, stdin="y\n")
    assert r.returncode == 1, r.stdout + r.stderr
    assert _bytes_of(eng.parent) == was
    assert "native/src/zed/zed_core.c" in r.stderr, r.stderr


def test_a_build_tree_outside_is_neither_read_into_the_record_nor_cleared(
    eng, monkeypatch
):
    """``src/p/data -> /datasets``: never held in memory."""
    from just_makeit import _undo

    data = eng.parent / "theirs"
    data.mkdir()
    (data / "big.bin").write_bytes(b"x" * 64)
    (eng / "src/p/data").symlink_to(data, target_is_directory=True)
    (eng / "src/p/one.bin").symlink_to(data / "big.bin")
    held = []

    class Seen(_undo.Undo):
        def __init__(self, root):
            super().__init__(root)
            held.extend(self._files)

    monkeypatch.setattr(_undo, "Undo", Seen)
    _ok(eng, "method", "eng", "m")
    assert held, "the record was taken"
    assert [p for p in held if p.name in ("big.bin", "one.bin")] == []
    # Nor by `apply`, which reads every file of the tree to report changes.
    from just_makeit import _apply

    read = _apply._tree_digests(eng)
    assert [k for k in read if k.endswith(".bin")] == []


def test_a_read_through_a_link_outside_is_allowed(eng):
    _outside(eng, "native/inc/p/eng/eng_core.h")
    _ok(eng, "status")
    _ok(eng, "apply")


#: Every way to change the filesystem, by the name jm's source calls it,
#: done to *path* (``out/x``, reached through a link out of the project).
_PROBES = {
    "write_text": lambda p, own: p.write_text("jm", encoding="utf-8"),
    "write_bytes": lambda p, own: p.write_bytes(b"jm"),
    "open": lambda p, own: open(p, "a", encoding="utf-8"),
    "touch": lambda p, own: p.touch(),
    "mkdir": lambda p, own: (p.parent / "new").mkdir(),
    "makedirs": lambda p, own: os.makedirs(p.parent / "new" / "deeper"),
    "unlink": lambda p, own: p.unlink(),
    "remove": lambda p, own: os.remove(p),
    "rmdir": lambda p, own: (p.parent / "empty").rmdir(),
    "rmtree": lambda p, own: shutil.rmtree(p.parent / "tree"),
    "rename": lambda p, own: p.rename(own),
    "replace": lambda p, own: os.replace(own, p),
    "renames": lambda p, own: os.renames(own, p.parent / "n" / "own"),
    "move": lambda p, own: shutil.move(str(own), str(p)),
    "symlink_to": lambda p, own: (p.parent / "link").symlink_to("y"),
    "link": lambda p, own: os.link(own, p.parent / "hard"),
    "copy": lambda p, own: shutil.copy(own, p),
    "copy2": lambda p, own: shutil.copy2(own, p),
    "copyfile": lambda p, own: shutil.copyfile(own, p),
    "copytree": lambda p, own: shutil.copytree(
        own.parent / "d", p.parent / "c"
    ),
    "utime": lambda p, own: os.utime(p),
    "chown": lambda p, own: os.chown(p, -1, -1),
    "mkfifo": lambda p, own: os.mkfifo(p.parent / "pipe"),
    "mknod": lambda p, own: os.mknod(p.parent / "node"),
    "chmod": lambda p, own: p.chmod(0o600),
    "truncate": lambda p, own: os.truncate(p, 0),
}


def _probe_tree(tmp_path: Path) -> "tuple[Path, Path]":
    """A project whose ``out`` leads to a directory outside it."""
    theirs, root = tmp_path / "theirs", tmp_path / "p"
    for d in (theirs / "empty", theirs / "tree", root / "d"):
        d.mkdir(parents=True)
    (theirs / "x").write_bytes(b"theirs")
    (theirs / "tree" / "f").write_bytes(b"theirs")
    (root / "own").write_bytes(b"own")
    (root / "d" / "f").write_bytes(b"own")
    (root / "out").symlink_to(theirs, target_is_directory=True)
    return root, theirs


@pytest.mark.parametrize("name", sorted(_PROBES))
def test_no_write_gets_past_the_write_path(tmp_path, name):
    root, theirs = _probe_tree(tmp_path)
    was = _bytes_of(theirs)
    with pytest.raises(_links.OutsideProject), _links.confined(root):
        _PROBES[name](root / "out" / "x", root / "own")
    assert _bytes_of(theirs) == was


#: Every way jm opens a file to write it.
_OPENS = {
    "w": lambda p: open(p, "w", encoding="utf-8"),
    "wb": lambda p: open(p, "wb"),
    "x": lambda p: open(p, "x", encoding="utf-8"),
    "a": lambda p: open(p, "a", encoding="utf-8"),
    "r+": lambda p: open(p, "r+", encoding="utf-8"),
    "os.open": lambda p: os.close(os.open(p, os.O_WRONLY | os.O_CREAT)),
}


@pytest.mark.parametrize("there", [False, True], ids=["absent", "present"])
@pytest.mark.parametrize("how", sorted(_OPENS))
def test_a_refused_open_creates_and_truncates_nothing(tmp_path, how, there):
    """The hook raises INSTEAD of the open: no file appears at the target,
    through a directory link or a dangling one, and one there keeps every
    byte, so nothing is left half written."""
    root, theirs = _probe_tree(tmp_path)
    (root / "dangling").symlink_to(theirs / "new")
    targets = [root / "out" / "new", root / "dangling"]
    if there:
        targets = [root / "out" / "x"]
    was = _bytes_of(theirs)
    for target in targets:
        with pytest.raises(_links.OutsideProject), _links.confined(root):
            _OPENS[how](target)
    assert _bytes_of(theirs) == was


def test_every_writing_call_jm_uses_has_a_probe():
    """Derived from the source: a writer jm starts using fails here until
    the write path is shown to see it."""
    import re

    mutating = re.compile(
        r"^(write(_text|_bytes)?|touch|mkdir|makedirs|unlink|remove|rmdir"
        r"|removedirs|rmtree|rename|renames|replace|move|symlink(_to)?"
        r"|link(_to)?|hardlink_to|copy|copy2|copyfile|copytree|copymode"
        r"|copystat|utime|chmod|chown|truncate|extractall|mkfifo)$"
    )
    modules = {"os", "shutil"}
    used = set()
    src = Path(_links.__file__).parent
    for path in src.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            if isinstance(f, ast.Name) and f.id == "open":
                used.add("open")
            elif isinstance(f, ast.Attribute) and mutating.match(f.attr):
                on = f.value.id if isinstance(f.value, ast.Name) else None
                # `str.replace`, `list.remove`, `dict.copy` are no write.
                if f.attr in ("replace", "remove", "copy", "write"):
                    if on not in modules:
                        continue
                used.add(f.attr)
    # `_textio.write_text` and `_links.remove` / `move` end in these.
    assert used - set(_PROBES) == set()


def test_no_write_is_made_through_a_resolved_path():
    """A resolved path no longer says which link it came through, so the
    write path cannot ask about it. The two that do, delete only what the
    command was seen to create, which the write path allowed."""
    asked = {
        ("_apply.py", "holding"),
        ("_undo.py", "rollback"),
        ("_undo.py", "relink"),  # the step of `rollback` that does it
    }
    found = set()
    src = Path(_links.__file__).parent
    for path in sorted(src.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef):
                continue
            for node in ast.walk(fn):
                if not isinstance(node, ast.Call):
                    continue
                f = node.func
                if (
                    isinstance(f, ast.Attribute)
                    and f.attr in _PROBES
                    and isinstance(f.value, ast.Call)
                    and isinstance(f.value.func, ast.Attribute)
                    and f.value.func.attr in ("resolve", "realpath")
                ):
                    found.add((path.name, fn.name))
    assert found == asked


_SCRATCH = "runs in a scratch project jm made"
_ASKS_NOTHING = "writes no file of a project"

#: ``(file, function)`` that starts a program -> the ``(file, function)``
#: that asks about what it writes before it starts, or why there is nothing
#: to ask.
_LAUNCHES = {
    ("_cfmt.py", "_to_fixed_point"): ("_cfmt.py", "_run_formatter"),
    ("_pyfmt.py", "format_project"): ("_pyfmt.py", "format_project"),
    ("_build.py", "_make"): ("_build.py", "cmd_build"),
    ("_build.py", "_cmake_configure"): ("_build.py", "cmd_build"),
    ("_build.py", "_cmake_build"): ("_build.py", "cmd_build"),
    ("_build.py", "cmd_build"): ("_build.py", "cmd_build"),
    ("_build.py", "cmd_test"): ("_build.py", "cmd_test"),
    ("_build.py", "_run_python_tests"): ("_build.py", "cmd_test"),
    ("_build.py", "_has_pytest"): _ASKS_NOTHING,
    ("_build.py", "run_generated_pytest"): _SCRATCH,
    ("_msvc.py", "_platform_tag"): _ASKS_NOTHING,
    ("_bench.py", "_build_bench_target"): ("_bench.py", "run"),
    ("_bench.py", "_collect_c"): ("_bench.py", "run"),
    ("_bench.py", "_bench_only_listing"): ("_bench.py", "run"),
    ("_bench.py", "_run_one"): ("_bench.py", "run"),
    ("_bench.py", "_has_pytest_benchmark"): _ASKS_NOTHING,
    # `git rev-parse` and `status`: the repository's own bookkeeping.
    ("_bench.py", "_commit_info"): _ASKS_NOTHING,
    ("_bench.py", "_git"): _ASKS_NOTHING,
    ("_fmtprobe.py", "command_version"): _ASKS_NOTHING,
    # `install-deps` asks about its venv; `docker-e2e` works on jm's tree.
    ("_scripts.py", "_run_sh"): ("_scripts.py", "install_deps"),
    ("_scripts.py", "run_tests"): ("_scripts.py", "run_tests"),
    ("_example.py", "run"): _SCRATCH,
    ("_vsexample.py", "sh_status"): _SCRATCH,
}


def _launches(fn: ast.AST) -> bool:
    for node in ast.walk(fn):
        if not (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
        ):
            continue
        on, name = node.value.id, node.attr
        if on == "subprocess" and name in (
            "run",
            "Popen",
            "call",
            "check_call",
            "check_output",
        ):
            return True
        if on == "os" and name.startswith(
            ("exec", "spawn", "system", "popen")
        ):
            return True
        if on == "_testrun" and name in ("pytest", "unittest"):
            return True
    return False


def _functions(name: str) -> "dict[str, ast.FunctionDef]":
    path = Path(_links.__file__).parent / name
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
    }


def test_every_launch_is_classified_and_the_writers_ask():
    """The write hook does not see another process. A new launch fails here
    until it says what it asks first; the asker must still ask."""
    src = Path(_links.__file__).parent
    found = {
        (path.name, name)
        for path in sorted(src.glob("*.py"))
        # `_testrun` is the wrapper; the functions that call it are listed.
        if path.name != "_testrun.py"
        for name, fn in _functions(path.name).items()
        if _launches(fn)
    }
    assert found == set(_LAUNCHES)
    for asker in {a for a in _LAUNCHES.values() if isinstance(a, tuple)}:
        file, name = asker
        called = {
            n.func.attr if isinstance(n.func, ast.Attribute) else n.func.id
            for n in ast.walk(_functions(file)[name])
            if isinstance(n, ast.Call)
            and isinstance(n.func, (ast.Attribute, ast.Name))
        }
        assert called & {
            "refuse_outside",
            "ready_toolchain",
            "refuse_venv",
        }, asker


@pytest.fixture
def no_launch(monkeypatch):
    """Record every program started, and start none."""
    import subprocess

    started = []

    def run(cmd, *a, **k):
        started.append(cmd)
        raise AssertionError(f"started {cmd}")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(os, "execlp", lambda *a: run(a))
    return started


#: command -> a place it writes, linked out of the project.
_REFUSED = [
    (("build",), "src/p"),
    (("test",), "src/p"),
    (("bench",), "src"),
    (("build", "wheels"), "wheels"),
    (("bench",), "benchmarks"),
    (("bench",), "benchmarks/history"),
    (("install-deps",), ".venv"),
    (("install-deps", "env"), "env"),
]


def _link_out(eng: Path, rel: str) -> Path:
    """Put *rel* of *eng* outside the project, what it holds with it, and a
    link in its place."""
    there = eng.parent / "theirs" / Path(rel).name
    there.parent.mkdir(exist_ok=True)
    if (eng / rel).exists():
        shutil.move(eng / rel, there)
    else:
        there.mkdir()
        (eng / rel).parent.mkdir(parents=True, exist_ok=True)
    (eng / rel).symlink_to(there, target_is_directory=True)
    return there


@pytest.mark.parametrize(
    "argv, rel", _REFUSED, ids=[f"{a[0]}-{r}" for a, r in _REFUSED]
)
def test_no_program_is_started_on_a_link_that_leaves_the_project(
    eng, no_launch, argv, rel
):
    there = _link_out(eng, rel)
    was = _bytes_of(there, pycache=True)

    r = run_cli(*argv, cwd=eng)
    errors = [x for x in r.stderr.splitlines() if x.startswith("error:")]
    assert r.returncode == 1 and len(errors) == 1, r.stdout + r.stderr
    assert str(eng / rel) in errors[0] and str(there) in errors[0]
    assert no_launch == []
    assert _bytes_of(there, pycache=True) == was


def test_the_build_puts_extensions_where_it_is_asked_about(tmp_path):
    """`_bench.extensions` against a real build: every extension under
    ``src/`` afterwards, and no other."""
    from just_makeit import _bench

    _ok(tmp_path, "new", "p", "--object", "eng")
    root = tmp_path / "p"
    no_repair(root)
    _ok(root, "module", "flat")
    _ok(root, "object", "osc", "--module", "flat")
    _ok(root, "module", "dsp.filters")
    _ok(root, "object", "fir", "--module", "dsp.filters")
    _ok(root, "module", "guest")
    _ok(root, "function", "twice", "--module", "guest")
    _ok(root, "module", "away")
    _ok(root, "function", "thrice", "--module", "away")
    elsewhere = "windows" if sys.platform != "win32" else "linux"
    for module, line in (
        ("guest", 'package = "flat"'),
        ("away", f'platforms = ["{elsewhere}"]'),
    ):
        fragment = root / "modules" / f"{module}.toml"
        text = fragment.read_text(encoding="utf-8")
        head = f"[module.{module}]\n"
        assert text.count(head) == 1, text
        fragment.write_text(
            text.replace(head, f"{head}{line}\n"), encoding="utf-8"
        )
    _ok(root, "apply")

    _ok(root, "build")
    held = {
        p.with_name(p.name.split(".")[0])
        for pattern in ("*.so", "*.pyd")
        for p in (root / "src").rglob(pattern)
    }
    assert held == set(_bench.extensions(root))
    assert held == {
        root / "src/p" / f
        for f in ("eng", "flat/flat", "dsp/filters/filters", "flat/guest")
    }


@pytest.mark.parametrize("backend", ["cmake", "make"])
def test_a_place_a_run_only_reads_may_be_linked_out(
    tmp_path, backend, monkeypatch
):
    """The real toolchain over everything a run reads, each linked out of
    the project: every command passes and writes nothing there. A linked
    extension is replaced by the linker, not written through."""
    _ok(tmp_path, "new", "p", "--object", "eng", "--build-system", backend)
    root = tmp_path / "p"
    no_repair(root)
    _ok(root, "build")
    (extension,) = (root / "src/p").glob("eng.*[!i]")
    made = {
        "native/vendor/v.h": "/* v */\n",
        "tests/data/t.txt": "t\n",
        "src/p/data/d.txt": "d\n",
        "src/p/util.py": "X = 1\n",
        "src/p/helpers/__init__.py": "Y = 1\n",
        "src/b/__init__.py": "Z = 1\n",
        "native/inc/b/b.h": "/* b */\n",
        "compile_commands.json": "[]\n",
    }
    for rel, text in made.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    (root / "src/p/tests/test_links.py").write_text(
        "import unittest\n\nimport b\nimport p.helpers\nimport p.util\n\n\n"
        "class TestLinks(unittest.TestCase):\n"
        "    def test_links(self):\n"
        "        self.assertEqual((b.Z, p.helpers.Y, p.util.X), (1, 1, 1))\n",
        encoding="utf-8",
    )
    theirs = tmp_path / "theirs"
    for rel in (
        "native/vendor",
        "native/inc/p/eng/eng_core.h",
        "native/src/eng",
        "native/inc/b",
        "tests/data",
        "src/p/data",
        "src/p/util.py",
        "src/p/helpers",
        "src/p/tests",
        "src/b",
        "compile_commands.json",
        extension.relative_to(root).as_posix(),
    ):
        (theirs / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.move(root / rel, theirs / rel)
        (root / rel).symlink_to(theirs / rel)
    # Older than its sources, so it is linked again -- by more than the second
    # it was built in: macOS's make 3.81 compares whole seconds.
    os.utime(theirs / extension.relative_to(root), (0, 0))
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    was = _bytes_of(theirs, pycache=True)

    for verb in ("build", "test", *(["bench"] if backend == "cmake" else [])):
        _ok(root, verb)
        assert _bytes_of(theirs, pycache=True) == was, verb
    assert not extension.is_symlink(), "the linker replaces it"


_SUFFIX = sysconfig.get_config_var("EXT_SUFFIX")


@pytest.mark.parametrize("target", ["missing", "empty", "with content"])
@pytest.mark.parametrize(
    "rel, backend",
    [
        (f"src/p/eng{_SUFFIX}", "cmake"),
        (f"src/p/dsp/filters/filters{_SUFFIX}", "cmake"),
        (f"src/p/eng{_SUFFIX}", "make"),
        ("test_eng_core", "make"),
    ],
    ids=["cmake-object", "cmake-module", "make-object", "make-test"],
)
def test_a_file_the_linker_writes_linked_out(tmp_path, rel, backend, target):
    """GNU ld writes its output through a link to a missing or an empty
    file, and replaces a link to one with content. By the real toolchain,
    beside links to nowhere that no build writes."""
    _ok(tmp_path, "new", "p", "--object", "eng", "--build-system", backend)
    root = tmp_path / "p"
    no_repair(root)
    if backend == "cmake":
        _ok(root, "module", "dsp.filters")
        _ok(root, "object", "fir", "--module", "dsp.filters")
    theirs = tmp_path / "theirs"
    theirs.mkdir()
    output = root / rel
    there = theirs / output.name
    if target != "missing":
        there.write_bytes(_THEIRS if target == "with content" else b"")
        # Older than the sources, or `make` has nothing to do.
        os.utime(there, (0, 0))
    output.symlink_to(there)
    beside = [
        output.with_name(n)
        for n in (f"other{_SUFFIX}", "eng.so.bak", "eng_old.so", "filters.txt")
    ]
    for link in beside:
        link.symlink_to(theirs / f"not {link.name}")
    was = _bytes_of(theirs)

    verbs = ["test", "bench"] if backend == "cmake" else ["test"]
    # `jm build` links no test program, and copies every link of the package
    # into the wheel, where one to nowhere fails on main too.
    if rel != "test_eng_core":
        verbs.append("build")
    for verb in verbs:
        if target == "with content":
            if verb == "build":
                for link in beside:
                    link.unlink()
            _ok(root, verb)
            assert not output.is_symlink(), "the linker replaces it"
        else:
            r = run_cli(verb, cwd=root)
            assert r.returncode == 1, (verb, r.stdout, r.stderr)
            assert f"error: {output} is a symlink to {there}" in r.stderr
            assert output.is_symlink()
        assert _bytes_of(theirs) == was, verb


def test_a_make_build_does_not_ask_about_the_test_program(tmp_path):
    """`jm build` with the ``make`` backend links no test program, so a link
    to nowhere in its place does not stop it, and nothing is written there.
    `jm test` does link it, and is refused above."""
    _ok(tmp_path, "new", "p", "--object", "eng", "--build-system", "make")
    root = tmp_path / "p"
    no_repair(root)
    theirs = tmp_path / "theirs"
    theirs.mkdir()
    link = root / "test_eng_core"
    link.symlink_to(theirs / "test_eng_core")

    _ok(root, "build")
    assert link.is_symlink() and _bytes_of(theirs) == {}


def test_bench_check_reads_a_linked_history(tmp_path):
    """It compares with a snapshot and saves none, so it is not refused."""
    _ok(tmp_path, "new", "p", "--object", "eng")
    root = tmp_path / "p"
    _ok(root, "bench", "--c-only")
    there = _link_out(root, "benchmarks/history")
    was = _bytes_of(there)
    assert was, "a snapshot to compare with"

    r = _ok(root, "bench", "--c-only", "--check", "--threshold", "1000000")
    assert "eng" in r.stdout and _bytes_of(there) == was


@pytest.mark.parametrize("name", _links.DISPOSABLE)
def test_a_linked_disposable_directory_is_followed(eng, name):
    theirs = eng.parent / "theirs"
    theirs.mkdir()
    (eng / name).symlink_to(theirs, target_is_directory=True)

    with _links.confined(eng):
        _links.ready_toolchain(eng)
        # jm's own writes follow it too, and no other way out is opened.
        (eng / name / "made").write_bytes(b"jm")
    assert (theirs / "made").read_bytes() == b"jm"
    (eng / "other").symlink_to(theirs, target_is_directory=True)
    with pytest.raises(_links.OutsideProject), _links.confined(eng):
        (eng / "other" / "made").write_bytes(b"jm")


@pytest.mark.parametrize("at", ["below the project", "outside it"])
def test_a_link_nested_in_a_disposable_directory(eng, at):
    """The toolchain's own links there are not scanned; jm writes through
    none that leaves both the project and the followed directory; deleting
    takes the link and never what it names."""
    theirs, other = eng.parent / "theirs", eng.parent / "other"
    theirs.mkdir()
    other.mkdir()
    (other / "kept").write_bytes(_THEIRS)
    if at == "outside it":
        (eng / "build").symlink_to(theirs, target_is_directory=True)
    else:
        (eng / "build").mkdir()
    (eng / "build/own/sub").mkdir(parents=True)
    (eng / "build/own/near").symlink_to("sub", target_is_directory=True)
    (eng / "build/own/src").symlink_to(
        eng / "native", target_is_directory=True
    )
    far = eng / "build/own/far"
    far.symlink_to(other, target_is_directory=True)

    with _links.confined(eng):
        _links.ready_toolchain(eng)
        (eng / "build/own/near/made").write_bytes(b"jm")
    with pytest.raises(_links.OutsideProject) as refused:
        with _links.confined(eng):
            (far / "x").write_bytes(b"jm")
    assert str(refused.value).startswith(f"{far / 'x'} is reached through")
    assert f" {far}," in str(refused.value)

    with _links.confined(eng):
        with pytest.raises(OSError):
            shutil.rmtree(far)
        far.unlink()
        far.symlink_to(other, target_is_directory=True)
        shutil.rmtree(eng / "build/own")
    assert not (eng / "build/own").exists() and (eng / "native").is_dir()
    assert _bytes_of(other) == {"kept": _THEIRS}


def test_a_venv_inside_the_build_directory_builds_and_tests_green(tmp_path):
    """Its ``bin/python`` links to the interpreter it was made from, outside
    the project. Twice, so the second run meets a build tree holding it."""
    import venv

    _ok(tmp_path, "new", "p", "--object", "eng")
    root = tmp_path / "p"
    no_repair(root)
    venv.EnvBuilder(symlinks=True).create(root / "build" / "venv")
    python = root / "build" / "venv" / "bin" / "python"
    assert python.is_symlink()
    assert _links.escapes(python, root) is not None, "it leaves the project"

    for _ in range(2):
        for argv in (("build",), ("test",)):
            _ok(root, *argv)
    assert python.is_symlink()


def test_a_link_in_the_sources_into_a_followed_directory_is_refused(eng):
    """The followed directory is reached by its own link and no other."""
    theirs = eng.parent / "theirs"
    theirs.mkdir()
    (eng / "build").symlink_to(theirs, target_is_directory=True)
    for name in ("shortcut", "build"):
        (eng / "src/p" / name).symlink_to(theirs, target_is_directory=True)
        with pytest.raises(_links.OutsideProject), _links.confined(eng):
            (eng / "src/p" / name / "x").write_bytes(b"jm")
    assert list(theirs.iterdir()) == []


def test_a_linked_build_directory_builds_and_tests_green(tmp_path):
    """The real toolchain: ``build/``, ``dist/`` and ``.pytest_cache/`` on
    "another disk", and the ``compile_commands.json`` link doppler keeps.
    Twice, so a build tree that is already there is asked about too."""
    _ok(tmp_path, "new", "p", "--object", "eng")
    root = tmp_path / "p"
    no_repair(root)
    fast = tmp_path / "fast"
    for name in ("build", "dist", ".pytest_cache"):
        (fast / name).mkdir(parents=True)
        (root / name).symlink_to(fast / name, target_is_directory=True)
    (root / "compile_commands.json").symlink_to("build/compile_commands.json")

    for _ in range(2):
        for argv in (("test",), ("build",), ("apply",), ("status",)):
            _ok(root, *argv)
    assert (fast / "build" / "CMakeCache.txt").is_file()
    assert list((fast / "dist").glob("*.whl"))
    assert os.readlink(root / "build") == str(fast / "build")


def test_the_documented_disposable_directories_are_the_table(eng):
    docs = Path(__file__).resolve().parent.parent / "docs/configuration.md"
    (row,) = re.findall(
        r"^- Disposable output directories:((?:.*\n(?: {2}.*\n)*))",
        docs.read_text(encoding="utf-8"),
        re.M,
    )
    named = re.findall(r"`([^`]+)/`", row.split("--")[0])
    assert tuple(named) == _links.DISPOSABLE


def test_install_deps_names_the_fix_for_a_linked_venv(eng, no_launch):
    theirs = eng.parent / "theirs"
    theirs.mkdir()
    (eng / ".venv").symlink_to(theirs, target_is_directory=True)

    r = run_cli("install-deps", cwd=eng)
    assert r.returncode == 1 and no_launch == []
    assert r.stderr == (
        f"error: {eng / '.venv'} is a symlink to {theirs}, outside the"
        " project, and `python -m venv --clear` would empty it. Remove the"
        " link, or name the directory itself: jm install-deps"
        f" {theirs}\n"
    )


def test_install_deps_takes_the_directory_the_refusal_names(eng, monkeypatch):
    """The fix the message gives is one the command accepts."""
    theirs = eng.parent / "theirs"
    theirs.mkdir()
    (eng / ".venv").symlink_to(theirs, target_is_directory=True)
    started = []
    monkeypatch.setattr(os, "execlp", lambda *a: started.append(a))

    _ok(eng, "install-deps", str(theirs))
    assert started and started[0][-1] == str(theirs)


def test_a_make_backend_may_install_into_a_linked_venv(tmp_path, monkeypatch):
    """The venv is the project's environment wherever it is: the Makefile
    is started, to install into it if it needs to."""
    import subprocess

    _ok(tmp_path, "new", "p", "--build-system", "make", "--object", "o")
    root = tmp_path / "p"
    theirs = tmp_path / "theirs"
    theirs.mkdir()
    (root / ".venv").symlink_to(theirs, target_is_directory=True)
    started = []

    def run(cmd, *a, **k):
        started.append(Path(cmd[0]).name)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    for verb in ("build", "test"):
        r = run_cli(verb, cwd=root)
        assert "outside the project" not in r.stderr, r.stderr
    assert started.count("make") == 2, started


def test_a_build_writes_nothing_into_a_venv_outside(tmp_path, monkeypatch):
    """``cmake`` backend: the venv's interpreter runs, and caches nothing."""
    import venv

    _ok(tmp_path, "new", "p", "--object", "eng")
    root = tmp_path / "p"
    theirs = tmp_path / "theirs"
    venv.EnvBuilder(symlinks=True).create(theirs)
    # What the project's code needs, taken from the interpreter running this,
    # plus one module of its own that has no bytecode yet. Not the system
    # site-packages as well: the base interpreter's are not all ones this
    # one sees, and a distribution there in a second version is listed from
    # one copy and imported from the other.
    site = next(theirs.glob("lib*/python*/site-packages"))
    (site / "_theirs.pth").write_text(
        "".join(f"{p}\n" for p in sys.path if p.endswith("site-packages"))
        + "import _theirs_mod\n",
        encoding="utf-8",
    )
    (site / "_theirs_mod.py").write_text("X = 1\n", encoding="utf-8")
    (root / ".venv").symlink_to(theirs, target_is_directory=True)
    # The cache this looks for is jm's to prevent, not the caller's.
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    before = _bytes_of(theirs, pycache=True)

    _ok(root, "test")
    assert _bytes_of(theirs, pycache=True) == before
    assert "PYTHONDONTWRITEBYTECODE" not in os.environ


def test_bench_tells_the_interpreters_it_starts_to_cache_nothing(
    eng, monkeypatch
):
    import subprocess

    theirs = eng.parent / "theirs"
    theirs.mkdir()
    (eng / ".venv").symlink_to(theirs, target_is_directory=True)
    seen = []

    def run(cmd, *a, **k):
        seen.append(os.environ.get("PYTHONDONTWRITEBYTECODE"))
        raise _links.OutsideProject(eng, eng, theirs)

    monkeypatch.setattr(subprocess, "run", run)
    run_cli("bench", cwd=eng)
    assert seen == ["1"]


def test_the_standalone_scripts_ask_too(eng, no_launch, monkeypatch, capsys):
    """``jm-install-deps`` and ``jm-run-tests`` are not run by `main`: one
    would empty the linked venv; the other only reads, and caches nothing
    there."""
    from just_makeit import _scripts

    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "")
    monkeypatch.chdir(eng)
    monkeypatch.setattr(sys, "argv", ["jm"])
    with pytest.raises(AssertionError, match="started"):
        _scripts.run_tests()
    assert not os.environ["PYTHONDONTWRITEBYTECODE"], "nothing is linked"
    no_launch.clear()

    for rel in (".venv", "tests"):
        _link_out(eng, rel)
    with pytest.raises(SystemExit) as exit_:
        _scripts.install_deps()
    assert exit_.value.code == 1 and no_launch == []
    assert capsys.readouterr().err.startswith(f"error: {eng}")
    (eng / ".venv").unlink()
    with pytest.raises(AssertionError, match="started"):
        _scripts.run_tests()
    assert os.environ["PYTHONDONTWRITEBYTECODE"] == "1"


#: A formatter that writes over the file it is given, as ``ruff format`` does:
#: through a link, so nothing in jm's own process sees the write.
_IN_PLACE = """\
import sys
for name in sys.argv[1:]:
    if not name.startswith("-"):
        with open(name, "a", encoding="utf-8") as fh:
            fh.write("\\n")
"""


@pytest.mark.parametrize("key", ["c_format_command", "py_format_command"])
def test_a_formatter_is_never_handed_a_file_outside(eng, key):
    script = eng.parent / "fmt.py"
    script.write_text(_IN_PLACE, encoding="utf-8")
    manifest = eng / C.FILENAME
    text = manifest.read_text(encoding="utf-8")
    command = json.dumps([sys.executable, str(script)])
    manifest.write_text(
        text.replace("[project]\n", f"[project]\n{key} = {command}\n"),
        encoding="utf-8",
    )
    rel = "native/src/eng/eng_ext.c" if key[0] == "c" else "src/p/eng.pyi"
    target = _outside(eng, rel)

    error = _refused(eng, "apply")
    # It names the file the formatter would have been handed, and its target.
    assert error.startswith(f"error: {eng / rel} is a symlink to {target}, ")


# ── As the kernel walks it ───────────────────────────────────────────────────


def _two_places(tmp_path: Path) -> "tuple[Path, Path]":
    """A project whose ``native/inc/o`` leads to ``theirs/deep``, and whose
    ``native/inc/i`` leads to ``inner/deep`` inside it."""
    root, theirs = tmp_path / "p", tmp_path / "theirs"
    (root / "native/inc").mkdir(parents=True)
    (theirs / "deep").mkdir(parents=True)
    (theirs / "y.h").write_bytes(_THEIRS)
    (theirs / "tree").mkdir()
    (root / "inner/deep").mkdir(parents=True)
    (root / "own.h").write_bytes(b"own")
    (root / "native/inc/o").symlink_to(
        theirs / "deep", target_is_directory=True
    )
    (root / "native/inc/i").symlink_to(
        "../../inner/deep", target_is_directory=True
    )
    return root, theirs


#: Each way to change what ``<out link>/..`` leads to, and what is there.
_DOTDOT = {
    "write": lambda up, own: (up / "x.h").write_bytes(b"jm"),
    "mkdir": lambda up, own: (up / "new").mkdir(),
    "unlink": lambda up, own: (up / "y.h").unlink(),
    "rename from": lambda up, own: (up / "y.h").rename(own.parent / "z"),
    "rename to": lambda up, own: own.rename(up / "y.h"),
    "rmtree": lambda up, own: shutil.rmtree(up / "tree"),
    "ask": lambda up, own: _links.refuse_outside([up / "x.h"]),
    "toolchain": lambda up, own: _links.ready_toolchain(
        own.parent, writes=(up / "wheels",)
    ),
}


def test_a_path_given_as_bytes_is_asked_too(tmp_path):
    root, theirs = _two_places(tmp_path)
    out = os.fsencode(root / "native/inc/o/x.h")
    was = _bytes_of(theirs)
    for write in (
        lambda: open(out, "wb"),
        lambda: os.open(out, os.O_WRONLY | os.O_CREAT),
        lambda: os.rename(os.fsencode(root / "own.h"), out),
    ):
        with pytest.raises(_links.OutsideProject), _links.confined(root):
            write()
    assert _bytes_of(theirs) == was and (root / "own.h").is_file()


@pytest.mark.parametrize("how", sorted(_DOTDOT))
def test_dotdot_after_a_link_out_is_the_parent_of_what_it_names(tmp_path, how):
    """Folded as text, ``native/inc/o/..`` is ``native/inc``; the kernel
    follows ``o`` first and lands outside."""
    root, theirs = _two_places(tmp_path)
    was = _bytes_of(theirs)
    up = root / "native/inc/o/.."
    with pytest.raises(_links.OutsideProject), _links.confined(root):
        _DOTDOT[how](up, root / "own.h")
    assert _bytes_of(theirs) == was and (root / "own.h").is_file()
    with _links.confined(root):
        assert _links.linked_on(up / "x.h") == root / "native/inc/o"


def test_dotdot_after_a_link_inside_stays_inside(tmp_path):
    root, theirs = _two_places(tmp_path)
    with _links.confined(root):
        (root / "native/inc/i/../x.h").write_bytes(b"jm")
    assert (root / "inner/x.h").read_bytes() == b"jm"
    assert not (root / "native/inc/x.h").exists()
    # What the project names such a path is where it lands.
    path = root / "native/inc/i/../x.h"
    assert _links.name_in(path, root) == "inner/x.h"


def test_a_dangling_link_before_dotdot_is_still_the_one_found(tmp_path):
    (tmp_path / "gone").symlink_to("nowhere/deeper")
    assert _links.dangling_on(tmp_path / "gone/../x") == tmp_path / "gone"


def test_a_held_writer_keeps_what_another_program_made(eng, monkeypatch):
    """Behind a dangling link inside the project too."""
    from just_makeit import _apply

    link = eng / "held.txt"
    link.symlink_to("target.txt")
    cfg = {"module": {"hand": {"no_generate": "true"}}}
    monkeypatch.chdir(eng)

    def another_program() -> None:
        with monkeypatch.context() as unseen:
            unseen.setattr(_links, "_root", None)
            (eng / "target.txt").write_bytes(b"theirs")

    with _links.confined(eng):
        _apply.held_writes(cfg, eng, [link], True, another_program, "hand")
    assert (eng / "target.txt").read_bytes() == b"theirs"


def test_dotdot_in_a_links_own_text_is_followed_the_same_way(tmp_path):
    root, theirs = _two_places(tmp_path)
    (root / "via").symlink_to("native/inc/o/../z.h")
    with pytest.raises(_links.OutsideProject), _links.confined(root):
        (root / "via").write_bytes(b"jm")
    assert not (theirs / "z.h").exists()


@pytest.mark.parametrize(
    "path, text",
    [("build/../x.h", None), ("compile_commands.json", "build/../x.h")],
    ids=["path", "link text"],
)
def test_a_followed_directory_does_not_lend_its_parent(tmp_path, path, text):
    root, theirs = tmp_path / "p", tmp_path / "theirs"
    root.mkdir()
    (theirs / "build").mkdir(parents=True)
    (root / "build").symlink_to(theirs / "build", target_is_directory=True)
    if text:
        (root / path).symlink_to(text)
    with pytest.raises(_links.OutsideProject), _links.confined(root):
        (root / path).write_bytes(b"jm")
    assert not (theirs / "x.h").exists()


def test_a_moved_link_keeps_what_it_named_through_another_link(tmp_path):
    root, theirs = _two_places(tmp_path)
    (theirs / "t.h").write_bytes(_THEIRS)
    (root / "link").symlink_to("native/inc/o/../t.h")
    (root / "sub/deeper").mkdir(parents=True)

    _links.move(root / "link", root / "sub/deeper/link")
    assert (root / "sub/deeper/link").read_bytes() == _THEIRS


@pytest.mark.parametrize("name", ["x__pycache__y", "__pycache__"])
def test_only_a_directory_of_that_name_is_the_interpreters(tmp_path, name):
    root, theirs = tmp_path / "p", tmp_path / "theirs"
    root.mkdir()
    theirs.mkdir()
    (root / name).symlink_to(theirs, target_is_directory=True)
    if name == "__pycache__":
        with _links.confined(root):
            (root / name / "z.pyc").write_bytes(b"")
        return
    with pytest.raises(_links.OutsideProject), _links.confined(root):
        (root / name / "z").write_bytes(b"jm")
    assert list(theirs.iterdir()) == []


def test_pycache_further_back_does_not_excuse_a_path(tmp_path):
    root, theirs = _two_places(tmp_path)
    (root / "native/inc/real/__pycache__").mkdir(parents=True)
    path = root / "native/inc/real/__pycache__/../../o/evil.h"
    with pytest.raises(_links.OutsideProject), _links.confined(root):
        path.write_bytes(b"jm")
    assert not (theirs / "deep/evil.h").exists()


def _by_fd(name: str):
    """A write naming ``x`` relative to a descriptor of a directory."""
    calls = {
        "open": lambda fd: os.close(
            os.open("x", os.O_WRONLY | os.O_TRUNC, dir_fd=fd)
        ),
        "unlink": lambda fd: os.unlink("x", dir_fd=fd),
        "mkdir": lambda fd: os.mkdir("new", dir_fd=fd),
        "rename": lambda fd: os.rename("x", "y", src_dir_fd=fd, dst_dir_fd=fd),
        "chmod": lambda fd: os.chmod("x", 0o600, dir_fd=fd),
        "mkfifo": lambda fd: os.mkfifo("pipe", dir_fd=fd),
    }
    return calls[name]


_FD_WRITES = ("open", "unlink", "mkdir", "rename", "chmod", "mkfifo")


@pytest.mark.skipif(
    os.open not in os.supports_dir_fd, reason="no dir_fd on this platform"
)
@pytest.mark.parametrize("name", _FD_WRITES)
def test_a_write_relative_to_a_descriptor_is_asked_where_it_lands(
    tmp_path, monkeypatch, name
):
    root, theirs = _probe_tree(tmp_path)
    was = _bytes_of(theirs)
    # The same name in the working directory must not be what is asked.
    (root / "x").write_bytes(b"own")
    monkeypatch.chdir(root)
    fd = os.open(root / "out", os.O_RDONLY)
    inside = os.open(root / "d", os.O_RDONLY)
    try:
        with pytest.raises(_links.OutsideProject), _links.confined(root):
            _by_fd(name)(fd)
        assert _bytes_of(theirs) == was
        (root / "d/x").write_bytes(b"own")
        with _links.confined(root):
            if getattr(os, name) in os.supports_dir_fd:
                _by_fd(name)(inside)
            else:
                # Python's own answer, passed on: 3.12 on macOS is built
                # without `mkfifoat`, where 3.13 has it.
                with pytest.raises(NotImplementedError):
                    _by_fd(name)(inside)
    finally:
        os.close(fd)
        os.close(inside)


def test_a_tree_outside_the_project_is_still_cleared_by_rmtree(tmp_path):
    """`rmtree` works down a tree by descriptor: a temporary directory a
    command made elsewhere is removed as before."""
    root, theirs = _probe_tree(tmp_path)
    scratch = tmp_path / "scratch"
    (scratch / "a/b").mkdir(parents=True)
    (scratch / "a/b/f").write_bytes(b"jm")
    with _links.confined(root):
        shutil.rmtree(scratch)
    assert not scratch.exists()


@pytest.mark.skipif(
    os.open not in os.supports_dir_fd, reason="no dir_fd on this platform"
)
def test_a_mode_reset_inside_rmtree_is_part_of_it(tmp_path, monkeypatch):
    """`TemporaryDirectory` resets the mode of what it may not delete, on
    macOS by name relative to a descriptor. `jm status` cleans up its copy
    of a read-only directory that way, and was refused. The same call with
    no `rmtree` under way is refused above."""
    root, _ = _probe_tree(tmp_path)
    scratch = tmp_path / "scratch"
    (scratch / "data").mkdir(parents=True)
    (scratch / "data/f").write_bytes(b"jm")
    real, refused = os.unlink, []

    def unlink(path, *args, **kwargs):
        # Injected, so that it happens as root too.
        if os.path.basename(path) == "f" and not refused:
            refused.append(path)
            raise PermissionError(13, "injected", path)
        return real(path, *args, **kwargs)

    def reset(_func, path, _exc):
        fd = os.open(os.path.dirname(path), os.O_RDONLY)
        try:
            os.chmod(os.path.basename(path), 0o700, dir_fd=fd)
            os.unlink(os.path.basename(path), dir_fd=fd)
        finally:
            os.close(fd)

    monkeypatch.setattr(os, "unlink", unlink)
    handler = "onexc" if sys.version_info >= (3, 12) else "onerror"
    with _links.confined(root):
        shutil.rmtree(scratch, **{handler: reset})
    assert refused and not scratch.exists()


@pytest.mark.parametrize("shape", ["f", "sub/", "sub/f", "sub/deeper/f"])
def test_a_temporary_directory_holding_a_read_only_one_is_removed(
    tmp_path, monkeypatch, shape
):
    """`TemporaryDirectory` itself, over each thing a read-only directory can
    hold: a directory it may not delete gets a second `rmtree`."""
    root, _ = _probe_tree(tmp_path)
    refused = []

    def held(real):
        def call(path, *args, dir_fd=None):
            parent = os.path.dirname(path) or "."
            at = os.stat(parent if dir_fd is None else dir_fd)
            if not at.st_mode & 0o200:
                # Said here, so that root is refused too.
                refused.append(path)
                raise PermissionError(13, "read-only parent", path)
            return real(path, *args, dir_fd=dir_fd)

        return call

    for name in ("unlink", "rmdir"):
        monkeypatch.setattr(os, name, held(getattr(os, name)))
    with _links.confined(root):
        with tempfile.TemporaryDirectory(dir=tmp_path) as tmp:
            data = Path(tmp) / "data"
            if shape.endswith("/"):
                (data / shape).mkdir(parents=True)
            else:
                (data / shape).parent.mkdir(parents=True)
                (data / shape).write_bytes(b"jm")
            for d in [p for p in data.rglob("*") if p.is_dir()] + [data]:
                d.chmod(0o500)
    assert refused and not Path(tmp).exists()


@pytest.mark.skipif(
    os.open not in os.supports_dir_fd, reason="no dir_fd on this platform"
)
def test_an_rmtree_by_descriptor_is_not_a_step_of_itself(tmp_path):
    root, theirs = _probe_tree(tmp_path)
    (theirs / "kept").mkdir()
    (theirs / "kept/f").write_bytes(b"theirs")
    fd = os.open(theirs, os.O_RDONLY)
    # `rmtree` takes a `dir_fd` from Python 3.11.
    answer = (
        _links.OutsideProject if sys.version_info >= (3, 11) else TypeError
    )
    try:
        with pytest.raises(answer), _links.confined(root):
            shutil.rmtree("kept", dir_fd=fd)
    finally:
        os.close(fd)
    assert (theirs / "kept/f").read_bytes() == b"theirs"


def test_no_source_gives_rmtree_a_handler():
    """What a handler does inside an `rmtree` is taken for a step of it, so
    jm passes none: the standard library's follows no link."""
    src = Path(_links.__file__).parent
    calls = [
        node
        for path in src.glob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and getattr(node.func, "attr", getattr(node.func, "id", ""))
        == "rmtree"
    ]
    assert calls
    for call in calls:
        assert len(call.args) == 1, ast.unparse(call)
        assert {k.arg for k in call.keywords} <= {"ignore_errors"}, (
            ast.unparse(call)
        )


@pytest.mark.skipif(
    os.open not in os.supports_dir_fd, reason="no dir_fd on this platform"
)
def test_a_descriptor_of_a_followed_directory_is_written(tmp_path):
    root, fast = tmp_path / "p", tmp_path / "fast"
    root.mkdir()
    fast.mkdir()
    (root / "build").symlink_to(fast, target_is_directory=True)
    fd = os.open(fast, os.O_RDONLY)
    try:
        with _links.confined(root):
            os.mkdir("made", dir_fd=fd)
    finally:
        os.close(fd)
    assert (fast / "made").is_dir()


def test_a_descriptor_that_cannot_be_placed_is_refused(tmp_path, monkeypatch):
    root, theirs = _probe_tree(tmp_path)
    monkeypatch.setattr(_links, "_directory_of", lambda fd: None)
    fd = os.open(root / "d", os.O_RDONLY)
    try:
        with pytest.raises(_links.OutsideProject), _links.confined(root):
            os.unlink("f", dir_fd=fd)
    finally:
        os.close(fd)
    assert (root / "d/f").is_file()


@pytest.mark.parametrize("call", [os.rename, os.replace])
def test_a_file_renamed_into_place_is_one_jm_made(eng, call):
    from just_makeit import _undo

    (eng / "build").mkdir()
    (eng / "waiting.json").symlink_to("build/made.json")
    with _links.confined(eng):
        undo = _undo.Undo(eng)
        (eng / "build/tmp").write_bytes(b"jm")
        call(eng / "build/tmp", eng / "build/made.json")
        undo.rollback()
    assert not (eng / "build/made.json").exists()


def test_no_source_names_a_file_by_a_directory_descriptor():
    """The write hook is given a path; one relative to a descriptor would be
    asked about from the wrong place."""
    src = Path(_links.__file__).parent
    found = {
        path.name
        for path in src.glob("*.py")
        # `_links` is what places one.
        if path.name != "_links.py"
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.keyword)
        and node.arg in ("dir_fd", "src_dir_fd", "dst_dir_fd")
    }
    assert found == set()


@pytest.mark.parametrize("at", ["build/db.json", "native/made.json"])
@pytest.mark.parametrize("who", ["another program", "jm"])
def test_a_failed_command_deletes_only_what_it_made_behind_a_dangling_link(
    eng, monkeypatch, at, who
):
    """An IDE configuring ``build/`` while a command runs makes the file a
    dangling link was waiting for; that file is not jm's to remove."""
    from just_makeit import _undo

    (eng / "build").mkdir()
    (eng / "waiting.json").symlink_to(at)
    with _links.confined(eng):
        undo = _undo.Undo(eng)
        with monkeypatch.context() as unseen:
            if who == "another program":
                unseen.setattr(_links, "_root", None)
            (eng / at).write_bytes(b"made")
        undo.rollback()
    assert (eng / at).exists() == (who == "another program")
    assert (eng / "waiting.json").is_symlink()


def test_naming_a_new_project_does_not_outlive_the_guard(tmp_path):
    """A guard opened without `confined` (a caller of the Python API, a
    test) must not leave every later command in the process confined to the
    directory it named: order-dependent failures in unrelated tests."""
    from just_makeit import _undo

    assert _links.project() is None
    with pytest.raises(RuntimeError):
        with _undo.guard(None, creates=True):
            _undo.creating(tmp_path / "new")
            assert _links.project() == os.path.realpath(tmp_path / "new")
            raise RuntimeError("the command failed")
    assert _links.project() is None
    with _links.confined(tmp_path):
        with _undo.guard(None, creates=True):
            _undo.creating(tmp_path / "other")
        assert _links.project() == os.path.realpath(tmp_path)


def test_the_rollback_runs_confined_to_the_project_it_puts_back(
    tmp_path, monkeypatch
):
    """The guard gives the old project back AFTER the rollback: the put-back
    of a created project writes inside it, and that is asked of it. Given
    back first, a rollback through a link out of the new project would be
    unasked."""
    from just_makeit import _undo

    seen = []
    real = _undo.Undo.rollback

    def spy(self):
        seen.append(_links.project())
        return real(self)

    monkeypatch.setattr(_undo.Undo, "rollback", spy)
    new = tmp_path / "new"
    with _links.confined(tmp_path):
        with pytest.raises(RuntimeError):
            with _undo.guard(None, creates=True):
                _undo.creating(new)
                new.mkdir()
                raise RuntimeError("the command failed")
        after = _links.project()
    assert seen == [os.path.realpath(new)]
    assert after == os.path.realpath(tmp_path)


def test_an_inner_guard_leaves_the_outer_ones_record(tmp_path):
    """Guards nest: the inner one puts the outer record back when it
    leaves, so what the outer recorded is still rolled back."""
    from just_makeit import _undo

    outer, inner = tmp_path / "outer", tmp_path / "inner"
    for d in (outer, inner):
        d.mkdir()
        (d / "f.txt").write_text("before", encoding="utf-8")
    with pytest.raises(RuntimeError):
        with _undo.guard(outer):
            (outer / "f.txt").write_text("changed", encoding="utf-8")
            with _undo.guard(inner):
                (inner / "f.txt").write_text("changed", encoding="utf-8")
                _undo.commit()
            assert _undo._active is not None and _undo._active.root == outer
            raise RuntimeError("the outer command failed")
    assert (outer / "f.txt").read_text(encoding="utf-8") == "before"
    assert (inner / "f.txt").read_text(encoding="utf-8") == "changed"
    assert _undo._active is None and _undo._awaiting_root is False


def test_a_put_back_that_breaks_does_not_replace_the_commands_error(
    tmp_path, monkeypatch, capsys
):
    """Any failure of the put-back, not only an `OSError`, is one more line
    and not the error the user sees."""
    from just_makeit import _undo

    def bug(self):
        raise KeyError("a bug in the put-back")

    monkeypatch.setattr(_undo.Undo, "rollback", bug)
    with pytest.raises(RuntimeError, match="the command failed"):
        with _undo.guard(tmp_path):
            raise RuntimeError("the command failed")
    out = capsys.readouterr().out
    assert f"could not put back {tmp_path}: KeyError" in out, out
    assert "left behind" in out, out


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="root, and Windows, write to a read-only file",
)
@pytest.mark.parametrize("what", ["read-only", "swapped", "link", "new"])
def test_one_path_that_cannot_be_put_back_leaves_the_rest_put_back(
    tmp_path, capsys, what
):
    """Another program changes one path while the command runs: the first its
    step of the put-back comes to, with three more after it. Each of those is
    restored, and so is every step after, and the one is named."""
    from just_makeit import _undo

    root, theirs = tmp_path / "p", tmp_path / "theirs"
    theirs.mkdir()
    (theirs / "x").write_bytes(_THEIRS)
    dirs = [root / f"d{i}" for i in range(4)]
    # A link to a file is recorded as both, and named once.
    target = "f" if what == "link" else "../keep"
    for d in dirs:
        d.mkdir(parents=True)
        (d / "f").write_bytes(b"before")
        (d / "l").symlink_to(target)
    (root / "gone").mkdir()
    (root / "keep").mkdir()
    shut = root / "d0"
    try:
        with pytest.raises(RuntimeError, match="the command's own"):
            with _links.confined(root), _undo.guard(root):
                for d in dirs:
                    (d / "f").write_bytes(b"changed")
                    (d / "l").unlink()
                (root / "gone").rmdir()
                for name in ("a_new", "b_new", "c_new"):
                    (root / name).mkdir()
                    (root / name / "x").write_bytes(b"jm")
                victim = next(iter(_undo._active._files))
                if what == "read-only":
                    victim.chmod(0o400)
                elif what == "swapped":
                    victim.unlink()
                    victim.symlink_to(theirs / "x")
                else:
                    victim = root / "a_new/x"
                    if what == "link":
                        victim = next(iter(_undo._active._links))
                    shut = victim.parent
                    shut.chmod(0o500)
                raise RuntimeError("the command's own")
    finally:
        shut.chmod(0o700)
    out = capsys.readouterr().out
    named = [x for x in out.splitlines() if "could not put back" in x]
    assert len(named) == 1, out
    (named,) = named
    assert f"put back {victim}: " in named, out
    assert named.endswith("; it is left behind."), out
    assert "what is named above is not as it was." in out
    assert "the project is as it was" not in out

    for d in dirs:
        if d / "f" != victim:
            assert (d / "f").read_bytes() == b"before", out
        if d / "l" != victim:
            assert os.readlink(d / "l") == target, out
    assert (root / "a_new").exists() == (what == "new")
    assert not (root / "b_new").exists() and not (root / "c_new").exists()
    assert (root / "gone").is_dir()
    assert _bytes_of(theirs) == {"x": _THEIRS}


@pytest.mark.parametrize("linked", ["files", "refused"])
def test_a_project_reached_through_a_linked_parent(tmp_path, linked):
    """The root spelled through an alias: the same project, the same rule."""
    (tmp_path / "real").mkdir()
    (tmp_path / "alias").symlink_to("real", target_is_directory=True)
    _ok(tmp_path / "alias", "new", "p", "--object", "eng")
    root, spelled = tmp_path / "real/p", tmp_path / "alias/p"
    ext = "native/src/eng/eng_ext.c"
    if linked == "files":
        _own_files(root, _held(root))
        _ok(spelled, "apply")
        _ok(spelled, "status")
    else:
        target = _outside(root, ext)
        target.write_bytes(b"stale\n")
        r = run_cli("apply", cwd=spelled)
        assert r.returncode == 1 and "outside the project" in r.stderr
        assert target.read_bytes() == b"stale\n"
        # Either spelling of the path, against either of the root.
        for path in (root / ext, spelled / ext):
            for at in (root, spelled):
                assert _links.escapes(path, at) is not None, (path, at)


# ── What main added since ────────────────────────────────────────────────────


@pytest.mark.parametrize("linked", ["the directory", "the file"])
@pytest.mark.parametrize(
    "spelled",
    ["${CMAKE_SOURCE_DIR}/vendor/m2.c", "../../../vendor/m2.c"],
    ids=["from the root", "relative"],
)
def test_a_listed_source_linked_in_from_outside_is_read(
    tmp_path, linked, spelled
):
    """gh-2942 reads a source the core library lists before saying a symbol
    is undefined. A linked one is the project's, and reading it is allowed:
    skipped, `status --check` reports a definition that is there."""
    from test_gh2942_status_reports_unbuildable import _with_extra_source

    root = _with_extra_source(
        tmp_path,
        spelled,
        '#include "o/o_core.h"\nfloat\no_m2(o_state_t *state)\n'
        "{\n    (void)state;\n    return 0.0f;\n}\n",
    )
    rel = "vendor" if linked == "the directory" else "vendor/m2.c"
    theirs = tmp_path / "theirs"
    theirs.mkdir()
    shutil.move(root / rel, theirs / Path(rel).name)
    (root / rel).symlink_to(theirs / Path(rel).name)

    apply = run_cli("apply", cwd=root)
    assert apply.returncode == 0, apply.stdout + apply.stderr
    assert "does not define" not in apply.stderr, apply.stderr
    s = run_cli("status", "--check", cwd=root)
    assert "UNDEFINED" not in s.stdout, s.stdout


# ── The declarations ─────────────────────────────────────────────────────────


def test_jm_writes_only_under_the_directories_it_follows(tmp_path):
    """A linked directory is followed under `JM_DIRS`; a top directory jm
    creates that is missing there would not be, and a failed command could
    not put back what it wrote behind it."""
    made = set()
    for n, shape in enumerate(G.SHAPES.values()):
        (tmp_path / str(n)).mkdir()
        root = G._build(tmp_path / str(n), shape)
        _ok(root, "ci")
        made |= {p.name for p in root.iterdir() if p.is_dir()}
    assert made - _links.JM_DIRS == set()


#: What lists a directory. The name counts, so an alias or a `map` over it
#: is seen as well as a call. `copytree` lists everything it copies; `fwalk`
#: is `walk` by descriptor.
_LISTS = frozenset(
    {
        "glob",
        "iglob",
        "rglob",
        "iterdir",
        "listdir",
        "scandir",
        "walk",
        "fwalk",
        "copytree",
    }
)

#: The modules whose listing functions are imported by name.
_LISTING_MODULES = ("os", "glob", "shutil")

_JMS = "jm's own tree: its examples, or a replay it rendered"
_NAMES_ONLY = "asks what is there, and reads nothing it finds"
_LINKS_ARE_ITS = "deletes or moves entries, so it must meet every link"

#: ``(file, function, name) -> (how many, why not through `_links`)``: every
#: place a directory is listed other than through `_links`.
_LISTS_OWN = {
    ("_adopt.py", "packaging_survey", "glob"): (1, _JMS),
    ("_apply.py", "_owned_scaffolds", "glob"): (1, _JMS),
    ("_apply.py", "_apply_manifest", "copytree"): (1, _JMS),
    ("_status.py", "run", "copytree"): (
        1,
        "copies the private snapshot `LK.copytree` made of the project",
    ),
    ("_scratch.py", "_sweep", "scandir"): (
        1,
        "lists the temporary directory, not a project",
    ),
    ("_example.py", "_discover", "iterdir"): (1, _JMS),
    ("_vsexample.py", "_check_names_against_presets", "glob"): (2, _JMS),
    ("_app.py", "remove", "iterdir"): (1, _NAMES_ONLY),
    ("_apply.py", "_relocate_native", "iterdir"): (1, _NAMES_ONLY),
    ("_new.py", "run", "iterdir"): (1, _NAMES_ONLY),
    ("_remove.py", "_prune_native_dirs", "iterdir"): (1, _NAMES_ONLY),
    ("_remove.py", "_prune_parent_packages", "iterdir"): (1, _NAMES_ONLY),
    ("_undo.py", "prune", "iterdir"): (1, _NAMES_ONLY),
    ("_remove.py", "_deleted_files", "walk"): (
        1,
        "names what `_rm` deletes, a link by its own name and never "
        "followed; the plan it walks was listed through `_links`",
    ),
    ("_remove.py", "_rm_tree_keeping_hooks", "iterdir"): (1, _LINKS_ARE_ITS),
    ("_remove.py", "_own_part", "iterdir"): (1, _LINKS_ARE_ITS),
    ("_regenerate.py", "_set_links_aside", "walk"): (1, _LINKS_ARE_ITS),
    ("_undo.py", "_remove_owned", "walk"): (1, _LINKS_ARE_ITS),
    ("_upgrade.py", "_prefix_headers", "iterdir"): (2, _LINKS_ARE_ITS),
    ("_incpath.py", "src_dirs", "iterdir"): (1, "keeps directories only"),
}


def _listings(tree: ast.AST) -> "list[tuple[str, str]]":
    """``(function, name)`` for each way *tree* lists a directory without
    `_links`: any ``.glob``, ``.iterdir`` and the rest that is not ``LK``'s
    (``ast.walk`` lists none), called or only named, and any such name
    imported bare.

    A ``glob`` asked for ``**`` (or ``recursive=True``) is named
    ``glob(**)``: it is a different listing from a flat one, and an entry
    allowed for the flat one does not excuse it.
    """
    found = []
    deep = {
        id(node.func)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and (
            any("**" in ast.dump(a) for a in node.args[:1])
            or any(
                k.arg == "recursive"
                and isinstance(k.value, ast.Constant)
                and k.value.value
                for k in node.keywords
            )
        )
    }

    def visit(node, fn):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn = node.name
        if (
            isinstance(node, ast.Attribute)
            and node.attr in _LISTS
            and not (_is_name(node.value, "LK") or _is_name(node.value, "ast"))
        ):
            found.append(
                (fn, node.attr + ("(**)" if id(node) in deep else ""))
            )
        if (
            isinstance(node, ast.ImportFrom)
            and node.module in _LISTING_MODULES
        ):
            found.extend((fn, a.name) for a in node.names if a.name in _LISTS)
        for child in ast.iter_child_nodes(node):
            visit(child, fn)

    visit(tree, "<module>")
    return found


def _is_name(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


@pytest.mark.parametrize(
    "body, name",
    [
        ("for p in d.glob('*.c'):\n        p.read_text()", "glob"),
        ("return sorted(d.iterdir())", "iterdir"),
        ("return d.rglob('*')", "rglob"),
        ("return os.listdir(d)", "listdir"),
        ("return os.scandir(d)", "scandir"),
        ("return os.walk(d)", "walk"),
        ("return map(Path.iterdir, d)", "iterdir"),
        ("find = d.glob\n    return find('*')", "glob"),
        ("from glob import glob\n    return glob(d)", "glob"),
        ("return os.fwalk(d)", "fwalk"),
        ("return shutil.copytree(d, e)", "copytree"),
        ("from shutil import copytree\n    return copytree(d, e)", "copytree"),
        ("from os import fwalk as w\n    return w(d)", "fwalk"),
        ("return d.glob('**/*.c')", "glob(**)"),
        ("return glob.glob(d, recursive=True)", "glob(**)"),
        ("return d.glob(f'{x}/**/y')", "glob(**)"),
    ],
)
def test_the_listing_gate_sees_each_shape(body, name):
    assert _listings(ast.parse(f"def f(d):\n    {body}")) == [("f", name)]
    through = (
        "def f(d):\n    return LK.files(d, '*'), ast.walk(d),"
        " LK.copytree(d, e), LK.rglob(d, '*'), LK.walk(d)"
    )
    assert _listings(ast.parse(through)) == []


def test_an_allowed_glob_made_recursive_is_a_new_listing():
    """The table allows the flat one; ``**`` is not it."""
    flat = "def f(d):\n    return d.glob('*.toml')"
    deep = "def f(d):\n    return d.glob('**/*.toml')"
    assert _listings(ast.parse(flat)) == [("f", "glob")]
    assert _listings(ast.parse(deep)) == [("f", "glob(**)")]


def test_every_directory_listing_goes_through_links():
    """`glob` and `iterdir` list a link whose target is missing, so a reader
    of what they return meets a file that is not there; `rglob` and
    `os.walk` also pass a linked directory by. Whether a result is read is
    not decided from the source: every listing is `_links`'s, or is named
    above with its reason."""
    src = Path(_links.__file__).parent
    found = Counter(
        (path.relative_to(src).as_posix(), fn, name)
        for path in sorted(src.rglob("*.py"))
        if path.name != "_links.py"
        and path.relative_to(src).parts[0] not in ("examples", "templates")
        for fn, name in _listings(ast.parse(path.read_text(encoding="utf-8")))
    )
    assert dict(found) == {k: n for k, (n, _why) in _LISTS_OWN.items()}


@pytest.mark.parametrize("is_c", [False, True], ids=["python", "c"])
def test_a_dangling_snapshot_does_not_hide_the_baseline(tmp_path, is_c):
    """`jm bench` compares against the latest snapshot by name; a link with
    nothing behind it is not one."""
    suffix = "-c.json" if is_c else ".json"
    (tmp_path / f"20260101T000000Z{suffix}").write_text(
        '{"benchmarks": []}', encoding="utf-8"
    )
    (tmp_path / f"20260201T000000Z{suffix}").symlink_to("no/such/target")

    assert _bench._baseline_snapshot(tmp_path, is_c) == {"benchmarks": []}
    previous = _bench._prev_snapshot(tmp_path, "20260301T000000Z", is_c)
    assert previous == {"benchmarks": []}
