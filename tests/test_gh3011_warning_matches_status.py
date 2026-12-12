"""A command's drift warning and ``jm status`` agree (gh-3011).

``jm property <obj> _capsule`` warned that ``destroy`` and ``__exit__``
lacked a safety guard and that this failed ``jm status --check`` (GUARD),
then rewrote both teardowns itself: the check run straight after exited 0.
`_docsync.reconcile_fragment` asked what the fragment still lacked half way
through, before it had finished rewriting it. A record's field table had
the same shape: reported as stale by the ``jm record`` that then updated
it.

The question is now asked once the command is done, of the text the tree
holds (`_docsync.warn_fragment_drift`), by both callers of the reconcile.

GATE: every command that leaves a fragment names, as lacking a guard or a
record column, exactly what ``status --json`` then reports -- nothing where
jm rewrote it, the same members where the author's body is kept, whether
jm kept it because it was edited or because ``status_allow`` names the
file. The warning and ``status`` are asserted in separate tests, so each
fails on its own. Registration-free over the reconcile: no call to a drift
reporter may sit inside it. And a command that regenerates and then
applies (``jm add --state``) prints the warning once, from the apply, with
the trailer that counts it.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit import _docsync, _textio

FRAG = "native/src/m/m_ext_o.c"
LENDS = ("property", "o", "_capsule", "--module", "m",
         "--type", "capsule", "--capsule", "p.o")  # fmt: skip

_WARNED_GUARDS = re.compile(r"Missing safety guard\(s\) in ([\w, ]+):")
_WARNED_RECORD = re.compile(r"warning[^\n]*: record (\w+) builds")


def _ok(root: Path, *argv: str):
    r = run_cli(*argv, cwd=root)
    assert r.returncode == 0, (argv, (r.stdout + r.stderr)[-3000:])
    return r


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    _ok(tmp_path, "new", "p")
    root = tmp_path / "p"
    _ok(root, "module", "m")
    _ok(root, "object", "o", "--module", "m")
    return root


def _warned(run) -> "set[str]":
    return {
        member
        for hit in _WARNED_GUARDS.findall(run.stdout + run.stderr)
        for member in hit.split(", ")
    }


def _status(root: Path) -> dict:
    return json.loads(run_cli("status", "--json", cwd=root).stdout)


def _reported(root: Path) -> "set[str]":
    return {row["member"] for row in _status(root)["missing_guards"]}


def _own_destroy(root: Path) -> None:
    """The author's edit: a statement, so jm may not re-render the body."""
    path = root / FRAG
    anchor = "p_o_destroy(self->handle);\n        self->handle = NULL;"
    text = path.read_text(encoding="utf-8")
    head, sep, tail = text.partition("O_destroy(OObject *self")
    assert sep and anchor in tail
    tail = tail.replace(anchor, f'puts("mine");\n        {anchor}', 1)
    _textio.write_text(path, head + sep + tail)


def _allow(root: Path) -> None:
    cfg = C.load(root)
    cfg["project"]["status_allow"] = [FRAG]
    C.save(root, cfg)


def _by_apply(root: Path):
    """The same declaration, written into the manifest and applied."""
    cfg = C.load(root)
    cfg["o"].setdefault("properties", []).append(
        {"name": "_capsule", "type": "capsule", "capsule": "p.o"}
    )
    C.save(root, cfg)
    return _ok(root, "apply")


_CASES = pytest.mark.parametrize(
    "prepare, command, lacking",
    [
        pytest.param([], None, set(), id="verb-rewrites"),
        pytest.param([], _by_apply, set(), id="apply-rewrites"),
        pytest.param([_own_destroy], None, {"destroy"}, id="verb-keeps-edit"),
        pytest.param(
            [_own_destroy], _by_apply, {"destroy"}, id="apply-keeps-edit"
        ),
        pytest.param(
            [_allow], None, {"destroy", "__exit__"}, id="verb-allowed"
        ),
        pytest.param(
            [_allow], _by_apply, {"destroy", "__exit__"}, id="apply-allowed"
        ),
    ],
)


def _lend(root: Path, prepare, command):
    for step in prepare:
        step(root)
    return command(root) if command else _ok(root, *LENDS)


# The two halves are separate tests, each against the expected answer
# rather than against each other: a sabotage of either reader turns its
# own test red, and one of the predicate both read turns both red.
@_CASES
def test_the_warning_names_what_is_lacking(
    proj: Path, prepare, command, lacking
):
    run = _lend(proj, prepare, command)
    assert _warned(run) == lacking, run.stdout + run.stderr


@_CASES
def test_status_reports_what_is_lacking(proj: Path, prepare, command, lacking):
    _lend(proj, prepare, command)
    assert _reported(proj) == lacking
    check = run_cli("status", "--check", cwd=proj)
    assert (check.returncode != 0) == bool(lacking), check.stdout


def test_a_command_that_applies_twice_warns_once(proj: Path):
    """`jm add --state` regenerates the module, then applies the manifest:
    two askings of one unchanged fragment, one warning, and the trailer
    still counts it."""
    _own_destroy(proj)
    _ok(proj, *LENDS)
    run = _ok(proj, "add", "--state", "g:double", "--object", "o", "-f")
    said = run.stdout + run.stderr
    assert said.count("Missing safety guard(s) in destroy:") == 1, said
    assert "1 of the warning(s) above fail" in said, said
    assert _reported(proj) == {"destroy"}


@pytest.mark.parametrize("allowed", [False, True], ids=["written", "kept"])
def test_a_record_warning_names_what_status_reports(proj: Path, allowed: bool):
    cols = ("--field", "locked:int", "--field", "snr:double")
    _ok(proj, "record", "o", "st_t", *cols)
    _ok(proj, "method", "o", "st", "--module", "m", "--single",
        "--return-type", "st_t", "--arg-type", "void")  # fmt: skip
    if allowed:
        _allow(proj)
    run = _ok(proj, "record", "o", "st_t", *cols, "--field", "age:int")
    warned = bool(_WARNED_RECORD.search(run.stdout + run.stderr))
    reported = bool(_status(proj)["record_drift"])
    assert (warned, reported) == (allowed, allowed), run.stdout + run.stderr


def test_the_reconcile_reports_nothing_it_may_still_change():
    """No drift question is asked from inside `reconcile_fragment`."""
    tree = ast.parse(Path(_docsync.__file__).read_text(encoding="utf-8"))
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}

    def called(name: str) -> "set[str]":
        return {
            c.func.id
            for c in ast.walk(funcs[name])
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
        }

    reporters = called("warn_fragment_drift")
    assert reporters, "warn_fragment_drift calls no reporter"
    early = called("reconcile_fragment") & (
        reporters | {"warn_fragment_drift"}
    )
    assert not early, early
