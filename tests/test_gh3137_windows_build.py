"""gh-3136, gh-3137: `jm new` then `jm test`, in a plain Windows window.

Simulated here, so these run on every OS; CI's `try-it-windows` job does the
real thing on x64 and ARM64.
"""

from __future__ import annotations

import os
import subprocess
import sys
import types

import pytest

from just_makeit import _bench, _build, _msvc
from just_makeit._report import Refusal

from _jmrun import run_cli


@pytest.fixture
def windows(monkeypatch):
    """A Windows machine whose Visual Studio is just-buildit's to find."""
    asked: list = []

    def environment(tag, env):
        asked.append((tag, env.get("VSCMD_ARG_TGT_ARCH")))
        return {"VSCMD_ARG_TGT_ARCH": "arm64"}

    fake = types.SimpleNamespace(
        environment=environment, missing=lambda tag: f"install it for {tag}"
    )
    monkeypatch.setitem(sys.modules, "just_buildit", types.ModuleType("jb"))
    monkeypatch.setattr(
        sys.modules["just_buildit"], "msvc", fake, raising=False
    )
    monkeypatch.setattr(_msvc, "is_windows", lambda: True)
    monkeypatch.setattr(_msvc, "_platform_tag", lambda python: "win-arm64")
    monkeypatch.setattr(_msvc.shutil, "which", lambda name: name)
    # A copy, so that what `ready` sets does not outlive the test.
    monkeypatch.setattr(os, "environ", dict(os.environ))
    for name in ("CC", "CMAKE_GENERATOR", "VSCMD_ARG_TGT_ARCH"):
        os.environ.pop(name, None)
    fake.asked = asked
    return fake


def test_ready_chooses_clang_cl_and_ninja(windows, tmp_path):
    _msvc.ready("python", tmp_path / "build")
    assert windows.asked == [("win-arm64", None)]
    assert os.environ["CC"] == "clang-cl"
    assert os.environ["CMAKE_GENERATOR"] == "Ninja"
    assert os.environ["VSCMD_ARG_TGT_ARCH"] == "arm64"


def test_the_callers_own_choice_wins(windows, tmp_path):
    os.environ["CC"] = "mine"
    os.environ["CMAKE_GENERATOR"] = "NMake Makefiles"
    _msvc.ready("python", tmp_path / "build")
    assert os.environ["CC"] == "mine"
    assert os.environ["CMAKE_GENERATOR"] == "NMake Makefiles"


def test_no_compiler_is_refused_with_just_buildits_words(
    windows, tmp_path, monkeypatch
):
    monkeypatch.setattr(_msvc.shutil, "which", lambda name: None)
    with pytest.raises(Refusal, match="install it for win-arm64"):
        _msvc.ready("python", tmp_path / "build")


def test_a_window_for_another_architecture_is_refused(windows, tmp_path):
    def environment(tag, env):
        raise RuntimeError("This window builds for x64")

    windows.environment = environment
    with pytest.raises(Refusal, match="builds for x64"):
        _msvc.ready("python", tmp_path / "build")


def test_a_tree_configured_for_cl_exe_is_refused(windows, tmp_path):
    (tmp_path / "CMakeCache.txt").write_text(
        "CMAKE_GENERATOR:INTERNAL=Visual Studio 17 2022\n", encoding="utf-8"
    )
    with pytest.raises(Refusal, match="Delete that folder"):
        _msvc.ready("python", tmp_path)


def test_off_windows_nothing_is_set(monkeypatch, tmp_path):
    monkeypatch.setattr(_msvc, "is_windows", lambda: False)
    before = dict(os.environ)
    _msvc.ready("python", tmp_path)
    assert dict(os.environ) == before


def test_the_tag_is_the_interpreters():
    import sysconfig

    assert _msvc._platform_tag(sys.executable) == sysconfig.get_platform()


