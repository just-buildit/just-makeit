"""gh-3026: `jm add` and `jm remove state` keep what the author wrote.

Both verbs rebuilt the object with ``discard=True``: ``<obj>_core.c`` and
``<obj>_core.h`` were deleted and written fresh, so every function body,
``#include``, ``#define``, helper and comment the author had written there
went, with exit 0 and a clean ``status --check``. Without ``discard`` the
rebuild kept only bodies, by name, and that was not enough either: an
edited ``create()`` whose signature the new field moved was dropped
silently (gh-267's skip), and an unedited ``reset()`` kept its old body and
stopped covering the new field.

The verbs now merge their edit into the author's core, three ways, item by
item (`_object.merge_core`): against jm's render of the manifest before the
edit (`_apply.replay_project`) and the rebuild's. What jm rendered and the
author left follows the edit; what the author changed stays where it is;
an item both changed is refused, naming it, and the command's `_undo`
record leaves the tree byte-identical. A tree that is not at its manifest
is refused too: the merge could not tell the author's text from jm's.

GATE, for a standalone and a module object:

1. both verbs keep a marker in a body, an ``#include`` in each file, a
   ``#define``, a typedef, a global, a helper its caller uses, a comment
   above a helper, a comment above a function jm rewrites, and the file's
   tail; the round trip gives the author's files back byte for byte, and
   the project builds with cmake and its C test passes;
2. an edited ``create()`` the edit rewrites is refused, naming it, and the
   tree is byte-identical, under either verb;
3. an unedited ``reset()`` follows the new render and covers the field;
4. after the verb, ``jm apply`` changes nothing and ``status --check``
   passes;
5. a tree behind its manifest is refused, saying so, byte-identical;
6. a CRLF core stays CRLF;
7. the declined prompt says what is kept, and writes nothing;
8. a row added by hand and `jm apply`ed, then `jm add`, is refused,
   pointing at ``regenerate --discard``, byte-identical; so is a core a
   formatter rewrote (both lose nothing, so a refusal is acceptable);
9. the object named for its module still discards (gh-3030), and its
   prompt says so and why; a standalone object's prompt does not.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from _cmake import PYTHON3_ARG
from _jmrun import run_cli

from just_makeit import _config as C
from just_makeit import _incpath as INC
from just_makeit import _regenerate

#: (file, anchor, text inserted after the anchor, marker it leaves). The
#: core files are ``C`` (``g_core.c``) and ``H`` (``g_core.h``); ``{s}``
#: is the object's C stem.
_MARKS = [
    ("C", '#include "p/g/g_core.h"\n', "#include <string.h> /* MK_INC_C */\n"),
    (
        "C",
        "#include <string.h> /* MK_INC_C */\n",
        "\nint mk_global = 0; /* MK_GLOBAL */\n"
        "\n/* MK_FREE: a note above a helper */\n"
        "static int\nmk_helper(void)\n{\n    return mk_global; /* MK_HELPER */\n}\n",
    ),
    ("C", "    free(state);\n", "    (void)mk_helper(); /* MK_BODY */\n"),
    (
        "H",
        '#include "p/clib_common.h"\n',
        "#include <math.h> /* MK_INC_H */\n",
    ),
    (
        "H",
        "#include <math.h> /* MK_INC_H */\n",
        "#define MK_DEFINE 1\ntypedef int mk_int_t; /* MK_TYPEDEF */\n",
    ),
]
#: A comment above jm's own reset(): the comment is the author's, the
#: function stays jm's (gh-3026's lead/code split).
_ABOVE_RESET = "/* MK_ABOVE_RESET */\n"
_TAIL = "\n/* MK_TAIL */\n"
_STEP = (
    "    (void)state; /* TODO: implement using state variables */",
    "    (void)state; /* MK_STEP */",
)

MARKERS = [
    "MK_INC_C", "MK_GLOBAL", "MK_FREE", "MK_HELPER", "MK_BODY",
    "MK_ABOVE_RESET", "MK_TAIL", "MK_INC_H", "MK_DEFINE", "MK_TYPEDEF",
    "MK_STEP",
]  # fmt: skip


def _cores(proj: Path) -> "dict[str, Path]":
    cfg = C.load(proj)
    return {
        "C": INC.src_path(proj, "g", cfg) / "g_core.c",
        "H": INC.core_h(proj, "g", cfg),
    }


def _stem(proj: Path) -> str:
    from just_makeit import _csym

    return _csym.stem(C.load(proj), "g")


def _mark(proj: Path) -> None:
    """Write the author's text into both core files."""
    files = _cores(proj)
    stem = _stem(proj)
    for which, anchor, text in [m for m in _MARKS if m[2] is not None]:
        src = files[which].read_text(encoding="utf-8")
        assert src.count(anchor) == 1, (anchor, src)
        files[which].write_text(
            src.replace(anchor, anchor + text), encoding="utf-8"
        )
    c = files["C"].read_text(encoding="utf-8")
    reset = f"void\n{stem}_reset("
    assert c.count(reset) == 1, c
    c = c.replace(reset, _ABOVE_RESET + reset).rstrip("\n") + "\n" + _TAIL
    files["C"].write_text(c, encoding="utf-8")
    h = files["H"].read_text(encoding="utf-8")
    assert h.count(_STEP[0]) == 1, h
    files["H"].write_text(h.replace(*_STEP), encoding="utf-8")


