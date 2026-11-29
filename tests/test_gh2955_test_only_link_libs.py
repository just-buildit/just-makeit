"""gh-2955: a link library only the C test needs stays off every shipped line.

``extra_link_libs`` had no test-only form, so a non-component library a C
test calls had to be listed there and landed on the core's PUBLIC link line,
where every consumer linked it. ``depends_on``'s spelling now serves both: a
``{ name = "x", test_only = true }`` row links ``x`` into the C test and
benchmark and nowhere else, read by the one predicate
(`_config.shipped_deps`) that reads it on ``depends_on``.

The project here has a hand-written ``c_deps`` directory declaring an OBJECT
library (``helper_core``, doppler's shape) and a STATIC one (``jmextra``,
which cannot be on an installed library's link line at all: CMake refuses to
export it). Every place an ``extra_link_libs`` list is read is in it: a
standalone object, a module object, a collocated object, and a function
module's own table.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from _cmake import PYTHON3_ARG
from _compilers import default_cc
from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit import _incpath as INC
from just_makeit import _textio

_HAVE_TOOLCHAIN = bool(shutil.which("cmake")) and default_cc() is not None

LIBS = ("helper_core", "jmextra")
ROWS = [{"name": lib, "test_only": True} for lib in LIBS]
OBJECTS = ("solo", "fir", "dsp")
#: Each component's C test and benchmark: the only targets that may name them.
TESTED = (*OBJECTS, "fns")
TEST_TARGETS = {f"{k}_{c}_core" for c in TESTED for k in ("test", "bench")}


def _jm(root: Path, *args: str) -> str:
    r = run_cli(*args, cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def _declare(root: Path, libs: list) -> None:
    cfg = C.load(root)
    for obj in OBJECTS:
        cfg[obj]["extra_link_libs"] = libs
    cfg["module"]["fns"]["extra_link_libs"] = libs
    C.save(root, cfg)


def _project(tmp_path: Path) -> Path:
    _jm(tmp_path, "new", "demo", "--c-dep", "helper")
    root = tmp_path / "demo"
    helper = root / "native" / "src" / "helper"
    helper.mkdir(parents=True, exist_ok=True)
    for stem in ("helper", "extra"):
        _textio.write_text(
            helper / f"{stem}.c",
            f"int {stem}_value(void) {{ return 1; }}\n",
        )
    _textio.write_text(
        helper / "CMakeLists.txt",
        "add_library(helper_core OBJECT helper.c)\n"
        "add_library(jmextra STATIC extra.c)\n"
        "set_target_properties(helper_core jmextra PROPERTIES\n"
        "                      POSITION_INDEPENDENT_CODE ON)\n",
    )
    # The project's own hand-written core, which no library of its folds in.
    cfg = C.load(root)
    cfg["project"]["status_allow"] = ["CMakeLists.txt:helper_core"]
    C.save(root, cfg)
    _jm(root, "object", "solo")
    _jm(root, "module", "dsp")
    _jm(root, "object", "dsp", "--module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp")
    _jm(root, "module", "fns")
    _jm(
        root,
        "function",
        "twice",
        "--module",
        "fns",
        "--param",
        "x:double",
        "--return-type",
        "double",
    )
    return root


def _link_calls(root: Path) -> "list[tuple[str, list[str]]]":
    """``(target, items)`` of every ``target_link_libraries`` in the tree."""
    found = []
    files = [root / "CMakeLists.txt", *root.glob("native/**/CMakeLists.txt")]
    for path in files:
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"target_link_libraries\(([^)]*)\)", text):
            target, *items = m.group(1).split()
            found.append((target, items))
    return found


def _linkers(root: Path, lib: str) -> "set[str]":
    return {t for t, items in _link_calls(root) if lib in items}


@pytest.fixture(scope="module")
def declared(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Rows declared, applied once. Read-only: a test that edits copies."""
    root = _project(tmp_path_factory.mktemp("gh2955"))
    _declare(root, ROWS)
    _jm(root, "apply")
    return root


def _copy(root: Path, tmp_path: Path) -> Path:
    return Path(shutil.copytree(root, tmp_path / "demo"))


@pytest.mark.parametrize("lib", LIBS)
def test_only_the_tests_and_benchmarks_link_it(
    declared: Path, lib: str
) -> None:
    assert _linkers(declared, lib) == TEST_TARGETS


@pytest.mark.parametrize("lib", LIBS)
def test_a_shipped_library_flipped_leaves_every_shipped_line(
    declared: Path, tmp_path: Path, lib: str
) -> None:
    root = _copy(declared, tmp_path)
    _declare(root, [lib])
    _jm(root, "apply")
    assert _linkers(root, lib) - TEST_TARGETS
    _declare(root, [{"name": lib, "test_only": True}])
    _jm(root, "apply")
    assert _linkers(root, lib) == TEST_TARGETS
    _jm(root, "status", "--check")


