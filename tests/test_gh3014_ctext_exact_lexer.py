"""`_ctext`: the one exact lexer for C text (gh-3014, gh-3004).

The compilers are the oracle (`_coracle`): a test that lexed both sides
with `_ctext` would pass a mistake both share. Four gates:

- **Token starts.** Outside the regions the lexer says it cannot tell,
  every token starts where clang's raw lexer starts one, under each of
  c99, gnu99, gnu11 and gnu17 -- on every C file jm ships, every hand case
  below and a fixed-seed fuzzed corpus.
- **Liveness.** A ``#pragma`` sentinel before each line survives
  ``cc -E -std=<std>`` exactly where the lexer calls the line live, and is
  dropped exactly where it calls it dead, under each standard, with clang
  and (where it is real) gcc.
- **Invariants**, on fixed-seed mutations of hard text: the pieces
  reassemble, offsets and lines are right, a region that cannot be told is
  sorted, disjoint, never empty, and covers every token it touches.
- **Hand cases**, one per finding of the review, each expected result
  written down first.

A missing compiler FAILS the gate; it does not skip it.
"""

from __future__ import annotations

import hashlib
import random
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import _coracle as O
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from just_makeit import _ctext as X  # noqa: E402

ROOT = Path(__file__).parent.parent
SRC = ROOT / "src" / "just_makeit"

#: The fuzz seeds and sizes, stated so a failure reproduces.
FUZZ_SEED = 3014
FUZZ_CASES = 3000
ORACLE_FUZZ_CASES = 400


def why(src: str) -> str:
    return " | ".join(sp.reason for sp in X.lex(src).cannot_tell)


def covered(src: str, needle: str) -> bool:
    """Whether every character of *needle* in *src* cannot be told."""
    lx = X.lex(src)
    a = src.index(needle)
    return all(
        lx.overlaps_cannot_tell(k, k) for k in range(a, a + len(needle))
    )


# -- hand cases, one per finding ------------------------------------------------

#: Every hand case also goes through the compiler gates below.
HAND: "list[str]" = []


def hand(src: str) -> str:
    HAND.append(src)
    return src


B2 = hand(
    "#if 0\nwe don't use /* here\n#endif\n"
    "int live_f(void) { return 1; }\nint g(void) { return 2; }\n"
)


def test_b2_a_quote_in_a_skipped_group_ends_at_its_line_as_gcc_reads_it():
    lx = X.lex(B2)
    assert [t.text for t in lx if t.kind == "char"] == ["'t use /* here"]
    names = {t.text: t.live for t in lx if t.kind == "ident"}
    assert names["live_f"] is True and names["g"] is True
    assert lx.cannot_tell == ()


@pytest.mark.parametrize(
    "src",
    [
        hand("int x = \u00b2;\n"),
        hand("#if 0\n\u2460\n#endif\nint y;\n"),
        hand("int \u00e9\u00b2 = 1;\n"),
    ],
)
def test_b1_any_character_reads_without_raising(src):
    lx = X.lex(src)
    assert X.reassembles(lx)
    odd = next(c for c in src if c in "\u00b2\u2460")
    assert covered(src, odd), lx.cannot_tell


def test_b1_identifier_characters_every_standard_reads_alike():
    assert covered(hand("int \\u0041b = 1;\n"), "\\u0041b")
    assert X.lex(hand("int caf\\u00e9 = 1;\n")).cannot_tell == ()
    assert why("int a\udcff;") == "invalid UTF-8"
    assert X.lex("int caf\u00e9;").cannot_tell == ()


def test_b1_only_ascii_digits_start_a_number():
    # U+0661 ARABIC-INDIC DIGIT ONE is a digit to str.isdigit, not to C
    lx = X.lex(hand("int a = \u0661;\n"))
    assert [t.kind for t in lx][3] == "ident"


def test_b3_a_bom_at_the_start_is_a_gap_and_a_nul_cannot_be_told():
    bom = hand("\ufeff#if 0\nint dead;\n#endif\nint live;\n")
    lx = X.lex(bom)
    assert lx[0].kind == "directive" and lx[0].start == 1
    assert [t.live for t in lx if t.text == "dead"] == [False]
    assert lx.cannot_tell == () and X.reassembles(lx)
    nul = hand("\x00#if 0\nint dead;\n#endif\nint live;\n")
    assert covered(nul, "#if 0")
    assert covered(hand("int a = 1; \\\x00\nint b;\n"), "int b")


