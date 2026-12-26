"""
_msvc.py -- what jm's own CMake builds need on Windows (gh-3137).

`jm test`, `jm build` and `jm bench` handed CMake no generator and no
compiler. On Windows CMake then picks Visual Studio and ``cl.exe``, which has
no C99 ``_Complex``, so no generated project could build. The generated
Makefile and the presets already choose Ninja and clang-cl (gh-1368);
:func:`ready` makes the same choice for the builds jm runs itself.

Finding Visual Studio and loading its environment is just-buildit's
(``just_buildit.msvc``): it packages what these builds compile, so both must
answer alike. This module adds only what a CMake build needs on top.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

from ._report import Refusal


def is_windows() -> bool:
    """Whether this is native Windows. A function, so that a test can say."""
    return os.name == "nt"


def _platform_tag(python: str) -> str:
    """What *python* loads extensions for, as ``sysconfig`` spells it.

    Asked of the project's interpreter, not of jm's or of the machine: on
    Windows on ARM an x64 Python runs emulated and needs x64 extensions.
    """
    r = subprocess.run(
        [python, "-c", "import sysconfig; print(sysconfig.get_platform())"],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        raise Refusal(f"{python} does not run: {r.stderr.strip()}")
    return r.stdout.strip()


def _refuse_visual_studio_generator(build_dir: Path) -> None:
    """Refuse CMake's Visual Studio generator, asked for or in *build_dir*.

    It keeps several configurations in one tree, and jm's builds and tests
    name none, so CTest would find no test. On its own it also takes
    ``cl.exe``. An older jm left such trees, and CMake keeps a tree's
    generator, so the choice made in :func:`ready` would not reach it.
    """
    if os.environ.get("CMAKE_GENERATOR", "").startswith("Visual Studio"):
        raise Refusal(
            "CMAKE_GENERATOR names Visual Studio, whose projects jm cannot "
            "test. Unset it, and jm uses Ninja."
        )
    cache = build_dir / "CMakeCache.txt"
    if cache.is_file() and (
        "CMAKE_GENERATOR:INTERNAL=Visual Studio"
        in cache.read_text(encoding="utf-8", errors="replace")
    ):
        raise Refusal(
            f"{build_dir} was configured for Visual Studio, whose projects jm "
            "cannot test. Delete that folder and run the command again."
        )


def ready(python: str, build_dir: Path) -> None:
    """Make this process able to configure and build for *python*.

    Does nothing off Windows. There it sets what jm's CMake processes
    inherit: the MSVC environment when none is loaded, then ``CC`` and
    ``CMAKE_GENERATOR``, which CMake reads, where the caller set neither.
    """
    if not is_windows():
        return
    from just_buildit import msvc

    _refuse_visual_studio_generator(build_dir)
    tag = _platform_tag(python)
    # Someone who set CC chose the compiler, and may not need Visual Studio:
    # just-buildit goes on with a warning then too.
    chosen = "CC" in os.environ
    try:
        found = msvc.environment(tag, os.environ)
    except RuntimeError as e:
        if not chosen:
            raise Refusal(str(e)) from None
        print(f"just-makeit: warning: {e}", file=sys.stderr)
        found = {}
    os.environ.update(found or {})
    # None: no Visual Studio has the tools for this architecture. Then
    # clang-cl alone, as LLVM installs it, finds no headers or libraries.
    if not chosen and (found is None or shutil.which("clang-cl") is None):
        raise Refusal(msvc.missing(tag))
    os.environ.setdefault("CC", "clang-cl")
    os.environ.setdefault("CMAKE_GENERATOR", "Ninja")
    if os.environ["CMAKE_GENERATOR"] == "Ninja" and not shutil.which("ninja"):
        raise Refusal(
            "Ninja was not found. It comes with Visual Studio's CMake tools; "
            "or install it with:\n\n  winget install Ninja-build.Ninja"
        )


def _is_uvx() -> bool:
    """Whether `uvx` runs jm, so that no ``just-makeit`` stays on PATH.

    uv keeps such an environment in its cache, under ``archive-v0``. Were uv
    to move it, the hint would name the command as an installed jm has it.
    """
    return "archive-v0" in Path(sys.prefix).parts


def test_steps(root: Path) -> "list[str]":
    """The commands that build and test the project at *root* on Windows.

    Without a ``.venv``, jm's own interpreter builds it, and that one needs
    numpy. It has it after ``pip install just-makeit numpy``, and not after
    ``install.ps1`` or ``uv tool install``, whose venv holds jm alone: there
    ``uv sync`` makes the project its own. Under ``uvx``, :func:`next_steps`
    asks uv for numpy instead.
    """
    ready_python = (
        _is_uvx()
        or (root / ".venv").is_dir()
        or importlib.util.find_spec("numpy")
    )
    return [*([] if ready_python else ["uv sync"]), "just-makeit test"]


def next_steps(posix: str, windows: "list[str]") -> str:
    """What a closing ``Done!`` line tells the reader to run next.

    *posix* as it is, except on Windows: there one command a line, because
    Windows PowerShell 5.1 has no ``&&``, and Windows has no ``make``
    (gh-3136). Under ``uvx``, each jm command is a ``uvx`` one again.
    """
    if not is_windows():
        return posix
    if _is_uvx():
        windows = [
            line.replace("just-makeit test", "--with numpy just-makeit test")
            for line in windows
        ]
        windows = [
            f"uvx {line}" if "just-makeit " in line else line
            for line in windows
        ]
    return "\n" + "\n".join(f"    {line}" for line in windows)
