"""`_ctext`: the one exact lexer for C text (gh-3014, gh-3004).

Every expectation below is written by hand, from the C standard and gcc's
behaviour, and read off the lexer's output only to compare. Three gates:

- **Reassembly.** The tokens and the gaps between them are the text, exactly
  (`reassembles`), for every C file jm ships and for every prefix of each
  -- a cut through a splice, a comment or a literal reads as the same text
  with a region it cannot tell.
- **The edge cases of the ruling**, one assertion each: skipped groups,
  directives, line endings, tokens, trigraphs, invalid text.
- **The compiler's own preprocessor.** What jm reads as live code is what
  ``cc -E`` keeps, token for token, on text with comments, splices and
  constant ``#if`` chains.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest
from _cbuild import preprocess
from _compilers import default_cc

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from just_makeit import _ctext as X  # noqa: E402

ROOT = Path(__file__).parent.parent
SRC = ROOT / "src" / "just_makeit"


def texts(src: str, **kw) -> "list[str]":
    return [t.text for t in X.lex(src, **kw)]


def kinds(src: str) -> "list[str]":
    return [t.kind for t in X.lex(src)]


def lives(src: str) -> "list[tuple[str, bool | None]]":
    return [(t.text, t.live) for t in X.lex(src) if t.kind == "ident"]


# -- the tokens ----------------------------------------------------------------


def test_maximal_munch_tells_a_plus_plus_b_from_a_plus_space_plus_b():
    assert texts("a++b") == ["a", "++", "b"]
    assert texts("a+ +b") == ["a", "+", "+", "b"]
    assert texts("a+++b") == ["a", "++", "+", "b"]
    assert texts("x<<=1, y>>=2, p->q, ...") == [
        *("x", "<<=", "1", ",", "y", ">>=", "2", ",", "p", "->", "q", ","),
        "...",
    ]
    assert texts("[[gnu::hot]]") == ["[", "[", "gnu", "::", "hot", "]", "]"]


def test_digraphs_are_punctuators_and_spelled_canonically():
    toks = X.lex("<% %> <: :> a %:%: b")
    assert [t.text for t in toks] == ["<%", "%>", "<:", ":>", "a", "%:%:", "b"]
    assert [t.canonical for t in toks] == ["{", "}", "[", "]", "a", "##", "b"]
    # `%:` is the digraph for `#`, so it opens a directive at a line start.
    d = X.lex("%:define X 1\n")[0]
    assert d.kind == "directive" and X.directive_parts(d) == ("define", "X 1")


@pytest.mark.parametrize(
    "lit",
    ['"a"', 'u8"a"', 'u"a"', 'U"a"', 'L"a"', "'a'", "u8'a'", "L'a'", "u'a'"],
)
def test_every_string_prefix_is_one_literal(lit):
    (t,) = X.lex(lit)
    assert t.text == lit and t.kind in ("string", "char")


def test_escaped_quotes_and_backslashes_stay_inside_their_literal():
    assert texts(r"""'\'' "\"" "\\" '\\'""") == [
        r"'\''", r'"\""', r'"\\"', r"'\\'",
    ]  # fmt: skip
    assert not X.lex(r'"\\"').cannot_tell


@pytest.mark.parametrize(
    "num",
    ["1e+5", "0x1p-3", "1'000", "1'000'000", ".5", "1.5f", "0b1010", "0XFFul"],
)
def test_a_pp_number_is_one_token(num):
    (t,) = X.lex(num)
    assert (t.kind, t.text) == ("number", num)


def test_a_digit_separator_is_not_a_character_literal():
    assert texts("x = 1'000 + 'a';") == ["x", "=", "1'000", "+", "'a'", ";"]


def test_non_ascii_and_ucn_identifiers():
    (t,) = X.lex("café")
    assert (t.kind, t.text) == ("ident", "café")
    (t,) = X.lex(r"aéb")
    assert (t.kind, t.text) == ("ident", r"aéb")


# -- splices, line endings, offsets ---------------------------------------------


def test_a_splice_inside_an_identifier_keeps_its_exact_spelling():
    src = "p_o_\\\ndestroy(x)"
    t = X.lex(src)[0]
    assert (t.kind, t.text, t.logical) == (
        "ident",
        "p_o_\\\ndestroy",
        "p_o_destroy",
    )
    assert (t.start, t.end) == (0, len("p_o_\\\ndestroy"))
    assert src[t.start : t.end] == t.text


def test_a_splice_may_hide_a_comment_delimiter():
    src = "/\\\n* x *\\\n/ int y;"
    toks = X.lex(src)
    assert [t.kind for t in toks] == ["comment", "ident", "ident", "punct"]
    assert toks[0].text == "/\\\n* x *\\\n/"


def test_backslash_spaces_newline_is_a_splice_as_gcc_reads_it():
    (t,) = X.lex("ab\\  \ncd")
    assert (t.kind, t.logical) == ("ident", "abcd")


def test_a_line_comment_ending_in_a_backslash_swallows_the_next_line():
    toks = X.lex("// one \\\n two\nint x;")
    assert [t.kind for t in toks] == ["comment", "ident", "ident", "punct"]
    assert toks[0].text == "// one \\\n two"


def test_crlf_and_a_missing_final_newline_and_form_feeds():
    src = "int a;\r\nint b;\f\r\nint c;"
    toks = X.lex(src)
    assert X.reassembles(toks) and not toks.cannot_tell
    assert [(t.text, t.line) for t in toks if t.kind == "ident"] == [
        ("int", 1), ("a", 1), ("int", 2), ("b", 2), ("int", 3), ("c", 3),
    ]  # fmt: skip
    assert [t.start for t in toks][:2] == [0, 4]


def test_lines_count_a_lone_carriage_return_too():
    assert [t.line for t in X.lex("a\rb\nc\r\nd")] == [1, 2, 3, 4]


# -- directives ------------------------------------------------------------------


def test_a_directive_is_one_token_to_the_end_of_its_logical_line():
    src = "#define F(a) \\\n   ((a) + 1)\nint x;"
    toks = X.lex(src)
    assert toks[0].kind == "directive"
    assert toks[0].text == "#define F(a) \\\n   ((a) + 1)"
    assert [t.text for t in toks[1:]] == ["int", "x", ";"]


def test_a_block_comment_extends_the_directive_that_holds_it():
    src = "#define X /* spans\nlines */ 1\nint y;"
    toks = X.lex(src)
    assert toks[0].text == "#define X /* spans\nlines */ 1"
    assert X.directive_parts(toks[0]) == ("define", "X 1")
    assert [t.text for t in toks[1:]] == ["int", "y", ";"]


def test_a_directive_may_follow_a_comment_on_its_line():
    toks = X.lex("/* c */ # define A 1\nint z;")
    assert [t.kind for t in toks][:2] == ["comment", "directive"]


@pytest.mark.parametrize(
    "line",
    [
        "#error can't go on",
        "#warning don't",
        "#include <a'b.h>",
        "#pragma x'y",
    ],
)
def test_an_unmatched_quote_in_a_directive_is_not_a_literal(line):
    toks = X.lex(line + "\nint x;")
    assert [t.kind for t in toks] == ["directive", "ident", "ident", "punct"]
    assert not toks.cannot_tell


def test_directive_names_read_through_spacing_and_comments():
    for src, name in (
        ("#  ifdef X", "ifdef"),
        ("# /* c */ if X", "if"),
        ("#\telif Y", "elif"),
        ("%: endif", "endif"),
        ("#elifdef Z", "elifdef"),
        ("#", ""),
    ):
        assert X.directive_parts(X.lex(src)[0])[0] == name, src


def test_define_of_reads_object_and_function_like_macros():
    assert X.define_of(X.lex("#define N 3")[0])[:2] == ("N", None)
    name, params, repl = X.define_of(X.lex("#define F(a, b) a+b")[0])
    assert (name, params, [t.text for t in repl]) == (
        "F", ("a", "b"), ["a", "+", "b"],
    )  # fmt: skip
    assert X.define_of(X.lex("#define G() 0")[0])[1] == ()


# -- skipped groups ---------------------------------------------------------------


def test_the_reviewers_if_0_text_with_an_apostrophe_is_read_exactly():
    src = "{\n#if 0\n we don't free here\n#endif\n}\n"
    toks = X.lex(src)
    assert not toks.cannot_tell
    assert X.reassembles(toks)
    assert [t.text for t in X.lex(src, include_dead=False)] == [
        "{", "#if 0", "#endif", "}",
    ]  # fmt: skip


def test_liveness_of_constant_chains_nested_and_elif_and_else():
    chain = "#if 0\nA\n#elif 1\nB\n#else\nC\n#endif\nD\n"
    assert lives(chain) == [
        ("A", False),
        ("B", True),
        ("C", False),
        ("D", True),
    ]
    assert lives("#if 1\nA\n#else\nB\n#endif\n") == [("A", True), ("B", False)]
    assert lives("#if 0\n#if 1\nX\n#endif\n#endif\nY") == [
        ("X", False), ("Y", True),
    ]  # fmt: skip
    # Anything not a constant depends on the configuration.
    assert lives("#ifdef Z\nA\n#else\nB\n#endif\n") == [
        ("A", None),
        ("B", None),
    ]
    assert lives("#if Q\n#if 0\nX\n#endif\nY\n#endif\n") == [
        ("X", False), ("Y", None),
    ]  # fmt: skip
    # A branch after an unknown one is unknown, unless its own condition is 0.
    assert lives("#if Q\nA\n#elif 1\nB\n#elif 0\nC\n#else\nD\n#endif") == [
        ("A", None), ("B", None), ("C", False), ("D", None),
    ]  # fmt: skip
    # After a constant-true branch every later one is dead.
    assert lives("#if 1\nA\n#elif Q\nB\n#else\nC\n#endif") == [
        ("A", True), ("B", False), ("C", False),
    ]  # fmt: skip


def test_constants_are_read_through_parens_comments_and_suffixes():
    for cond, live in (("0", False), ("(0)", False), ("1 /* x */", True),
                       ("((1))", True), ("0L", False), ("1U", True),
                       ("defined(A)", None), ("A", None), ("0 + 1", None)):  # fmt: skip
        assert lives(f"#if {cond}\nA\n#endif")[0][1] is live, cond


def test_a_directive_is_as_live_as_the_text_around_it():
    toks = X.lex("#if 0\n#if 1\n#else\n#endif\n#endif\n#if 1\n#endif\n")
    assert [(t.kind, t.live) for t in toks] == [
        ("directive", True),  # the #if 0
        ("directive", False),  # inside it
        ("directive", False),
        ("directive", False),
        ("directive", True),  # its #endif
        ("directive", True),
        ("directive", True),
    ]


def test_groups_are_the_conditional_tree_by_token_index():
    lx = X.lex("#if A\nx\n#elif B\ny\n#else\nz\n#endif\n#ifdef Q\n#endif\n")
    assert X.groups(lx) == (
        X.Group(open=0, branches=(2, 4), close=6, kind="if"),
        X.Group(open=7, branches=(), close=8, kind="ifdef"),
    )
    assert X.groups(X.lex("#if A\n"))[0].close is None


# -- what it cannot tell ----------------------------------------------------------


@pytest.mark.parametrize(
    "src, why",
    [
        ('int s = "abc;\nint t;', "unterminated string literal"),
        ("char c = 'a;\n", "unterminated character literal"),
        ("int x; /* never ends", "unterminated comment"),
        ("#define A /* never ends", "unterminated comment"),
        ('const char *s = R"x(raw)x";', "raw string literal"),
        ("int a \\ b;", "stray backslash"),
        ("a ??= b", "trigraph that could change the code"),
        ("// note ??/\nint x;", "trigraph that could change the code"),
        ("#if A\nint x;\n", "an unterminated conditional directive"),
        ("#endif\n", "#endif with no #if"),
        (
            "#if A\n don't\n#endif\n",
            "an unmatched quote in a conditional group",
        ),
        ("#if 1\f\nint x;\n#endif\n", "form feed in a directive"),
        ("int x; // \udc80\n", "invalid UTF-8"),
    ],
)
def test_what_the_lexer_cannot_tell_and_says_so(src, why):
    lx = X.lex(src)
    assert why in [sp.reason for sp in lx.cannot_tell], lx.cannot_tell
    assert X.reassembles(lx)
    with pytest.raises(X.Unreadable) as e:
        X.lex_strict(src)
    assert e.value.line >= 1 and e.value.reason


def test_a_trigraph_inside_a_string_or_comment_is_only_text():
    for src in ('s = "??=";', "/* ??( */", "// ??! \n"):
        assert not X.lex(src).cannot_tell, src


def test_an_unmatched_quote_in_a_dead_group_is_silent():
    assert not X.lex("#if 0\n it's, \"half\n#endif\n").cannot_tell


def test_offsets_are_character_positions_in_the_original_text():
    src = "int é = 1; /* éé */ int z;"
    for t in X.lex(src):
        assert src[t.start : t.end] == t.text


# -- digests and values -----------------------------------------------------------


def test_a_digest_keeps_every_spelling_and_a_value_compare_does_not():
    ab, a_b = X.lex('f("ab");'), X.lex('f("a" "b");')
    assert X.spelled(ab) != X.spelled(a_b)
    assert X.concat_values([t for t in a_b if t.kind == "string"]) == b"ab"
    assert X.string_value(ab[2]) == b"ab"
    # `\x` takes every hex digit that follows, so these two differ.
    two = [t for t in X.lex(r'"\x1" "2"') if t.kind == "string"]
    assert X.concat_values(two) == b"\x01" + b"2"
    assert X.string_value(X.lex(r'"\x12"')[0]) == b"\x12"
    assert X.concat_values(two) != X.string_value(X.lex(r'"\x12"')[0])
    # Layout is the one thing a digest ignores; a comment is its text.
    assert X.spelled(X.lex("f( a ,b );")) == X.spelled(X.lex("f(a,\n b)  ;"))
    assert X.spelled(X.lex("f(a); /* x */")) != X.spelled(
        X.lex("f(a); /*  x */")
    )
    assert X.spelled(X.lex("a++b")) != X.spelled(X.lex("a+ +b"))


@pytest.mark.parametrize(
    "lit, value",
    [
        (r'"\n\t\\\""', b'\n\t\\"'),
        (r'"\101\60"', b"A0"),
        (r'"é"', "é".encode()),
        (r"'\0'", b"\x00"),
        # `\x` takes EVERY hex digit that follows, and keeps the low byte.
        (r'"\x123"', b"\x23"),
        (r'"\x1g"', b"\x01g"),
        ('"café"', "café".encode()),
    ],
)
def test_string_values_decode_as_c_does(lit, value):
    assert X.string_value(X.lex(lit)[0]) == value


def test_values_that_cannot_be_decoded_answer_none():
    for lit in ('L"x"', 'u"x"', r'"\q"', r'"\x"', r'"\u12"'):
        assert X.string_value(X.lex(lit)[0]) is None, lit


# -- reassembly -------------------------------------------------------------------


def _corpus() -> "list[Path]":
    files = sorted(
        p for ext in ("*.c", "*.h") for p in (SRC / "templates").rglob(ext)
    ) + sorted(
        p for ext in ("*.c", "*.h") for p in (SRC / "examples").rglob(ext)
    )
    assert len(files) > 20, "the corpus is empty"
    return files


@pytest.mark.parametrize(
    "path", _corpus(), ids=lambda p: p.relative_to(SRC).as_posix()
)
def test_every_c_file_jm_ships_reassembles(path):
    text = path.read_text(encoding="utf-8")
    lx = X.lex(text)
    assert X.reassembles(lx), path
    for t in lx:
        assert text[t.start : t.end] == t.text


def test_every_prefix_of_hard_text_reassembles():
    hard = (
        '#if 0\n we don\'t \\\n  x\n#endif\n#define S "a\\\nb" /* c\n d */ 1\n'
        "int f(void)\r\n{\r\n  /\\\n* x *\\\n/ return 1'000 + 0x1p-3; // y \\\n z\n}"
        "\n%:define Z <: :> '\\'' L\"w\" u8'c'\n#error can't\n"
    )
    for cut in range(len(hard) + 1):
        lx = X.lex(hard[:cut])
        assert X.reassembles(lx), (cut, hard[:cut][-30:])


# -- the compiler's own preprocessor ------------------------------------------------

_SNIPPETS = [
    "int a = 1; /* c */ int b = 2; // d\n",
    "#if 0\nint no;\n#else\nint yes;\n#endif\n",
    "#if 1\nint one;\n#elif 1\nint two;\n#else\nint three;\n#endif\n",
    "#if 0\n#if 1\nint x;\n#endif\n#elif 0\nint y;\n#else\nint z;\n#endif\n",
    "#if 0\n it's \"half\n#endif\nint after;\n",
    "int p_o_\\\ndestroy(int x /* a\nb */ ) { return x ? 1'000 : 0x1p-3 > 1; }\n",
    'const char *s = "a" "b\\"c" /* ; */ ;\nchar c = \'\\\'\';\n',
    "int v = (1\n#if 0\n+ 2\n#endif\n);\n",
    "#define KEEP_ME_OUT 1\nint k;\n",
    "int a = b++ + ++c; int d = e+ +f;\n",
    "// line \\\ncontinued\nint g;\n",
    "int h = 1; /* \\\n */ int i;\n",
]


def _live_tokens(lx) -> "list[tuple[str, str]]":
    return [
        (t.kind, t.logical)
        for t in lx
        if t.kind not in ("comment", "directive") and t.live is not False
    ]


@pytest.mark.skipif(default_cc() is None, reason="no C compiler")
@pytest.mark.parametrize("src", _SNIPPETS)
def test_the_live_tokens_are_what_the_compilers_preprocessor_keeps(src):
    # `#define` of an unused name leaves no token, so it is dropped on both
    # sides by the comparison above; everything else is compared as lexed.
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "snippet.c"
        f.write_text(src, encoding="utf-8")
        out = preprocess(f)
    assert _live_tokens(X.lex(src)) == _live_tokens(X.lex(out)), (src, out)
