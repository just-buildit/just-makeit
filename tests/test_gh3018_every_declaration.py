"""gh-3018: every declaration the compiler may read, and none added blindly.

The sibling file, `test_gh3018_decl_sync_keeps_author_text.py`, holds that a
refreshed prototype changes its own bytes and nothing above it. This one
holds the rest of the review:

* a prototype under ``#ifdef P_WIDE`` and another under ``#else`` are BOTH
  updated, each planned before anything is written; one in ``#if 0`` is the
  author's and stays; two that differ from each other and both need to
  change are refused, naming each line;
* an attribute between the ``)`` and the ``;`` is kept, and the prototype is
  found, so nothing is added beside it;
* a declaration is added only where the header shows it missing: a mention
  in a comment, a string, a macro body, a call or a dead group does not stop
  it, and a use jm cannot read refuses and changes nothing;
* a header with nothing to change is not rewritten, CRLF included, and one
  that is changed comes back with LF;
* gh-1098 changes only `@param` lines of the comment directly above.

Each header is also compiled with ``o_core.c``, in every configuration, after
the definition is changed to match: the compiler is what sees a second,
conflicting prototype.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from _cbuild import build, output
from _compilers import default_cc
from _jmrun import run_cli

from just_makeit import _textio
from just_makeit._init import _inject_decls_into_core_h, declared_return
from just_makeit._report import Refusal

_CC = pytest.mark.skipif(default_cc() is None, reason="needs a C compiler")

WANT = "float _Complex p_o_tune(p_o_state_t *state, double x);"
HEAD = "#ifndef P_O_CORE_H\n#define P_O_CORE_H\n\nint a(void);\n\n"
TAIL = "\nint z(void);\n\n#endif\n"
TWO = (
    "#ifdef P_WIDE\nfloat _Complex p_o_tune(p_o_state_t *state, float x);\n"
    "#else\nfloat _Complex p_o_tune(p_o_state_t *state, float x);\n#endif\n"
)


def _sync(tmp_path: Path, text: str, want: str = WANT) -> "tuple[Path, bool]":
    path = tmp_path / "o_core.h"
    path.write_bytes(text.encode())
    return path, _inject_decls_into_core_h(path, "o", [want], family=None)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# -- every declaration the compiler may read --------------------------------


def test_a_prototype_under_ifdef_and_one_under_else_are_both_updated(
    tmp_path,
) -> None:
    path, changed = _sync(tmp_path, HEAD + TWO + TAIL)
    assert changed
    want = HEAD + TWO.replace("float x", "double x") + TAIL
    assert _read(path) == want


def test_a_prototype_in_a_dead_group_is_left_alone(tmp_path) -> None:
    dead = "#if 0\nfloat _Complex p_o_tune(p_o_state_t *state, int old);\n#endif\n"
    live = "float _Complex p_o_tune(p_o_state_t *state, float x);\n"
    path, changed = _sync(tmp_path, HEAD + dead + live + TAIL)
    assert changed
    want = HEAD + dead + live.replace("float x", "double x") + TAIL
    assert _read(path) == want


def test_one_already_right_and_one_not_updates_only_the_other(
    tmp_path,
) -> None:
    both = TWO.replace("float x", "double x", 1)
    path, changed = _sync(tmp_path, HEAD + both + TAIL)
    assert changed
    assert _read(path) == HEAD + TWO.replace("float x", "double x") + TAIL


def test_declarations_that_differ_from_each_other_are_refused(
    tmp_path,
) -> None:
    text = HEAD + TWO.replace("float x", "int x", 1) + TAIL
    path = tmp_path / "o_core.h"
    path.write_bytes(text.encode())
    with pytest.raises(Refusal) as e:
        _inject_decls_into_core_h(path, "o", [WANT], family=None)
    assert f"{path}:7" in str(e.value) and f"{path}:9" in str(e.value)
    assert path.read_bytes() == text.encode()


def test_declared_return_does_not_answer_from_one_of_two_that_differ() -> None:
    differ = (
        "#ifdef P_WIDE\ndouble p_o_tune(int x);\n#else\n"
        "float p_o_tune(int x);\n#endif\n"
    )
    assert declared_return(differ, "p_o_tune") is None
    assert declared_return(TWO, "p_o_tune") == "float _Complex"


# -- the C++ guard, and what stands after it --------------------------------

GUARD_OPEN = '#ifdef __cplusplus\nextern "C" {\n#endif\n\n'
GUARD_CLOSE = "\n#ifdef __cplusplus\n}\n#endif\n\n"
INLINE_CALL = "static inline void g(void)\n{\n    f(1);\n}\n"


def _compiles(tmp_path: Path, header: Path) -> None:
    src = tmp_path / "use.c"
    src.write_text(f'#include "{header.name}"\n', encoding="utf-8")
    build("syntax", [src], std="c11", includes=[header.parent])


@_CC
def test_a_call_after_the_guard_closes_is_not_a_declaration(tmp_path) -> None:
    """`extern "C" {` is not counted as a brace, so neither is the `}` that
    closes it: after the guard the depth is the file's, not one below it."""
    text = (
        GUARD_OPEN
        + "int f(int a);\n"
        + GUARD_CLOSE
        + INLINE_CALL
        + "\n#endif\n"
    )
    text = "#ifndef H_H\n#define H_H\n" + text
    path, changed = _sync(tmp_path, text, "double f(int a);")
    assert changed
    assert _read(path) == text.replace("int f(int a);", "double f(int a);")
    _compiles(tmp_path, path)


