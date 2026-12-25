"""The umbrella header's include guard may carry the project's
``c_prefix`` (gh-3120).

jm renders ``<PKG>_H``. Under a prefix that is not the package name, that is
the one macro the umbrella defines outside the project's namespace, and a
project that respelled it ``<PREFIX>_<PKG>_H`` failed `jm status --check` and
had `jm apply` write the bare one back.

GATE, through the CLI: with the prefixed guard on disk, `status --check`
passes, and `apply` and `jm object` keep it while still adding includes; the
bare guard is still what a new project gets and still accepted; and any other
guard, or one whose two lines disagree, is still drift that `apply` repairs.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from _jmrun import run_cli


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    r = run_cli("new", "mylib", "--c-prefix", "dp", cwd=tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    root = tmp_path / "mylib"
    r = run_cli("object", "gain", cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return root


def _umbrella(root: Path) -> Path:
    return root / "native" / "inc" / "mylib" / "mylib.h"


def _respell(root: Path, new: str, count: int = 0) -> None:
    p = _umbrella(root)
    text = p.read_text(encoding="utf-8")
    p.write_text(
        re.sub(r"\bMYLIB_H\b", new, text, count=count), encoding="utf-8"
    )


def _guards(root: Path) -> "set[str]":
    """Every ``..._H`` word on the umbrella's guard lines."""
    text = _umbrella(root).read_text(encoding="utf-8")
    return set(
        re.findall(r"^#(?:ifndef|define|endif).*?(\w+_H)\b", text, re.M)
    )


def _check(root: Path) -> int:
    return run_cli("status", "--check", cwd=root).returncode


def test_a_new_project_keeps_the_bare_guard(project: Path) -> None:
    assert _guards(project) == {"MYLIB_H"}
    assert _check(project) == 0


def test_the_prefixed_guard_is_kept(project: Path) -> None:
    _respell(project, "DP_MYLIB_H")
    assert _check(project) == 0
    # A new component still reaches the umbrella, under the kept guard.
    r = run_cli("object", "biq", cwd=project)
    assert r.returncode == 0, r.stdout + r.stderr
    r = run_cli("apply", cwd=project)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _guards(project) == {"DP_MYLIB_H"}
    assert "biq/biq_core.h" in _umbrella(project).read_text(encoding="utf-8")
    assert _check(project) == 0


@pytest.mark.parametrize(
    ("guard", "count"),
    [("OTHER_H", 0), ("DP_MYLIB_H", 1)],
    ids=["another name", "only the #ifndef line"],
)
def test_any_other_guard_is_still_repaired(
    project: Path, guard: str, count: int
) -> None:
    _respell(project, guard, count)
    assert _check(project) == 1
    r = run_cli("apply", cwd=project)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _guards(project) == {"MYLIB_H"}


def test_a_deleted_umbrella_has_no_guard_to_keep(project: Path) -> None:
    """`apply` reads the guard off the file, so it must not need one."""
    _respell(project, "DP_MYLIB_H")
    _umbrella(project).unlink()
    r = run_cli("apply", cwd=project)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _guards(project) == {"MYLIB_H"}