@pytest.mark.parametrize("blank", [" ", "\t", "\f", "\v", " \f\v\t"])
def test_b4_a_splice_takes_the_blanks_gcc_takes(blank):
    src = hand(f"int ab\\{blank}\ncd = 1;\n")
    lx = X.lex(src)
    assert [t.logical for t in lx][:2] == ["int", "abcd"]
    assert lx.cannot_tell == ()


@pytest.mark.parametrize("src", ["'a\\", '"x\\', "'\\", "x = 'a\\"])
def test_b5_an_escape_never_runs_past_the_text(src):
    lx = X.lex(src)
    assert all(t.end <= len(src) for t in lx)
    assert lx[-1].end == len(src) and X.reassembles(lx)
    assert "unterminated" in why(src)


def test_b5_reassembles_refuses_a_token_past_the_text():
    tok = X.lex("ab").all[0]
    assert X.reassembles(X.Lexed([tok], "ab", (), ()))
    for bad in (
        tok._replace(end=3),
        tok._replace(text="b", start=1),
        tok._replace(line=2),
        tok._replace(index=1),
        tok._replace(text="xy"),
    ):
        assert not X.reassembles(X.Lexed([bad], "ab", (), ())), bad
    d = X.lex("#define A 1").all[0]
    cut = d._replace(parts=d.parts[:-1])
    assert not X.reassembles(X.Lexed([cut], "#define A 1", (), ()))
    odd = d.parts[1]._replace(text="xxxxxx")
    wrong = d._replace(parts=(d.parts[0], odd, *d.parts[2:]))
    assert not X.reassembles(X.Lexed([wrong], "#define A 1", (), ()))


@pytest.mark.parametrize(
    "src, needle",
    [
        (hand('const char *r = R"x(a)" ")x";\nint w;\n'), 'R"x(a)" ")x"'),
        (hand("int b = u'a';\n"), "u'a'"),
        (hand('const char *c = u8"x";\n'), 'u8"x"'),
        (hand("??=if 0\nint t;\n#endif\n"), "int t;"),
        (hand("int q = 1 ??/\n+ 2;\n"), "??/"),
        (hand("#if 0\n#elifdef X\nint e;\n#endif\n"), "int e"),
        (hand("#if 1\n#else\nint a;\n#else\nint b;\n#endif\n"), "int b"),
        (hand("#if 1\nint a;\n#else\n#elif 1\nint b;\n#endif\n"), "int b"),
        (hand("int x;\n#if A\nint y;\n"), "int y;"),
        (hand("int x;\n#endif\nint y;\n"), "int x;"),
        (hand("int c = 1; /* never\nends"), "ends"),
        (hand('f(R"x(never ends);\nint y;\n'), "int y;"),
        (hand('f(R"(a)\\\n", 1);\nint y;\n'), "int y;"),
        (hand("int a = 1 \\ 2;\n"), "\\"),
    ],
)
def test_b6_what_cannot_be_told_covers_the_whole_region(src, needle):
    assert covered(src, needle), X.lex(src).cannot_tell
    for sp in X.lex(src).cannot_tell:
        assert sp.start < sp.end and sp.reason


def test_b6_a_raw_string_runs_to_its_end_in_the_gnu_modes():
    src = 'f(R"x(a)" ")x", 1);'
    lx = X.lex(src)
    assert lx[2].text == 'R"x(a)" ")x"'
    assert lx.cannot_tell[0][:2] == (2, 14)


@pytest.mark.parametrize("src", [hand("int n = 1'000;\n"), "f(1'a'b);"])
def test_b7_a_digit_separator_is_c23_and_never_read_silently(src):
    lx = X.lex(src)
    num = next(t for t in lx if t.kind == "number")
    assert num.text == "1"
    assert "C23 digit separator" in why(src)


