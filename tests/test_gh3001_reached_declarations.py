"""gh-3001: jm adds no declaration or definition a header already gives.

`jm property`, `jm method` and `apply` put an accessor's prototype in the
sacred ``_core.h`` and its stub in ``_core.c``. Both looked only at those
two files, so an author whose own header -- one ``_core.h`` includes --
already declares the function got a second, conflicting declaration
(``conflicting types for 'row_count'``), and one who wrote it ``static
inline`` or as a macro got a definition of it in ``_core.c`` as well.

A name a header ``_core.h`` reaches declares, as a prototype, a ``static
inline`` function or a macro, is declared: with any valid signature, jm adds
no prototype and no stub for it. Both ways the standalone and the module
object are the same: the one injector and the one definition reader.
"""

from __future__ import annotations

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

_NEEDS_BUILD = pytest.mark.skipif(
    shutil.which("cmake") is None or default_cc() is None,
    reason="needs cmake and a compiler",
)

ROWS = "demo/rows/rows.h"
NAMES = ("row_count", "row_at")

#: What each provider gives the project. A prototype needs its body: the
#: author's, in ``_core.c``. The others define it in the header.
HEADER = {
    "proto": (
        "int row_count(const void *s);\nint row_at(const void *s, int i);\n"
    ),
    "inline": (
        "static inline int row_count(const void *s)\n"
        "{\n    (void)s;\n    return 0;\n}\n"
        "static inline int row_at(const void *s, int i)\n"
        "{\n    (void)s;\n    return i;\n}\n"
    ),
    "macro": "#define row_count(s) ((size_t)0)\n#define row_at(s, i) ((int)(i))\n",
}
BODY = (
    "\nint row_count(const void *s) { (void)s; return 0; }\n"
    "int row_at(const void *s, int i) { (void)s; return i; }\n"
)
PROVIDERS = list(HEADER)


def _jm(root: Path, *args: str) -> str:
    r = run_cli(*args, cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def _include(root: Path, comp: str, spelling: str) -> None:
    core_h = INC.core_h(root, comp)
    text = core_h.read_text(encoding="utf-8")
    anchor = '#include "demo/clib_common.h"'
    assert text.count(anchor) == 1
    line = f'{anchor}\n#include "{spelling}"'
    _textio.write_text(core_h, text.replace(anchor, line))


def _rows_header(root: Path, provider: str) -> None:
    path = INC.resolve(root, ROWS)
    path.parent.mkdir(parents=True)
    _textio.write_text(
        path,
        "#ifndef ROWS_H\n#define ROWS_H\n#include <stddef.h>\n"
        + HEADER[provider]
        + "#endif\n",
    )


def _standalone(tmp_path: Path, provider: str) -> Path:
    """``rd``, whose ``_core.h`` includes the author's ``rows.h``."""
    _jm(tmp_path, "new", "demo")
    root = tmp_path / "demo"
    _jm(root, "object", "rd")
    _rows_header(root, provider)
    _include(root, "rd", ROWS)
    if provider == "proto":
        core_c = INC.src_path(root, "rd") / "rd_core.c"
        with core_c.open("a", encoding="utf-8") as fh:
            fh.write(BODY)
    return root


def _property(root: Path, comp: str = "rd") -> None:
    _jm(
        root,
        *("property", comp, "rows", "--type", "list"),
        *("--value-type", "int"),
        *("--count-fn", "row_count", "--value-fn", "row_at"),
    )


def _mentions(path: Path) -> int:
    text = path.read_text(encoding="utf-8")
    return sum(text.count(n) for n in NAMES)


def _build(root: Path) -> None:
    build = root / "build"
    for cmd in (
        ["cmake", "-S", root, "-B", build, PYTHON3_ARG],
        ["cmake", "--build", build],
    ):
        r = subprocess.run(
            [str(c) for c in cmd], capture_output=True, text=True
        )
        assert r.returncode == 0, r.stdout + r.stderr


def _snapshot(root: Path) -> "dict[str, bytes]":
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "build" not in p.relative_to(root).parts
    }