@pytest.mark.parametrize(
    "table, expected",
    [
        (("module", "dsp"), ("dsp",)),
        (("dsp",), ("dsp",)),
        (("fir",), ("fir",)),
        (("solo",), ("solo",)),
        (("module", "fns"), ("fns",)),
    ],
    ids=["module-of-collocated", "collocated", "member", "standalone", "fns"],
)
def test_each_table_reaches_its_own_tests_alone(
    declared: Path, tmp_path: Path, table: tuple, expected: tuple
) -> None:
    root = _copy(declared, tmp_path)
    _declare(root, [])
    cfg = C.load(root)
    node = cfg
    for key in table:
        node = node[key]
    node["extra_link_libs"] = ROWS
    C.save(root, cfg)
    _jm(root, "apply")
    want = {f"{k}_{c}_core" for c in expected for k in ("test", "bench")}
    assert _linkers(root, "jmextra") == want


#: Every target a component's shipped library is on: its core, its C test
#: and benchmark, its extension, and both combined libraries.
def _shipped_targets(obj: str, extension: str) -> "set[str]":
    return {
        f"{obj}_core",
        f"test_{obj}_core",
        f"bench_{obj}_core",
        extension,
        "${PROJECT_NAME}_lib",
        "${PROJECT_NAME}_lib_static",
    }


@pytest.mark.parametrize(
    "obj, extension",
    [("dsp", "dsp"), ("fir", "dsp"), ("solo", "solo")],
    ids=["collocated", "member", "standalone"],
)
def test_a_shipped_library_reaches_everything_its_object_builds(
    declared: Path, tmp_path: Path, obj: str, extension: str
) -> None:
    """The collocated object's own reached its extension alone."""
    root = _copy(declared, tmp_path)
    _declare(root, [])
    cfg = C.load(root)
    cfg[obj]["extra_link_libs"] = ["dl"]
    C.save(root, cfg)
    _jm(root, "apply")
    assert _linkers(root, "dl") == _shipped_targets(obj, extension)
    _jm(root, "status", "--check")


@pytest.mark.skipif(not _HAVE_TOOLCHAIN, reason="needs cmake and a compiler")
def test_a_collocated_core_links_its_own_library(
    declared: Path, tmp_path: Path
) -> None:
    """Its C test calls the library: undefined at link before."""
    root = _copy(declared, tmp_path)
    _declare(root, [])
    cfg = C.load(root)
    cfg["dsp"]["extra_link_libs"] = ["helper_core"]
    C.save(root, cfg)
    _jm(root, "apply")
    path = root / INC.native_rel("test", "dsp", cfg)
    _textio.write_text(
        path,
        "int helper_value(void);\n"
        "int (*const uses_helper)(void) = helper_value;\n"
        + path.read_text(encoding="utf-8"),
    )
    build = tmp_path / "build"
    for cmd in (
        ["cmake", "-S", root, "-B", build, PYTHON3_ARG],
        ["cmake", "--build", build, "--target", "test_dsp_core"],
        ["ctest", "--test-dir", build, "-R", "^test_dsp_core$"],
    ):
        r = subprocess.run(
            [str(c) for c in cmd], capture_output=True, text=True
        )
        assert r.returncode == 0, r.stdout + r.stderr


#: Every per-object key that shapes an object's CMake, set at once. A key
#: added here is checked on every line without naming the line.
EVERY_CMAKE_KEY = {
    "extra_include_dirs": ["${CMAKE_SOURCE_DIR}/jmprobe_inc"],
    "extra_link_libs": ["jmprobe_lib", {"name": "jmprobe_t", "test_only": 1}],
    "depends_on": ["lo", {"name": "wr", "test_only": 1}],
}


def _names(root: Path, probe: str) -> "set[tuple[str, str]]":
    """``(command, target)`` of every CMake call that names *probe* among
    the object ``probe``'s core, test, benchmark and the libraries."""
    mine = {"probe_core", "test_probe_core", "bench_probe_core"}
    mine |= {"${PROJECT_NAME}_lib", "${PROJECT_NAME}_lib_static"}
    found = set()
    for path in root.glob("native/**/CMakeLists.txt"):
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"(target_\w+)\(([^()]*)\)", text):
            target, *items = m.group(2).split()
            if target in mine and any(probe in i for i in items):
                found.add((m.group(1), target))
    return found


