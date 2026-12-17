"""gh-3080: a constructor's body and block tags reach the class docstring.

A method's Doxygen body paragraphs and ``@note`` / ``@warning`` / ``@see``
reach both faces, the ``.pyi`` and the runtime ``__doc__`` (gh-652). The
class docstring, built from ``create()``'s block, kept only the ``@brief``
and the constructor ``Parameters``: the body and the tags were dropped from
both faces of every class built from a constructor block.

The decision (on the issue): render them through the layout a member's
sections use; drop exactly jm's own scaffold note, ``Caller must call
<stem>_destroy() when done.``, which is true of C and false of Python; keep
``@return`` out, since a class has no ``Returns``.

Gated three ways:

* every ``class_docstring`` call that renders a block's body also renders
  its tags -- read off the source, so a fourth class face is held to it
  without being listed here;
* each class face that reads a constructor block -- a standalone object, a
  module object, a view, a handle, and a composer type's struct block --
  shows the body and the tags on both faces, and not ``@return``;
* jm's own note reaches no face, from a fresh scaffold, from a header an
  older jm wrote, or from any bundled example's header.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from _jminc import INC_ROOT
from _jmrun import run_cli
from just_makeit import _composer, _handle
from just_makeit._docstring import authored_tags, scaffold_create_note

SRC = Path(__file__).resolve().parent.parent / "src" / "just_makeit"

BODY = "CTOR_BODY_MARKER describes the whole class."
NOTE = "CTOR_NOTE_MARKER one instance per thread."
WARN = "CTOR_WARNING_MARKER is not reentrant."
SEE = "CTOR_SEE_MARKER"
RET = "CTOR_RETURN_MARKER"


def _block(brief: str, extra: str = "") -> str:
    """A constructor block carrying every part the class docstring takes."""
    return (
        "/**\n"
        f" * @brief {brief}\n"
        " *\n"
        f" * {BODY}\n"
        " *\n"
        f"{extra}"
        f" * @return {RET} state.\n"
        f" * @note {NOTE}\n"
        f" * @warning {WARN}\n"
        f" * @see {SEE}\n"
        " */\n"
    )


def _assert_rendered(face: str, where: str) -> None:
    for text in (BODY, NOTE, WARN, SEE):
        assert text in face, f"{where}: {text!r} missing\n{face}"
    for heading in ("Notes", "Warnings", "See Also"):
        assert heading in face, f"{where}: no {heading} section\n{face}"
    assert RET not in face, f"{where}: a class has no Returns\n{face}"


# ── every class face, read off the source ─────────────────────────────────


def _class_docstring_calls() -> "list[tuple[str, int, set[str]]]":
    out = []
    # jm's own modules: `templates/` and `examples/` are what it writes.
    paths = [*SRC.glob("*.py"), *SRC.glob("_context/*.py")]
    for path in sorted(paths):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "class_docstring"
            ):
                kws = {k.arg for k in node.keywords if k.arg}
                out.append((path.name, node.lineno, kws))
    return out


def test_every_class_face_with_a_body_renders_the_tags():
    """A class docstring built from a block renders the block's tags.

    The faces are the callers of `_docstring.class_docstring`; one that
    passes the block's ``body`` and not its ``tags`` is the gh-3080 shape.
    """
    calls = _class_docstring_calls()
    with_body = [c for c in calls if "body" in c[2]]
    # The object, handle and composer faces: proof the scan found them.
    assert {c[0] for c in with_body} >= {
        "_stubs.py",
        "_handle.py",
        "_composer.py",
    }, calls
    missing = [f"{f}:{ln}" for f, ln, kws in with_body if "tags" not in kws]
    assert not missing, f"renders a block's body but not its tags: {missing}"


# ── an object, a module object and a view, end to end ─────────────────────


def _insert_before(header: Path, decl_re: str, text: str) -> None:
    body = header.read_text(encoding="utf-8")
    m = re.search(decl_re, body, re.M)
    assert m, body
    # Replace the scaffold block above the declaration, if there is one.
    start = m.start()
    pre = body[:start]
    if pre.rstrip().endswith("*/"):
        start = pre.rindex("/**")
    header.write_text(body[:start] + text + body[m.start() :], "utf-8")


@pytest.fixture(scope="module")
def project(tmp_path_factory) -> Path:
    tmp = tmp_path_factory.mktemp("gh3080")
    assert run_cli("new", "pp", cwd=tmp).returncode == 0
    root = tmp / "pp"
    for args in (
        ("object", "eng"),
        ("module", "coding"),
        ("object", "inter", "--module", "coding"),
        (
            "view",
            "inter",
            "Deinterleaver",
            "--module",
            "coding",
            "--create-fn",
            "pp_inter_create_rx",
        ),
    ):
        r = run_cli(*args, cwd=root)
        assert r.returncode == 0, r.stdout + r.stderr
    inc = root / INC_ROOT
    _insert_before(
        inc / "eng" / "eng_core.h",
        r"^pp_eng_state_t \*pp_eng_create\(",
        _block("Create a eng instance."),
    )
    _insert_before(
        inc / "inter" / "inter_core.h",
        r"^pp_inter_state_t \*pp_inter_create\(",
        _block("An interleaver."),
    )
    _insert_before(
        inc / "inter" / "inter_core.h",
        r"^.*pp_inter_create_rx\(",
        _block("A deinterleaver."),
    )
    r = run_cli("apply", cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return root


def _class_doc(pyi: str, cls: str) -> str:
    i = pyi.index(f"class {cls}")
    return pyi[i : pyi.index('"""', pyi.index('"""', i) + 3)]


def _tp_doc(src: str) -> str:
    """The ``.tp_doc`` initialiser, up to the next slot or the struct's end."""
    i = src.index(".tp_doc")
    return src[i : re.compile(r"\n\s*(\.tp_|\}\s*;)").search(src, i).start()]