@_CC
def test_no_prototype_and_a_call_after_the_guard_adds_one(tmp_path) -> None:
    """The call in the body is not rewritten into a prototype."""
    text = (
        "#ifndef H_H\n#define H_H\n"
        + GUARD_OPEN
        + "int k(int a);\n"
        + GUARD_CLOSE
        + INLINE_CALL
        + "\n#endif\n"
    )
    path, changed = _sync(tmp_path, text, "int f(int a);")
    assert changed
    got = _read(path)
    assert "    f(1);\n" in got, "the author's call is still a call"
    assert got.count("int f(int a);") == 1
    _compiles(tmp_path, path)


@_CC
def test_two_consecutive_extern_c_blocks(tmp_path) -> None:
    text = (
        "#ifndef H_H\n#define H_H\n"
        + GUARD_OPEN
        + "int f(int a);\n"
        + GUARD_CLOSE
        + GUARD_OPEN
        + "int k(int a);\n"
        + GUARD_CLOSE
        + INLINE_CALL
        + "\n#endif\n"
    )
    path, changed = _sync(tmp_path, text, "double f(int a);")
    assert changed
    assert _read(path) == text.replace("int f(int a);", "double f(int a);")
    _compiles(tmp_path, path)


def test_an_unbalanced_close_does_not_make_the_depth_negative(
    tmp_path,
) -> None:
    """A stray `}` (a header meant to be included inside a block) must not
    turn the next body into file scope."""
    text = "}\nstatic inline void g(void)\n{\n    f(1);\n}\nint f(int a);\n"
    path, changed = _sync(tmp_path, text, "double f(int a);")
    assert changed
    assert _read(path) == text.replace("int f(int a);", "double f(int a);")


# -- the compiler's view, in every configuration ----------------------------