def _probe_project(tmp_path: Path, module: str) -> Path:
    """The object ``probe``, in a module of its own name (collocated) or in
    another (an ordinary member), with every key set."""
    _jm(tmp_path, "new", "demo")
    root = tmp_path / "demo"
    _jm(root, "object", "lo")
    _jm(root, "object", "wr")
    _jm(root, "module", module)
    _jm(root, "object", "probe", "--module", module)
    cfg = C.load(root)
    # gh-531: the module's own include directory, which its object has too.
    cfg["module"][module]["extra_include_dirs"] = [
        "${CMAKE_SOURCE_DIR}/jmprobe_modinc"
    ]
    for key, value in EVERY_CMAKE_KEY.items():
        cfg["probe"][key] = [
            {**v, "test_only": True} if isinstance(v, dict) else v
            for v in value
        ]
    C.save(root, cfg)
    _jm(root, "apply")
    return root


@pytest.mark.parametrize(
    "probe",
    [
        "jmprobe_inc",
        "jmprobe_modinc",
        "jmprobe_lib",
        "jmprobe_t",
        "lo_core",
        "wr_core",
    ],
)
def test_a_collocated_object_is_wired_as_a_member_is(
    tmp_path: Path, probe: str
) -> None:
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    collocated = _names(_probe_project(tmp_path / "one", "probe"), probe)
    member = _names(_probe_project(tmp_path / "two", "other"), probe)
    assert member, "the probe reaches nothing on a member either"
    assert collocated == member


@pytest.mark.skipif(not _HAVE_TOOLCHAIN, reason="needs cmake and a compiler")
def test_a_collocated_core_compiles_against_its_own_include_dir(
    declared: Path, tmp_path: Path
) -> None:
    root = _copy(declared, tmp_path)
    _declare(root, [])
    (root / "vendor").mkdir()
    _textio.write_text(root / "vendor" / "vendor.h", "#define VENDORED 1\n")
    cfg = C.load(root)
    cfg["dsp"]["extra_include_dirs"] = ["${CMAKE_SOURCE_DIR}/vendor"]
    C.save(root, cfg)
    _jm(root, "apply")
    core = root / "native" / "src" / "dsp" / "dsp_core.c"
    _textio.write_text(
        core, '#include "vendor.h"\n' + core.read_text(encoding="utf-8")
    )
    build = tmp_path / "build"
    for cmd in (
        ["cmake", "-S", root, "-B", build, PYTHON3_ARG],
        ["cmake", "--build", build, "--parallel", "4", "--target"]
        + ["test_dsp_core", "bench_dsp_core", "dsp"],
    ):
        r = subprocess.run(
            [str(c) for c in cmd], capture_output=True, text=True
        )
        assert r.returncode == 0, r.stdout + r.stderr


def test_apply_has_nothing_left_to_do(declared: Path) -> None:
    _jm(declared, "status", "--check")


def test_the_rows_survive_a_save(declared: Path, tmp_path: Path) -> None:
    root = _copy(declared, tmp_path)
    cfg = C.load(root)
    cfg["solo"]["extra_link_libs"] = ["m", ROWS[0], {"name": "Foo::bar"}]
    C.save(root, cfg)
    again = C.load(root)
    assert again["solo"]["extra_link_libs"] == [
        "m",
        ROWS[0],
        {"name": "Foo::bar"},
    ]
    assert C.component_extra_link_libs(again, "solo") == ["m", "Foo::bar"]


def test_a_core_a_real_dependency_needs_stays_public(
    declared: Path, tmp_path: Path
) -> None:
    """The same name by a shipped edge: that edge still ships it."""
    root = _copy(declared, tmp_path)
    _jm(root, "object", "lo")
    cfg = C.load(root)
    cfg["fir"]["depends_on"] = ["lo"]
    cfg["fir"]["extra_link_libs"] = [{"name": "lo_core", "test_only": True}]
    C.save(root, cfg)
    _jm(root, "apply")
    assert "fir_core" in _linkers(root, "lo_core")


@pytest.mark.parametrize(
    "row, said",
    [
        ({"name": "x", "testonly": True}, "unknown key `testonly`"),
        ({"test_only": True}, "a table with a `name`"),
        ({"name": "x", "test_only": "yes"}, "must be true or false"),
        (3, "a table with a `name`"),
    ],
    ids=["unknown-key", "no-name", "bad-flag", "not-a-name"],
)
def test_a_row_jm_cannot_honour_is_refused(
    declared: Path, tmp_path: Path, row: object, said: str
) -> None:
    """Read as shipped, it would put a test's library on the public line."""
    root = _copy(declared, tmp_path)
    cfg = C.load(root)
    del cfg["solo"]["extra_link_libs"]
    C.save(root, cfg)
    toml = str(row)
    if isinstance(row, dict):
        pairs = (
            f"{k} = {'true' if v is True else repr(v)}" for k, v in row.items()
        )
        toml = "{ " + ", ".join(pairs) + " }"
    frag = root / "objects" / "solo.toml"
    text = frag.read_text(encoding="utf-8")
    assert "extra_link_libs" not in text, text
    _textio.write_text(
        frag,
        text.replace("[solo]\n", f"[solo]\nextra_link_libs = [{toml}]\n", 1),
    )
    r = run_cli("apply", cwd=root)
    assert r.returncode != 0, r.stdout + r.stderr
    assert said in r.stdout + r.stderr, r.stdout + r.stderr


