"""gh-2459 (part 2 of 2): under ``[project] layout = "nested"`` a
component's C follows its module.

gh-2427 put a component's header, test and bench under its module's path;
its C stayed in ``native/src/<name>/``. `_incpath.src_dir` is now
``native/src/<core_dir>`` -- ``native/src/<module package>/<name>`` under
nested, ``native/src/<name>`` in the flat and mirrored layouts -- and the
root wiring names that path. A switch, or a module ``package`` change, moves
the C file by file from where jm last put it -- computed from the record
`apply` keeps in the manifest (``applied_layout``, ``applied_package``;
`_incpath.applied`), never from a file in the tree.

GATES:

1. Every component's C (each object's, a module's own core with its
   functions and binding, a composer's) sits in its ``src_dir``, the root
   wiring names exactly those paths, and nothing is on record as having
   moved.
2. Switching flat <-> nested and mirrored <-> nested, each way, carries the
   author's C beside the core, a hook beside the CMakeLists and an edited
   test; `status --check` is clean at each step and the round trip is
   byte-identical.
3. Changing a module's ``package`` under nested moves its C, both ways.
4. A foreign tree in jm's own shapes -- a vendored ``native/src/third_party``
   holding a copy of jm's own rendered CMakeLists, wired by the author --
   is never a former place, in any layout: nothing is listed to move,
   `apply` moves and rewrites none of it, `status --check` is clean.
5. Removing a component whose source directory is an ancestor of another's
   leaves the other's C, and leaves no empty directory behind.
6. The record, not the tree (review of #2481): a component declared over
   a vendored directory carrying jm's hook line, or a verbatim copy of
   another jm project's (F1), and an empty submodule directory the author
   wires (F2), are never a former place, in any layout; nor is a module
   declared since the last `apply`. A flat project carries no record and
   returning to flat removes it; `jm script` never replays it; a project
   switched before the record moves only its C; a file jm has no record of
   placing is named, never moved.

The e2e build of a nested project (two objects, one depending on the other,
a module function, a standalone object) and of a composer with a bridge is
gh-2427's: its fixtures now scaffold the nested source tree, and
``test_the_nested_project_builds_and_imports`` /
``test_a_composer_bridge_lands_beside_its_core_under_nested`` build them,
run ``ctest`` and import them. Its oracle
(``test_nested_is_mirrored_with_the_module_directories_moved``) moves
``native/src/`` too.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit import _incpath as INC
from just_makeit import _libwiring
from test_gh2427_nested_layout import (
    _MODULE,
    _assert_settled,
    _author_edits,
    _composer_project,
    _declare,
    _builds,
    _digest,
    _jm,
    _scaffold,
)

_HELPER = "/* AUTHOR: a helper beside the core */\nint fir_helper(void);\n"
_HOOK = "# AUTHOR: my own CMake for fir's directory\n"


def _wired(root: Path) -> "set[str]":
    """The source directories jm's root wiring names."""
    text = (root / "CMakeLists.txt").read_text(encoding="utf-8")
    cfg = C.load(root)
    return {m.group(1) for m in _libwiring.jm_blocks(text, cfg)}


def _assert_in_place(root: Path) -> None:
    cfg = C.load(root)
    names = INC.native_names(cfg)
    for name in names:
        d = INC.src_path(root, name, cfg)
        assert (d / "CMakeLists.txt").is_file(), d
        assert INC.src_below(name, cfg) == INC.core_dir(name, cfg)
    deps = set(C.c_deps(cfg))
    assert _wired(root) - deps == {INC.src_below(n, cfg) for n in names}
    # Settled: the record is what is declared, so nothing has a former place.
    assert INC.relocations(root) == []


# ── 1. every component's C in its src_dir ───────────────────────────────────


@pytest.fixture(scope="module")
def nested(tmp_path_factory) -> Path:
    return _scaffold(tmp_path_factory.mktemp("nested"), "nested")


def test_every_component_s_c_sits_in_its_src_dir(nested):
    _assert_in_place(nested)
    package = C.module_package_resolved(C.load(nested), _MODULE)
    for name in ("fir", "gain", "rx_ss_burst"):
        assert INC.src_dir(name, nested) == f"native/src/{package}/{name}"
        assert not (nested / "native" / "src" / name).exists(), name
    # The module's own core and its function, and each object's binding
    # fragment, sit in the module's directory.
    module_dir = INC.src_path(nested, "rx_ss_burst")
    for f in (
        "rx_ss_burst_core.c",
        "clip.c",
        "rx_ss_burst_ext.c",
        "rx_ss_burst_ext_fir.c",
        "rx_ss_burst_ext_gain.c",
    ):
        assert (module_dir / f).is_file(), f
    # A standalone object does not move.
    assert INC.src_dir("amp", nested) == "native/src/amp"
    _jm(nested, "status", "--check")


def test_a_composer_s_c_sits_in_its_src_dir(tmp_path):
    root = _composer_project(tmp_path, "nested")
    _assert_in_place(root)
    assert INC.src_dir("playlist", root) == "native/src/playlist/playlist"
    # A c_dep is the author's, and stays where it is wired.
    assert (root / "native" / "src" / "backing" / "CMakeLists.txt").is_file()
    assert "backing" in _wired(root)
    _jm(root, "status", "--check")


@pytest.fixture(scope="module")
def mirrored(tmp_path_factory) -> Path:
    return _scaffold(tmp_path_factory.mktemp("mirrored"), "mirrored")


