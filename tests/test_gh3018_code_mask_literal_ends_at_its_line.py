"""gh-3018: a literal ends at its line, so one stray quote hides one line.

`_code_mask` blanks comments and the inside of string and character
literals so a structural scan never sees punctuation in them. Its pattern let
a literal run past a newline, so an unmatched quote -- ``don't`` in an
``#if 0``, ``#error can't`` in an unused ``#ifdef`` -- hid everything up to
the next quote anywhere below it. `apply` then could not find the real
prototype under it, and added a second, conflicting one.

GATE: a literal ends at the first newline that is not part of a line
splice; the newline of a splice stays, in the literal and in a ``//``
comment the splice continues; the mask is the text's length with the text's
lines; and the cases that must not change, do not.
"""

from __future__ import annotations

import pytest

from just_makeit._docsync import _code_mask


def _shape(text: str) -> None:
    mask = _code_mask(text)
    assert len(mask) == len(text), (text, mask)
    assert mask.count("\n") == text.count("\n"), (text, mask)
    assert [m == "\n" for m in mask if m == "\n"] == [
        t == "\n" for t in text if t == "\n"
    ]
    assert [i for i, c in enumerate(mask) if c == "\n"] == [
        i for i, c in enumerate(text) if c == "\n"
    ], (text, mask)


@pytest.mark.parametrize(
    "text, code",
    [
        # An unmatched apostrophe hides the rest of its line, no more.
        ("#error can't build\nint f(void);\n", "int f(void);"),
        ("#if 0\nwe don't use this\n#endif\nint f(void);\n", "int f(void);"),
        ('puts("a);\nint f(void);\n', "int f(void);"),
        ("char c = 'a;\nint f(void);\n", "int f(void);"),
        # The same, with CRLF line ends.
        ("#error can't\r\nint f(void);\r\n", "int f(void);"),
        # An unmatched quote on the last line, no newline after it.
        ('int g;\nconst char *s = "abc', "int g;"),
    ],
)
def test_an_unmatched_quote_hides_only_its_own_line(text, code) -> None:
    _shape(text)
    assert code in _code_mask(text)


@pytest.mark.parametrize(
    "text",
    [
        "int a = 1;\n#error can't\nint b = 2; /* it's */\nint c = 3;\n",
        'puts("// not a comment"); int a;\n',
        'puts("/* not a comment */"); int a;\n',
        "// it's a comment\nint a;\n",
        "/* it's\n a comment */ int a;\n",
        "char q = '\"'; int a;\n",
        'char *s = "\\"quoted\\""; int a;\n',
        'char *s = "a\\\nb"; int a;\n',
        'char *s = "a\\\r\nb"; int a;\n',
        'char *s = "a\\ \nb"; int a;\n',
        "// a \\\nstill a comment\nint a;\n",
        "// a \\\r\nstill a comment\r\nint a;\r\n",
        "int a; /* unterminated",
        'int a; "unterminated',
    ],
)
def test_the_mask_has_the_texts_length_and_lines(text) -> None:
    _shape(text)


def test_a_continued_literal_keeps_its_newline() -> None:
    """Blanking it made two line lists of different lengths: gh-3014's
    ``zip`` lost the end of a fragment that way."""
    text = 'char *s = "a\\\nb";\nint x;\n'
    mask = _code_mask(text)
    assert mask.count("\n") == 3
    assert mask.splitlines()[-1] == "int x;"
    assert len(mask.splitlines()) == len(text.splitlines())


def test_a_comment_continued_by_a_splice_hides_the_next_line() -> None:
    mask = _code_mask("// a \\\nint hidden;\nint shown;\n")
    assert "hidden" not in mask and "shown" in mask


def test_nothing_that_was_a_literal_or_a_comment_changed() -> None:
    text = (
        "int f(void) { return puts(\"a;b\") + '{'; } // x;y\n/* } */ int g;\n"
    )
    assert _code_mask(text) == (
        "int f(void) { return puts(\"   \") + ' '; }       \n        int g;\n"
    )
