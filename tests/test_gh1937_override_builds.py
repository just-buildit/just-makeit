"""gh-1937: a method that replaces a built-in leaves a tree that builds.

gh-994's withdrawal, end to end. A declared ``reset(start)``, or a
variable-output ``steps(x)``, replaces the built-in of that name: the
built-in's body comes out of ``_core.c`` so the method's stub can take the
symbol. Two things stopped that tree from building:

- an object scaffolded before gh-1857 (#1927) holds its ``reset()`` body
  without the ``(void)state;`` line a fresh render now has, so the body no
  longer matched jm's render: jm called it the author's, warned, and left
  it -- beside the method's stub, two definitions of one symbol. A body is
  now jm's when it is a render from any jm, the ``(void)<param>;`` lines
  set aside (`_builtins._scaffold_body`);
- the C smoke test still called the built-in at its old arity --
  ``<obj>_reset(obj)`` against ``reset(state, start)`` -- which does not
  compile. Its calls of a replaced built-in are blanked, on both paths
  (`_builtins.builtin_test_calls`, read off the render for every built-in
  a method may replace).

GATE: for each replacing override, on both paths that write an object (a
      `jm method` on an existing object, and `jm apply` of a manifest that
      names the method), under the default ``c_prefix`` and without one,
      for a stateful and a ``--no-state`` object, and from a pre-gh-1857
      ``reset()`` body: the object's extension and C test build, and the
      test passes under CTest. (The C benchmark is gh-2837 / gh-2050.)
      Prefixed incremental runs need #1951's withdrawal fix (PR #2934).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from _cmake import PYTHON3_ARG
from _jmrun import run_cli
from just_makeit import _config as C

_NO_TOOLCHAIN = shutil.which("cmake") is None or shutil.which("ctest") is None

#: Each replacing override: its `jm method` arguments after the name.
OVERRIDES = {
    "reset-with-params": (
        "reset", "--arg-type", "void", "--return-type", "void",
        "--param", "start:uint32_t",
    ),
    "steps-variable-output": (
        "steps", "--arg-type", "float[]", "--return-type", "float",
        "--variable-output",
    ),
}  # fmt: skip

#: The objects it runs on.
OBJECTS = {
    "stateful": ("--state", "gain:double:1.0"),
    "no-state": ("--no-state",),
}

#: The pre-gh-1857 reset() body: today's, without its `(void)state;`.
_NEW_RESET = "    /* <<IMPLEMENT: restore defaults >> */\n    (void)state;\n}"
_OLD_RESET = "    /* <<IMPLEMENT: restore defaults >> */\n}"


def _ok(root: Path, *argv: str) -> str:
    r = run_cli(*argv, cwd=root)
    assert r.returncode == 0, (argv, (r.stdout + r.stderr)[-3000:])
    return r.stdout + r.stderr


def _builds(root: Path) -> None:
    """The object's extension and its C test build, and CTest passes.

    Its targets, not `all`: the C BENCHMARK calling a replaced `steps()`
    at the built-in's arity is gh-2837 / gh-2050, tracked there, and this
    gate does not hold the bench to it.
    """
    build = root / "build"
    for cmd in (
        ["cmake", "-S", str(root), "-B", str(build), PYTHON3_ARG],
        ["cmake", "--build", str(build), "--target", "o", "test_o_core"],
    ):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        assert r.returncode == 0, (cmd, (r.stdout + r.stderr)[-3000:])
    ctest = subprocess.run(
        ["ctest", "--test-dir", str(build), "-R", "^test_o_core$",
         "--output-on-failure"],
        capture_output=True,
        text=True,
        timeout=600,
    )  # fmt: skip
    assert ctest.returncode == 0, ctest.stdout[-3000:]
    assert "100% tests passed" in ctest.stdout, ctest.stdout[-1500:]


def _project(base: Path, prefix: bool) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    _ok(base, "new", "p", *(() if prefix else ("--no-c-prefix",)))
    return base / "p"


def _params():
    for over in OVERRIDES:
        for obj in OBJECTS:
            # A variable-output steps() needs a step() to replace.
            if over.startswith("steps") and obj == "no-state":
                continue
            for prefix in (True, False):
                for path in ("method", "apply"):
                    yield pytest.param(
                        over,
                        obj,
                        prefix,
                        path,
                        id=f"{over}-{obj}-"
                        f"{'prefix' if prefix else 'no-prefix'}-{path}",
                    )


@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / ctest")
@pytest.mark.parametrize("over, obj, prefix, path", list(_params()))
def test_a_replacing_override_builds(tmp_path, over, obj, prefix, path):
    root = _project(tmp_path / "cli", prefix)
    _ok(root, "object", "o", *OBJECTS[obj])
    _ok(root, "method", "o", *OVERRIDES[over])
    if path == "apply":
        # The same manifest, scaffolded from scratch: the method is known
        # before `_core.c` and the C test are written.
        other = _project(tmp_path / "fresh", prefix)
        for f in C.manifest_files(other)[1:]:
            f.unlink()
        for f in C.manifest_files(root):
            rel = f.relative_to(root)
            (other / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, other / rel)
        _ok(other, "apply")
        root = other
    _builds(root)


@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / ctest")
@pytest.mark.parametrize("prefix", [True, False], ids=["prefix", "no-prefix"])
def test_a_pre_1927_reset_body_is_withdrawn(tmp_path, prefix):
    """The issue's case: the body an older jm scaffolded is jm's still."""
    root = _project(tmp_path, prefix)
    _ok(root, "object", "o", "--no-state")
    core = next((root / "native" / "src").rglob("o_core.c"))
    text = core.read_text(encoding="utf-8")
    assert text.count(_NEW_RESET) == 1, text
    core.write_text(text.replace(_NEW_RESET, _OLD_RESET), encoding="utf-8")
    out = _ok(root, "method", "o", *OVERRIDES["reset-with-params"])
    assert "withdrew the built-in reset()" in out, out
    assert "no longer jm's scaffold" not in out, out
    _builds(root)


@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / ctest")
def test_an_authors_c_test_is_kept_and_named(tmp_path):
    """The C test is the author's once they grow it: kept, and its stale
    call named, rather than rewritten."""
    root = _project(tmp_path, False)
    _ok(root, "object", "o", "--state", "gain:double:1.0")
    test_c = next((root / "native" / "tests").rglob("test_o_core.c"))
    test_c.write_text(
        test_c.read_text(encoding="utf-8").replace(
            "int main(void)\n{", "int main(void)\n{\n    /* mine */"
        ),
        encoding="utf-8",
    )
    out = _ok(root, "method", "o", *OVERRIDES["reset-with-params"])
    assert "/* mine */" in test_c.read_text(encoding="utf-8")
    assert "calls o_reset() with the built-in's arguments" in out, out


def test_a_c_test_status_allow_names_is_kept(tmp_path):
    """The refresh asks the one write guard (gh-2906): a C test the project
    lists in `status_allow` is the author's, scaffold or not."""
    root = _project(tmp_path, False)
    _ok(root, "object", "o", "--state", "gain:double:1.0")
    cfg = C.load(root)
    cfg["project"]["status_allow"] = ["native/tests/test_o_core.c"]
    C.save(root, cfg)
    test_c = next((root / "native" / "tests").rglob("test_o_core.c"))
    before = test_c.read_bytes()
    out = _ok(root, "method", "o", *OVERRIDES["reset-with-params"])
    assert test_c.read_bytes() == before
    assert f"keep    {test_c}" in out, out
