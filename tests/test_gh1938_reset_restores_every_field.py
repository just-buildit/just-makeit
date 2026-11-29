"""gh-1938: ``reset()`` restores every declared state field.

`make_state_ctx` took a ``roles`` mapping under which a ``"config"`` field
was skipped by ``reset()`` -- "preserved on reset" -- and no caller ever
passed one, so the path was unreachable since the `_context` split. It is
deleted: a field ``reset()`` should keep is the author's to say, through
``reset_impl`` (gh-1882), and jm's own reset restores them all.

GATE: (a) the rendered ``<comp>_reset`` body assigns every declared field
      -- each scalar its default, each array zeroed -- for the field shapes
      a state can take; (b) end to end, a built object whose fields were
      moved off their defaults through its setters reads every default
      back after ``reset()``.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _cmake import PYTHON3_ARG
from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit import _csym as CSYM
from just_makeit._context import make_state_ctx

#: Field shapes: scalars of each kind, a bool, and an array.
_FIELDS = [
    ("gain", "double", "1.5"),
    ("order", "int", "3"),
    ("on", "bool", "true"),
    ("taps", "float[4]", "0"),
]


@pytest.mark.parametrize("n", range(1, len(_FIELDS) + 1))
def test_the_reset_body_restores_every_field(n):
    fields = _FIELDS[:n]
    ctx = make_state_ctx("o", "O", fields, csym="o")
    body = ctx["reset_assignments"]
    for name, ctype, dflt in fields:
        if ctype.endswith("]"):
            want = f"memset(state->{name}, 0, sizeof(state->{name}));"
        else:
            want = f"state->{name} = "
        assert want in body, (name, body)


def _ok(root: Path, *argv: str) -> None:
    r = run_cli(*argv, cwd=root)
    assert r.returncode == 0, (argv, (r.stdout + r.stderr)[-3000:])


@pytest.mark.skipif(shutil.which("cmake") is None, reason="no cmake")
def test_a_built_object_reads_every_default_back(tmp_path):
    pytest.importorskip("numpy")
    _ok(tmp_path, "new", "p")
    root = tmp_path / "p"
    _ok(root, "object", "o", "--arg-type", "float", "--return-type", "float",
        *(a for f in _FIELDS for a in ("--state", ":".join(f))))  # fmt: skip
    # cmake itself, not `jm build`: that goes on to package a wheel, whose
    # repair step needs patchelf, and nothing here is about the wheel. The
    # extension lands in `src/p/`, where the program below imports it.
    for cmd in (
        ["cmake", "-S", str(root), "-B", str(root / "build"), PYTHON3_ARG],
        ["cmake", "--build", str(root / "build"), "--parallel"],
    ):
        built = subprocess.run(cmd, capture_output=True, text=True)
        assert built.returncode == 0, (cmd, built.stdout + built.stderr)
    cfg = C.load(root)
    assert C.state_vars(cfg, "o"), CSYM.stem(cfg, "o")
    prog = "\n".join(
        [
            "import sys",
            "sys.path.insert(0, 'src')",
            "import numpy as np",
            "from p import O",
            "o = O()",
            "o.set_gain(9.0)",
            "o.set_order(7)",
            "o.set_on(False)",
            "o.set_taps(np.full(4, 2.0, dtype=np.float32))",
            "o.reset()",
            "print('gain', o.get_gain())",
            "print('order', o.get_order())",
            "print('on', o.get_on())",
            "print('taps', [float(v) for v in o.get_taps()])",
        ]
    )
    r = subprocess.run(
        [sys.executable, "-c", prog], cwd=root, capture_output=True, text=True
    )
    assert r.returncode == 0, r.stderr[-3000:]
    out = r.stdout.split("\n")
    assert "gain 1.5" in out, r.stdout
    assert "order 3" in out, r.stdout
    assert "on True" in out, r.stdout
    assert "taps [0.0, 0.0, 0.0, 0.0]" in out, r.stdout
