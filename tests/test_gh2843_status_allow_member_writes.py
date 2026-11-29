"""gh-2843 item 2: a member verb keeps a file `status_allow` names.

`[project] status_allow` lists files the author maintains by hand. `jm
apply` never rewrites one (gh-441), but the member verbs wrote through
their own route: `jm object b --module m` rewrote the module's
CMakeLists (dropping an author's line), its aggregator and its `.pyi`, and
a standalone object's verbs rewrote its `_ext.c` and `.pyi`; `jm add`,
which deletes the component's files and re-applies, rebuilt every one.

Now the one write guard every member verb asks
(`_config.may_write_module_file`, gh-2116) has a second clause: an
EXISTING file `status_allow` names is kept, with a ``keep`` line beside the
verb's ``update`` lines. A file the verb creates is nobody's yet, and the
sacred ``_core.h`` / ``_core.c`` still take the declaration a verb was asked
to add.

GATE: with every file allowed, neither a member verb -- module and
      standalone -- nor `jm apply` of the manifest it leaves changes an
      existing file but the sacred core (gh-2906);
      the issue's repro keeps each allowed file byte for byte and still
      updates one that is not; a file the verb creates is written; and the
      sacred header still takes a new method's declaration.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit import _textio

SACRED = ("_core.h", "_core.c")


def _ok(root: Path, *argv: str) -> str:
    r = run_cli(*argv, cwd=root)
    assert r.returncode == 0, (argv, (r.stdout + r.stderr)[-3000:])
    return r.stdout


def _tree(root: Path) -> "dict[str, bytes]":
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "build" not in p.parts
    }


def _allow(root: Path, patterns: "list[str]") -> None:
    cfg = C.load(root)
    cfg["project"]["status_allow"] = patterns
    C.save(root, cfg)


@pytest.fixture(scope="module")
def base(tmp_path_factory) -> Path:
    """Module `m` with object `k` and function `g`; standalone `a`."""
    d = tmp_path_factory.mktemp("base")
    _ok(d, "new", "p")
    root = d / "p"
    _ok(root, "module", "m")
    _ok(root, "object", "k", "--module", "m")
    _ok(root, "object", "a")
    _ok(root, "function", "g", "--module", "m", "--param", "x:double",
        "--return-type", "double")  # fmt: skip
    _ok(root, "warning", "a", "--condition", "c0", "--message", "cold")
    return root


_M = ("--module", "m")
_D = ("--arg-type", "double", "--return-type", "double")

#: Every member verb, on a module member and on a standalone object.
VERBS = {
    "object-in-module": ("object", "b", *_M),
    "object-standalone": ("object", "s"),
    "method-module": ("method", "k", "run2", *_M, *_D),
    "method-standalone": ("method", "a", "run2", *_D),
    "method-varargs-module": ("method", "k", "call", *_M, "--varargs"),
    "method-varargs-standalone": ("method", "a", "call", "--varargs"),
    "property-module": ("property", "k", "gain", "--type", "double", *_M),
    "property-standalone": ("property", "a", "gain", "--type", "double"),
    "warning-module": ("warning", "k", "--condition", "c1", "--message",
                       "hot", *_M),
    "warning-standalone": ("warning", "a", "--condition", "c1", "--message",
                           "hot"),
    "error-standalone": ("error", "a", "--category", "ValueError",
                         "--message", "bad"),
    "function": ("function", "h", *_M, "--param", "x:double",
                 "--return-type", "double"),
    "view": ("view", "k", "V", *_M, "--create-fn", "k_mk_v"),
    "add-state": ("add", "--object", "a", "--state", "z:double:0",
                  "--force"),
    "remove-function": ("remove", "function", "g", *_M, "--force"),
    "remove-warning": ("remove", "warning", "c0", "--object", "a",
                       "--force"),
}  # fmt: skip


def _is_manifest(rel: str) -> bool:
    """The manifest, which a verb exists to edit -- not ``pyproject.toml``
    or ``bootstrap.toml``, which `status_allow` can hold like any file."""
    return rel == C.FILENAME or rel.startswith(("objects/", "modules/"))


def _manifests(root: Path) -> "dict[str, bytes]":
    return {k: v for k, v in _tree(root).items() if _is_manifest(k)}


@pytest.mark.parametrize("verb", sorted(VERBS))
def test_no_allowed_file_is_rewritten(base, tmp_path, verb):
    """Under ``status_allow = ["*"]`` neither the verb nor `jm apply` of the
    manifest it leaves changes an existing file (gh-2843, gh-2906). The
    exception is the sacred ``_core.h`` / ``_core.c``, which take the
    declaration asked for."""
    root = tmp_path / "v"
    shutil.copytree(base, root)
    _allow(root, ["*"])
    before = _tree(root)
    out = _ok(root, *VERBS[verb])
    after = _tree(root)

    applied = tmp_path / "a"
    shutil.copytree(base, applied)
    _allow(applied, ["*"])
    for rel, data in _manifests(root).items():
        (applied / rel).parent.mkdir(parents=True, exist_ok=True)
        (applied / rel).write_bytes(data)
    applied_out = _ok(applied, "apply")
    by_apply = _tree(applied)

    def changed(t: "dict[str, bytes]") -> "list[str]":
        return sorted(
            k
            for k in before
            if k in t
            and t[k] != before[k]
            and not _is_manifest(k)
            and not k.endswith(SACRED)
        )

    assert not changed(after), (changed(after), out)
    assert not changed(by_apply), (changed(by_apply), applied_out)


def test_the_issues_repro_keeps_each_allowed_file(base, tmp_path):
    root = tmp_path / "p"
    shutil.copytree(base, root)
    cml = root / "native" / "src" / "m" / "CMakeLists.txt"
    _textio.write_text(
        cml, cml.read_text(encoding="utf-8") + 'message(STATUS "mine")\n'
    )
    # A glob, as an author writes one: it names the aggregator, and the
    # new object's fragment too.
    _allow(root, ["native/src/m/CMakeLists.txt", "native/src/m/m_ext*.c",
                  "src/p/m/m.pyi"])  # fmt: skip
    kept = ["native/src/m/CMakeLists.txt", "native/src/m/m_ext.c",
            "src/p/m/m.pyi"]  # fmt: skip
    before = _tree(root)

    out = _ok(root, "object", "b", *_M)

    after = _tree(root)
    for rel in kept:
        assert after[rel] == before[rel], rel
        assert f"keep    {root / rel}" in out, out
    # A file the list does not name is still jm's.
    init = "src/p/m/__init__.py"
    assert after[init] != before[init] and "B" in after[init].decode()
    # And a file the verb creates is nobody's yet: written, though the
    # glob names it.
    assert "native/src/m/m_ext_b.c" not in before
    assert "native/src/m/m_ext_b.c" in after


def test_the_sacred_header_still_takes_the_declaration(base, tmp_path):
    root = tmp_path / "p"
    shutil.copytree(base, root)
    _allow(root, ["*"])
    _ok(root, "method", "a", "run2", *_D)
    core_h = (root / "native/inc/p/a/a_core.h").read_text(encoding="utf-8")
    assert "run2" in core_h, core_h


def test_a_new_standalone_objects_files_are_written(base, tmp_path):
    root = tmp_path / "p"
    shutil.copytree(base, root)
    _allow(root, ["*"])
    _ok(root, "object", "s")
    assert (root / "native/src/s/s_ext.c").is_file()
    assert (root / "src/p/s.pyi").is_file()


# --- gh-2906: every other writer, one case each ---------------------------


def _manifest_of(base: Path, tmp: Path, *argv: str) -> "dict[str, bytes]":
    """The manifest *argv* leaves, run on a scratch copy of *base*."""
    w = tmp / "scratch"
    shutil.copytree(base, w)
    _ok(w, *argv)
    return _manifests(w)


def _put_manifest(root: Path, files: "dict[str, bytes]") -> None:
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)


def _edit(root: Path, fn) -> None:
    cfg = C.load(root)
    fn(cfg)
    C.save(root, cfg)


def _append(root: Path, rel: str, line: str) -> None:
    p = root / rel
    _textio.write_text(p, p.read_text(encoding="utf-8") + line)


def _drop_lines(root: Path, rel: str, needle: str) -> None:
    p = root / rel
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
    keep = [ln for ln in lines if needle not in ln]
    assert len(keep) < len(lines), f"{needle!r} not in {rel}"
    _textio.write_text(p, "".join(keep))


def _element_pair(root: Path) -> None:
    """`a` writes and reads a declared element: a contract (gh-1404),
    which the prep then takes over by hand."""
    _ok(root, "record", "a", "sample", "--type", "float")
    _ok(root, "method", "a", "write", "--arg-type", "sample[]",
        "--return-type", "bool")  # fmt: skip
    _ok(root, "method", "a", "wait", "--arg-type", "void", "--return-type",
        "sample", "--borrow", "--param", "n:size_t")  # fmt: skip
    from just_makeit import _invariants

    out = _invariants.file_for(root, C.load(root), "a")
    assert out.is_file(), "not vacuous: the pair has a contract"
    _textio.write_text(out, out.read_text(encoding="utf-8") + "# mine\n")


def _collocated_with_dependent(root: Path) -> None:
    """Module n's collocated object, and a standalone that depends on its
    core: removing the object rewires the core under the dependent."""
    _ok(root, "module", "n")
    _ok(root, "object", "n", "--module", "n")
    _ok(root, "object", "d")
    _edit(root, lambda c: c["d"].__setitem__("depends_on", ["n"]))
    _ok(root, "apply")
    # The core's wiring taken out by hand, so the remove's strip has
    # nothing to do and only the rewire would write the root CMakeLists.
    _drop_lines(root, "CMakeLists.txt", "$<TARGET_OBJECTS:n_core>")


def _drop_classifier(root: Path) -> None:
    _ok(root, "ci")
    p = root / "pyproject.toml"
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
    py = [ln for ln in lines if "Programming Language :: Python :: 3." in ln]
    assert len(py) > 1, py
    _textio.write_text(p, "".join(ln for ln in lines if ln != py[0]))


def _out_of_order(root: Path) -> None:
    """Objects z and b, their root CMakeLists blocks and umbrella includes
    swapped, so `split-objects` would put them back in order."""
    _ok(root, "object", "z")
    _ok(root, "object", "b")
    # One central manifest, as an older project has, for `split-objects`
    # to split.
    main = root / C.FILENAME
    text = "".join(
        ln
        for ln in main.read_text(encoding="utf-8").splitlines(keepends=True)
        if not ln.startswith("include")
    )
    for frag in sorted((root / "objects").glob("*.toml")):
        text += "\n" + frag.read_text(encoding="utf-8")
    _textio.write_text(main, text)
    shutil.rmtree(root / "objects")
    assert "include" not in C.load(root)
    cml = root / "CMakeLists.txt"
    text = cml.read_text(encoding="utf-8")

    def block(n: str) -> str:
        return (
            f"add_subdirectory(native/src/{n})\n"
            f"target_sources(p_lib PRIVATE $<TARGET_OBJECTS:{n}_core>)\n"
            f"target_sources(p_lib_static PRIVATE $<TARGET_OBJECTS:{n}_core>)\n"
        )

    assert block("z") + block("b") in text, text
    _textio.write_text(
        cml, text.replace(block("z") + block("b"), block("b") + block("z"))
    )
    h = root / "native/inc/p/p.h"
    text = h.read_text(encoding="utf-8")
    b, z = '#include "p/b/b_core.h"', '#include "p/z/z_core.h"'
    assert text.index(b) < text.index(z), text
    _textio.write_text(h, text.replace(b, "\0").replace(z, b).replace("\0", z))


#: name -> (prep, run before `status_allow` is set; the command then run).
SCENARIOS = {
    "apply-only-standalone": (
        lambda root, tmp, base: _put_manifest(
            root, _manifest_of(base, tmp, "object", "s")
        ),
        ("apply", "--only=s"),
    ),
    "apply-only-module": (
        lambda root, tmp, base: _put_manifest(
            root, _manifest_of(base, tmp, "object", "b", *_M)
        ),
        ("apply", "--only=b"),
    ),
    "find-packages": (
        lambda root, tmp, base: _edit(
            root,
            lambda c: c["project"].__setitem__("find_packages", ["Threads"]),
        ),
        ("apply",),
    ),
    "module-object-depends-on": (
        lambda root, tmp, base: _edit(
            root, lambda c: c["k"].__setitem__("depends_on", ["a"])
        ),
        ("apply",),
    ),
    "bench-target": (
        lambda root, tmp, base: _drop_lines(
            root, "native/src/a/CMakeLists.txt", "bench_a_core"
        ),
        ("apply",),
    ),
    "backend": (
        lambda root, tmp, base: _edit(
            root, lambda c: c["project"].__setitem__("build", "make")
        ),
        ("apply",),
    ),
    "ci-pythons": (
        lambda root, tmp, base: _drop_classifier(root),
        ("apply",),
    ),
    "contract-apply": (
        lambda root, tmp, base: _element_pair(root),
        ("apply",),
    ),
    "contract-verb": (
        lambda root, tmp, base: _element_pair(root),
        ("property", "a", "gain", "--type", "double"),
    ),
    "regenerate-table": (
        lambda root, tmp, base: _append(
            root, "native/tests/test_a_symbols.c", "/* mine */\n"
        ),
        ("regenerate", "a", "--force"),
    ),
    "split-objects": (
        lambda root, tmp, base: _out_of_order(root),
        ("split-objects",),
    ),
    # The verbs' own routes (gh-2906 audit, every writer classified in
    # tests/test_gh2906_every_writer_classified.py).
    "remove-standalone": (
        lambda root, tmp, base: None,
        ("remove", "object", "a", "--force"),
    ),
    "remove-collocated-with-a-dependent": (
        lambda root, tmp, base: _collocated_with_dependent(root),
        ("remove", "object", "n", "--force"),
    ),
    "app-c": (
        lambda root, tmp, base: None,
        ("app", "--object", "a", "--target", "c", "--name", "tool"),
    ),
    "app-console": (
        lambda root, tmp, base: None,
        ("app", "--object", "a", "--target", "console", "--name", "tool"),
    ),
    "table-after-property": (
        lambda root, tmp, base: _append(
            root, "native/tests/test_a_symbols.c", "/* mine */\n"
        ),
        ("property", "a", "gain2", "--type", "double"),
    ),
    "app-console-remove": (
        lambda root, tmp, base: _ok(
            root,
            "app",
            "--object",
            "a",
            "--target",
            "console",
            "--name",
            "tool",
        ),  # fmt: skip
        ("remove", "app", "tool", "--force"),
    ),
    "config-version": (
        lambda root, tmp, base: None,
        ("config", "version", "0.2.0"),
    ),
    "ci-force": (
        lambda root, tmp, base: (
            _ok(root, "ci"),
            _append(root, ".github/workflows/ci.yml", "# mine\n"),
        ),
        ("ci", "--force"),
    ),
    "make-backend-object": (
        lambda root, tmp, base: (
            _edit(root, lambda c: c["project"].__setitem__("build", "make")),
            _ok(root, "apply"),
        ),
        ("object", "s"),
    ),
    "tests-init-object": (
        lambda root, tmp, base: _append(
            root, "src/p/tests/__init__.py", "# mine\n"
        ),
        ("object", "s"),
    ),
    "install-block": (
        lambda root, tmp, base: _drop_lines(
            root, "CMakeLists.txt", "include(CMakePackageConfigHelpers)"
        ),
        ("apply",),
    ),
}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_writer_keeps_an_allowed_file(base, tmp_path, name):
    """gh-2906: each writer `apply` (and a verb beside it) reaches by a
    route of its own keeps an existing file `status_allow` names."""
    prep, argv = SCENARIOS[name]
    root = tmp_path / "p"
    shutil.copytree(base, root)
    prep(root, tmp_path, base)
    _allow(root, ["*"])
    before = _tree(root)
    out = _ok(root, *argv)
    after = _tree(root)
    changed = sorted(
        k
        for k in before
        if k in after
        and after[k] != before[k]
        and not _is_manifest(k)
        and not k.endswith(SACRED)
    )
    assert not changed, (changed, out)


STALE = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "just_makeit"
    / "examples"
    / "stale_project"
    / "tree2"  # gh-2109: the freeze that still applies
)


@pytest.mark.parametrize("allowed", [False, True], ids=["control", "allowed"])
def test_adopt_keeps_an_allowed_root_cmakelists(tmp_path, allowed):
    """`jm adopt --packaging` hands an old install section to jm (gh-1589);
    on a root CMakeLists `status_allow` names it keeps the author's. The
    control proves adopt writes it otherwise."""
    root = tmp_path / "stale"
    shutil.copytree(STALE, root)
    if allowed:
        _allow(root, ["CMakeLists.txt"])
    before = (root / "CMakeLists.txt").read_bytes()
    out = _ok(root, "adopt", "--packaging")
    after = (root / "CMakeLists.txt").read_bytes()
    if allowed:
        assert after == before, out
        assert f"keep    {root / 'CMakeLists.txt'}" in out, out
    else:
        assert after != before, out