def test_b8_the_digest_is_the_exact_text():
    # one space or two inside a literal: the old token digest read both
    # alike; past the C23 separator (which cannot be told) they differ
    one = "FIRST(1'a' 'p q' '2'x)"
    two = "FIRST(1'a' 'p  q' '2'x)"
    assert X.digest(X.lex(one), 0, len(one)) is None
    d1 = X.digest(X.lex(one), 11, len(one))
    assert d1 is not None and d1 != X.digest(X.lex(two), 11, len(two))
    a, b = "f(a+ +b);", "f(a++b);"
    assert X.digest(X.lex(a), 0, 9) != X.digest(X.lex(b), 0, 8)
    lf, crlf, cr = "x;\ny;", "x;\r\ny;", "x;\ry;"
    want = hashlib.sha256(b"x;\ny;").hexdigest()
    assert X.digest(X.lex(lf), 0, 5) == want
    assert X.digest(X.lex(crlf), 0, 6) == want
    assert X.digest(X.lex(cr), 0, 5) != want
    assert X.digest(X.lex('f() { "x; }'), 0, 11) is None


def test_b9_define_of_keeps_exact_tokens_and_offsets():
    src = hand('int k;\n#define S(x, ...) #x "a  b" caf\u00e9 /* c */\n')
    tok = X.lex(src)[3]
    d = X.define_of(tok)
    assert d.name.text == "S" and src[d.name.start : d.name.end] == "S"
    assert [p.text for p in d.params] == ["x", "..."]
    assert [t.text for t in d.replacement] == [
        "#", "x", '"a  b"', "caf\u00e9", "/* c */",
    ]  # fmt: skip
    assert d.replacement[0].kind == "punct"
    for t in d.replacement:
        assert src[t.start : t.end] == t.text
    assert X.define_of(X.lex("#define F (a)")[0]).params is None
    assert X.define_of(X.lex("#define F/**/(a)")[0]).params is None
    assert X.define_of(X.lex("#define F\\\n(a) a")[0]).params is not None
    assert X.define_of(X.lex("#define F() 1")[0]).params == ()
    assert X.define_of(X.lex("#define /* c */ G 2")[0]).name.text == "G"
    with pytest.raises(X.Unreadable):
        X.define_of(X.lex("#define F(a,) 1")[0])
    with pytest.raises(X.Unreadable):
        X.define_of(X.lex("#undef F")[0])


def test_b9_directive_parts_keeps_spelling_comments_and_offsets():
    src = "#  /* a */ if /* c */ FOO \\\n  && BAR\n"
    d = X.directive_parts(X.lex(src)[0])
    assert d.hash.text == "#" and d.name.text == "if"
    assert [t.text for t in d.rest] == [
        "/* a */", "/* c */", "FOO", "&&", "BAR",
    ]  # fmt: skip
    for t in (d.hash, d.name, *d.rest):
        assert src[t.start : t.end] == t.text
    assert X.directive_parts(X.lex('# 1 "f.c"')[0]).name is None
    assert X.directive_parts(X.lex("#\n")[0]).name is None
    cafe = X.directive_parts(X.lex("%:caf\u00e9\n")[0])
    assert cafe.name.text == "caf\u00e9"


def test_b10_a_lexed_cannot_be_changed():
    src = 'int a; int s = "x;\n'
    lx = X.lex(src)
    spans = lx.cannot_tell
    assert spans
    with pytest.raises(AttributeError):
        lx.cannot_tell = ()
    with pytest.raises(AttributeError):
        lx.text = "y"
    with pytest.raises(AttributeError):
        lx._bad = ()
    with pytest.raises(TypeError):
        lx[0] = lx[1]  # type: ignore[index]
    with pytest.raises(AttributeError):
        lx[0].start = 3  # type: ignore[misc]
    assert X.lex(src).cannot_tell == spans
    sl = lx[3:]
    assert isinstance(sl, X.Lexed) and sl.cannot_tell == spans
    assert [t.index for t in sl] == list(range(3, len(lx)))
    with pytest.raises(AttributeError):
        sl.cannot_tell = ()


def test_include_dead_false_keeps_the_index():
    src = "a\n#if 0\nb\n#endif\nc\n"
    live = X.lex(src, include_dead=False)
    assert [(t.text, t.index) for t in live if t.kind == "ident"] == [
        ("a", 0), ("c", 4),
    ]  # fmt: skip
    assert X.lex(src).all[live[-1].index] == live[-1]