def test_bench_builds_the_way_test_does(monkeypatch, tmp_path):
    """One configure for `jm test`, `jm build` and `jm bench`, or Windows is
    fixed in one of them and not in the others."""
    seen = []
    monkeypatch.setattr(_msvc, "ready", lambda *a: seen.append(a))
    monkeypatch.setattr(
        _build.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0),
    )
    monkeypatch.setattr(_build, "_require", lambda tool: tool)
    for module in (_build, _bench):
        module._ensure_built(tmp_path, tmp_path / "build", "the-python")
    assert seen == [("the-python", tmp_path / "build")] * 2


@pytest.mark.parametrize("nt", [False, True])
def test_new_ends_with_commands_that_run_there(nt, monkeypatch, tmp_path):
    monkeypatch.setattr(_msvc, "is_windows", lambda: nt)
    monkeypatch.setattr(
        _msvc, "test_steps", lambda root: ["uv sync", "just-makeit test"]
    )
    monkeypatch.chdir(tmp_path)
    out = run_cli("new", "p", "--object", "gain", cwd=tmp_path).stdout
    tail = out[out.rindex("Done!") :]
    if nt:
        assert "    cd p\n    uv sync\n    just-makeit test" in tail
        assert "&&" not in tail and "make test" not in tail.replace(
            "just-makeit test", ""
        )
    else:
        assert "cd p && make && make test" in tail


@pytest.mark.parametrize("numpy", [None, object()])
def test_uv_sync_is_a_step_only_where_numpy_is_missing(
    numpy, monkeypatch, tmp_path
):
    monkeypatch.setattr(_msvc.importlib.util, "find_spec", lambda name: numpy)
    monkeypatch.setattr(_msvc.sys, "prefix", "/some/venv")
    sync = [] if numpy else ["uv sync"]
    assert _msvc.test_steps(tmp_path) == [*sync, "just-makeit test"]
    (tmp_path / ".venv").mkdir()
    assert _msvc.test_steps(tmp_path) == ["just-makeit test"]


def test_under_uvx_the_next_steps_are_uvx_too(monkeypatch, tmp_path):
    """`just-makeit` is on no PATH once `uvx just-makeit new` is done."""
    monkeypatch.setattr(_msvc, "is_windows", lambda: True)
    monkeypatch.setattr(_msvc.sys, "prefix", "/c/uv/archive-v0/abc")
    steps = ["cd p", "just-makeit object <name>", *_msvc.test_steps(tmp_path)]
    assert _msvc.next_steps("", steps).split("\n    ")[1:] == [
        "cd p",
        "uvx just-makeit object <name>",
        "uvx --with numpy just-makeit test",
    ]


def test_a_chosen_compiler_is_not_stopped(windows, tmp_path, capsys):
    def environment(tag, env):
        raise RuntimeError("This window builds for x64")

    windows.environment = environment
    os.environ["CC"] = "mine"
    _msvc.ready("python", tmp_path / "build")
    assert "builds for x64" in capsys.readouterr().err


def test_visual_studios_generator_is_refused_before_it_configures(
    windows, tmp_path
):
    """Not accepted once and refused, by its own tree, the second time."""
    os.environ["CMAKE_GENERATOR"] = "Visual Studio 17 2022"
    with pytest.raises(Refusal, match="CMAKE_GENERATOR names"):
        _msvc.ready("python", tmp_path)


def test_no_ninja_is_refused_with_its_install_line(
    windows, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        _msvc.shutil, "which", lambda n: None if n == "ninja" else n
    )
    with pytest.raises(Refusal, match="winget install Ninja"):
        _msvc.ready("python", tmp_path)
    os.environ["CMAKE_GENERATOR"] = "NMake Makefiles"
    _msvc.ready("python", tmp_path)


def test_clang_cl_without_visual_studio_is_refused(windows, tmp_path):
    """LLVM's own installer: clang-cl on PATH, and nothing to link with."""
    windows.environment = lambda tag, env: None
    with pytest.raises(Refusal, match="install it for win-arm64"):
        _msvc.ready("python", tmp_path / "build")
    os.environ["CC"] = "mine"
    _msvc.ready("python", tmp_path / "build")
