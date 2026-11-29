"""gh-2927: a ``[module.X] objects`` entry must name a component.

A module's objects are components, each with its own ``[<obj>]`` table,
which `jm object --module` writes beside the entry. An entry naming no table
referred to nothing, and every reader went on as if it were a declaration:
`apply` built a default object under the name -- core, binding fragment,
stub, tests -- and exited 0, and a misspelt ``biqaud`` left the real
``biquad`` out of the module. `_config.member_table_errors` refuses the
entry in `load` and in `save`.

GATE: on a module project whose ``objects`` list gains a name with no table,
      every command -- one case of each from
      `test_gh2057_verb_leaves_what_apply_writes.CASES`, the derived list of
      every command jm dispatches that reads a project -- exits non-zero,
      names the entry on its ``error:`` line, and leaves the tree byte for
      byte; and `save` refuses to write one.
"""

from __future__ import annotations

import pytest

from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit._report import Refusal
from test_gh2057_verb_leaves_what_apply_writes import (
    CASES,
    SHAPES,
    _admits,
    _expand,
    _tree,
    shape_copy,  # noqa: F401  (the fixture)
)

#: The name the ghost entry spells: `o` misspelt, so the refusal can say
#: which table was meant.
_GHOST = "oo"


def _one_case_per_command():
    """The first case of each command that runs on the module shape."""
    for verb, cases in CASES.items():
        for cname, case in cases.items():
            if _admits(case, "module") and not case.refuses:
                yield pytest.param(verb, cname, id=verb)
                break


def _with_a_ghost(root) -> None:
    path = next(root.glob("modules/*.toml"))
    text = path.read_text(encoding="utf-8")
    assert text.count('objects = ["o"]') == 1, text
    path.write_text(
        text.replace('objects = ["o"]', f'objects = ["o", "{_GHOST}"]'),
        encoding="utf-8",
    )


@pytest.mark.parametrize("verb, cname", list(_one_case_per_command()))
def test_every_command_refuses_a_ghost_member(
    shape_copy,  # noqa: F811
    verb,
    cname,
):
    root = shape_copy("module")
    _with_a_ghost(root)
    before = _tree(root)
    r = run_cli(
        *_expand(CASES[verb][cname].argv, SHAPES["module"], root), cwd=root
    )
    errors = [ln for ln in r.stderr.splitlines() if ln.startswith("error:")]
    assert r.returncode != 0, (r.stdout + r.stderr)[-2000:]
    assert any(f"'{_GHOST}'" in e for e in errors), r.stderr[-2000:]
    assert "did you mean 'o'?" in r.stderr, r.stderr[-2000:]
    assert f"`jm object {_GHOST} --module mod`" in r.stderr, r.stderr[-2000:]
    assert _tree(root) == before, "a refused command wrote"


def test_save_refuses_a_ghost_member(shape_copy):  # noqa: F811
    root = shape_copy("module")
    cfg = C.load(root)
    cfg["module"]["mod"]["objects"].append(_GHOST)
    with pytest.raises(Refusal, match=f"names '{_GHOST}'"):
        C.save(root, cfg)


def test_a_member_with_a_table_is_not_refused():
    """The rule is about a table, not about spelling: an entry whose table
    exists, however short, loads."""
    assert (
        C.member_table_errors(
            {"module": {"m": {"objects": ["fir", "x"]}}, "fir": {}, "x": {}}
        )
        == []
    )