def test_the_cache_is_bounded_in_bytes_and_define_of_does_not_lex(
    monkeypatch,
):
    assert X._CACHE.maxsize == X._CACHE_BYTES
    assert X._CACHE.weigh("\u00e9" * 10) == 20
    # the same weighing over a small budget, so the test lexes little
    cache = type(X._CACHE)(1000, weigh=X._CACHE.weigh)
    monkeypatch.setattr(X, "_CACHE", cache)
    X.lex("int cached_text;")
    assert "int cached_text;" in cache
    big = "x " * 501
    X.lex(big)
    assert big not in cache and cache.total <= cache.maxsize
    third = "y " * 170
    for k in range(3):
        X.lex(f"{k}" + third)
    assert "0" + third not in cache and "2" + third in cache
    assert cache.total <= cache.maxsize
    tok = X.lex("#define A(b) b\n")[0]
    monkeypatch.setattr(X, "_lex", None)
    monkeypatch.setattr(X, "_lex_uncached", None)
    assert X.define_of(tok).name.text == "A"


# -- the other rules ---------------------------------------------------------


@pytest.mark.parametrize(
    "src",
    [
        hand("#error can't go on\nint x;\n"),
        hand("#if 0\n#error it's /* not a comment\n#endif\nint x;\n"),
        hand("#define Q 'a\nint x;\n"),
    ],
)
def test_one_scanner_reads_quotes_in_directives_and_skipped_groups(src):
    lx = X.lex(src)
    assert [t.text for t in lx][-3:] == ["int", "x", ";"]
    assert lx.cannot_tell == ()


def test_an_include_name_is_one_token_only_where_gcc_includes():
    live = X.lex(hand("#include <a'b/*c.h>\nint x;\n"))
    assert [p.kind for p in live[0].parts][-1] == "header"
    assert live.cannot_tell == ()
    dead = X.lex(hand("#if 0\n#include <a'b.h>\n#endif\nint x;\n"))
    assert "header" not in [p.kind for p in dead[1].parts]
    maybe = hand("#if A\n#include <a/*b.h>\n#endif\nint x;\n")
    assert covered(maybe, "<a/*b.h>")
    assert X.lex('#if A\n#include "a/*b.h"\n#endif\n').cannot_tell == ()


def test_double_hash_at_a_line_start_is_no_directive():
    for src in ("## x\n", "%:%: x\n"):
        assert X.lex(hand(src))[0].kind == "punct"
    assert X.lex("%: define X 1\n")[0].kind == "directive"


def test_a_comment_inside_the_directive_name_is_read():
    lx = X.lex(hand("#/**/if 0\nint x;\n#endif\n"))
    assert [t.live for t in lx if t.text == "x"] == [False]


def test_groups_give_values_liveness_conditions_and_parents():
    src = hand(
        "#if Q\nint a;\n#elif 1\nint b;\n#else\nint c;\n"
        "#if (0)\nint d;\n#endif\n#endif\n"
    )
    lx = X.lex(src)
    outer, inner = lx.groups
    assert [(b.name, b.value, b.live) for b in outer.branches] == [
        ("if", None, None), ("elif", True, None), ("else", True, False),
    ]  # fmt: skip
    assert [t.text for t in outer.branches[0].cond] == ["Q"]
    assert (inner.parent, inner.parent_branch) == (0, 2)
    assert inner.branches[0].value is False
    assert inner.branches[0].live is False
    assert [t.live for t in lx if t.text in "abc"] == [None, None, False]
    assert lx.all[outer.close].text == "#endif"


@pytest.mark.parametrize(
    "cond, value",
    [
        ("0", False), ("1", True), ("0x0", False), ("010", True),
        ("2u", True), ("(((0)))", False), ("0b1", None), ("08", None),
        ("1 + 0", None), ("(0) + (1)", None), ("1lL", None),
        ("defined X", None), ("", None),
    ],
)  # fmt: skip
def test_a_constant_condition(cond, value):
    (g,) = X.lex(hand(f"#if {cond}\nint z;\n#endif\n")).groups
    assert g.branches[0].value is value


