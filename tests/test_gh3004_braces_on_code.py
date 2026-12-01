"""gh-3004: braces in author C are counted on code, not on text.

``--impl``'s extractor counted every ``{`` and ``}`` in the file, so a
``"}"``, a ``'}'`` or a ``/* } */`` ended the lifted body early, in silence,
and a ``{`` in a string failed with "unmatched braces". The same counting
sat under every path that finds a function in the author's C: `apply`'s step
patch, `regenerate`'s body lift, the header's declaration sync, ``bind``.

All of them now read `_docsync._structure`: comments, literals, ``#if 0``
and preprocessor lines blanked, and one branch counted where a conditional's
branches all open and close alike. A body no single brace can end under
every configuration is refused.

GATE: ``jm object --impl`` lifts each such body whole and the tree builds
      with the C compiler; a body the preprocessor splits is refused with the
      tree unchanged; `apply`, `regenerate` and a signature change keep an
      author's body and comments holding braces, and that tree builds.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from _compilers import default_cc
from _jmrun import run_cli

from just_makeit import _bind, _impl, _textio
from just_makeit import _config as C
from just_makeit._apply import _patch_destroy_signatures
from just_makeit._csym import declared
from just_makeit._ctorsig import signatures
from just_makeit._init import _function_bodies_blanked, step_def_start
from just_makeit._invariants import kernel_is_stub
from just_makeit._object import (
    _extract_c_function_bodies,
    _restore_c_function_bodies,
    _top_level_items,
)
from just_makeit._report import Refusal

_BUILD = pytest.mark.skipif(
    shutil.which("cmake") is None or default_cc() is None,
    reason="needs cmake and a C compiler",
)

# Each body ends in the statement after the construct, so a body cut short
# is one that does not return, and does not compile.
BODIES = {
    "str_close": 'const char *s = "}";\n(void)s;',
    "str_open": 'const char *s = "{x";\n(void)s;',
    "char_close": "char c = '}';\n(void)c;",
    "char_open": "char c = '{';\n(void)c;",
    "block_comment": "/* } */",
    "line_comment": "// {",
    "spliced_comment": "// a path ending in a backslash \\\n}",
    "apostrophe": "#ifdef JM_NEVER\n#error can't happen\n#endif",
    "open_quote": '#ifdef JM_NEVER\n#error say "x\n#endif',
    "define": "#define OPEN_ONE {\n#undef OPEN_ONE",
    # One directive: the preprocessor reads the comment as a space.
    "define_comment": "#define OPEN_TWO /* a\n   comment */ {\n#undef OPEN_TWO",
    "if_zero": "#if 0\n}\n#endif",
    "both_open": (
        "#ifdef JM_NEVER\nif (x > 1.0f) {\n#else\nif (x > 0.0f) {\n"
        "#endif\n    x += 0.0f;\n}"
    ),
    "else_added": (
        "if (x > 0.0f) {\n    x += 0.0f;\n#ifdef JM_NEVER\n} else {\n"
        "    x -= 0.0f;\n#endif\n}"
    ),
    "paired": (
        "#ifdef JM_NEVER\n{\n#endif\n    x += 0.0f;\n"
        "#ifdef JM_NEVER\n}\n#endif"
    ),
}


def _kernel(body: str) -> str:
    indented = "\n".join(
        ln if ln.startswith("#") or ln == "}" else "    " + ln
        for ln in body.split("\n")
    )
    return f"float\nkernel(float x)\n{{\n{indented}\n    return x;\n}}\n"


#: What may stand BEFORE the definition and must not be taken for it.
BEFORE = {
    "name_in_comment": "/* kernel(x) opens { and never closes */\n",
    "name_in_string": 'static const char *u = "kernel( {";\n',
    "call_first": (
        "float kernel(float);\n"
        "static int g(float x)\n{\n"
        "    if (kernel(x) > 0.0f) { return 1; }\n    return 0;\n}\n"
    ),
    "semicolon_in_signature": "float\nkernel(float x) /* a; b */;\n",
}


def _new(tmp_path: Path) -> Path:
    r = run_cli("new", "p", cwd=tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    return tmp_path / "p"


def _ok(root: Path, *args: str) -> str:
    r = run_cli(*args, cwd=root)
    assert r.returncode == 0, f"{args}\n{r.stdout}{r.stderr}"
    return r.stdout + r.stderr


def _build(root: Path, into: str = "b", flags: str = "") -> None:
    for cmd in (
        [
            "cmake",
            "-S",
            ".",
            "-B",
            into,
            "-DBUILD_PYTHON=OFF",
            f"-DCMAKE_C_FLAGS=-Werror=return-type {flags}",
        ],
        ["cmake", "--build", into],
        ["ctest", "--test-dir", into, "--output-on-failure"],
    ):
        r = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
        assert r.returncode == 0, f"{cmd}\n{(r.stdout + r.stderr)[-4000:]}"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _tree(root: Path) -> dict:
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


@_BUILD
def test_impl_lifts_each_body_whole_and_it_builds(tmp_path) -> None:
    root = _new(tmp_path)
    shapes = {n: _kernel(b) for n, b in BODIES.items()}
    shapes.update((n, pre + _kernel("(void)0;")) for n, pre in BEFORE.items())
    for name, src in shapes.items():
        ref = tmp_path / f"{name}.c"
        _textio.write_text(ref, src)
        _ok(
            root,
            "object",
            name,
            "--arg-type",
            "float",
            "--return-type",
            "float",
            "--impl",
            f"{ref}::kernel",
        )
        header = _read(root / f"native/inc/p/{name}/{name}_core.h")
        # The whole definition's body, as the reference spells it.
        inner = src[src.rindex("kernel(float x)\n{\n") :]
        for line in inner.split("\n")[2:-2]:
            assert line.strip() in header, (name, line, header)
    _build(root)


@pytest.mark.parametrize(
    "source, why",
    [
        # One closer per branch: no single brace ends the function.
        (
            "{\n#ifdef A\n    x(); }\n#else\n    y(); }\n#endif\n",
            "different preprocessor branches",
        ),
        # Two openers sharing a body.
        (
            "#ifdef A\n{\n#else\n{\n#endif\n    x();\n}\n",
            "different preprocessor branches",
        ),
        # A whole body per branch, under one signature.
        (
            "#ifdef A\n{\n    x();\n}\n#else\n{\n    y();\n}\n#endif\n",
            "a second body follows it",
        ),
        # A macro that opens a brace, closed by a literal one.
        (
            "{\n#define LOOP for (;;) {\n    LOOP break; }\n}\n",
            "macro LOOP",
        ),
        # An opener only one configuration closes.
        (
            "{\n#ifdef A\n    {\n#endif\n    x();\n#ifdef B\n    }\n"
            "#endif\n}\n",
            "`#ifdef",
        ),
    ],
)
def test_a_body_no_one_brace_ends_is_refused(tmp_path, source, why) -> None:
    root = _new(tmp_path)
    ref = tmp_path / "ref.c"
    _textio.write_text(ref, "void\nkernel(void)\n" + source)
    before = _tree(root)
    r = run_cli("object", "o", "--impl", f"{ref}::kernel", cwd=root)
    assert r.returncode != 0, r.stdout + r.stderr
    assert "cannot tell where the body of kernel" in r.stderr, r.stderr
    assert "--impl file::N:M" in r.stderr, r.stderr
    assert why in r.stderr, r.stderr
    assert _tree(root) == before


_TWICE = (
    "#ifdef FAST\nfloat\nkernel(float x)\n{\n    return x + 1.0f;\n}\n"
    "#else\nfloat\nkernel(float x)\n{\n    return x;\n}\n#endif\n"
)


def test_a_function_defined_twice_is_refused_not_picked(tmp_path) -> None:
    root = _new(tmp_path)
    ref = tmp_path / "ref.c"
    _textio.write_text(ref, _TWICE)
    before = _tree(root)
    r = run_cli("object", "o", "--impl", f"{ref}::kernel", cwd=root)
    assert r.returncode != 0, r.stdout + r.stderr
    assert "kernel is defined 2 times" in r.stderr, r.stderr
    assert "line 3 (under `#ifdef FAST`)" in r.stderr, r.stderr
    assert "line 9 (under `#else` of `#ifdef FAST`)" in r.stderr, r.stderr
    assert "--impl file::N:M" in r.stderr, r.stderr
    assert _tree(root) == before


def test_apply_does_not_pick_one_of_two_steps(tmp_path) -> None:
    """`apply` writes the manifest's `impl` into the header's step: with two
    of them it names the header and writes neither."""
    root = _new(tmp_path)
    _ok(root, "object", "o", "--arg-type", "float", "--return-type", "float")
    header = root / "native/inc/p/o/o_core.h"
    text = _read(header)
    steps = _extract_c_function_bodies(text, require_static=False)
    step = steps["p_o_step"]
    start = text.rindex("static", 0, text.index(step) + len(step))
    one = text[start : text.index(step) + len(step)]
    two = f"#ifdef FAST\n{one}\n#else\n{one}\n#endif"
    _textio.write_text(header, text.replace(one, two))
    toml = root / "objects/o.toml"
    _textio.write_text(
        toml, _read(toml).replace("[o]\n", "[o]\nimpl = 'return x;'\n")
    )
    before = _tree(root)
    r = run_cli("apply", cwd=root)
    assert r.returncode != 0, r.stdout + r.stderr
    assert "p_o_step is defined 2 times in native/inc/p/o" in r.stderr, (
        r.stderr
    )
    assert _tree(root) == before


#: Compiles only if the two continued strings keep their bytes: "ab", and
#: "a" + four spaces + "b".
_STRINGS = (
    '    typedef char kept_short[sizeof("a\\\nb") == 3 ? 1 : -1];\n'
    '    typedef char kept_wide[sizeof("a\\\n    b") == 7 ? 1 : -1];\n'
)


@_BUILD
def test_reindenting_leaves_a_continued_string_as_written(tmp_path) -> None:
    """Every slot ``--impl`` lifts into: the header's step, the three
    lifecycle bodies and a method."""
    root = _new(tmp_path)
    ref = tmp_path / "ref.c"
    _textio.write_text(
        ref,
        f"float\nkernel(float x)\n{{\n{_STRINGS}    return x;\n}}\n"
        f"void\nlife(void)\n{{\n{_STRINGS}}}\n",
    )
    _ok(
        root,
        "object",
        "o",
        "--arg-type",
        "float",
        "--return-type",
        "float",
        "--impl",
        f"{ref}::kernel",
        "--impl",
        f"create::{ref}::life",
        "--impl",
        f"reset::{ref}::life",
        "--impl",
        f"destroy::{ref}::life",
    )
    _ok(
        root,
        "method",
        "o",
        "twice",
        "--arg-type",
        "float",
        "--return-type",
        "float",
        "--impl",
        f"{ref}::kernel",
    )
    header = _read(root / "native/inc/p/o/o_core.h")
    core = _read(root / "native/src/o/o_core.c")
    for line in _STRINGS.split("\n")[1:4:2]:  # the continued lines
        assert f"\n{line}\n" in header, header
        assert core.count(f"\n{line}\n") == 4, core
    # And the lines that do start their own are still reindented to jm's 4.
    assert "\n    typedef char kept_short" in header, header
    assert core.count("\n    typedef char kept_short") == 4, core
    _build(root)


def test_a_definition_inside_the_body_is_not_a_second_one() -> None:
    """An `impl` that spells the whole function leaves one inside the other;
    the next `apply` still patches the outer."""
    nested = "int\nf(void)\n{\n    int f(void) { return 1; }\n}\nint z;\n"
    assert _impl.patch_function_body(nested, "f", "g();") == (
        "int\nf(void)\n{\n    g();\n}\nint z;\n"
    )


def test_two_signatures_over_one_body_are_one_definition() -> None:
    shared = (
        "#ifdef A\nint f(int a)\n#else\nint f(long a)\n#endif\n"
        "{\n    old();\n}\n"
    )
    assert _impl.patch_function_body(shared, "f", "new();") == (
        shared.replace("old", "new")
    )


#: An author's body whose every brace outside code would mislead a counter.
_AUTHORED = """\
    /* } */
    const char *s = "}";
