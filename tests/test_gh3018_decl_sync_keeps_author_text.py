"""gh-3018: refreshing a prototype in `_core.h` changes the prototype only.

`apply` and every verb that syncs a header (`method`, `property`, `view`)
replace a prototype that differs from the manifest's through
`_init._inject_decls_into_core_h`. The old lookup replaced everything from
the first earlier line that began with an identifier, so a macro use above a
wrapped prototype (and the comment documenting it) were deleted with it, and
`apply` exited 0.

GATE: for each thing an author puts above a prototype and each way of laying
the prototype out, the function every verb calls changes the bytes of the
prototype and no others; `apply` does the same on a built project; and when
the return type changes beneath something jm cannot tell is the author's, it
refuses, naming the header and the line, with the tree byte-identical.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from _cbuild import build, output
from _compilers import default_cc
from _jmrun import run_cli

from just_makeit import _textio
from just_makeit._init import _inject_decls_into_core_h, declared_return

_BUILD = pytest.mark.skipif(
    shutil.which("cmake") is None or default_cc() is None,
    reason="needs cmake and a C compiler",
)

#: What an author may put above a prototype. Each is valid C that includes
#: the header; none holds the prototype.
ABOVE = {
    "macro_use_no_semicolon_doc_without": (
        "#define P_LIMIT(n) static const int p_limit_##n = 3;\n"
        "P_LIMIT(o)\n\n/** Tune the gain in dB. */\n"
    ),
    "macro_use_doc_with_semicolon": (
        "#define P_LIMIT(n) static const int p_limit_##n = 3;\n"
        "P_LIMIT(o)\n\n/** Tune the gain; in dB. */\n"
    ),
    "export_macro_on_its_own_line": "#define P_API\nP_API\n",
    "attribute_macro_and_doc": (
        "#define P_ATTR __attribute__((unused))\nP_ATTR\n/** Tune it. */\n"
    ),
    "line_comments_naming_the_function": (
        "// Tune; p_o_tune(state, x) is the way.\n// More words\n"
    ),
    "doc_naming_the_function_no_semicolon": (
        "/**\n Calls p_o_tune(state, x) to tune\n the gain\n */\n"
    ),
    "preprocessor_and_blank_lines": (
        "#ifndef P_X\n#define P_X 1\n#endif\n\n\n"
    ),
    # An unmatched quote above: it hid the real prototype from the lookup,
    # and a second, conflicting one was added.
    "apostrophe_in_a_dead_group": ("#if 0\nwe don't use this\n#endif\n"),
    "apostrophe_in_an_error_directive": (
        "#ifdef P_NEVER\n#error can't build this\n#endif\n"
    ),
    "string_continued_over_three_lines": (
        '#define P_MSG "a \\\n  b \\\n  c"\n'
    ),
}

#: How a prototype may be written. ``{n}`` is its parameter.
LAYOUTS = {
    "one_line": "float _Complex p_o_tune(p_o_state_t *state, {n});",
    "wrapped": "float _Complex p_o_tune(p_o_state_t *state,\n         {n});",
    "return_type_on_its_own_line": (
        "float _Complex\np_o_tune(p_o_state_t *state,\n           {n});"
    ),
    "comments_between_tokens": (
        "float /* ret */ _Complex p_o_tune /* name */ (p_o_state_t *state,"
        " /* s */\n {n});"
    ),
}

#: What the manifest now asks for, and the part of it from the name on.
WANT = "float _Complex p_o_tune(p_o_state_t *state, double x);"
FROM_NAME = WANT[WANT.index("p_o_tune") :]
HEAD = "#ifndef P_O_CORE_H\n#define P_O_CORE_H\n\nint a(void);\n\n"
TAIL = "\nint z(void);\n\n#endif\n"


@pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("above", ABOVE)
def test_only_the_prototype_changes(tmp_path, above, layout, eol) -> None:
    proto = LAYOUTS[layout].format(n="float x").replace("\n", eol)
    top = (HEAD + ABOVE[above]).replace("\n", eol)
    old = top + proto + TAIL.replace("\n", eol)
    path = tmp_path / "o_core.h"
    path.write_bytes(old.encode())
    assert declared_return(old, "p_o_tune").endswith("float _Complex")
    assert _inject_decls_into_core_h(path, "o", [WANT], family=None)
    # The name's own parameter list is all that is new: every byte before
    # it, and after the `;`, is what the author wrote. Two things are not
    # the prototype and are allowed to move: the line ending (jm's one
    # writer is LF, so a CRLF header is rewritten whole, on main too), and
    # the `@param` lines gh-1098 keeps in step with the parameters, which go
    # inside the Doxygen comment directly above it and nowhere else.
    start = len(top) + proto.index("p_o_tune")
    end = len(top) + len(proto)
    want = (old[:start] + FROM_NAME + old[end:]).replace("\r\n", "\n")
    got = path.read_bytes().decode()
    assert "\r" not in got
    outside = re.sub(r"/\*.*?\*/", "", got, flags=re.S)
    assert "@param" not in outside, got
    assert _params_out(got) == _params_out(want), (got, want)
    # And a second run has nothing left to do.
    assert not _inject_decls_into_core_h(path, "o", [WANT], family=None)


def _params_out(text: str) -> str:
    """*text* without the `@param` lines of its comments."""
    return re.sub(r"(?m)^ \* @param (?:state|x)\n", "", text)


def _new(tmp_path: Path) -> Path:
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


def _build(root: Path) -> None:
    for cmd in (
        ["cmake", "-S", ".", "-B", "b", "-DBUILD_PYTHON=OFF"],
        ["cmake", "--build", "b"],
        ["ctest", "--test-dir", "b", "--output-on-failure"],
    ):
        r = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
        assert r.returncode == 0, f"{cmd}\n{(r.stdout + r.stderr)[-3000:]}"


#: The prototype `jm method` wrote for tune, and the doc above it.
_TUNE = re.compile(
    r"/\*\*\n \* @brief tune\.(?:(?!\*/).)*\*/\n[^\n;]*\bp_o_tune\([^;]*;",
    re.S,
)


def _set_tune(toml: Path, key: str, value: str) -> None:
    text = toml.read_text(encoding="utf-8")
    new, n = re.subn(
        rf'(name = "tune"\n(?:\w+ = [^\n]*\n)*?{key} = )"[^"\n]*"',
        rf'\g<1>"{value}"',
        text,
    )
    assert n == 1, text
    _textio.write_text(toml, new)


def _compile_core(root: Path, tmp: Path, configs) -> None:
    """``o_core.c`` and the header it reads, once per configuration."""
    core = root / "native/src/o/o_core.c"
    for i, defines in enumerate(configs):
        build(
            "obj",
            [core],
            output(tmp, f"core{i}", "obj"),
            std="c11",
            includes=[root / "native/inc"],
            defines=list(defines),
        )


@_BUILD
def test_apply_keeps_what_is_above_the_prototype_and_it_builds(
    tmp_path,
) -> None:
    """Each thing above a prototype, the manifest moving the argument type
    and the author moving the definition to match: the header and
    ``o_core.c`` compile together, in every configuration. A text
    comparison cannot see a second, conflicting prototype; the compiler
    does."""
    root = _new(tmp_path)
    header = root / "native/inc/p/o/o_core.h"
    core = root / "native/src/o/o_core.c"
    toml = root / "objects/o.toml"
    clean = header.read_text(encoding="utf-8")
    clean_core = core.read_text(encoding="utf-8")
    generated = _TUNE.search(clean).group(0)
    assert "float x)" in clean_core
    for above in ABOVE.values():
        _textio.write_text(core, clean_core)
        wrapped = above + LAYOUTS["wrapped"].format(n="float x")
        _textio.write_text(header, clean.replace(generated, wrapped))
        _set_tune(toml, "arg_type", "float")
        _compile_core(root, tmp_path, [()])
        _set_tune(toml, "arg_type", "double")
        r = run_cli("apply", cwd=root)
        assert r.returncode == 0, r.stdout + r.stderr
        # jm's own spelling of the name and its parameters; the return
        # type's, and everything above it, stays the author's.
        mine = (
            wrapped[: wrapped.index("p_o_tune", len(above))]
            + "p_o_tune(p_o_state_t *state, double x);"
        )
        # (gh-1098 may add `@param` lines inside the comment above.)
        got = header.read_text(encoding="utf-8")
        want = clean.replace(generated, mine)
        assert _params_out(got) == _params_out(want), above
        # The author moves the definition to match, and it all compiles.
        _textio.write_text(
            core,
            clean_core.replace(
                "p_o_tune(p_o_state_t *state, float x)",
                "p_o_tune(p_o_state_t *state, double x)",
            ),
        )
        _compile_core(root, tmp_path, [()])


def test_a_return_type_changed_under_the_authors_text_is_refused(
    tmp_path,
) -> None:
    root = _new(tmp_path)
    header = root / "native/inc/p/o/o_core.h"
    text = header.read_text(encoding="utf-8")
    above = ABOVE["macro_use_no_semicolon_doc_without"]
    wrapped = above + LAYOUTS["wrapped"].format(n="float x")
    _textio.write_text(
        header, text.replace(_TUNE.search(text).group(0), wrapped)
    )
    _set_tune(root / "objects/o.toml", "return_type", "double")
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    r = run_cli("apply", cwd=root)
    assert r.returncode != 0, r.stdout + r.stderr
    assert "cannot tell where the prototype of p_o_tune() starts" in r.stderr
    assert re.search(r"o_core\.h:\d+:", r.stderr), r.stderr
    assert {
        p: p.read_bytes() for p in root.rglob("*") if p.is_file()
    } == before


def test_a_return_type_changed_with_only_type_words_above_is_replaced(
    tmp_path,
) -> None:
    path = tmp_path / "o_core.h"
    path.write_text(
        HEAD
        + "static inline float\np_o_tune(p_o_state_t *state,\n   float x);\n",
        encoding="utf-8",
    )
    want = "double p_o_tune(p_o_state_t *state, double x);"
    assert _inject_decls_into_core_h(path, "o", [want], family=None)
    assert path.read_text(encoding="utf-8") == HEAD + want + "\n"


def test_a_call_in_a_body_is_not_the_prototype(tmp_path) -> None:
    """A statement that calls the function ends in ``);`` too, and stands
    after a ``;`` or a ``{`` like a declaration does."""
    path = tmp_path / "o_core.h"
    call = (
        "static inline float\ng(p_o_state_t *s, float x)\n{\n"
        "    float y = 0.0f;\n    return p_o_tune(s, x);\n}\n\n"
    )
    old = (
        HEAD + call + "float _Complex p_o_tune(p_o_state_t *state, float x);\n"
    )
    path.write_text(old, encoding="utf-8")
    assert _inject_decls_into_core_h(path, "o", [WANT], family=None)
    assert path.read_text(encoding="utf-8") == old.replace(
        "float x);\n", "double x);\n"
    )