def test_colons_and_dollar_numbers_gcc_and_clang_read_apart():
    assert covered(hand("int a = b ? c ::d;\n"), "::")
    assert covered(hand("int a = 1$x;\n"), "1$x")


def test_crlf_lone_cr_and_lines():
    src = hand("int a;\r\nint b;\rint c;\n")
    assert [t.line for t in X.lex(src) if t.kind == "ident"] == [
        1, 1, 2, 2, 3, 3,
    ]  # fmt: skip


def test_string_values_where_every_standard_agrees():
    def v(lit):
        return X.string_value(X.lex(lit)[0])

    assert v('"a\\n\\x41\\101"') == b"a\nAA"
    assert v('"\\u00e9"') == "\u00e9".encode()
    assert v("'x'") == b"x"
    for lit in (
        'L"x"', 'u8"x"', 'u"x"', "'ab'", "''", '"\\777"', '"\\x100"',
        '"\\u0041"', '"\\ud800"', '"??="', '"\\e"', '"\\q"', 'R"(x)"',
        "'\u00e9'", '"a',
    ):  # fmt: skip
        assert v(lit) is None, lit
    assert X.concat_values([]) is None
    assert X.concat_values(X.lex('"a" /* c */ "b"')) == b"ab"
    assert X.concat_values(X.lex('"a" L"b"')) is None


def test_token_at_and_overlaps_cannot_tell():
    lx = X.lex('ab  "x;\n')
    assert lx.token_at(0).text == "ab" and lx.token_at(2) is None
    assert lx.token_at(4).kind == "string"
    assert not lx.overlaps_cannot_tell(0, 2)
    assert lx.overlaps_cannot_tell(4, 4) and lx.overlaps_cannot_tell(0, 5)
    assert not lx.overlaps_cannot_tell(7, 7)


@pytest.mark.parametrize(
    "src",
    [
        "'" * 32000, '"' * 32000, "/*" * 16000, "1" + "e+" * 16000,
        "#define X " + "a " * 16000, "a" * 32000, "\\" * 32000,
        "#" * 32000, "\\\n" * 16000, "??/\n" * 8000, "u'" * 16000,
        "#if 0\n" * 5000, 'R"(' * 10000, "#endif\n" * 5000,
    ],
    ids=lambda s: repr(s[:6]),
)  # fmt: skip
def test_scanning_is_linear(src):
    t = time.perf_counter()
    lx = X._lex_uncached(src)
    assert time.perf_counter() - t < 3.0, "32 KB took over 3 s"
    assert X.reassembles(lx)


# -- the fuzzed corpus and its invariants ------------------------------------

_FRAGMENTS = [
    "'", '"', "/*", "*/", "//", "\\\n", "\\ \n", "\\\f\n", "\n", "\r\n",
    "\r", "#if 0\n", "#if 1\n", "#if X\n", "#else\n", "#elif 1\n",
    "#elifdef X\n", "#endif\n", "??/", "??=", "??(", "\x00", "\ufeff",
    'R"(', ')"', 'u8"', "u'", "L'", "\u00b2", "\u00e9", "\\u00e9", "1'0",
    "%:", "%:%:", "<%", "##", "::", "$", "#define F(a) #a\n",
    "#include <a'b>\n", "\t", "\f", "\v", "{", "}", "@", "\udcff",
]  # fmt: skip

_SEEDS = [
    B2,
    "int f(int a)\n{\n  return a ? 1 : 2; // c\n}\n",
    "#define S(x) #x\n#if 0\nit's\n#elif X\n\"a\n#else\nint y;\n#endif\n",
    "/* c */ #include <x.h>\nchar c = '\\'';\nconst char *s = \"\\\\\";\n",
    "int p_o_\\\ndestroy(void) { return 0x1p-3 > .5e+1; }\n",
    "#if 1\n#if 0\nno\n#else\nyes\n#endif\n#endif\n%:define Z <: :>\n",
]