@pytest.mark.parametrize(
    "libs",
    ["m", [{"name": "x", "testonly": True}], [""]],
    ids=["not-a-list", "unknown-key", "empty-name"],
)
def test_a_link_refusal_cites_this_keys_issue(libs: object) -> None:
    from just_makeit._keys import row_errors

    (err,) = row_errors({"o": {"extra_link_libs": libs}})
    assert "gh-2955" in err and "gh-2954" not in err, err


def test_a_module_rows_flag_is_read_as_a_flag() -> None:
    """The one flag walk reaches a module's row as it does an object's."""
    from just_makeit._keys import flag_errors

    row = {"name": "x", "test_only": "yes"}
    (err,) = flag_errors({"module": {"m": {"extra_link_libs": [row]}}})
    assert "must be true or false" in err


def test_a_kind_module_takes_names_only() -> None:
    """It has no C test for the row to reach."""
    from just_makeit._keys import row_errors

    for row in (ROWS[0], {"name": "m"}):
        cfg = {"module": {"h": {"kind": "handle", "extra_link_libs": [row]}}}
        (err,) = row_errors(cfg)
        assert "no C test" in err
    cfg["module"]["h"]["extra_link_libs"] = ["m"]
    assert row_errors(cfg) == []


def test_script_does_not_replay_it_as_shipped(
    declared: Path, tmp_path: Path
) -> None:
    """Each table's entries, each with its own name: a module's shipped
    one is replayed as a flag, its ``test_only`` ones are NOTE'd under that
    module, and an object's are in the script nowhere. The last is so on
    main for every object ``extra_link_libs`` entry (gh-2971)."""
    root = _copy(declared, tmp_path)
    cfg = C.load(root)
    for mod in ("dsp", "fns"):
        cfg["module"][mod]["extra_link_libs"] = [
            f"{mod}_shipped",
            {"name": f"{mod}_tested", "test_only": True},
        ]
    for obj in OBJECTS:
        cfg[obj]["extra_link_libs"] = [
            f"obj_{obj}_shipped",
            {"name": f"obj_{obj}_tested", "test_only": True},
        ]
    C.save(root, cfg)
    out = _jm(root, "script")
    replayed = re.findall(r"--extra-link-libs\s+(\S+)", out)
    assert sorted(replayed) == ["dsp_shipped", "fns_shipped"], out
    noted = re.findall(
        r"# NOTE: \[module\.(\w+)\] extra_link_libs entry "
        r'\{ name = "(\w+)", test_only = true \}',
        out,
    )
    assert sorted(noted) == [("dsp", "dsp_tested"), ("fns", "fns_tested")]
    assert "obj_" not in out, out


@pytest.mark.skipif(not _HAVE_TOOLCHAIN, reason="needs cmake and a compiler")
def test_the_c_tests_link_and_run_and_the_install_names_neither(
    declared: Path, tmp_path: Path
) -> None:
    root = _copy(declared, tmp_path)
    cfg = C.load(root)
    for comp in TESTED:
        path = root / INC.native_rel("test", comp, cfg)
        _textio.write_text(
            path,
            "int helper_value(void);\nint extra_value(void);\n"
            "int (*const uses_test_libs[])(void) = {helper_value, "
            "extra_value};\n" + path.read_text(encoding="utf-8"),
        )
    build, prefix = tmp_path / "build", tmp_path / "inst"
    for cmd in (
        ["cmake", "-S", root, "-B", build, PYTHON3_ARG],
        ["cmake", "--build", build, "--parallel", "4"],
        ["ctest", "--test-dir", build, "-R", "^test_.*_core$"],
        ["cmake", "--install", build, "--prefix", prefix],
    ):
        r = subprocess.run(
            [str(c) for c in cmd], capture_output=True, text=True
        )
        assert r.returncode == 0, r.stdout + r.stderr
        if cmd[0] == "ctest":
            for comp in TESTED:
                assert f"test_{comp}_core" in r.stdout, r.stdout
    installed = [*prefix.rglob("*.cmake"), *prefix.rglob("*.pc")]
    assert {p.suffix for p in installed} == {".cmake", ".pc"}, installed
    for path in installed:
        text = path.read_text(encoding="utf-8")
        for lib in LIBS:
            assert lib not in text, f"{path} names {lib}"
