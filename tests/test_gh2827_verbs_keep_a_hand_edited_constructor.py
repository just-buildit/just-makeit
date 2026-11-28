"""gh-2827: a member verb leaves a hand-edited module constructor alone.

`jm apply` keeps a module fragment's ``tp_init`` (gh-2555): it re-renders
the create-failure block and warnings only when the rest is jm's render,
and otherwise keeps the constructor and reports, gating. Every member verb
(`error`, `warning`, `method`, ...) went through
`_object._regenerate_module_now`, which regenerates ``<Obj>_init`` whole, so
an edit anywhere in the constructor was lost with no word.

A verb now does to a kept fragment's constructor exactly what `apply` does:
`_docsync.reconcile_constructor`, one helper both call. An owned fragment
(``fragment = "generated"``) is still rendered whole.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from _jmrun import run_cli
from just_makeit import _docsync

EDIT = "(void) 0; /* hand edit */"


def _ok(*args: str, cwd: Path) -> str:
    r = run_cli(*args, cwd=cwd)
    assert r.returncode == 0, (args, r.stdout, r.stderr)
    return r.stdout + r.stderr


def _frag(proj: Path) -> Path:
    return proj / "native" / "src" / "dsp" / "dsp_ext_acc.c"


def _project(root: Path, *, owned: bool = False) -> Path:
    _ok("new", "p", cwd=root)
    proj = root / "p"
    _ok("module", "dsp", cwd=proj)
    _ok(
        "object", "acc", "--module", "dsp", "--state", "flag:bool:false",
        "--init-param", "mode:int:0", cwd=proj,
    )  # fmt: skip
    _ok(
        "error", "acc", "--module", "dsp", "--category", "ValueError",
        "--message", "first", cwd=proj,
    )  # fmt: skip
    if owned:
        path = proj / "objects" / "acc.toml"
        text = path.read_text("utf-8")
        assert text.count("[acc]\n") == 1, text
        path.write_text(
            text.replace("[acc]\n", '[acc]\nfragment = "generated"\n'),
            "utf-8",
        )
        _ok("apply", cwd=proj)
    return proj


def _hand_edit(proj: Path) -> None:
    """A statement of the author's in `Acc_init`, before its return."""
    frag = _frag(proj)
    text = frag.read_text("utf-8")
    body = _docsync._init_body(text)
    assert body and body.count("    return 0;\n}") == 1, body
    frag.write_text(
        text.replace(
            body,
            body.replace("    return 0;\n}", f"    {EDIT}\n    return 0;\n}}"),
        ),
        "utf-8",
    )


VERBS = {
    "error": (
        "error", "acc", "--module", "dsp", "--category", "KeyError",
        "--message", "second",
    ),
    "warning": (
        "warning", "acc", "--module", "dsp", "--condition", "flag",
        "--category", "UserWarning", "--message", "w",
    ),
    "method": (
        "method", "acc", "bump", "--module", "dsp", "--param", "n:int",
        "--return-type", "int",
    ),
}  # fmt: skip


@pytest.mark.parametrize("verb", sorted(VERBS))
def test_a_verb_keeps_an_edit_in_the_constructor(tmp_path, verb) -> None:
    proj = _project(tmp_path)
    _hand_edit(proj)
    out = _ok(*VERBS[verb], cwd=proj)
    assert EDIT in _frag(proj).read_text("utf-8"), out
    if verb == "method":
        assert "Acc_bump" in _frag(proj).read_text("utf-8"), out


def test_an_error_verb_over_a_hand_edited_constructor_reports(
    tmp_path,
) -> None:
    """The edit is kept, the new exception is NOT written into a
    constructor jm cannot show is its own, and the disagreement is
    reported, gating -- `apply`'s answer."""
    proj = _project(tmp_path)
    _hand_edit(proj)
    out = _ok(*VERBS["error"], cwd=proj)
    assert "constructor's diagnostics disagree" in out, out
    init = _docsync._init_body(_frag(proj).read_text("utf-8"))
    assert '"first"' in init and "second" not in init, init
    r = run_cli("status", "--check", cwd=proj)
    assert r.returncode != 0, r.stdout


def test_a_verb_still_rerenders_the_diagnostics_of_jms_constructor(
    tmp_path,
) -> None:
    proj = _project(tmp_path)
    out = _ok(*VERBS["error"], cwd=proj)
    assert "constructor (" in out, out
    init = _docsync._init_body(_frag(proj).read_text("utf-8"))
    assert "PyExc_KeyError" in init and '"second"' in init, init
    assert "first" not in init, init