def _fuzz(seed: int, count: int) -> "list[str]":
    rng = random.Random(seed)
    out = []
    for _ in range(count):
        s = rng.choice(_SEEDS)
        for _ in range(rng.randint(1, 4)):
            k = rng.randint(0, len(s))
            op = rng.random()
            if op < 0.6:
                s = s[:k] + rng.choice(_FRAGMENTS) + s[k:]
            elif op < 0.8:
                s = s[:k] + s[k + rng.randint(1, 8) :]
            else:
                j = rng.randint(0, len(s))
                s = s[:k] + s[min(k, j) : max(k, j)][:20] + s[k:]
        out.append(s)
    return out


def check_invariants(src: str) -> None:
    """Every invariant the review named, on one text."""
    lx = X._lex_uncached(src)
    assert X.reassembles(lx), "the pieces are not the text"
    n = len(src)
    prev_end = 0
    for k, t in enumerate(lx.all):
        assert t.index == k and src[t.start : t.end] == t.text
        assert t.start >= prev_end and t.end > t.start, "overlap or empty"
        assert t.line == 1 + len(re.findall(r"\r\n|\r|\n", src[: t.start]))
        assert t.live in (True, False, None)
        assert lx.token_at(t.start) == t and lx.token_at(t.end - 1) == t
        if t.kind in ("string", "char") and not t.text.startswith(
            ("R", "LR", "uR", "UR", "u8R")
        ):
            assert not re.search(r"[\r\n]", t.logical), (
                "a literal crossed a line"
            )
        prev_end = t.end
    last = -1
    for sp in lx.cannot_tell:
        assert 0 <= sp.start < sp.end <= n and sp.reason, sp
        assert sp.start > last, "not sorted and disjoint"
        last = sp.end
    for t in lx.all:
        for sp in lx.cannot_tell:
            if sp.start < t.end and t.start < sp.end:
                assert sp.start <= t.start and t.end <= sp.end, (t, sp)
    for gi, g in enumerate(lx.groups):
        assert all(lx.all[b.directive].kind == "directive" for b in g.branches)
        assert g.close is None or lx.all[g.close].kind == "directive"
        assert g.parent is None or g.parent < gi
    live = X.lex(src, include_dead=False)
    assert all(lx.all[t.index] == t for t in live)


def test_fuzzed_text_keeps_every_invariant():
    cases = _fuzz(FUZZ_SEED, FUZZ_CASES)
    t = time.perf_counter()
    for k, src in enumerate(cases):
        try:
            check_invariants(src)
        except AssertionError as e:
            raise AssertionError(f"seed {FUZZ_SEED} case {k}: {src!r}") from e
    assert time.perf_counter() - t < 60


# -- the compilers as the oracle ---------------------------------------------


def _shipped() -> "list[str]":
    files = sorted(
        p for ext in ("*.c", "*.h") for p in SRC.rglob(ext) if p.is_file()
    )
    assert len(files) > 20, "the corpus is empty"
    return [p.read_text(encoding="utf-8") for p in files]


def _oracle_corpus() -> "list[str]":
    return _shipped() + HAND + _SEEDS + _fuzz(FUZZ_SEED + 1, ORACLE_FUZZ_CASES)


def _outside(lx, starts) -> "set[int]":
    """*starts* outside what cannot be told and inside no ``<...>`` name.

    The raw lexer does not know an include name: it reads ``<a/*b.h>`` as
    ``<``, ``a`` and a comment that may run on, so after a name holding a
    comment or a quote the rest of the text is not compared.
    """
    names = [
        (
            p.start,
            p.end if not re.search(r"/[*/]|['\"]", p.text) else len(lx.text),
        )
        for t in lx.all
        for p in t.parts
        if p.kind == "header" and p.text.startswith("<")
    ]
    return {
        x
        for x in starts
        if not lx.overlaps_cannot_tell(x, x)
        and not any(a <= x < b for a, b in names)
    }


@pytest.mark.parametrize("std", O.STANDARDS)
def test_token_starts_are_clangs_outside_what_cannot_be_told(std):
    corpus = _oracle_corpus()
    bad = []
    for k, (src, theirs) in enumerate(zip(corpus, O.raw_starts(corpus, std))):
        lx = X.lex(src)
        mine = _outside(lx, O.lexer_starts(lx))
        theirs = _outside(lx, theirs)
        if mine != theirs:
            diff = sorted(mine ^ theirs)[:3]
            bad.append(
                (k, src[:60], [(x, x in mine, src[x : x + 8]) for x in diff])
            )
    assert not bad, f"{len(bad)} texts differ from clang -std={std}: {bad[:5]}"