# -- the declaration ---------------------------------------------------------


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_property_declares_nothing_a_reached_header_declares(
    tmp_path: Path, provider: str
) -> None:
    root = _standalone(tmp_path, provider)
    _property(root)
    assert _mentions(INC.core_h(root, "rd")) == 0
    _jm(root, "apply")
    assert _mentions(INC.core_h(root, "rd")) == 0


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_second_apply_changes_nothing(tmp_path: Path, provider: str) -> None:
    root = _standalone(tmp_path, provider)
    _property(root)
    before = _snapshot(root)
    _jm(root, "apply")
    assert _snapshot(root) == before
    _jm(root, "status", "--check")


@_NEEDS_BUILD
@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_standalone_object_builds(tmp_path: Path, provider: str) -> None:
    """On main every one of these stops at `conflicting types`."""
    root = _standalone(tmp_path, provider)
    _property(root)
    _jm(root, "apply")
    _build(root)


def test_a_macro_of_its_own_header_is_not_declared_again(
    tmp_path: Path,
) -> None:
    """`_core.h` itself `#define`s the accessors."""
    _jm(tmp_path, "new", "demo")
    root = tmp_path / "demo"
    _jm(root, "object", "rd")
    core_h = INC.core_h(root, "rd")
    text = core_h.read_text(encoding="utf-8")
    anchor = '#include "demo/clib_common.h"'
    macros = HEADER["macro"]
    _textio.write_text(core_h, text.replace(anchor, f"{anchor}\n{macros}"))
    _property(root)
    assert text.count("row_count") == 0
    assert _mentions(core_h) == 2  # the author's two `#define`s
    assert core_h.read_text(encoding="utf-8").count("row_count(") == 1


# -- the definition ----------------------------------------------------------


@pytest.mark.parametrize("provider", ["inline", "macro"])
def test_a_property_defines_nothing_a_header_defines(
    tmp_path: Path, provider: str
) -> None:
    root = _standalone(tmp_path, provider)
    _property(root)
    assert _mentions(INC.src_path(root, "rd") / "rd_core.c") == 0


@pytest.mark.parametrize("provider", ["inline", "macro"])
def test_a_method_stub_is_not_written_for_what_a_header_defines(
    tmp_path: Path, provider: str
) -> None:
    """`jm method` and the splice `apply` makes read the same sources."""
    root = _standalone(tmp_path, provider)
    _jm(
        root,
        *("method", "rd", "count", "--fn", "row_count"),
        *("--arg-type", "void", "--return-type", "int"),
    )
    core_c = INC.src_path(root, "rd") / "rd_core.c"
    assert "row_count" not in core_c.read_text(encoding="utf-8")
    _jm(root, "apply")
    assert "row_count" not in core_c.read_text(encoding="utf-8")
    assert _mentions(INC.core_h(root, "rd")) == 0


# -- a module object, from the manifest --------------------------------------


@pytest.mark.parametrize("provider", ["inline", "macro"])
def test_apply_adds_neither_to_a_module_object(
    tmp_path: Path, provider: str
) -> None:
    """A method added by editing the manifest: the additive path."""
    _jm(tmp_path, "new", "demo")
    root = tmp_path / "demo"
    _jm(root, "module", "dsp")
    _jm(root, "object", "lo", "--module", "dsp")
    _rows_header(root, provider)
    _include(root, "lo", ROWS)
    cfg = C.load(root)
    cfg["lo"]["methods"] = [
        {
            "name": "count",
            "fn": "row_count",
            "arg_type": "void",
            "return_type": "int",
        }
    ]
    C.save(root, cfg)
    _jm(root, "apply")
    core_h = INC.core_h(root, "lo").read_text(encoding="utf-8")
    assert "row_count" not in core_h
    core_c = INC.src_path(root, "lo") / "lo_core.c"
    assert "row_count" not in core_c.read_text(encoding="utf-8")
