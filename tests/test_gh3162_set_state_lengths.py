"""gh-3162: an existing project gets the ``set_state`` that names the lengths.

``set_state`` refused a state of the wrong length with "state blob size
mismatch" and neither length. The new text is in every fresh render, and a
module fragment keeps the function bodies it has, so ``jm apply`` has to
recognise its own earlier wrapper and replace it -- and leave alone one whose
code or message the author changed.

What the message says is asserted on a compiled project by
``test_gh1509_serializable_scaffold.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from _jmrun import run_cli

from just_makeit._context._methods import (
    set_state_size_c,
    set_state_size_c_before_3162,
)

SIZE = "{}_state_bytes(self->handle)"
FILES = {
    "solo": "native/src/solo/solo_ext.c",  # a standalone object
    "osc": "native/src/m/m_ext_osc.c",  # a module's fragment
}


def _ok(root: Path, *argv: str) -> str:
    r = run_cli(*argv, cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


@pytest.fixture
def old(tmp_path) -> Path:
    """A settled project whose bindings are the ones jm wrote before."""
    _ok(tmp_path, "new", "p", "--no-c-prefix")
    root = tmp_path / "p"
    _ok(root, "module", "m")
    state = ("--serializable", "--state", "phase:double:0.0")
    _ok(root, "object", "solo", *state)
    _ok(
        root,
        *("object", "osc", "--module", "m", *state),
        *("--set-state-status-error", "OSC_E:RuntimeError:not this one"),
    )
    _ok(root, "apply")
    for comp, rel in FILES.items():
        size = SIZE.format(comp)
        _edit(
            root / rel,
            set_state_size_c(size),
            set_state_size_c_before_3162(size),
        )
    return root


def _edit(path: Path, was: str, now: str) -> None:
    text = path.read_text("utf-8")
    assert text.count(was) == 1, text
    path.write_text(text.replace(was, now), encoding="utf-8")


def test_apply_replaces_jms_earlier_wrapper(old):
    assert run_cli("status", "--check", cwd=old).returncode != 0
    _ok(old, "apply")
    for comp, rel in FILES.items():
        text = (old / rel).read_text("utf-8")
        assert text.count(set_state_size_c(SIZE.format(comp))) == 1, text
        assert text.count("state blob size mismatch") == 1, text
    _ok(old, "status", "--check")


def test_a_formatted_wrapper_is_still_jms(old):
    """clang-format's spacing, and a literal it split in two."""
    path = old / FILES["osc"]
    _edit(
        path,
        '(PyExc_ValueError, "state blob size mismatch");',
        '(PyExc_ValueError,\n                 "state blob "\n'
        '                 "size mismatch");',
    )
    _edit(path, "if (!PyBytes_Check(arg)) {", "if (!PyBytes_Check (arg))\n  {")
    _ok(old, "apply")
    assert set_state_size_c(SIZE.format("osc")) in path.read_text("utf-8")


@pytest.mark.parametrize(
    "was, now",
    [
        ('"state blob size mismatch"', '"wrong oscillator"'),
        ('"set_state expects bytes"', '"give me bytes"'),
        (
            "    if (!PyBytes_Check(arg)) {",
            "    osc_note(self->handle);\n    if (!PyBytes_Check(arg)) {",
        ),
    ],
)
def test_a_wrapper_the_author_changed_is_kept(old, was, now):
    path = old / FILES["osc"]
    _edit(path, was, now)
    _ok(old, "apply")
    text = path.read_text("utf-8")
    assert now in text and "got %zd bytes" not in text, text