def _liveness_cases() -> "list[str]":
    return HAND + _SEEDS + _fuzz(FUZZ_SEED + 2, ORACLE_FUZZ_CASES)


@pytest.mark.parametrize("std", O.STANDARDS)
def test_liveness_is_the_preprocessors_under_every_standard(std):
    cases = _liveness_cases()
    texts, expect = [], {}
    for k, src in enumerate(cases):
        itext, _ = O.instrument(src, str(k))
        lx = X.lex(itext)
        for t in lx:
            m = (
                re.search(r"JMSENT_\w+", t.text)
                if t.kind == "directive"
                else None
            )
            if m and not lx.overlaps_cannot_tell(t.start, t.end):
                expect[m.group()] = (t.live, k)
        texts.append(itext)
    assert sum(1 for v, _ in expect.values() if v is False) > 50
    assert sum(1 for v, _ in expect.values() if v is True) > 500
    for cc in O.liveness_compilers():
        kept = O.live_sentinels(cc, texts, std)
        wrong = [
            (name, live, cases[k][:60])
            for name, (live, k) in expect.items()
            if live is not None and (name in kept) != live
        ]
        assert not wrong, f"{cc} -std={std}: {len(wrong)} wrong: {wrong[:4]}"


def test_every_safe_identifier_character_compiles_under_every_standard():
    # the first and last character of each range `_IDENT_SAFE` names,
    # first and later in an identifier, spelled and as a UCN
    chars = [chr(c) for a, b in X._IDENT_SAFE for c in (a, b)]
    src = "".join(
        f"int {c}x{k}; int y{k}{c};\nint \\u{ord(c):04x}u{k};\n"
        for k, c in enumerate(chars)
    )
    assert X.lex(src).cannot_tell == ()
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "ids.c"
        f.write_text(src, encoding="utf-8")
        for cc in O.liveness_compilers():
            for std in O.STANDARDS:
                r = subprocess.run(
                    [cc, f"-std={std}", "-fsyntax-only", str(f)],
                    capture_output=True,
                    text=True,
                )
                assert r.returncode == 0, (cc, std, r.stderr[-400:])


# -- the byte-bounded cache keeps its bound through every mutator ------------


def _weighed():
    from just_makeit._perprocess import Bounded

    w = Bounded(5, weigh=len)
    w["abc"], w["de"] = 1, 2
    return w


def _held(w) -> int:
    return sum(w.weigh(k) for k in w)


@pytest.mark.parametrize(
    "change",
    [
        lambda w: w.pop("abc"),
        lambda w: w.pop("zz", None),
        lambda w: w.__delitem__("de"),
        lambda w: w.popitem(),
        lambda w: w.clear(),
        lambda w: w.update({"wxyz": 1}),
        lambda w: w.update(f=1, g=2, hhhh=3),
        lambda w: w.setdefault("wxyz", 1),
        lambda w: w.setdefault("toolong", 1),
        lambda w: w.__ior__({"vwxyz": 1}),
    ],
    ids=[
        "pop", "pop-missing", "del", "popitem", "clear", "update",
        "update-kwargs", "setdefault", "setdefault-too-heavy", "ior",
    ],
)  # fmt: skip
def test_bounded_keeps_total_and_bound_through_every_mutator(change):
    w = _weighed()
    change(w)
    assert w.total == _held(w) <= w.maxsize
    w["abcde"] = 9  # a later insertion still evicts to the bound
    assert list(w) == ["abcde"] and w.total == 5


def test_bounded_copies_keep_the_bound_and_fromkeys_is_refused():
    import copy

    w = _weighed()
    for c in (w.copy(), copy.copy(w), w | {"f": 1}):
        assert type(c) is type(w) and c.maxsize == 5
        assert c.total == _held(c) <= 5
    assert list(w | {"wxyz": 1}) == ["wxyz"]
    assert list(w) == ["abc", "de"] and w.total == 5
    with pytest.raises(TypeError):
        type(w).fromkeys(["a"])