@pytest.mark.parametrize(
    "cls, pyi, ext",
    [
        ("Eng", "src/pp/eng.pyi", "native/src/eng/eng_ext.c"),
        (
            "Inter",
            "src/pp/coding/coding.pyi",
            "native/src/coding/coding_ext_inter.c",
        ),
        (
            "Deinterleaver",
            "src/pp/coding/coding.pyi",
            "native/src/coding/coding_ext_deinterleaver.c",
        ),
    ],
)
def test_an_object_class_renders_its_constructor_block(
    project: Path, cls: str, pyi: str, ext: str
) -> None:
    """Under jm's own ``create()`` brief too: the tags are the author's."""
    stub = (project / pyi).read_text(encoding="utf-8")
    _assert_rendered(_class_doc(stub, cls), f"{cls} .pyi")
    runtime = (project / ext).read_text(encoding="utf-8")
    _assert_rendered(_tp_doc(runtime), f"{cls} tp_doc")


# ── a handle and a composer type ──────────────────────────────────────────


def _handle_cfg() -> dict:
    return {
        "project": {"name": "p"},
        "module": {
            "sink": {
                "kind": "handle",
                "backing": "b",
                "header": "b/b.h",
                "type_name": "Sink",
                "close_fn": "b_close",
                "create_fn": "b_open",
                "create_args": [{"name": "path", "type": "path"}],
            }
        },
    }


def test_a_handle_class_renders_its_create_fn_block():
    blocks = {
        "b_open": _block(
            "Open a sink.", f" * @note {scaffold_create_note('b_close')}\n"
        )
    }
    cfg = _handle_cfg()
    stub = _handle.render_pyi(cfg, "sink", blocks)
    _assert_rendered(_class_doc(stub, "Sink"), "handle .pyi")
    ext = _handle.render_ext(cfg, "sink", blocks)
    _assert_rendered(_tp_doc(ext), "handle tp_doc")
    # The note naming the function that frees it is jm's lifecycle note.
    assert "Caller must call" not in stub + ext


def test_a_composer_type_renders_its_struct_block():
    """A composer's Source documents itself from its struct's block."""
    lines = _composer._pyi_doc_lines(
        "Source", [], {}, _block("A source configuration.")
    )
    _assert_rendered("\n".join(lines), "composer type")


# ── jm's own note reaches no face ─────────────────────────────────────────


def _faces(root: Path) -> str:
    return (root / "src" / "pp" / "eng.pyi").read_text("utf-8") + (
        root / "native" / "src" / "eng" / "eng_ext.c"
    ).read_text("utf-8")


@pytest.fixture
def fresh(tmp_path: Path) -> Path:
    assert run_cli("new", "pp", cwd=tmp_path).returncode == 0
    root = tmp_path / "pp"
    assert run_cli("object", "eng", cwd=root).returncode == 0
    return root


