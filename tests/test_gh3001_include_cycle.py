"""gh-3001: jm writes no include that would make a header include itself.

A param's ``header`` is written into the ``_core.h`` that names its type. A
header that includes that ``_core.h`` back -- directly, or through others --
is read before the types the core declares, or leaves the core without the
ones it includes the header for: one of the two breaks, by the order a
translation unit meets them. The author's own project builds with the type
forward-declared in ``lo_core.h``; writing the include broke it with
``unknown type name 'demo_lo_state_t'``.

The rule, for a header that reaches the core it would be written into:

- the core already has the types: ``apply`` writes nothing and says nothing;
- it provably lacks one: a refusal before anything is written, naming the
  cycle and the way out;
- jm cannot tell (an include it cannot read could declare the type):
  nothing is written, and the same text is a warning.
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

FOREIGN = "demo/tlm/tlm.h"
SPEC = f"t:tlm_t *:capsule:demo.tlm:{FOREIGN}"
FORWARD = "typedef struct tlm tlm_t;"
#: The header the author wrote: it needs the core's state type, so it
#: includes the core.
TLM = (
    "#ifndef TLM_H\n#define TLM_H\n{inc}\n"
    "typedef struct tlm tlm_t;\n"
    "demo_lo_state_t *tlm_owner(tlm_t *t);\n#endif\n"
)
CORE = '#include "demo/lo/lo_core.h"'


def _jm(root: Path, *args: str) -> str:
    r = run_cli(*args, cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def _snapshot(root: Path) -> "dict[str, bytes]":
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "build" not in p.relative_to(root).parts
    }


def _project(
    tmp_path: Path, *, forward: str = "", tlm: str = TLM, via: str = CORE
) -> Path:
    """``dsp.lo``, whose ``lo_core.h`` the author gave the line *forward*,
    and ``demo/tlm/tlm.h`` that includes *via*."""
    _jm(tmp_path, "new", "demo")
    root = tmp_path / "demo"
    _jm(root, "module", "dsp")
    _jm(root, "object", "lo", "--module", "dsp")
    path = INC.resolve(root, FOREIGN)
    path.parent.mkdir(parents=True)
    _textio.write_text(path, tlm.format(inc=via))
    mid = INC.resolve(root, "demo/tlm/mid.h")
    _textio.write_text(mid, f"#ifndef MID_H\n#define MID_H\n{CORE}\n#endif\n")
    core_h = INC.core_h(root, "lo")
    text = core_h.read_text(encoding="utf-8")
    anchor = '#include "demo/clib_common.h"'
    assert text.count(anchor) == 1
    _textio.write_text(core_h, text.replace(anchor, f"{anchor}\n{forward}"))
    return root


def _view(root: Path) -> "run_cli.__class__":
    return run_cli(
        *("view", "lo", "Slow", "--module", "dsp"),
        *("--create-fn", "demo_lo_slow", "--init-param", SPEC),
        cwd=root,
    )


def _includes_foreign(root: Path) -> bool:
    return FOREIGN in INC.core_h(root, "lo").read_text(encoding="utf-8")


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


def _define_owner(root: Path) -> None:
    """The author's body for the one function ``tlm.h`` declares."""
    core_c = INC.src_path(root, "lo") / "lo_core.c"
    with core_c.open("a", encoding="utf-8") as fh:
        fh.write("\ndemo_lo_state_t *tlm_owner(tlm_t *t)\n")
        fh.write("{\n    (void)t;\n    return 0;\n}\n")


# -- the type is already there -----------------------------------------------


@pytest.mark.parametrize("via", [CORE, '#include "demo/tlm/mid.h"'])
def test_a_forward_declared_type_writes_no_include(
    tmp_path: Path, via: str
) -> None:
    """Directly or through another header, the core has `tlm_t`."""
    root = _project(tmp_path, forward=FORWARD, via=via)
    r = _view(root)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not _includes_foreign(root)
    assert "includes" not in r.stderr, r.stderr
    before = _snapshot(root)
    _jm(root, "apply")
    assert _snapshot(root) == before
    _jm(root, "status", "--check")


@_NEEDS_BUILD
def test_a_forward_declared_type_builds(tmp_path: Path) -> None:
    root = _project(tmp_path, forward=FORWARD)
    _jm(
        root,
        "view",
        "lo",
        "Slow",
        "--module",
        "dsp",
        "--create-fn",
        "demo_lo_slow",
        "--init-param",
        SPEC,
    )
    _define_owner(root)
    _build(root)


def test_apply_writes_no_include_for_a_view_declared_by_hand(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path, forward=FORWARD)
    _jm(
        root,
        "view",
        "lo",
        "Slow",
        "--module",
        "dsp",
        "--create-fn",
        "demo_lo_slow",
    )
    cfg = C.load(root)
    cfg["lo"]["views"][0]["init_params"] = [
        {
            "name": "t",
            "type": "tlm_t *",
            "capsule": "demo.tlm",
            "header": FOREIGN,
        }
    ]
    C.save(root, cfg)
    _jm(root, "apply")
    assert not _includes_foreign(root)


# -- the type is missing -----------------------------------------------------


@pytest.mark.parametrize("via", [CORE, '#include "demo/tlm/mid.h"'])
def test_a_missing_type_is_refused_before_anything_is_written(
    tmp_path: Path, via: str
) -> None:
    root = _project(tmp_path, via=via)
    before = _snapshot(root)
    r = _view(root)
    assert r.returncode == 1, r.stdout + r.stderr
    msg = r.stderr
    assert "includes native/inc/demo/lo/lo_core.h back" in msg, msg
    assert "native/inc/demo/tlm/tlm.h -> " in msg, msg
    assert "forward-declare" in msg and "`tlm_t *`" in msg, msg
    assert _snapshot(root) == before


# -- jm cannot tell ----------------------------------------------------------


def test_an_unreadable_include_warns_and_writes_nothing(
    tmp_path: Path,
) -> None:
    """`<vendor/types.h>` might declare `tlm_t`: no refusal, no include."""
    root = _project(tmp_path, forward="#include <vendor/types.h>")
    r = _view(root)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "jm cannot tell" in r.stderr, r.stderr
    assert "includes native/inc/demo/lo/lo_core.h back" in r.stderr
    assert not _includes_foreign(root)


def test_a_standard_include_does_not_hide_a_missing_type(
    tmp_path: Path,
) -> None:
    """`<stddef.h>` declares nothing of the project's."""
    root = _project(tmp_path, forward="#include <stddef.h>")
    r = _view(root)
    assert r.returncode == 1, r.stdout + r.stderr


# -- no cycle, no change -----------------------------------------------------


def test_a_header_that_does_not_include_the_core_is_still_written(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path, via="#include <stddef.h>")
    r = _view(root)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _includes_foreign(root)
    assert "jm cannot tell" not in r.stderr