def test_a_nested_source_file_is_classified_as_its_flat_twin(nested, mirrored):
    """What `apply` may rewrite and what is the author's (`_createonly`) is
    asked of each file: a nested source file is answered as the same file
    in a layout that keeps one level -- the sacred ``_core.c`` stays the
    author's, the binding stays jm's."""
    from just_makeit import _createonly

    checked = 0
    for p in sorted((nested / "native" / "src").rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(nested).as_posix()
        twin = INC.src_layout_free(rel, nested)
        got = _createonly.classify(rel, nested)
        want = _createonly.classify(twin, mirrored)
        assert (got and got.kind) == (want and want.kind), rel
        checked += rel != twin
    assert checked >= 8, checked
    core = _createonly.classify(
        INC.src_rel("fir", "fir_core.c", nested), nested
    )
    assert core is not None and core.kind == _createonly.AUTHOR


def test_a_c_dep_never_nests(tmp_path):
    """A ``c_deps`` directory is the author's, wired where it is: a c_dep
    sharing a module member's name keeps ``native/src/<dep>``."""
    from just_makeit import _apply

    cfg = {
        "project": {"name": "p", "layout": "nested", "c_deps": ["fir"]},
        "module": {"rx": {"objects": ["fir"]}},
        "fir": {},
    }
    assert INC.src_dir("fir", cfg) == "native/src/rx/fir"
    text = (
        f"{_libwiring.COMPONENTS_SENTINEL}\n# ──\n\n"
        f"{_libwiring.MODULES_SENTINEL}\n# ──\n"
    )
    real, temp = tmp_path / "real.txt", tmp_path / "temp.txt"
    real.write_text(text, encoding="utf-8")
    temp.write_text(text, encoding="utf-8")
    _apply._splice_cmake_components(real, temp, cfg)
    assert INC.c_dep_line("fir") in real.read_text(encoding="utf-8")
    assert "native/src/rx/fir" not in real.read_text(encoding="utf-8")


# ── 2. switching carries the author's C, both ways ─────────────────────────


def _native(root: Path) -> "dict[str, str]":
    """:func:`_digest` of the C tree and the root wiring: a ``package``
    change also moves the module's Python, which is not this gate's."""
    return {
        k: v
        for k, v in _digest(root).items()
        if k.startswith("native/") or k == "CMakeLists.txt"
    }


def _author_c(root: Path) -> None:
    """The author's own C beside fir's core, and its directory's hook."""
    d = INC.src_path(root, "fir")
    (d / "fir_helper.c").write_text(_HELPER, encoding="utf-8")
    (d / "fir_extra.cmake").write_text(_HOOK, encoding="utf-8")


def _assert_author_c(root: Path) -> None:
    d = INC.src_path(root, "fir")
    assert (d / "fir_helper.c").read_text(encoding="utf-8") == _HELPER
    assert (d / "fir_extra.cmake").read_text(encoding="utf-8") == _HOOK


@pytest.mark.parametrize("start", ["", "mirrored"])
def test_switching_to_nested_and_back_moves_the_c(tmp_path, start):
    root = _scaffold(tmp_path, start)
    _author_edits(root)
    _author_c(root)
    old = INC.src_rel("fir", "fir_helper.c", root)
    before = _digest(root)
    _assert_in_place(root)

    _declare(root, "nested")
    cfg = C.load(root)
    assert INC.src_dir("fir", INC.applied(cfg)) == "native/src/fir"
    r = run_cli("status", cwd=root)
    assert old in r.stdout.split("SUPERSEDED", 1)[-1], r.stdout
    r = _jm(root, "apply")
    assert "Materialized 0 new file(s)" in r.stdout, r.stdout
    assert f"renamed {old} -> " in r.stdout
    assert INC.src_dir("fir", root) == "native/src/rx/ss/burst/fir"
    _assert_author_c(root)
    _assert_settled(root)
    _assert_in_place(root)

    _declare(root, start)
    _jm(root, "apply")
    _assert_author_c(root)
    _assert_settled(root)
    _assert_in_place(root)
    after = _digest(root)
    assert {k for k in after if after.get(k) != before.get(k)} | {
        k for k in before if k not in after
    } == set()


def test_upgrade_moves_the_c_too(tmp_path):
    root = _scaffold(tmp_path, "")
    _author_c(root)
    _declare(root, "nested")
    _jm(root, "upgrade")
    # Moved by `upgrade` alone; `apply` then rewires the root, as it
    # re-renders every glue file `upgrade` leaves.
    _assert_author_c(root)
    assert not (root / "native" / "src" / "fir").exists()
    _jm(root, "apply")
    _assert_author_c(root)
    _assert_in_place(root)
    _jm(root, "status", "--check")


def test_a_module_under_an_objects_own_name_moves_only_its_files(tmp_path):
    """An object ``fir`` of ``[module."fir.sub"]``: its flat ``native/src/fir``
    becomes an ancestor of its nested ``native/src/fir/sub/fir``. The files
    jm names after it move one by one -- never the directory into itself --
    and a file of the author's not named for it stays where it was."""
    root = tmp_path / "p"
    _jm(tmp_path, "new", "p")
    _jm(root, "module", "fir.sub")
    _jm(root, "object", "fir", "--module", "fir.sub")
    _jm(root, "apply")
    old = INC.src_path(root, "fir")
    (old / "fir_helper.c").write_text(_HELPER, encoding="utf-8")
    (old / "NOTES.md").write_text("mine\n", encoding="utf-8")
    _declare(root, "nested")
    _jm(root, "apply")
    new = INC.src_path(root, "fir")
    assert new == old / "sub" / "fir"
    assert (new / "fir_helper.c").read_text(encoding="utf-8") == _HELPER
    assert (new / "fir_core.c").is_file()
    assert not (old / "fir_core.c").exists()
    assert (old / "NOTES.md").read_text(encoding="utf-8") == "mine\n"
    _jm(root, "status", "--check")


# ── 3. a package change moves the C ─────────────────────────────────────────


def _set_package(root: Path, package: "str | None") -> None:
    frag = root / "modules" / "radio.toml"
    text = frag.read_text(encoding="utf-8")
    text = re.sub(r'^package = "[^"]*"\n', "", text, flags=re.M)
    if package:
        text = text.replace(
            "[module.radio]\n", f'[module.radio]\npackage = "{package}"\n', 1
        )
    frag.write_text(text, encoding="utf-8")


def test_changing_a_modules_package_moves_its_c(tmp_path):
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    _declare(root, "nested")
    _jm(root, "module", "radio")
    _jm(root, "object", "fir", "--module", "radio")
    _jm(root, "apply")
    assert (root / "modules" / "radio.toml").is_file()
    _author_c(root)
    before = _native(root)
    assert INC.src_dir("fir", root) == "native/src/radio/fir"

    _set_package(root, "front/end")
    cfg = C.load(root)
    was = INC.applied(cfg)
    assert INC.src_dir("fir", was) == "native/src/radio/fir"
    assert INC.src_dir("radio", was) == "native/src/radio/radio"
    _jm(root, "apply")
    assert INC.src_dir("fir", root) == "native/src/front/end/fir"
    _assert_author_c(root)
    assert not (root / "native" / "src" / "radio").exists()
    _assert_in_place(root)
    _jm(root, "status", "--check")

    _set_package(root, None)
    _jm(root, "apply")
    _assert_author_c(root)
    _assert_in_place(root)
    _jm(root, "status", "--check")
    assert _native(root) == before


# ── 4. a foreign tree is never a former place ───────────────────────────────


@pytest.mark.parametrize("layout", ["", "mirrored", "nested"])
def test_a_foreign_tree_in_jms_shape_is_never_a_former_place(tmp_path, layout):
    """A vendored ``native/src/third_party/`` the author wires: ``fir`` and
    ``amp`` hold a copy of jm's own rendered CMakeLists for that name --
    jm's hook line and all -- and ``dsp`` a CMakeLists of its own. In every
    layout a settled project's root wires each component where it is, so
    the root wiring records no former place and nothing moves; and when the
    project then switches layout, only jm's own directories move: the
    vendored ``dsp``, wired ahead of jm's line for the module, has no jm
    hook and is never taken for the module's old place."""
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    _declare(root, layout)
    _jm(root, "module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp")
    _jm(root, "object", "amp")
    _jm(root, "apply")
    tp = root / "native" / "src" / "third_party"
    for name in ("fir", "amp", "dsp"):
        d = tp / name
        d.mkdir(parents=True)
        if name == "dsp":
            (d / "CMakeLists.txt").write_text("# vendored\n", "utf-8")
        else:
            shutil.copy(
                INC.src_path(root, name) / "CMakeLists.txt",
                d / "CMakeLists.txt",
            )
        (d / f"{name}_core.c").write_text("/* vendored */\n", "utf-8")
        (d / f"{name}_helper.c").write_text("/* vendored */\n", "utf-8")
    top = root / "CMakeLists.txt"
    text = top.read_text(encoding="utf-8")
    # One wired at the end of the file, two at the end of jm's Components
    # run -- ahead of jm's own line for the module.
    text += "add_subdirectory(native/src/third_party/fir)\n"
    close = "\n# ── Modules"
    text = text.replace(
        close,
        "add_subdirectory(native/src/third_party/amp)\n"
        "add_subdirectory(native/src/third_party/dsp)\n" + close,
        1,
    )
    top.write_text(text, encoding="utf-8")
    foreign = {p: p.read_bytes() for p in tp.rglob("*") if p.is_file()}
    lines = [
        ln
        for ln in text.splitlines()
        if ln.startswith("add_subdirectory(native/src/third_party/")
    ]
    assert len(lines) == 3

    cfg = C.load(root)
    assert INC.relocations(root) == []
    assert {m.group(1) for m in _libwiring.jm_blocks(text, cfg)}.isdisjoint(
        {"third_party/fir", "third_party/amp", "third_party/dsp"}
    )
    _jm(root, "status", "--check")
    before = _digest(root)
    _jm(root, "apply")
    assert _digest(root) == before

    # Then a switch: jm's own directories move, the vendored tree does not.
    _declare(root, "" if layout == "nested" else "nested")
    cfg = C.load(root)
    was = INC.applied(cfg)
    for name in ("fir", "dsp"):
        assert INC.src_below(name, was) == INC.src_below(
            name, _with(cfg, layout)
        )
    _jm(root, "apply")
    for path, data in foreign.items():
        assert path.read_bytes() == data, path
    text = top.read_text(encoding="utf-8")
    for line in lines:
        assert text.count(line + "\n") == 1, line
    _assert_in_place(root)
    _jm(root, "status", "--check")


def _with(cfg: dict, layout: str) -> dict:
    """*cfg* declaring *layout* (``""``: none)."""
    project = {k: v for k, v in cfg["project"].items() if k != "layout"}
    if layout:
        project["layout"] = layout
    return {**cfg, "project": project}


# ── 5. remove takes only its own part ──────────────────────────────────────


def test_a_standalone_above_a_dotted_module_is_refused_here_too(tmp_path):
    """A standalone ``rx`` above every member of ``[module."rx.ss"]`` was the
    one shape that put a component's C below another's here. It no longer
    reaches `jm remove`: ``p/rx.so`` and the package ``p/rx/`` claim one
    Python name, so the pair is refused at the verb, tree unchanged, and
    at load (#2854). gh-2427's ``module-object`` case still nests one
    directory below another, and gates `_remove._own_part` for both trees.
    """
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    _declare(root, "nested")
    _jm(root, "object", "rx")
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    r = run_cli("module", "rx.ss", cwd=root)
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert "claim the Python name 'p.rx'" in " ".join(r.stderr.split())
    after = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert after == before
    _jm(root, "module", "rxx.ss")
    frag = root / "modules" / "rxx_ss.toml"
    text = frag.read_text(encoding="utf-8")
    assert text.count('"rxx.ss"') == 1
    frag.unlink()
    (root / "modules" / "rx_ss.toml").write_text(
        text.replace('"rxx.ss"', '"rx.ss"'), encoding="utf-8"
    )
    with pytest.raises(ValueError) as e:
        C.load(root)
    assert "claim the Python name 'p.rx'" in " ".join(str(e.value).split())


# ── 6. the record, not the tree (review of #2481) ──────────────────────────

_VENDOR_CMAKE = (
    "add_library(vendor_fir STATIC vendor_fir.c)\n"
    "# local tweaks, if any\n"
    "include(${CMAKE_CURRENT_LIST_DIR}/fir_extra.cmake OPTIONAL)\n"
)


@pytest.mark.parametrize("layout", ["", "mirrored", "nested"])
def test_a_newly_declared_component_never_takes_a_vendored_dir(
    tmp_path, layout
):
    """F1: the author vendors ``native/src/third_party/fir`` (its own target,
    jm's hook line at the end) and a verbatim copy of another jm project's
    ``fir`` directory, wires both, then declares ``fir`` with a dropped-in
    fragment. A component with no record has no former place: `apply`
    writes ``fir`` where it goes and touches none of theirs."""
    _jm(tmp_path, "new", "donor")
    donor = tmp_path / "donor"
    _jm(donor, "object", "fir")
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    _declare(root, layout)
    _jm(root, "object", "amp")
    _jm(root, "apply")
    tp = root / "native" / "src" / "third_party"
    (tp / "fir").mkdir(parents=True)
    (tp / "fir" / "CMakeLists.txt").write_text(_VENDOR_CMAKE, "utf-8")
    (tp / "fir" / "vendor_fir.c").write_text(
        "int vendor_fir(void) { return 42; }\n", "utf-8"
    )
    shutil.copytree(INC.src_path(donor, "fir"), tp / "donor_fir" / "fir")
    top = root / "CMakeLists.txt"
    top.write_text(
        top.read_text(encoding="utf-8")
        + "add_subdirectory(native/src/third_party/fir)\n"
        + "add_subdirectory(native/src/third_party/donor_fir/fir)\n",
        encoding="utf-8",
    )
    foreign = {p: p.read_bytes() for p in tp.rglob("*") if p.is_file()}
    shutil.copy(donor / "objects" / "fir.toml", root / "objects" / "fir.toml")
    assert INC.relocations(root) == []
    _jm(root, "apply")
    for path, data in foreign.items():
        assert path.read_bytes() == data, path
    assert sorted(p for p in tp.rglob("*") if p.is_file()) == sorted(foreign)
    text = top.read_text(encoding="utf-8")
    assert "add_subdirectory(native/src/third_party/fir)\n" in text
    assert "add_subdirectory(native/src/third_party/donor_fir/fir)\n" in text
    assert (INC.src_path(root, "fir") / "fir_core.c").is_file()
    _jm(root, "status", "--check")


@pytest.mark.parametrize("layout", ["", "mirrored", "nested"])
def test_an_empty_wired_directory_is_never_a_place_jm_left(tmp_path, layout):
    """F2: an uninitialised submodule -- an empty ``native/src/ext/amp`` --
    wired by the author, guarded and unguarded. A missing CMakeLists is not
    a record: `status` reports nothing stale, `apply` keeps the lines."""
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    _declare(root, layout)
    _jm(root, "module", "dsp")
    _jm(root, "object", "amp", "--module", "dsp")
    _jm(root, "apply")
    (root / "native" / "src" / "ext" / "amp").mkdir(parents=True)
    top = root / "CMakeLists.txt"
    top.write_text(
        top.read_text(encoding="utf-8")
        + "if(EXISTS ${CMAKE_SOURCE_DIR}/native/src/ext/amp/CMakeLists.txt)\n"
        + "  add_subdirectory(native/src/ext/amp)\nendif()\n"
        + "add_subdirectory(native/src/ext/amp)\n",
        encoding="utf-8",
    )
    before = top.read_bytes()
    r = run_cli("status", cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "STALE" not in r.stdout, r.stdout
    _jm(root, "apply")
    assert top.read_bytes() == before


def test_a_flat_project_carries_no_record(tmp_path):
    """The record is written only where it differs from the default, so a
    flat project's manifest is what it has always been; a nested one
    carries it, and returning to flat takes it out again."""
    root = _scaffold(tmp_path, "")
    texts = {p: p.read_text("utf-8") for p in root.rglob("*.toml")}
    for text in texts.values():
        assert INC.APPLIED_LAYOUT not in text
        assert INC.APPLIED_PACKAGE not in text
    _declare(root, "nested")
    _jm(root, "apply")
    cfg = C.load(root)
    assert cfg["project"][INC.APPLIED_LAYOUT] == "nested"
    assert (
        cfg["module"][_MODULE][INC.APPLIED_PACKAGE]
        == C.module_paths(_MODULE).pypath
    )
    _declare(root, "")
    _jm(root, "apply")
    assert {p: p.read_text("utf-8") for p in root.rglob("*.toml")} == texts


def test_script_does_not_replay_the_record(nested):
    """``applied_*`` are derived: the replayed project's own `apply`
    writes them, so `jm script` never emits them."""
    assert INC.APPLIED_LAYOUT in (nested / "just-makeit.toml").read_text(
        "utf-8"
    )
    r = _jm(nested, "script")
    assert "applied_" not in r.stdout, r.stdout


def _move_files(src: Path, dst: Path) -> None:
    """Move the files directly in *src* to *dst*, by hand: file by file,
    since a module's own directory can be the parent of its other place
    (``native/src/dsp`` and ``native/src/dsp/dsp``)."""
    dst.mkdir(parents=True, exist_ok=True)
    for f in [f for f in src.iterdir() if f.is_file()]:
        shutil.move(str(f), str(dst / f.name))
    if not any(src.iterdir()):
        src.rmdir()


def _before_the_record(root: Path) -> None:
    """*root*, a settled nested project, as a jm before the record left it
    (gh-2459): every component's C flat, its wiring flat, no ``applied_*``
    key -- so its C waits to move."""
    cfg = C.load(root)
    old = {}
    for name in INC.native_names(cfg):
        here = INC.src_path(root, name, cfg)
        flat = root / "native" / "src" / name
        if here != flat:
            _move_files(here, flat)
            old[INC.src_below(name, cfg)] = name
    top = root / "CMakeLists.txt"
    text = top.read_text(encoding="utf-8")
    for below, name in old.items():
        text = text.replace(
            f"add_subdirectory(native/src/{below})",
            f"add_subdirectory(native/src/{name})",
        )
    top.write_text(text, encoding="utf-8")
    for toml in root.rglob("*.toml"):
        toml.write_text(
            re.sub(
                r"^applied_\w+ = [^\n]*\n",
                "",
                toml.read_text("utf-8"),
                flags=re.M,
            ),
            encoding="utf-8",
        )


def test_a_project_switched_before_the_record_moves_only_its_c(tmp_path):
    """A nested project from jm 0.118: headers, tests and benches nested,
    C flat, no record. It reads as last applied flat, so nothing already
    nested is found at a flat place, and its C -- which 0.118 never nested
    -- moves on the first `apply`."""
    root = _scaffold(tmp_path, "nested")
    _before_the_record(root)
    headers = {p: p.read_bytes() for p in (root / INC.INC_DIR).rglob("*.h")}
    _jm(root, "apply")
    for path, data in headers.items():
        assert path.read_bytes() == data, path
    _assert_in_place(root)
    _jm(root, "status", "--check")


@pytest.mark.parametrize("prefix", [True, False])
def test_a_file_jm_has_no_record_of_is_named_not_moved(tmp_path, prefix):
    """A component moved by hand (or by a jm before the record) sits where
    jm never recorded putting it. jm moves nothing: with a C prefix the
    collision `apply` refuses says where the file is and where it goes
    (gh-2463); without one `status` advises the same."""
    _jm(tmp_path, "new", "p", *(() if prefix else ("--no-c-prefix",)))
    root = tmp_path / "p"
    _jm(root, "module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp")
    _jm(root, "apply")
    here = INC.src_path(root, "fir")
    _declare(root, "nested")
    _jm(root, "apply")
    nested_dir = INC.src_path(root, "fir")
    shutil.move(str(nested_dir), str(here))
    hint = (
        "native/src/fir/CMakeLists.txt belongs to `fir`, but jm has no"
        " record of placing it there, and the manifest puts it at"
        " native/src/dsp/fir/CMakeLists.txt"
    )
    if prefix:
        r = run_cli("apply", cwd=root)
        assert r.returncode != 0
        assert hint in " ".join(r.stderr.split()), r.stderr
        assert "already declares" not in r.stderr, r.stderr
    else:
        r = run_cli("status", cwd=root)
        assert "ADVICE (1)" in r.stdout, r.stdout
        assert "? native/src/fir/CMakeLists.txt" in r.stdout
    assert here.is_dir() and not nested_dir.exists()


@pytest.mark.parametrize("change", ["package", "layout"])
def test_a_module_declared_since_the_last_apply_has_no_former_place(
    tmp_path, change
):
    """F1 for modules: in a nested project jm has recorded, the author
    vendors another jm project's ``gainv`` at ``native/src/third_party/
    gainv`` -- the very place a nested module ``third_party`` puts it --
    then declares that module, holding a ``gainv``, packaged elsewhere or
    with the project switched back to flat (and that switch applied). The
    module carries no ``applied_package``: no record, so no former place,
    and the vendored copy stays."""
    _jm(tmp_path, "new", "donor")
    donor = tmp_path / "donor"
    _jm(donor, "object", "gainv")
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    _declare(root, "nested")
    _jm(root, "module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp")
    _jm(root, "apply")
    vendored = root / "native" / "src" / "third_party" / "gainv"
    shutil.copytree(INC.src_path(donor, "gainv"), vendored)
    foreign = {p: p.read_bytes() for p in vendored.rglob("*") if p.is_file()}
    top = root / "CMakeLists.txt"
    line = "add_subdirectory(native/src/third_party/gainv)\n"
    top.write_text(top.read_text(encoding="utf-8") + line, encoding="utf-8")
    if change == "package":
        _jm(root, "module", "third_party", "--package", "vend")
        want = "native/src/vend/gainv"
    else:
        # The switch is applied first: with files waiting to move, every
        # other mutating command refuses (`_cli`).
        _declare(root, "")
        _jm(root, "apply")
        _jm(root, "module", "third_party")
        want = "native/src/gainv"
    _jm(root, "object", "gainv", "--module", "third_party")
    # Created by the command under the record's layout, it is on record at
    # its place (`package`); created in a flat project, there is no record
    # to be on (`layout`). Either way it has no former place.
    if change == "package":
        assert INC.placed(root, "gainv") is True
    else:
        assert INC.APPLIED_LAYOUT not in C.load(root)["project"]
        assert INC.placed(root, "gainv") is None
    _jm(root, "apply")
    for path, data in foreign.items():
        assert path.read_bytes() == data, path
    assert INC.src_dir("gainv", root) == want
    assert (INC.src_path(root, "gainv") / "gainv_core.c").is_file()
    assert top.read_text(encoding="utf-8").count(line) == 1
    assert "gainv" not in INC.unplaced(root)


# ── 7. jm writes, and moves, only what it can show is its own ─────────────

_VENDOR_ONLY = "add_library(vendor_fir STATIC vendor_fir.c)\n"


def _vendor(
    root: Path,
    below: str,
    kind: str = "vendorfir",
    donor: "Path | None" = None,
) -> dict:
    """A vendored ``native/src/<below>/``, wired by the author; returns its
    bytes, to compare after. Every shape here names files the way jm names
    ``fir``'s, so nothing but jm's own render can tell it from jm's:

    - ``vendorfir``: its own target over ``fir_ext.c`` / ``fir_taps.c``;
    - ``fir_core``: a library that happens to be called ``fir_core``;
    - ``donor``: a verbatim copy of another jm project's ``fir``.
    """
    d = root / "native" / "src" / below
    if kind == "donor":
        shutil.copytree(INC.src_path(donor, "fir"), d)
    else:
        d.mkdir(parents=True)
        lib = "vendorfir" if kind == "vendorfir" else "fir_core"
        (d / "CMakeLists.txt").write_text(
            f"add_library({lib} STATIC fir_ext.c fir_taps.c)\n"
            f"target_include_directories({lib} PUBLIC"
            " ${CMAKE_CURRENT_LIST_DIR})\n",
            "utf-8",
        )
        (d / "fir_ext.c").write_text(
            "int fir_ext_gain(void){return 1;}\n", "utf-8"
        )
        (d / "fir_taps.c").write_text(
            "int fir_taps(void){return 2;}\n", "utf-8"
        )
    top = root / "CMakeLists.txt"
    top.write_text(
        top.read_text("utf-8") + f"add_subdirectory(native/src/{below})\n",
        encoding="utf-8",
    )
    return {p: p.read_bytes() for p in d.rglob("*") if p.is_file()}


def _untouched(root: Path, foreign: dict, below: str) -> None:
    for path, data in foreign.items():
        assert path.read_bytes() == data, path
    d = root / "native" / "src" / below
    assert sorted(p for p in d.rglob("*") if p.is_file()) == sorted(foreign)
    line = f"add_subdirectory(native/src/{below})\n"
    assert (root / "CMakeLists.txt").read_text("utf-8").count(line) == 1


@pytest.mark.parametrize(
    "layout,kind,how",
    [
        (lay, kind, how)
        for lay in ("", "mirrored", "nested")
        for kind in ("vendorfir", "fir_core", "header")
        for how in ("cli", "fragment")
    ]
    # At `jm object` a verbatim copy of another project's `fir` is refused
    # too; declared by a fragment, a copy holding `fir_core.c` is the one
    # shape jm cannot tell from a component it placed (a known limit, in the
    # PR).
    + [(lay, "donor", "cli") for lay in ("", "mirrored", "nested")],
)
def test_a_new_place_holding_a_vendored_dir_is_refused(
    tmp_path, layout, how, kind
):
    """R1: the place a new component goes already holds the author's files
    -- under nested ``native/src/<package>/`` overlaps names like
    ``third_party``. Whatever they are named, and whatever their CMakeLists
    says, they are not what jm renders there: jm refuses, naming them, and
    writes nothing, whether the component comes from `jm object` or a
    fragment. ``header``: a vendored ``fir_core.h`` carrying exactly the
    guard jm would write, in a project with no C prefix."""
    _jm(tmp_path, "new", "donor", "--no-c-prefix")
    _jm(tmp_path / "donor", "object", "fir")
    _jm(tmp_path, "new", "p", "--no-c-prefix")
    root = tmp_path / "p"
    _declare(root, layout)
    _jm(root, "object", "amp")
    _jm(root, "module", "tp", "--package", "third_party")
    _jm(root, "apply")
    probe = C.with_module_member(C.load(root), "tp", "fir")
    below = INC.src_below("fir", probe)
    if kind == "header":
        from just_makeit import _csym

        vh = INC.core_h(root, "fir", probe)
        vh.parent.mkdir(parents=True, exist_ok=True)
        guard = _csym.upper(probe, "fir") + "_CORE_H"
        vh.write_text(
            f"#ifndef {guard}\n#define {guard}\n/* VENDOR */\n#endif\n",
            "utf-8",
        )
        foreign = {vh: vh.read_bytes()}
        named = INC.rel(INC.core_dir("fir", probe), probe)
    else:
        foreign = _vendor(root, below, kind, tmp_path / "donor")
        named = f"native/src/{below}/"
    if how == "cli":
        r = run_cli("object", "fir", "--module", "tp", cwd=root)
    else:
        frag = root / "objects" / "fir.toml"
        frag.write_text(
            (tmp_path / "donor" / "objects" / "fir.toml").read_text("utf-8"),
            encoding="utf-8",
        )
        mod = root / "modules" / "tp.toml"
        mod.write_text(
            re.sub(
                r"^objects = \[\]",
                'objects = ["fir"]',
                mod.read_text("utf-8"),
                flags=re.M,
            ),
            encoding="utf-8",
        )
        assert re.search(r'^objects = \["fir"\]', mod.read_text("utf-8"), re.M)
        r = run_cli("apply", cwd=root)
    assert r.returncode != 0, r.stdout
    text = " ".join(r.stderr.split())
    assert named in text, text
    assert "its own" in text, text
    for path, data in foreign.items():
        assert path.read_bytes() == data, path
    if kind != "header":
        _untouched(root, foreign, below)


@pytest.mark.parametrize("case", ["package", "layout"])
def test_a_record_pointing_at_a_vendored_dir_is_refused(tmp_path, case):
    """N2: a hand-edited (or stale) record names a vendored directory as a
    component's former place. jm checks the record against the tree first:
    the CMakeLists there is not the one jm renders, so it refuses, naming
    both places and the record, and moves and strips nothing."""
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    _declare(root, "nested" if case == "package" else "mirrored")
    _jm(root, "module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp")
    _jm(root, "apply")
    core = INC.src_path(root, "fir") / "fir_core.c"
    core.write_text(core.read_text("utf-8") + "/* AUTHOR */\n", "utf-8")
    frag = root / "modules" / "dsp.toml"
    if case == "package":
        foreign = _vendor(root, "third_party/fir")
        frag.write_text(
            re.sub(
                r'^applied_package = "[^"]*"',
                'applied_package = "third_party"',
                frag.read_text("utf-8"),
                flags=re.M,
            ),
            encoding="utf-8",
        )
        below = "third_party/fir"
    else:
        foreign = _vendor(root, "dsp/fir")
        top = root / "just-makeit.toml"
        top.write_text(
            top.read_text("utf-8").replace(
                'applied_layout = "mirrored"', 'applied_layout = "nested"'
            ),
            encoding="utf-8",
        )
        frag.write_text(
            frag.read_text("utf-8").replace(
                "[module.dsp]\n", '[module.dsp]\napplied_package = "dsp"\n'
            ),
            encoding="utf-8",
        )
        below = "dsp/fir"
    # ...and a vendored header where that record puts fir's.
    vh = INC.header_root(root) / below / "fir_core.h"
    vh.parent.mkdir(parents=True, exist_ok=True)
    vh.write_text(
        "#ifndef VENDOR_FIR_H\n#define VENDOR_FIR_H\n#endif\n", "utf-8"
    )
    foreign[vh] = vh.read_bytes()
    before = _digest(root)
    for cmd in ("status", "apply"):
        r = run_cli(cmd, cwd=root)
        assert r.returncode != 0, (cmd, r.stdout)
        text = " ".join((r.stdout + r.stderr).split())
        assert f"last placed `fir` at native/src/{below}/" in text, text
        assert "The record may be stale" in text, text
        assert "Merge anything" not in text, text
    assert _digest(root) == before
    # `upgrade` makes the same moves, so it asks the same check first.
    r = run_cli("upgrade", cwd=root)
    assert r.returncode != 0, r.stdout
    assert "The record may be stale" in " ".join(r.stderr.split())
    for path, data in foreign.items():
        assert path.read_bytes() == data, path
    assert core.read_text("utf-8").endswith("/* AUTHOR */\n")


def test_a_package_changed_before_the_first_apply_names_the_fix(tmp_path):
    """N3: a nested project last applied by a jm before the record (its C
    flat, no record) whose package changed before its first apply here.
    jm cannot show the flat directory's CMakeLists is what it renders for
    either package, so it refuses -- saying to apply once before changing
    the package -- instead of a C-prefix collision."""
    root = _scaffold(tmp_path, "nested")
    cfg = C.load(root)
    package = C.module_package_resolved(cfg, _MODULE)
    for name in INC.native_names(cfg):
        here = INC.src_path(root, name, cfg)
        flat = root / "native" / "src" / name
        if here != flat:
            shutil.move(str(here), str(flat))
    top = root / "CMakeLists.txt"
    top.write_text(
        top.read_text("utf-8").replace(
            f"native/src/{package}/", "native/src/"
        ),
        encoding="utf-8",
    )
    for toml in root.rglob("*.toml"):
        toml.write_text(
            re.sub(
                r"^applied_\w+ = [^\n]*\n",
                "",
                toml.read_text("utf-8"),
                flags=re.M,
            ),
            encoding="utf-8",
        )
    frag = root / "modules" / f"{C.module_paths(_MODULE).cname}.toml"
    frag.write_text(
        frag.read_text("utf-8").replace(
            f'[module."{_MODULE}"]\n',
            f'[module."{_MODULE}"]\npackage = "front"\n',
        ),
        encoding="utf-8",
    )
    assert 'package = "front"' in frag.read_text("utf-8")
    before = _digest(root)
    r = run_cli("apply", cwd=root)
    assert r.returncode != 0
    text = " ".join(r.stderr.split())
    assert "jm has no record of placing" in text, text
    assert "run `jm apply` once on this version" in text, text
    assert "choose another c_prefix" not in text, text
    assert _digest(root) == before


def test_a_package_a_merge_dropped_is_named_not_collided(tmp_path):
    """N3: a merge keeps one side's module table, so the package the files
    sit under is in no manifest and no record. jm moves nothing; the
    refusal names where each file is (found by its content, as advice) and
    where the manifest puts it -- not a C-prefix collision."""
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    _declare(root, "nested")
    _jm(root, "module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp")
    _jm(root, "apply")
    frag = root / "modules" / "dsp.toml"
    plain = frag.read_text("utf-8")
    frag.write_text(
        plain.replace("[module.dsp]\n", '[module.dsp]\npackage = "front"\n'),
        encoding="utf-8",
    )
    _jm(root, "apply")
    frag.write_text(plain, encoding="utf-8")  # the other side's table
    r = run_cli("apply", cwd=root)
    assert r.returncode != 0
    text = " ".join(r.stderr.split())
    assert "native/src/front/fir/CMakeLists.txt belongs to `fir`" in text, text
    assert "choose another c_prefix" not in text, text


def test_only_refuses_while_files_wait_to_move(tmp_path):
    """N4: moving is a whole-project step, recorded by a full apply;
    `apply --only` refuses while a move is pending, and moves nothing."""
    root = _scaffold(tmp_path, "")
    _declare(root, "nested")
    before = _digest(root)
    r = run_cli("apply", "--only=fir", cwd=root)
    assert r.returncode != 0
    assert "Run `jm apply`" in " ".join(r.stderr.split()), r.stderr
    assert _digest(root) == before
    _jm(root, "apply")
    _assert_in_place(root)


def test_a_missing_record_is_advice_not_drift(tmp_path):
    """A project last applied before the record (a mirrored one: its files
    are where that jm put them): `status --check` says so in jm's own words
    and does not fail on it, and reports no module fragment as stale."""
    root = _scaffold(tmp_path, "mirrored")
    for toml in root.rglob("*.toml"):
        toml.write_text(
            re.sub(
                r"^applied_\w+ = [^\n]*\n",
                "",
                toml.read_text("utf-8"),
                flags=re.M,
            ),
            encoding="utf-8",
        )
    r = run_cli("status", "--check", cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "RECORD" in r.stdout, r.stdout
    assert "STALE" not in r.stdout, r.stdout


def test_an_author_file_at_a_flat_test_path_stays_unrecorded(tmp_path):
    """A mirrored project last applied before the record, with the author's
    own file at the flat test path beside jm's mirrored test. It reads as
    last applied flat, but jm's own build names the mirrored test, not the
    flat one: the flat file is not jm's, so nothing is listed to move and
    no "merge then delete" advice is given about it."""
    root = _scaffold(tmp_path, "mirrored")
    for toml in root.rglob("*.toml"):
        toml.write_text(
            re.sub(
                r"^applied_\w+ = [^\n]*\n",
                "",
                toml.read_text("utf-8"),
                flags=re.M,
            ),
            encoding="utf-8",
        )
    mine = root / "native" / "tests" / "test_fir_core.c"
    mine.write_text("/* AUTHOR-FLAT-PATH */\n", "utf-8")
    assert not [o for o, _n in INC.relocations(root) if (root / o).exists()]
    r = run_cli("status", "--check", cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "SUPERSEDED" not in r.stdout, r.stdout
    _jm(root, "apply")
    assert mine.read_text("utf-8") == "/* AUTHOR-FLAT-PATH */\n"
    assert INC.native_path(root, "test", "fir").is_file()


@pytest.mark.parametrize("what", ["src", "header"])
@pytest.mark.parametrize("start", ["", "mirrored"])
def test_a_switch_never_moves_into_a_vendored_dir(tmp_path, start, what):
    """N1, by a switch: under nested ``fir`` of module ``third_party`` goes
    to ``native/src/third_party/fir``, which already holds the author's
    vendored directory. jm's own files may be moved from their verified
    place, but never into a directory jm cannot show is its own: the apply
    is refused and the tree is left exactly as it was."""
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    _declare(root, start)
    _jm(root, "module", "third_party")
    _jm(root, "object", "fir", "--module", "third_party")
    _jm(root, "apply")
    _declare(root, "nested")
    below = INC.src_below("fir", C.load(root))
    assert below == "third_party/fir"
    if what == "src":
        foreign = _vendor(root, below)
        want = f"which already hold native/src/{below}/CMakeLists.txt"
    else:
        # Only a vendored header where fir's goes.
        vh = INC.core_h(root, "fir")
        vh.parent.mkdir(parents=True)
        vh.write_text("#ifndef VENDOR_H\n#define VENDOR_H\n#endif\n", "utf-8")
        foreign = {vh: vh.read_bytes()}
        want = f"which already hold {INC.core_rel('fir', root)}"
    before = _digest(root)
    r = run_cli("apply", cwd=root)
    assert r.returncode != 0, r.stdout
    assert want in " ".join(r.stderr.split()), r.stderr
    assert _digest(root) == before
    if what == "src":
        _untouched(root, foreign, below)
    for path, data in foreign.items():
        assert path.read_bytes() == data, path


@pytest.mark.parametrize("start", ["", "mirrored"])
def test_a_verified_core_with_riders_jm_keeps_still_moves(tmp_path, start):
    """R2: the recorded place's CMakeLists is jm's render plus a rider jm
    itself keeps across every apply -- an author's ``if(VAR)`` wiring block
    (gh-271). That is still jm's file: the switch verifies it and moves the
    component, rider and all."""
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    _declare(root, start)
    _jm(root, "module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp")
    _jm(root, "apply")
    cml = INC.src_path(root, "fir") / "CMakeLists.txt"
    rider = (
        "if(MY_EXTRA_LIB)\n"
        "  target_link_libraries(fir_core PUBLIC ${MY_EXTRA_LIB})\n"
        "endif()"
    )
    cml.write_text(
        cml.read_text("utf-8").rstrip("\n") + "\n\n" + rider + "\n",
        encoding="utf-8",
    )
    _jm(root, "apply")
    assert rider in cml.read_text("utf-8")  # jm keeps it
    _jm(root, "status", "--check")
    _declare(root, "nested")
    r = _jm(root, "apply")
    assert "renamed" in r.stdout, r.stdout
    moved = INC.src_path(root, "fir") / "CMakeLists.txt"
    assert moved != cml and moved.is_file() and not cml.exists()
    assert rider in moved.read_text("utf-8")
    _assert_in_place(root)
    _jm(root, "status", "--check")


# ── 8. under nested, placement is the record's (review round 5) ───────────

_VENDOR_CORE = "add_library(vendorfir STATIC fir_core.c)\n"


def _vendor_core(root: Path, below: str) -> dict:
    """A vendored directory holding its OWN ``fir_core.c`` -- jm's first
    file's name -- and wired by the author at the end of the root."""
    d = root / "native" / "src" / below
    d.mkdir(parents=True)
    (d / "CMakeLists.txt").write_text(_VENDOR_CORE, "utf-8")
    (d / "fir_core.c").write_text(
        "int vendor_fir(void){return 42;}\n", "utf-8"
    )
    top = root / "CMakeLists.txt"
    top.write_text(
        top.read_text("utf-8") + f"add_subdirectory(native/src/{below})\n",
        encoding="utf-8",
    )
    return {p: p.read_bytes() for p in d.rglob("*") if p.is_file()}


def _donor_fir(tmp_path: Path, module: str, package: "str | None") -> Path:
    _jm(tmp_path, "new", "donor")
    donor = tmp_path / "donor"
    _declare(donor, "nested")
    _jm(donor, "module", module, *(("--package", package) if package else ()))
    _jm(donor, "object", "fir", "--module", module)
    _jm(donor, "apply")
    return donor


@pytest.mark.parametrize(
    "shape", ["new_module", "recorded_module", "unrecorded_project"]
)
def test_a_member_jm_never_placed_never_adopts_a_vendored_core(
    tmp_path, shape
):
    """Q1: a vendored directory that holds its own ``fir_core.c`` sits where
    a nested member goes. ``new_module`` (coll3): a module declared by
    fragment, packaged over it. ``recorded_module`` (coll4): a module jm has
    placed gains the member by fragment. Neither member is in its module's
    ``applied_objects``, so its place is new: the sacred core already there
    is someone else's, and jm refuses, writing nothing into it.
    ``unrecorded_project``: the same over a project jm has never recorded --
    the record cannot say, so the tree must show the place is jm's, and a
    vendored CMakeLists does not."""
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    _declare(root, "nested")
    if shape in ("new_module", "unrecorded_project"):
        donor = _donor_fir(tmp_path, "tp", "third_party")
        if shape == "new_module":
            _jm(root, "apply")
        below = "third_party/fir"
        foreign = _vendor_core(root, below)
        (root / "modules").mkdir(exist_ok=True)
        (root / "objects").mkdir(exist_ok=True)
        for rel in ("modules/tp.toml", "objects/fir.toml"):
            text = (donor / rel).read_text("utf-8")
            (root / rel).write_text(
                re.sub(r"^applied_\w+ = [^\n]*\n", "", text, flags=re.M),
                "utf-8",
            )
    else:
        _jm(root, "module", "ext")
        _jm(root, "object", "amp", "--module", "ext")
        _jm(root, "apply")
        donor = _donor_fir(tmp_path, "ext", None)
        below = "ext/fir"
        foreign = _vendor_core(root, below)
        (root / "objects" / "fir.toml").write_text(
            (donor / "objects" / "fir.toml").read_text("utf-8"), "utf-8"
        )
        frag = root / "modules" / "ext.toml"
        frag.write_text(
            re.sub(
                r'^objects = \["amp"\]',
                'objects = ["amp", "fir"]',
                frag.read_text("utf-8"),
                flags=re.M,
            ),
            "utf-8",
        )
        assert INC.placed(C.load(root), "amp") is True
    want = None if shape == "unrecorded_project" else False
    assert INC.placed(C.load(root), "fir") is want
    r = run_cli("apply", cwd=root)
    assert r.returncode != 0, r.stdout
    text = " ".join(r.stderr.split())
    named = (
        f"native/src/{below}/CMakeLists.txt is not the CMakeLists jm renders"
        if shape == "unrecorded_project"
        else f"native/src/{below}/fir_core.c"
    )
    assert named in text, text
    _untouched(root, foreign, below)


def test_a_recorded_member_is_restored_and_regenerated(tmp_path):
    """The record is what makes a member jm's: its deleted directory comes
    back on `apply`, and `jm regenerate` rebuilds it, with no refusal."""
    root = _scaffold(tmp_path, "nested")
    assert INC.placed(root, "fir") is True
    shutil.rmtree(INC.src_path(root, "fir"))
    _jm(root, "apply")
    assert (INC.src_path(root, "fir") / "fir_core.c").is_file()
    _jm(root, "regenerate", "fir", "--force")
    assert (INC.src_path(root, "fir") / "fir_core.c").is_file()
    _jm(root, "apply")
    _jm(root, "status", "--check")


def test_a_removed_member_declared_again_is_checked_again(tmp_path):
    """`jm remove` takes a member off its module's ``applied_objects``: the
    same name declared again over a vendored directory is a new place, and
    refused."""
    root = _scaffold(tmp_path, "nested")
    frag = (root / "objects" / "fir.toml").read_text("utf-8")
    below = INC.src_below("fir", root)
    # gh-2962: `gain` links `fir`, so its entry goes before `fir` does.
    cfg = C.load(root)
    cfg["gain"].pop("depends_on")
    C.save(root, cfg)
    _jm(root, "apply")
    _jm(root, "remove", "object", "fir", "--force")
    assert "fir" not in C.load(root)["module"][_MODULE].get(
        INC.APPLIED_OBJECTS, []
    )
    _jm(root, "apply")
    foreign = _vendor_core(root, below)
    (root / "objects" / "fir.toml").write_text(frag, "utf-8")
    mod = root / "modules" / f"{C.module_paths(_MODULE).cname}.toml"
    text = mod.read_text("utf-8")
    mod.write_text(
        re.sub(
            r"^objects = \[", 'objects = ["fir", ', text, count=1, flags=re.M
        ),
        "utf-8",
    )
    assert "fir" in C.load(root)["module"][_MODULE]["objects"]
    r = run_cli("apply", cwd=root)
    assert r.returncode != 0, r.stdout
    _untouched(root, foreign, below)


@pytest.mark.parametrize("own", [True, False])
def test_a_record_without_members_is_shown_then_kept(tmp_path, own):
    """A module record that predates ``applied_objects``: its members'
    placement is unknown, so the tree must show it. A member whose
    CMakeLists is jm's render there is recorded by the next apply, and
    builds; one whose CMakeLists is someone else's is refused with the
    restore-then-apply advice."""
    root = _scaffold(tmp_path, "nested")
    for toml in root.rglob("*.toml"):
        toml.write_text(
            re.sub(
                r"^applied_objects = [^\n]*\n",
                "",
                toml.read_text("utf-8"),
                flags=re.M,
            ),
            "utf-8",
        )
    assert "applied_objects" not in "".join(
        t.read_text("utf-8") for t in root.rglob("*.toml")
    )
    assert INC.placed(C.load(root), "fir") is None
    if own:
        _jm(root, "apply")
        cfg = C.load(root)
        assert "fir" in cfg["module"][_MODULE][INC.APPLIED_OBJECTS]
        assert INC.placed(root, "fir") is True
        _jm(root, "status", "--check")
        if shutil.which("cmake"):
            build = tmp_path / "build"
            for cmd in (
                [
                    "cmake",
                    "-S",
                    str(root),
                    "-B",
                    str(build),
                    "-DBUILD_PYTHON=OFF",
                ],
                ["cmake", "--build", str(build), "-j4"],
            ):
                p = subprocess.run(cmd, capture_output=True, text=True)
                assert p.returncode == 0, (
                    cmd,
                    p.stdout[-2000:],
                    p.stderr[-2000:],
                )
    else:
        cml = INC.src_path(root, "fir") / "CMakeLists.txt"
        cml.write_text(_VENDOR_CORE, "utf-8")
        before = _digest(root)
        r = run_cli("apply", cwd=root)
        assert r.returncode != 0
        text = " ".join(r.stderr.split())
        assert "run `jm apply` once on this version" in text, text
        assert _digest(root) == before


def test_a_settled_project_with_no_record_is_shown_then_recorded(tmp_path):
    """Every key of the record gone (rec.sh's ``delkeys``): the record
    cannot say, so the tree shows each member's place is jm's -- its
    CMakeLists is jm's render there -- and the next apply records it."""
    root = _scaffold(tmp_path, "nested")
    for toml in root.rglob("*.toml"):
        toml.write_text(
            re.sub(
                r"^applied_\w+ = [^\n]*\n",
                "",
                toml.read_text("utf-8"),
                flags=re.M,
            ),
            "utf-8",
        )
    assert INC.placed(C.load(root), "fir") is None
    _jm(root, "apply")
    cfg = C.load(root)
    assert cfg["project"][INC.APPLIED_LAYOUT] == "nested"
    assert "fir" in cfg["module"][_MODULE][INC.APPLIED_OBJECTS]
    _jm(root, "status", "--check")


# ── 9. nothing else runs while files wait to move ─────────────────────────


def _waits(r) -> None:
    assert r.returncode != 0, r.stdout
    text = " ".join(r.stderr.split())
    assert "files are waiting to move" in text, text
    assert "run `jm apply` first" in text, text


def test_a_command_run_before_the_moves_waits_for_apply(tmp_path):
    """migd.sh: a nested project from a jm before the record, its C still
    flat, and the first command after upgrading jm is ``jm object mix
    --module ...``. It would write mix where the nested layout puts it
    while fir and gain wait at their flat places, and the next `apply`
    could no longer tell jm's files from the author's. So it refuses,
    naming `jm apply`, with the tree as it was; once `apply` has moved
    the files the same command succeeds, and the project builds."""
    root = _scaffold(tmp_path, "nested")
    _before_the_record(root)
    core = root / "native" / "src" / "fir" / "fir_core.c"
    core.write_text(core.read_text("utf-8") + "/* AUTHOR-CORE */\n", "utf-8")
    before = _digest(root)
    mix = ("object", "mix", "--module", _MODULE)
    _waits(run_cli(*mix, cwd=root))
    assert _digest(root) == before
    _jm(root, "apply")
    _jm(root, *mix)
    _jm(root, "apply")
    _assert_in_place(root)
    assert "AUTHOR-CORE" in (
        INC.src_path(root, "fir") / "fir_core.c"
    ).read_text("utf-8")
    assert INC.placed(root, "mix") is True
    _jm(root, "status", "--check")
    _builds(root, tmp_path)


@pytest.mark.parametrize(
    "argv",
    [
        ("method", "fir", "m", "--doc", "M."),
        ("add", "--object", "amp", "--state", "k:double:1.0", "--force"),
    ],
    ids=["method", "add"],
)
def test_every_mutating_command_waits_for_the_moves(tmp_path, argv):
    """The refusal is the MUTATING classification's, not one command's:
    `jm method` and `jm add` wait too, on a component that is not moving
    as well as one that is."""
    root = _scaffold(tmp_path, "nested")
    _before_the_record(root)
    before = _digest(root)
    _waits(run_cli(*argv, cwd=root))
    assert _digest(root) == before
    _jm(root, "apply")
    _jm(root, *argv)


@pytest.mark.parametrize("verb", ["apply", "upgrade"])
def test_the_commands_that_move_files_do_not_wait(tmp_path, verb):
    """`apply` makes the moves and `upgrade` comes first after upgrading
    jm, so neither is refused while files wait."""
    root = _scaffold(tmp_path, "nested")
    _before_the_record(root)
    assert INC.relocations(root)
    r = run_cli(verb, cwd=root)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "waiting to move" not in r.stderr
    _jm(root, "apply")
    _assert_in_place(root)


def test_a_creation_while_files_wait_records_nothing(tmp_path):
    """Behind the refusal, `record_created` itself: with no
    ``applied_layout`` and files waiting to move, it writes no key, in
    *cfg* or the manifest -- the record is established by the `apply`
    that makes the moves, never ahead of it."""
    root = _scaffold(tmp_path, "nested")
    _before_the_record(root)
    before = _digest(root)
    cfg = C.load(root)
    C.record_created(root, cfg, _MODULE, "mix")
    assert INC.APPLIED_LAYOUT not in cfg["project"]
    assert INC.APPLIED_PACKAGE not in cfg["module"][_MODULE]
    assert _digest(root) == before


def test_a_member_created_beside_unrecorded_ones_records_nothing(tmp_path):
    """dev.sh B: a nested project from a jm before the record, whose author
    moved its C to the nested places by hand -- so nothing waits -- runs
    ``jm object gain --module dsp``. Recording gain alone would begin a
    module record without fir and declare fir never placed, and `apply`
    would refuse fir's own directory. So the command writes no ``applied_*``
    key: the next `apply` shows the tree, records fir and gain both, and
    the project builds and its tests pass."""
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    _declare(root, "nested")
    _jm(root, "module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp")
    _jm(root, "apply")
    _before_the_record(root)
    cfg = C.load(root)
    for name in INC.native_names(cfg):
        flat = root / "native" / "src" / name
        here = INC.src_path(root, name, cfg)
        if flat != here and flat.is_dir():
            _move_files(flat, here)
    core = INC.src_path(root, "fir") / "fir_core.c"
    core.write_text(core.read_text("utf-8") + "/* AUTHOR */\n", "utf-8")
    assert not [o for o, _n in INC.relocations(root) if (root / o).is_file()]
    _jm(root, "object", "gain", "--module", "dsp")
    assert "applied_" not in "".join(
        t.read_text("utf-8") for t in root.rglob("*.toml")
    )
    _jm(root, "apply")
    cfg = C.load(root)
    assert cfg["project"][INC.APPLIED_LAYOUT] == "nested"
    assert cfg["module"]["dsp"][INC.APPLIED_OBJECTS] == ["fir", "gain"]
    assert "/* AUTHOR */" in core.read_text("utf-8")
    _assert_in_place(root)
    _jm(root, "status", "--check")
    if shutil.which("cmake"):
        build = tmp_path / "build"
        for cmd in (
            ["cmake", "-S", str(root), "-B", str(build), "-DBUILD_PYTHON=OFF"],
            ["cmake", "--build", str(build), "-j4"],
            ["ctest", "--test-dir", str(build), "--output-on-failure"],
        ):
            p = subprocess.run(cmd, capture_output=True, text=True)
            assert p.returncode == 0, (cmd, p.stdout[-2000:], p.stderr[-2000:])


def test_a_dependency_edit_before_the_first_apply_names_that_edit(tmp_path):
    """dep.sh: a project from a jm before the record whose author adds a
    ``depends_on`` before the first `apply` here. The CMakeLists no longer
    matches either render, so the move is refused -- naming the edit to
    undo, not a layout or package the author never changed."""
    root = _scaffold(tmp_path, "nested")
    _before_the_record(root)
    frag = root / "objects" / "fir.toml"
    frag.write_text(
        frag.read_text("utf-8").replace(
            "[fir]\n", '[fir]\ndepends_on = ["amp"]\n', 1
        ),
        "utf-8",
    )
    r = run_cli("apply", cwd=root)
    assert r.returncode != 0
    text = " ".join(r.stderr.split())
    assert "Undo the manifest edits made since the last apply" in text, text
    assert "Restore the layout" not in text, text


def test_the_wait_fails_closed(tmp_path, monkeypatch):
    """When jm cannot compute the moves, the mutating command does not run
    unguarded: the failure stops it before it starts."""
    from just_makeit import _cli

    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"

    def broken(_root):
        raise RuntimeError("cannot read the record")

    monkeypatch.chdir(root)
    monkeypatch.setattr(INC, "relocations", broken)
    with pytest.raises(RuntimeError, match="cannot read the record"):
        _cli._refuse_while_files_wait(["object", "amp"])


# ── 8. a hand-written module's objects (gh-3003) ────────────────────────────

#: The author's own header, under a guard jm never renders.
_HAND_H = (
    "#ifndef HAND_SRC_H\n#define HAND_SRC_H\n"
    "typedef struct { int n; } p_src_state_t;\n#endif\n"
)


def _hand_module(tmp_path: Path, layout: str) -> "tuple[Path, Path]":
    """A project declaring ``gen`` ``no_generate`` over ``src``, of which the
    author has written the header alone; and that header."""
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    _declare(root, layout)
    toml = root / "just-makeit.toml"
    toml.write_text(
        toml.read_text("utf-8") + '\n[module.gen]\nobjects = ["src"]\n'
        'no_generate = true\nno_generate_reason = "by hand"\n\n[src]\n',
        "utf-8",
    )
    header = INC.core_h(root, "src", C.load(root))
    header.parent.mkdir(parents=True)
    header.write_text(_HAND_H, "utf-8")
    return root, header


@pytest.mark.parametrize("layout", ["", "mirrored", "nested"])
def test_a_hand_written_modules_object_is_not_asked_whose_it_is(
    tmp_path, layout
):
    """`apply` writes nothing for an object of a ``no_generate`` module, so
    the header its author wrote is not in the way. The exemption covered
    the module's own name and not its objects."""
    root, header = _hand_module(tmp_path, layout)
    for _ in range(2):
        _jm(root, "apply")
        assert header.read_text("utf-8") == _HAND_H
        assert list(header.parent.iterdir()) == [header]
        assert not INC.src_path(root, "src", C.load(root)).exists()
    _jm(root, "status", "--check")


@pytest.mark.parametrize("layout", ["", "mirrored", "nested"])
def test_dropping_no_generate_asks_whose_the_header_is(tmp_path, layout):
    """The rule still holds: once jm would generate there, the author's
    header is one jm cannot show is its own -- an `apply` that wrote
    nothing recorded no placing."""
    root, header = _hand_module(tmp_path, layout)
    _jm(root, "apply")
    toml = root / "just-makeit.toml"
    text, n = re.subn(
        r"^no_generate.*\n", "", toml.read_text("utf-8"), flags=re.M
    )
    assert n == 2
    toml.write_text(text, "utf-8")
    before = _digest(root)
    r = run_cli("apply", cwd=root)
    assert r.returncode != 0, r.stdout
    assert "already hold" in r.stderr and "src_core.h" in r.stderr, r.stderr
    assert _digest(root) == before


def test_a_hand_written_object_never_moves_onto_a_foreign_header(tmp_path):
    """An object jm placed, then taken over by hand, still moves with its
    module's package -- and not into a directory holding someone else's."""
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    _declare(root, "nested")
    _jm(root, "module", "gen")
    _jm(root, "object", "src", "--module", "gen")
    _jm(root, "apply")
    frag = root / "modules" / "gen.toml"
    text = frag.read_text("utf-8")
    assert text.count("[module.gen]\n") == 1
    frag.write_text(
        text.replace(
            "[module.gen]\n",
            '[module.gen]\nno_generate = true\npackage = "other"\n'
            'no_generate_reason = "by hand"\n',
        ),
        "utf-8",
    )
    # Header-only now: with a source directory there, jm asks about that
    # first, and refuses before it looks at where the header would land.
    shutil.rmtree(root / "native" / "src" / "gen")
    foreign = INC.core_h(root, "src", C.load(root))
    assert "other/src" in foreign.as_posix()
    foreign.parent.mkdir(parents=True)
    foreign.write_text(_HAND_H, "utf-8")
    before = _digest(root)
    r = run_cli("apply", cwd=root)
    assert r.returncode != 0, r.stdout
    assert f"already hold {INC.core_rel('src', C.load(root))}" in " ".join(
        r.stderr.split()
    ), r.stderr
    assert _digest(root) == before


def test_an_object_jm_placed_stays_recorded_once_it_is_by_hand(tmp_path):
    """jm put these files where they are, and still knows it after
    ``no_generate``: a new ``package`` is refused while they are there.
    Forgotten, `apply` recorded the new package and left them behind."""
    _jm(tmp_path, "new", "p")
    root = tmp_path / "p"
    _declare(root, "nested")
    _jm(root, "module", "gen")
    _jm(root, "object", "src", "--module", "gen")
    _jm(root, "apply")
    frag = root / "modules" / "gen.toml"

    def declare(lines: str) -> None:
        text = frag.read_text("utf-8")
        assert text.count("[module.gen]\n") == 1
        frag.write_text(
            text.replace("[module.gen]\n", f"[module.gen]\n{lines}"), "utf-8"
        )

    declare('no_generate = true\nno_generate_reason = "by hand"\n')
    _jm(root, "apply")
    assert C.load(root)["module"]["gen"]["applied_objects"] == ["src"]
    declare('package = "other"\n')
    before = _digest(root)
    r = run_cli("apply", cwd=root)
    assert r.returncode != 0, r.stdout
    assert "last placed `src` at native/src/gen/src/" in r.stderr, r.stderr
    assert _digest(root) == before
