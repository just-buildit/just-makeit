"""gh-2983: a ``test_only`` link library that reaches no target is said.

A plain module's ``extra_link_libs`` reach its own C test and benchmark,
which only its functions or its collocated object give it. With neither, a
``test_only`` row linked nothing and nothing said so. The warning is held to
the CMake jm writes: it appears exactly when no target names the library.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from _jmrun import run_cli, warning_lines
from just_makeit import _config as C
from just_makeit import _textio

LIB = "testhelper"


def _jm(root: Path, *args: str) -> str:
    r = run_cli(*args, cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout + r.stderr


def _said(out: str) -> "list[str]":
    return [ln for ln in warning_lines(out) if "gh-2983" in ln]


def _linked(root: Path) -> bool:
    files = [root / "CMakeLists.txt", *root.glob("native/**/CMakeLists.txt")]
    return any(
        LIB in call.split()
        for path in files
        for call in re.findall(
            r"target_link_libraries\(([^)]*)\)",
            path.read_text(encoding="utf-8"),
        )
    )


def _function(root: Path) -> None:
    _jm(
        root,
        *("function", "twice", "--module", "m", "--param", "x:double"),
        *("--return-type", "double"),
    )


#: A plain module ``m`` of each shape, and whether it has a C test.
SHAPES = {
    "empty": (lambda root: None, False),
    "objects-only": (
        lambda root: _jm(root, "object", "fir", "--module", "m"),
        False,
    ),
    "functions": (_function, True),
    "collocated": (
        lambda root: _jm(root, "object", "m", "--module", "m"),
        True,
    ),
}


@pytest.mark.parametrize("shape", SHAPES)
def test_it_warns_exactly_when_no_target_links_it(
    tmp_path: Path, shape: str
) -> None:
    make, tested = SHAPES[shape]
    _jm(tmp_path, "new", "demo")
    root = tmp_path / "demo"
    _jm(root, "module", "m")
    make(root)
    cfg = C.load(root)
    cfg["module"]["m"]["extra_link_libs"] = [{"name": LIB, "test_only": True}]
    C.save(root, cfg)
    out = _jm(root, "apply")
    assert _linked(root) is tested, shape
    assert bool(_said(out)) is not tested, out
    if not tested:
        (line,) = _said(out)
        assert "[module.m]" in line and LIB in line, line


@pytest.mark.parametrize(
    "libs",
    [[LIB], [{"name": LIB, "test_only": False}]],
    ids=["name", "shipped-row"],
)
def test_a_shipped_entry_is_not_warned_about(
    tmp_path: Path, libs: list
) -> None:
    _jm(tmp_path, "new", "demo")
    root = tmp_path / "demo"
    _jm(root, "module", "m")
    cfg = C.load(root)
    cfg["module"]["m"]["extra_link_libs"] = libs
    C.save(root, cfg)
    assert not _said(_jm(root, "apply"))


def test_a_no_generate_module_is_the_authors(tmp_path: Path) -> None:
    """A ``no_generate`` module's build files are the author's, and may
    link the library into a test of their own: jm cannot see that, so it
    says nothing, and leaves the author's link line as written."""
    _jm(tmp_path, "new", "demo")
    root = tmp_path / "demo"
    _jm(root, "module", "m")
    cmake = root / "native" / "src" / "m" / "CMakeLists.txt"
    own = (
        "add_executable(test_m_own test_m_own.c)\n"
        f"target_link_libraries(test_m_own PRIVATE {LIB})\n"
    )
    _textio.write_text(cmake, cmake.read_text(encoding="utf-8") + own)
    cfg = C.load(root)
    cfg["module"]["m"]["no_generate"] = True
    cfg["module"]["m"]["extra_link_libs"] = [{"name": LIB, "test_only": True}]
    C.save(root, cfg)
    out = _jm(root, "apply")
    assert not _said(out), out
    assert cmake.read_text(encoding="utf-8").endswith(own)
    assert _linked(root)