def test_a_fresh_scaffold_writes_no_constructor_note(fresh: Path) -> None:
    header = (fresh / INC_ROOT / "eng" / "eng_core.h").read_text("utf-8")
    assert "Caller must call" not in header
    assert "Caller must call" not in _faces(fresh)
    assert "Notes" not in _faces(fresh)


@pytest.mark.parametrize("destroy", ["pp_eng_destroy", "eng_destroy"])
def test_an_older_headers_note_changes_no_face(
    fresh: Path, destroy: str
) -> None:
    """A header an older jm wrote still carries the note: it renders as if
    it were absent, whether the rest of the block is jm's or the author's.

    ``eng_destroy`` is the note of a header scaffolded before the project
    took its ``c_prefix``: `jm upgrade` respells code, never a comment."""
    header = fresh / INC_ROOT / "eng" / "eng_core.h"
    jm_note = f" * @note {scaffold_create_note(destroy)}\n"
    for brief in ("Create a eng instance.", "An authored brief."):
        plain = (
            f"/**\n * @brief {brief}\n *\n"
            " * @return Heap-allocated state, or NULL on allocation failure.\n"
            " */\n"
        )
        _insert_before(header, r"^pp_eng_state_t \*pp_eng_create\(", plain)
        assert run_cli("apply", cwd=fresh).returncode == 0
        without = _faces(fresh)
        _insert_before(
            header,
            r"^pp_eng_state_t \*pp_eng_create\(",
            plain.replace(" */\n", jm_note + " */\n"),
        )
        assert run_cli("apply", cwd=fresh).returncode == 0
        assert _faces(fresh) == without, brief
        assert "Caller must call" not in without


def test_an_authors_note_alone_under_jms_brief_renders(fresh: Path) -> None:
    """The scaffold brief left as jm wrote it, one ``@note`` added: the note
    is the author's, so the block is no longer jm's boilerplate."""
    _insert_before(
        fresh / INC_ROOT / "eng" / "eng_core.h",
        r"^pp_eng_state_t \*pp_eng_create\(",
        f"/**\n * @brief Create a eng instance.\n * @note {NOTE}\n */\n",
    )
    assert run_cli("apply", cwd=fresh).returncode == 0
    stub = (fresh / "src" / "pp" / "eng.pyi").read_text("utf-8")
    assert NOTE in _class_doc(stub, "Eng")
    ext = (fresh / "native" / "src" / "eng" / "eng_ext.c").read_text("utf-8")
    assert NOTE in _tp_doc(ext)


@pytest.mark.parametrize("gap", [" ", "  "])
def test_a_note_continuing_jms_sentence_keeps_the_authors_rest(
    fresh: Path, gap: str
) -> None:
    """An author who wrote on after jm's sentence, in the same ``@note``:
    the sentence is dropped and the rest renders, on both faces."""
    rest = "CTOR_REST_MARKER argument order keeps the ABI."
    note = scaffold_create_note("pp_eng_destroy") + gap + rest
    _insert_before(
        fresh / INC_ROOT / "eng" / "eng_core.h",
        r"^pp_eng_state_t \*pp_eng_create\(",
        f"/**\n * @brief Create a eng instance.\n * @note {note}\n */\n",
    )
    assert run_cli("apply", cwd=fresh).returncode == 0
    stub = _class_doc(
        (fresh / "src" / "pp" / "eng.pyi").read_text("utf-8"), "Eng"
    )
    ext = _tp_doc(
        (fresh / "native" / "src" / "eng" / "eng_ext.c").read_text("utf-8")
    )
    for face in (stub, ext):
        assert rest in face, face
        assert "Caller must call" not in face, face


_JM_NOTE_RE = re.compile(r"@note (Caller must call (\w+)\(\) when done\.)")


def test_every_bundled_examples_note_is_recognised():
    """Each bundled example header (or step writing one) carrying jm's note
    names the destroy symbol of the constructor it documents, which is what
    the filter matches; so no example gains class-doc text from it."""
    seen = 0
    for path in sorted((SRC / "examples").rglob("*")):
        if path.suffix not in (".h", ".py") or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for m in _JM_NOTE_RE.finditer(text):
            seen += 1
            ctor = re.search(r"(\w+)_create\b", text[m.end() :])
            assert ctor, f"{path}: no constructor after the note"
            destroy = f"{ctor.group(1)}_destroy"
            assert m.group(2) == destroy, path
            assert not authored_tags([("note", m.group(1))], [destroy]), path
    assert seen, "the scan found no example carrying the note"