#ifdef JM_NEVER
    if (state != NULL) {
#else
    if (s != NULL) {
#endif
        (void)state;
    }
    // {
"""


def _author_reset(core_c: Path) -> str:
    text = _read(core_c)
    bodies = _extract_c_function_bodies(text, require_static=False)
    old = next(v for k, v in bodies.items() if k.endswith("_reset"))
    at = old.index("{") + 1
    new = old[:at] + "\n" + _AUTHORED + old[at:]
    _textio.write_text(core_c, text.replace(old, new))
    return new


@_BUILD
def test_regenerate_keeps_a_body_holding_braces(tmp_path) -> None:
    root = _new(tmp_path)
    _ok(root, "object", "o", "--state", "gain:float:1.0")
    core_c = root / "native/src/o/o_core.c"
    new = _author_reset(core_c)
    _ok(root, "regenerate", "o", "--force")
    assert new in _read(core_c), _read(core_c)
    _build(root)


@_BUILD
def test_apply_replaces_a_step_body_holding_braces(tmp_path) -> None:
    """`apply` rewrites the step from the manifest on every run: the second
    one finds the end of the body the first one wrote."""
    root = _new(tmp_path)
    _ok(root, "object", "o", "--arg-type", "float", "--return-type", "float")
    toml = root / "objects/o.toml"
    text = _read(toml)
    assert "[o]\n" in text, text
    impl = (
        "impl = '''\n/* } */\nconst char *s = \"}\";\n(void)s;\n"
        "return x;\n'''\n"
    )
    _textio.write_text(toml, text.replace("[o]\n", "[o]\n" + impl))
    _ok(root, "apply")
    header = root / "native/inc/p/o/o_core.h"
    once = _read(header)
    assert 'const char *s = "}";' in once, once
    _ok(root, "apply")
    assert _read(header) == once
    _build(root)


@_BUILD
def test_destroy_gains_its_return_past_a_comment(tmp_path) -> None:
    """The stub still gets ``return 0;`` when only a comment says return."""
    root = _new(tmp_path)
    _ok(root, "object", "o", "--state", "gain:float:1.0")
    core_c = root / "native/src/o/o_core.c"
    text = _read(core_c)
    bodies = _extract_c_function_bodies(text, require_static=False)
    old = next(v for k, v in bodies.items() if k.endswith("_destroy"))
    new = old.replace("{", '{\n    /* no early return here: "}" */', 1)
    _textio.write_text(
        core_c, "/* p_o_destroy(x) { */\n" + text.replace(old, new)
    )
    toml = root / "objects/o.toml"
    _textio.write_text(toml, _read(toml) + '\n[o.destroy]\nreturns = "int"\n')
    _ok(root, "apply")
    bodies = _extract_c_function_bodies(_read(core_c), require_static=False)
    done = next(v for k, v in bodies.items() if k.endswith("_destroy"))
    assert done.endswith("return 0;\n}"), done
    _build(root)


def _fallible(tmp_path: Path, shape) -> "tuple[Path, Path]":
    """A project whose `o_destroy` is *shape* of the scaffolded definition,
    with ``returns = "int"`` declared and not yet applied."""
    root = _new(tmp_path)
    _ok(root, "object", "o", "--state", "gain:float:1.0")
    core_c = root / "native/src/o/o_core.c"
    text = _read(core_c)
    one = re.search(r"void\np_o_destroy\(.*?\n\}\n", text, re.S).group(0)
    _textio.write_text(core_c, text.replace(one, shape(one)))
    toml = root / "objects/o.toml"
    _textio.write_text(toml, _read(toml) + '\n[o.destroy]\nreturns = "int"\n')
    return root, core_c


def _returning(one: str) -> str:
    """*one*, as an author who already gave it its return path."""
    signature = one.replace("void\n", "int\n", 1)
    return signature[: signature.rindex("}")] + "    return 0;\n}\n"


@_BUILD
@pytest.mark.parametrize(
    "first, second",
    [(str, str), (_returning, str), (str, _returning)],
    ids=["neither_returns", "first_returns", "second_returns"],
)
def test_every_destroy_definition_gains_its_return(
    tmp_path, first, second
) -> None:
    """Which definition is compiled is the preprocessor's answer, so each
    one is repaired; the project builds and passes either way."""
    root, core_c = _fallible(
        tmp_path,
        lambda one: f"#ifdef FAST\n{first(one)}#else\n{second(one)}#endif\n",
    )
    _ok(root, "apply")
    text = _read(core_c)
    both = text[text.index("#ifdef FAST") : text.index("#endif")]
    for branch in both.split("#else"):
        assert "int\np_o_destroy(" in branch, text
        assert branch.count("return 0;") == 1, text
        # The last statement: after the free it reports on, not before it.
        assert re.search(r"free\(state\);\s*return 0;\s*\}", branch), text
    header = root / "native/inc/p/o/o_core.h"
    once = (text, _read(header))
    _ok(root, "apply")
    assert (_read(core_c), _read(header)) == once
    _build(root)
    _build(root, "fast", "-DFAST")


def _cut(one: str) -> "tuple[str, str]":
    """The definition's signature, and the statements of its body."""
    head, body = one.split("{\n", 1)
    return head, body[: body.rindex("}")]


@pytest.mark.parametrize(
    "shape, why",
    [
        pytest.param(
            "{head}#ifdef FAST\n{{\n{body}}}\n#else\n{{\n{body}}}\n#endif\n",
            "a second body follows it",
            id="two_bodies_one_signature",
        ),
        pytest.param(
            "{head}{{\n#ifdef FAST\n{body}}}\n#else\n{body}}}\n#endif\n",
            "different preprocessor branches",
            id="a_closer_per_branch",
        ),
        pytest.param(
            "{head}{{\n{body}", "unmatched braces", id="never_closed"
        ),
        pytest.param(
            "{head}[[x]]\n{{\n{body}}}\n",
            "no body can be read",
            id="a_signature_the_finder_does_not_read",
        ),
        pytest.param(
            "#define HEAD {flat}\nHEAD\n{{\n{body}}}\n",
            "a `#define` spells",
            id="a_macro_signature",
        ),
        pytest.param(
            "void /* c */\n{named}{{\n{body}}}\n",
            "apart from its name",
            id="a_comment_after_void",
        ),
    ],
)
def test_a_destroy_body_not_read_reliably_changes_nothing(
    tmp_path, shape, why
) -> None:
    def written(one: str) -> str:
        head, body = _cut(one)
        flat = " ".join(head.split())
        named = head[head.index("p_o_destroy") :]
        return shape.format(head=head, body=body, flat=flat, named=named)

    root, _ = _fallible(tmp_path, written)
    before = _tree(root)
    r = run_cli("apply", cwd=root)
    assert r.returncode != 0, r.stdout + r.stderr
    assert "p_o_destroy" in r.stderr and why in r.stderr, r.stderr
    assert _tree(root) == before
    # The repair itself writes nothing, not even the header it read first.
    with pytest.raises(Refusal):
        _patch_destroy_signatures(root, C.load(root))
    assert _tree(root) == before


def test_a_commented_out_prototype_is_not_the_declaration(tmp_path) -> None:
    """`apply` rewrites the prototype the compiler reads, and leaves the one
    kept in a comment as written."""
    root = _new(tmp_path)
    _ok(root, "object", "o", "--state", "gain:float:1.0")
    _ok(root, "method", "o", "tune", "--arg-type", "float")
    header = root / "native/inc/p/o/o_core.h"
    text = _read(header)
    line = next(x for x in text.split("\n") if "p_o_tune(" in x)
    kept = "/* was:\nint p_o_tune(p_o_state_t *state, char c);\n*/\n"
    _textio.write_text(header, text.replace(line, kept + line))
    toml = root / "objects/o.toml"
    manifest = _read(toml)
    assert 'arg_type = "float"\n' in manifest.split("tune", 1)[1]
    head, tail = manifest.split("tune", 1)
    tail = tail.replace('arg_type = "float"\n', 'arg_type = "double"\n', 1)
    _textio.write_text(toml, head + "tune" + tail)
    _ok(root, "apply")
    now = _read(header)
    assert kept in now, now
    live = now.replace(kept, "")
    assert "double" in next(x for x in live.split("\n") if "p_o_tune(" in x)


def test_bind_reads_a_header_with_braces_in_comments(tmp_path) -> None:
    header = tmp_path / "x_core.h"
    _textio.write_text(
        header,
        "typedef struct {\n  double gain; /* in {dB} */\n"
        "  /* double old; */\n} x_state_t;\n"
        "/* static inline int x_step(const x_state_t *s, int v) */\n"
        "static inline float x_step(x_state_t *state, float x)\n"
        "{ return x; }\n",
    )
    got = _bind.parse_header(header)
    assert got["fields"] == [("gain", "double")], got
    assert got["arg_type"] == got["return_type"] == "float", got
    core = tmp_path / "x_core.c"
    _textio.write_text(
        core,
        "void x_reset(x_state_t *state)\n{\n  /* } */\n"
        "  state->gain = 2.0 /* dB; */;\n  state->mark = '}';\n}\n",
    )
    assert _bind.parse_reset_defaults(core) == {"gain": "2.0", "mark": "'}'"}


_SPLIT = (
    "static int\nf(int a)\n{\n#ifdef A\n    if (a) {\n#else\n"
    "    if (!a) {\n#endif\n        a = 0;\n    }\n    return a;\n}\n"
    "static int\ng(void)\n{\n    return 2;\n}\n"
)


def test_a_conditional_opening_two_ways_ends_nothing_early() -> None:
    """Every reader of file scope sees ``g`` after ``f``."""
    assert list(_extract_c_function_bodies(_SPLIT)) == ["f", "g"]
    assert [s.name for s in signatures(_SPLIT)] == ["f", "g"]
    assert {"f", "g"} <= declared(_SPLIT)
    assert [i.kind for i in _top_level_items(_SPLIT)] == ["def", "def"]
    assert "a = 0" not in _function_bodies_blanked(_SPLIT)
    assert "return 2" not in _function_bodies_blanked(_SPLIT)


def test_a_commented_out_definition_is_not_preserved_or_restored() -> None:
    old = "/* was:\nstatic int\nf(void)\n{\n    return 0;\n}\n*/\n"
    live = "static int\nf(void)\n{\n    return 1;\n}\n"
    assert _extract_c_function_bodies(old) == {}
    mine = live.replace("return 1", 'puts("}");\n    return 3').rstrip("\n")
    assert _restore_c_function_bodies(old + live, {"f": mine}) == (
        old + mine + "\n"
    )


def test_a_macro_invocation_does_not_claim_the_next_body() -> None:
    """With the ``;`` in the comment between them no longer read, the
    invocation would run on to the next function's brace."""
    text = (
        "/* a serializable state */\nDEFINE_STATE (o, o_state_t, MAGIC,\n"
        "              VERSION)\n\n/* hot; unrolled */\nvoid\no_steps(int n)\n"
        "{\n    (void)n;\n}\n"
    )
    got = _extract_c_function_bodies(text, require_static=False)
    assert list(got) == ["o_steps"], got


def test_a_comment_added_to_a_signature_keeps_the_body() -> None:
    fresh = "static int\nf(int a)\n{\n    return 0;\n}\n"
    mine = "static int\nf(int a /* {gain} */)\n{\n    return a;\n}"
    assert _restore_c_function_bodies(fresh, {"f": mine}) == mine + "\n"


def test_an_unliftable_body_is_refused_not_cut() -> None:
    bad = (
        "static int\nf(int a)\n{\n#ifdef A\n    return a; }\n#else\n"
        "    return 0; }\n#endif\n"
    )
    with pytest.raises(Refusal, match="body of f"):
        _extract_c_function_bodies(bad)


def test_patch_and_scans_read_code(tmp_path) -> None:
    text = 'void\nf(void)\n{\n  puts("}");\n}\nint z;\n'
    assert _impl.patch_function_body(text, "f", "g();") == (
        "void\nf(void)\n{\n    g();\n}\nint z;\n"
    )
    # A step kept in a comment is not the step.
    live = "static inline float\nq_step(float x)\n{ return x; }\n"
    step = "int a;\n/*\nfloat\nq_step(float x)\n{\n}\n*/\nint b;\n" + live
    at = step_def_start(step, "q")
    assert at is not None
    assert step[at:] == live
    # Statements after a "}" in a string are still inside the body.
    body = 'static void\ng(void)\n{\n    puts("}");\n    free(p);\n}\n'
    assert "free(p)" not in _function_bodies_blanked(body)
    kernel = "int f(s *state)\n{\n/*\n}\n*/\n    (void)state;\n}\n"
    assert kernel_is_stub(kernel, "f")
    done = "int f(s *state)\n{\n    /* (void)state; */\n    return 1;\n}\n"
    assert not kernel_is_stub(done, "f")