def _text(proj: Path) -> str:
    return "".join(
        f.read_text(encoding="utf-8") for f in _cores(proj).values()
    )


def _snapshot(root: Path) -> "dict[str, bytes]":
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "build" not in p.relative_to(root).parts
    }


def _changed(a: "dict[str, bytes]", b: "dict[str, bytes]") -> "list[str]":
    return sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))


@pytest.fixture(params=["standalone", "module"])
def proj(request, tmp_path) -> Path:
    """A project whose object ``g`` is standalone or in module ``dsp``."""
    if request.param == "standalone":
        assert (
            run_cli("new", "p", "--object", "g", cwd=tmp_path).returncode == 0
        )
        return tmp_path / "p"
    assert run_cli("new", "p", cwd=tmp_path).returncode == 0
    root = tmp_path / "p"
    assert run_cli("module", "dsp", cwd=root).returncode == 0
    r = run_cli("object", "g", "--module", "dsp", cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return root


def _ok(*args: str, cwd: Path) -> str:
    r = run_cli(*args, cwd=cwd)
    assert r.returncode == 0, f"jm {' '.join(args)}\n{r.stdout}\n{r.stderr}"
    return r.stdout


ADD = ("add", "--state", "bias:float", "--object", "g", "--force")
REMOVE = ("remove", "state", "bias", "--object", "g", "--force")


def _build_and_test(proj: Path) -> None:
    """Configure and build the project with cmake, and run its C test."""
    if not shutil.which("cmake"):
        pytest.fail("cmake is required: this gate builds what the merge kept")
    for cmd in (
        ["cmake", "-S", ".", "-B", "build", PYTHON3_ARG],
        ["cmake", "--build", "build"],
        ["ctest", "--test-dir", "build", "--output-on-failure"],
    ):
        r = subprocess.run(cmd, cwd=proj, capture_output=True, text=True)
        assert r.returncode == 0, f"{cmd}\n{r.stdout[-4000:]}\n{r.stderr}"


def test_both_verbs_keep_every_mark_and_it_builds(proj):
    """(1) Every marker survives both verbs, the round trip gives the
    author's files back byte for byte, and the project builds and passes."""
    _mark(proj)
    marked = {k: p.read_bytes() for k, p in _cores(proj).items()}
    _ok(*ADD, cwd=proj)
    text = _text(proj)
    lost = [m for m in MARKERS if m not in text]
    assert not lost, f"`jm add --state` lost {lost}\n{text}"
    assert f"{_stem(proj)}_get_bias" in text, text
    _build_and_test(proj)
    _ok(*REMOVE, cwd=proj)
    back = {k: p.read_bytes() for k, p in _cores(proj).items()}
    assert back == marked, (
        "`jm add --state` then `jm remove state` did not give the author's "
        f"core back byte for byte\n{_text(proj)}"
    )
    _build_and_test(proj)


def test_an_unedited_reset_covers_the_new_field(proj):
    """(3) An item jm rendered and the author left follows the change."""
    _mark(proj)
    _ok(*ADD, cwd=proj)
    c = _cores(proj)["C"].read_text(encoding="utf-8")
    reset = c[c.index(f"{_stem(proj)}_reset(") :]
    reset = reset[: reset.index("\n}")]
    assert "state->bias" in reset, (
        f"reset() kept its old body and does not reset the new field\n{reset}"
    )


@pytest.mark.parametrize("verb", ["add", "remove state"])
def test_an_edit_the_change_rewrites_is_refused(proj, verb):
    """(2) An edited create() whose signature the change moves is refused,
    naming it, and the tree is byte-identical."""
    if verb == "remove state":
        _ok(*ADD, cwd=proj)
    c = _cores(proj)["C"]
    src = c.read_text(encoding="utf-8")
    assert src.count("    obj->gain = gain;\n") == 1, src
    c.write_text(
        src.replace("    obj->gain = gain;\n", "    obj->gain = 2 * gain;\n"),
        encoding="utf-8",
    )
    before = _snapshot(proj)
    r = run_cli(*(ADD if verb == "add" else REMOVE), cwd=proj)
    assert r.returncode != 0, f"an edit to create() was lost\n{r.stdout}"
    assert f"{_stem(proj)}_create" in r.stderr, r.stderr
    changed = _changed(before, _snapshot(proj))
    assert not changed, f"a refused `jm {verb}` left {changed} changed"


def test_after_the_verb_apply_changes_nothing(proj):
    """(4) The merged tree is what the manifest renders: a second pass of
    `apply` writes nothing, and `status --check` passes."""
    _mark(proj)
    _ok(*ADD, cwd=proj)
    before = _snapshot(proj)
    _ok("apply", cwd=proj)
    changed = _changed(before, _snapshot(proj))
    assert not changed, f"`jm apply` after `jm add` changed {changed}"
    _ok("status", "--check", cwd=proj)


def test_a_tree_behind_its_manifest_is_refused(proj):
    """(5) The manifest declares a field the tree was never rebuilt for, so
    jm's old render is not the tree's: refused, saying so, byte-identical."""
    _mark(proj)
    cfg_file = proj / C.FILENAME
    frag = proj / "objects" / "g.toml"
    target = frag if frag.exists() else cfg_file
    target.write_text(
        target.read_text(encoding="utf-8")
        + '\n[[g.state]]\nname = "late"\ntype = "float"\ndefault = "0.0f"\n',
        encoding="utf-8",
    )
    before = _snapshot(proj)
    r = run_cli(*ADD, cwd=proj)
    assert r.returncode != 0, f"a stale tree was merged\n{r.stdout}"
    assert "jm apply" in r.stderr and "not what" in r.stderr, r.stderr
    changed = _changed(before, _snapshot(proj))
    assert not changed, f"a refused `jm add` left {changed} changed"


def test_a_crlf_core_stays_crlf(proj):
    """(6) The author's line endings are theirs: jm's text joins in CRLF."""
    _mark(proj)
    c = _cores(proj)["C"]
    c.write_bytes(c.read_bytes().replace(b"\n", b"\r\n"))
    _ok(*ADD, cwd=proj)
    data = c.read_bytes()
    assert b"MK_BODY" in data and b"_get_bias" in data, data
    assert data.count(b"\n") == data.count(b"\r\n"), data


@pytest.mark.parametrize("verb", ["add", "remove state"])
def test_the_prompt_says_what_is_kept(proj, verb):
    """(7) Declined, the prompt carries `_regenerate.MERGE_KEEPS`, and
    nothing is written."""
    _ok(*ADD, cwd=proj)
    before = _snapshot(proj)
    args = (
        ("add", "--state", "drive:float", "--object", "g")
        if verb == "add"
        else REMOVE[:-1]
    )
    r = run_cli(*args, cwd=proj, stdin="n\n")
    assert not _changed(before, _snapshot(proj)), r.stdout + r.stderr
    flat = " ".join(r.stdout.split())
    assert " ".join(_regenerate.MERGE_KEEPS.split()) in flat, r.stdout


def _append_row(proj: Path, name: str) -> None:
    """Add a state row to the manifest by hand, as an author would."""
    frag = proj / "objects" / "g.toml"
    target = frag if frag.exists() else proj / C.FILENAME
    target.write_text(
        target.read_text(encoding="utf-8")
        + f'\n[[g.state]]\nname = "{name}"\ntype = "float"\n'
        'default = "0.0f"\n',
        encoding="utf-8",
    )


def test_a_row_applied_by_hand_then_add_is_refused(proj):
    """A row added by hand and `jm apply`ed leaves the core's struct and
    create() at the earlier render (apply never rewrites the core), which
    the merge reads as the author's edit: refused, pointing at
    `regenerate --discard`, and nothing changed."""
    _append_row(proj, "late")
    _ok("apply", cwd=proj)
    before = _snapshot(proj)
    r = run_cli(*ADD, cwd=proj)
    assert r.returncode != 0, f"a stale core was merged\n{r.stdout}"
    assert "jm regenerate g --discard" in r.stderr, r.stderr
    changed = _changed(before, _snapshot(proj))
    assert not changed, f"a refused `jm add` left {changed} changed"


def test_a_reformatted_core_is_refused(proj):
    """A core a formatter rewrote differs from jm's render in every item,
    so an item the change rewrites reads as the author's: refused, naming
    it, and nothing changed -- never merged over."""
    c = _cores(proj)["C"]
    c.write_text(
        c.read_text(encoding="utf-8").replace("    ", "\t"), encoding="utf-8"
    )
    before = _snapshot(proj)
    r = run_cli(*ADD, cwd=proj)
    assert r.returncode != 0, f"a reformatted core was merged\n{r.stdout}"
    assert f"{_stem(proj)}_create" in r.stderr, r.stderr
    changed = _changed(before, _snapshot(proj))
    assert not changed, f"a refused `jm add` left {changed} changed"


@pytest.fixture()
def collocated(tmp_path) -> Path:
    """A project whose object ``m`` is named for its module ``m``."""
    assert run_cli("new", "p", cwd=tmp_path).returncode == 0
    root = tmp_path / "p"
    assert run_cli("module", "m", cwd=root).returncode == 0
    r = run_cli("object", "m", "--module", "m", cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return root


_DECLINED = {
    "add": ("add", "--state", "drive:float", "--object", "{o}"),
    "remove state": ("remove", "state", "gain", "--object", "{o}"),
}


def _declined(proj: Path, verb: str, obj: str) -> str:
    before = _snapshot(proj)
    args = [a.format(o=obj) for a in _DECLINED[verb]]
    r = run_cli(*args, cwd=proj, stdin="n\n")
    assert not _changed(before, _snapshot(proj)), r.stdout + r.stderr
    return " ".join(r.stdout.split())


@pytest.mark.parametrize("verb", sorted(_DECLINED))
def test_the_collocated_prompt_says_it_still_discards(collocated, verb):
    """gh-3030: the object named for its module still takes the discard
    path, and its prompt says so, and why."""
    said = _declined(collocated, verb, "m")
    assert " ".join(_regenerate.COLLOCATED_DISCARDS.split()) in said, said


@pytest.mark.parametrize("verb", sorted(_DECLINED))
def test_a_standalone_prompt_does_not_say_it(tmp_path, verb):
    """A standalone object merges, so its prompt carries no discard."""
    assert run_cli("new", "p", "--object", "g", cwd=tmp_path).returncode == 0
    said = _declined(tmp_path / "p", verb, "g")
    assert "gh-3030" not in said, said
    assert " ".join(_regenerate.MERGE_KEEPS.split()) in said, said
