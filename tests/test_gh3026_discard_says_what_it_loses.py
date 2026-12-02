"""gh-3026: `jm add` and `jm remove state` say what their rebuild destroys.

Both verbs rebuild the object through `_regenerate.run(..., discard=True)`,
which deletes ``<obj>_core.c`` and ``<obj>_core.h``, has `apply` write them
fresh, and restores nothing the author wrote in either. Their confirm
prompts said the rebuild "discards hand-written _core.c bodies": the header
went unnamed, and so did every ``#include``, ``#define``, helper and comment,
all of which went too. ``--force`` skips the prompt, so the whole loss was
silent, exit 0.

The wording now comes from one place, `_regenerate.discard_loss`, which
every prompt and the rebuild's own listing print.

GATE: on a project marked in each kind of text the wording names, each verb
      run with ``n`` prints the wording, which names both files and every
      kind, and writes nothing; the same verb under ``--force`` still
      prints it, and every marked kind is in fact gone. A verb that starts keeping
      a kind (gh-3026's merge) fails here until the wording stops claiming
      that kind is lost.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from _jmrun import run_cli

#: Each kind of hand-written text the wording names, the words it is named
#: by, and where the marker for it goes: (file, anchor, text inserted after
#: the anchor). The core files are `g_core.c` (C) and `g_core.h` (H).
_KINDS = {
    "function body": (
        "C",
        "    state->gain = 0.0f;\n",
        "    /* MARK_BODY */\n",
    ),
    "#include": (
        "H",
        '#include "p/clib_common.h"\n',
        "#include <math.h> /* MARK_INCLUDE */\n",
    ),
    "#define": (
        "H",
        '#include "p/clib_common.h"\n',
        "#define MARK_DEFINE 1\n",
    ),
    "helper function": (
        "C",
        '#include "p/g/g_core.h"\n',
        "\nstatic int\nmark_helper(void)\n{\n    return 0;\n}\n",
    ),
    "comment": (
        "C",
        '#include "p/g/g_core.h"\n',
        "\n/* MARK_COMMENT */\n",
    ),
}

#: The marker each kind leaves in the file, to ask whether it survived.
_MARKS = {
    "function body": "MARK_BODY",
    "#include": "MARK_INCLUDE",
    "#define": "MARK_DEFINE",
    "helper function": "mark_helper",
    "comment": "MARK_COMMENT",
}


def _core(proj: Path) -> "dict[str, Path]":
    return {
        "C": proj / "native" / "src" / "g" / "g_core.c",
        "H": proj / "native" / "inc" / "p" / "g" / "g_core.h",
    }


def _mark(proj: Path) -> None:
    files = _core(proj)
    for kind, (which, anchor, text) in _KINDS.items():
        f = files[which]
        src = f.read_text(encoding="utf-8")
        assert src.count(anchor) == 1, (kind, anchor, src)
        f.write_text(src.replace(anchor, anchor + text), encoding="utf-8")


def _snapshot(root: Path) -> "dict[str, bytes]":
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _project(tmp_path: Path) -> Path:
    assert run_cli("new", "p", "--object", "g", cwd=tmp_path).returncode == 0
    proj = tmp_path / "p"
    # `remove state` needs a field the scaffold's own code does not name.
    r = run_cli("add", "--state", "bias:float", "--force", cwd=proj)
    assert r.returncode == 0, r.stdout + r.stderr
    _mark(proj)
    return proj


_VERBS = {
    "add": ("add", "--state", "drive:float", "--object", "g"),
    "remove state": ("remove", "state", "bias", "--object", "g"),
}


def _wording(proj: Path) -> str:
    """The one statement of the loss, as `_regenerate.discard_loss` gives
    it for the project's object, whitespace-flattened."""
    from just_makeit import _config as C
    from just_makeit import _regenerate

    return " ".join(_regenerate.discard_loss(C.load(proj), "g").split())


def _flat(out: str) -> str:
    return " ".join(out.split())


def test_the_wording_names_both_files_and_every_kind(tmp_path):
    """The statement itself names both core files and every marked kind."""
    proj = _project(tmp_path)
    said = _wording(proj)
    unnamed = [w for w in ["g_core.c", "g_core.h", *_KINDS] if w not in said]
    assert not unnamed, f"discard_loss does not name {unnamed}: {said}"


@pytest.mark.parametrize("verb", sorted(_VERBS))
def test_the_prompt_says_it(tmp_path, verb):
    """Declined: the prompt carries the statement, and nothing is
    written."""
    proj = _project(tmp_path)
    before = _snapshot(proj)
    r = run_cli(*_VERBS[verb], cwd=proj, stdin="n\n")
    assert _snapshot(proj) == before, r.stdout + r.stderr
    assert _wording(proj) in _flat(r.stdout), (
        f"`jm {verb}`'s prompt does not say what its rebuild destroys"
        f"\n{r.stdout}"
    )


@pytest.mark.parametrize("verb", sorted(_VERBS))
def test_the_wording_is_what_force_does(tmp_path, verb):
    """Forced: the statement is still printed, and every kind it names is
    in fact gone -- the wording is held to the behavior both ways."""
    proj = _project(tmp_path)
    said = _wording(proj)
    r = run_cli(*_VERBS[verb], "--force", cwd=proj)
    assert r.returncode == 0, r.stdout + r.stderr
    assert said in _flat(r.stdout), (
        f"`jm {verb} --force` rebuilt the core without printing what it "
        f"destroys\n{r.stdout}"
    )
    text = "".join(f.read_text(encoding="utf-8") for f in _core(proj).values())
    kept = [kind for kind, mark in _MARKS.items() if mark in text]
    assert not kept, (
        f"`jm {verb} --force` kept {kept}, which its wording says is lost: "
        "update `_regenerate.discard_loss` to say what is kept"
    )