def _project(tmp_path: Path) -> Path:
    r = run_cli("new", "p", cwd=tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    root = tmp_path / "p"
    for args in (
        ("object", "o", "--arg-type", "float", "--return-type", "float"),
        ("method", "o", "tune", "--arg-type", "float"),
    ):
        r = run_cli(*args, cwd=root)
        assert r.returncode == 0, r.stdout + r.stderr
    return root


def _compile_core(root: Path, tmp: Path, configs) -> None:
    for i, defines in enumerate(configs):
        build(
            "obj",
            [root / "native/src/o/o_core.c"],
            output(tmp, f"core{i}", "obj"),
            std="c11",
            includes=[root / "native/inc"],
            defines=list(defines),
        )


@_CC
def test_both_conditional_prototypes_compile_after_apply(tmp_path) -> None:
    root = _project(tmp_path)
    header = root / "native/inc/p/o/o_core.h"
    core = root / "native/src/o/o_core.c"
    text = _read(header)
    start = text.index("/**\n * @brief tune.")
    end = text.index(";", text.index("p_o_tune(", start)) + 1
    _textio.write_text(header, text[:start] + TWO.rstrip("\n") + text[end:])
    toml = root / "objects/o.toml"
    rows = _read(toml)
    _textio.write_text(
        toml,
        rows.replace(
            'name = "tune"\narg_type = "float"',
            'name = "tune"\narg_type = "double"',
        ),
    )
    r = run_cli("apply", cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    got = _read(header)
    assert got.count("double x") == 2, got
    _textio.write_text(
        core,
        _read(core).replace(
            "p_o_tune(p_o_state_t *state, float x)",
            "p_o_tune(p_o_state_t *state, double x)",
        ),
    )
    _compile_core(root, tmp_path, [(), ("P_WIDE",)])


# -- what stands between the `)` and the `;` --------------------------------


@pytest.mark.parametrize(
    "attr",
    ["JM_COLD", "__attribute__((cold))", "[[nodiscard]]", "JM_NOEXCEPT(x)"],
    ids=["macro", "gnu", "c23", "macro_with_arguments"],
)
def test_an_attribute_before_the_semicolon_is_kept(tmp_path, attr) -> None:
    old = f"float _Complex p_o_tune(p_o_state_t *state, float x) {attr};\n"
    path, changed = _sync(tmp_path, HEAD + old + TAIL)
    assert changed
    new = f"float _Complex p_o_tune(p_o_state_t *state, double x) {attr};\n"
    assert _read(path) == HEAD + new + TAIL
    # The prototype is found, so it is updated and nothing is added beside it.
    assert _read(path).count("p_o_tune(") == 1


def test_an_attributed_prototype_that_is_right_adds_nothing(tmp_path) -> None:
    text = HEAD + WANT.replace(";", " JM_COLD;") + "\n" + TAIL
    path, changed = _sync(tmp_path, text)
    assert not changed and _read(path) == text


# -- never add a declaration unless the header shows it missing -------------


def _closed(body: str) -> str:
    return HEAD + body + "\n#ifdef __cplusplus\n}\n#endif\n\n#endif\n"


@pytest.mark.parametrize(
    "mention",
    [
        "/* p_o_tune(state, x) is declared elsewhere; really */\n",
        "// p_o_tune(a, b);\n",
        'static const char *u = "p_o_tune(a);";\n',
        "#define CALL_TUNE(s, x) p_o_tune(s, x)\n",
        "static inline float g(p_o_state_t *s, float x)\n{\n"
        "    return p_o_tune(s, x);\n}\n",
        "#if 0\nfloat _Complex p_o_tune(p_o_state_t *state, float x);\n#endif\n",
    ],
    ids=["comment", "line_comment", "string", "macro_body", "call", "dead"],
)
def test_a_mention_is_not_a_declaration_so_it_is_added(
    tmp_path, mention
) -> None:
    path, changed = _sync(tmp_path, _closed(mention))
    assert changed
    assert _read(path).count(WANT) == 1


@pytest.mark.parametrize(
    "use",
    [
        "EXPORT(float _Complex p_o_tune(p_o_state_t *state, float x));\n",
        "float _Complex p_o_tune(p_o_state_t *state, float x) UNKNOWN word;\n",
    ],
    ids=["wrapped_in_a_macro", "unknown_words_after_the_parameters"],
)
def test_a_use_jm_cannot_read_is_refused_not_added_beside(
    tmp_path, use
) -> None:
    text = _closed(use)
    path = tmp_path / "o_core.h"
    path.write_bytes(text.encode())
    with pytest.raises(Refusal) as e:
        _inject_decls_into_core_h(path, "o", [WANT], family=None)
    assert f"{path}:6" in str(e.value), str(e.value)
    assert path.read_bytes() == text.encode()


# -- line ends, and doing nothing -------------------------------------------


def test_nothing_to_change_does_not_rewrite_a_crlf_header(tmp_path) -> None:
    text = (HEAD + WANT + "\n" + TAIL).replace("\n", "\r\n")
    path, changed = _sync(tmp_path, text)
    assert not changed
    assert path.read_bytes() == text.encode(), (
        "a header at rest stays as it is"
    )


def test_a_changed_crlf_header_is_written_with_lf(tmp_path) -> None:
    """jm's one writer is LF (gh-1368), so a header it changes is converted
    whole. Said here so it is not mistaken for the prototype changing."""
    old = "float _Complex p_o_tune(p_o_state_t *state, float x);\n"
    text = (HEAD + old + TAIL).replace("\n", "\r\n")
    path, changed = _sync(tmp_path, text)
    assert changed
    got = path.read_bytes()
    assert b"\r" not in got
    want = text.replace("\r\n", "\n").replace("float x", "double x")
    assert got.decode() == want


# -- the @param rule --------------------------------------------------------


def test_only_param_lines_of_the_comment_above_may_change(tmp_path) -> None:
    doc = (
        "/**\n * Tune the gain; the author's prose.\n *\n"
        " * @param state The state, in the author's words.\n"
        " * @param old_name Gone from the signature.\n"
        " * @return The gain; more prose.\n */\n"
    )
    old = "float _Complex p_o_tune(p_o_state_t *state, int old_name);"
    path, changed = _sync(tmp_path, HEAD + doc + old + "\n" + TAIL)
    assert changed
    before = set((HEAD + doc + old + "\n" + TAIL).splitlines())
    after = set(_read(path).splitlines())
    moved = (before ^ after) - {old, WANT}
    # Whatever else moved is a `@param` line, and the prose is all there.
    assert moved and all("@param" in line for line in moved), moved
    for prose in (
        " * Tune the gain; the author's prose.",
        " * @param state The state, in the author's words.",
        " * @return The gain; more prose.",
    ):
        assert prose in after, prose
    assert any("@param x" in line for line in after)


def test_a_one_line_comment_gets_no_param_lines(tmp_path) -> None:
    old = "/** Tune it. */\nfloat _Complex p_o_tune(p_o_state_t *state, int x);\n"
    path, changed = _sync(tmp_path, HEAD + old + TAIL)
    assert changed
    assert "/** Tune it. */\n" + WANT in _read(path)
    assert "@param" not in _read(path)