def test_an_owned_fragment_is_rendered_whole(tmp_path) -> None:
    """`fragment = "generated"` is jm's file: an edit in it is not kept."""
    proj = _project(tmp_path, owned=True)
    _hand_edit(proj)
    _ok(*VERBS["error"], cwd=proj)
    text = _frag(proj).read_text("utf-8")
    assert EDIT not in text, text
    assert "PyExc_KeyError" in text, text


def test_a_changed_kwlist_rerenders_the_constructor_and_says_so(
    tmp_path,
) -> None:
    """A verb run after the manifest gained a constructor parameter must
    write the new kwlist, which a kept constructor cannot be left without:
    it re-renders the constructor whole and says what it replaced."""
    proj = _project(tmp_path)
    _hand_edit(proj)
    path = proj / "objects" / "acc.toml"
    path.write_text(
        path.read_text("utf-8")
        + '\n[[acc.init_params]]\nname = "extra"\ntype = "int"\n'
        'default = "0"\n',
        "utf-8",
    )
    out = _ok(*VERBS["error"], cwd=proj)
    text = _frag(proj).read_text("utf-8")
    assert '"extra"' in text, out
    assert "constructor re-rendered whole" in out, out
    assert EDIT not in text, text


def _warned_project(root: Path) -> Path:
    """A project declaring one warning, whose C condition the author then
    edits: a jm-shaped block under a condition the manifest does not
    render."""
    proj = _project(root)
    _ok(
        "warning", "acc", "--module", "dsp", "--condition", "flag",
        "--category", "UserWarning", "--message", "w", cwd=proj,
    )  # fmt: skip
    frag = _frag(proj)
    text = frag.read_text("utf-8")
    assert text.count("self->handle->flag") == 1, text
    frag.write_text(
        text.replace("self->handle->flag", "self->handle->flag && mode"),
        "utf-8",
    )
    return proj


@pytest.mark.parametrize("verb", ["error", "method"])
def test_an_edited_warning_condition_survives_a_verb(tmp_path, verb) -> None:
    """gh-2848's strictness holds for every verb but `remove warning`: a
    warning condition the author edited is theirs, kept, and `status
    --check` says the constructor disagrees with the manifest."""
    proj = _warned_project(tmp_path)
    _ok(*VERBS[verb], cwd=proj)
    assert "flag && mode" in _frag(proj).read_text("utf-8")
    r = run_cli("status", "--check", cwd=proj)
    assert r.returncode != 0, r.stdout
    assert "DIAGNOSTICS" in r.stdout, r.stdout


def test_remove_warning_releases_its_condition(tmp_path) -> None:
    """`jm remove warning` names the condition it drops, so the block under
    it -- whatever the author did to its text -- goes with it."""
    proj = _project(tmp_path)
    _ok(
        "warning", "acc", "--module", "dsp", "--condition", "flag",
        "--category", "UserWarning", "--message", "w", cwd=proj,
    )  # fmt: skip
    _ok("remove", "warning", "flag", "--object", "acc", "-f", cwd=proj)
    assert "PyErr_WarnEx" not in _frag(proj).read_text("utf-8")
    r = run_cli("status", "--check", cwd=proj)
    assert r.returncode == 0, r.stdout


def test_one_reconcile_serves_apply_and_the_verbs() -> None:
    """No second copy of the reconcile: `reconcile_init_diagnostics` is
    called from `reconcile_constructor` alone, and both `apply` and the verb
    path reach the constructor through `reconcile_fragment`, the one
    in-place reconcile of a kept fragment (gh-2918)."""
    src = Path(_docsync.__file__).parent
    calls = {
        p.name: len(re.findall(r"\breconcile_init_diagnostics\(", t))
        for p in sorted(src.glob("*.py"))
        if (t := p.read_text("utf-8"))
    }
    # the definition and its one call, both in _docsync
    assert {k: v for k, v in calls.items() if v} == {"_docsync.py": 2}, calls
    obj = (src / "_object.py").read_text("utf-8")
    ds = (src / "_docsync.py").read_text("utf-8")
    assert "_docsync.reconcile_fragment(" in obj
    assert "reconcile_constructor(" not in obj
    body = ds[ds.index("def reconcile_fragment(") :]
    body = body[: body.index("\ndef ")]
    assert "reconcile_constructor(" in body
    apply_side = ds[ds.index("def refresh_module_fragment_docs(") :]
    apply_side = apply_side[: apply_side.index("\ndef ")]
    assert "reconcile_fragment(" in apply_side
    assert "INIT_DIAGNOSTICS_FIX" not in obj
