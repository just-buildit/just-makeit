"""``jm object --impl reset::`` records the body it lifts (gh-2991).

The lift spliced the body into ``reset()`` and left the manifest silent. The
replay then read ``reset()`` as jm's own, so ``status --check`` reported the
``.pyi`` and the pytest file STALE the moment the object was made, and
``apply`` wrote back a claim that reset() restores every declared default.

The body is now an inline ``reset_impl``, through the channel ``create::``
records ``create_impl`` by (gh-2959), with the same two refusals.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))

from _jmrun import run_cli  # noqa: E402

from just_makeit import _config as C  # noqa: E402
from just_makeit._textio import write_text  # noqa: E402

#: What ``--impl`` lifts: a string literal holding what TOML must escape, and
#: a name ``--replace`` changes.
_LIFTED_C = r"""
void reset(void)
{
    (void)state;
    if ("a\n\"\"\""[0] == 'a')
        puts("SCALE");
}
void create(void)
{
    (void)obj;
}
"""

_SCALAR = ("--arg-type", "float", "--return-type", "float")
_STATE = ("--state", "gain:double:1.0", "--state", "n:int:3")

#: {shape: (module, the flags ``jm object`` takes beside ``--impl``)}.
SHAPES = {
    "standalone": ("", (*_SCALAR, *_STATE)),
    "module": ("m", (*_SCALAR, *_STATE)),
    "header_only": ("", (*_SCALAR, *_STATE, "--header-only")),
    "opaque": ("", (*_SCALAR, "--opaque-state", "--no-step")),
    "no_state": ("", (*_SCALAR, "--no-state")),
    "init_params": ("m", (*_SCALAR, "--init-param", "size:int:4")),
    "blocks": ("", ("--arg-type", "float", "--variable-output", *_STATE)),
    "array": (
        "",
        (*_SCALAR, *_STATE, "--state", "taps:float[4]", "--serializable"),
    ),
}


def _jm(*args: str, cwd: Path) -> None:
    r = run_cli(*args, cwd=cwd)
    assert r.returncode == 0, f"jm {args}:\n{r.stdout}\n{r.stderr}"


def _project(tmp_path: Path, module: str) -> Path:
    _jm("new", "pp", cwd=tmp_path)
    root = tmp_path / "pp"
    if module:
        _jm("module", module, cwd=root)
    write_text(tmp_path / "lifted.c", _LIFTED_C)
    return root


def _lift(root: Path, module: str, flags: "tuple[str, ...]", *slots: str):
    """``jm object o`` lifting each of *slots* from ``../lifted.c``."""
    return run_cli(
        "object", "o", *(("--module", module) if module else ()), *flags,
        *(a for s in slots for a in ("--impl", f"{s}::../lifted.c::{s}")),
        "--replace", "SCALE::3.0",
        cwd=root,
    )  # fmt: skip


def _tree(root: Path) -> "dict[str, bytes]":
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _reset_file(root: Path) -> Path:
    """The one file under ``native`` that defines ``pp_o_reset``."""
    found = [
        p
        for p in (root / "native").rglob("o_core.[ch]")
        if "\npp_o_reset(" in p.read_text("utf-8")
        and 'puts("3.0");' in p.read_text("utf-8")
    ]
    assert len(found) == 1, found
    return found[0]


@pytest.mark.parametrize("shape", SHAPES)
def test_the_lifted_body_is_what_apply_replays(
    tmp_path: Path, shape: str
) -> None:
    module, flags = SHAPES[shape]
    root = _project(tmp_path, module)
    r = _lift(root, module, flags, "reset")
    assert r.returncode == 0, r.stdout + r.stderr

    r = run_cli("status", "--check", cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr

    before = _tree(root)
    _jm("apply", cwd=root)
    assert _tree(root) == before

    # The sacred file holding the body, written again from the manifest.
    holder = _reset_file(root)
    holder.unlink()
    _jm("apply", cwd=root)
    assert holder.read_bytes() == before[holder.relative_to(root).as_posix()]


def test_create_and_reset_are_both_recorded(tmp_path: Path) -> None:
    root = _project(tmp_path, "")
    r = _lift(root, "", (*_SCALAR, *_STATE), "create", "reset")
    assert r.returncode == 0, r.stdout + r.stderr
    section = C.load(root)["o"]
    assert section["create_impl"].strip() == "(void)obj;"
    assert 'puts("3.0");' in section["reset_impl"]
    r = run_cli("status", "--check", cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr


def test_a_body_for_a_reset_that_is_not_there_is_refused(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path, "")
    before = _tree(root)
    r = _lift(root, "", (*_SCALAR, *_STATE, "--no-reset"), "reset")
    assert r.returncode != 0, r.stdout + r.stderr
    for said in ("--impl reset::", "--no-reset", "Drop one"):
        assert said in r.stderr, r.stderr
    assert _tree(root) == before


@pytest.mark.parametrize(
    "source, why",
    [
        ("void reset(void)\n{\n}\n", "an empty body"),
        ('void reset(void)\n{\n    puts("{component}");\n}\n', "placeholder"),
    ],
)
def test_a_body_that_would_not_replay_is_refused(
    tmp_path: Path, source: str, why: str
) -> None:
    root = _project(tmp_path, "")
    write_text(tmp_path / "lifted.c", source)
    before = _tree(root)
    r = _lift(root, "", (*_SCALAR, *_STATE), "reset")
    assert r.returncode != 0 and why in r.stderr, r.stdout + r.stderr
    assert "--impl reset::" in r.stderr, r.stderr
    assert _tree(root) == before
