"""One exact lexer for C text: the single way jm reads where C code is.

gh-3014 / gh-3004. jm read C three ways -- a regex mask that blanks comments
and literals (`_docsync._code_mask`), brace counting on raw text, and a
token regex over the mask -- and each was wrong where the others were right:
a ``}`` in a comment ended a function, ``zip`` over two differently-split
line lists silently dropped the end of a fragment, an apostrophe in an
``#if 0`` block derailed a scan. This module is the one answer, and it is
exact: every character of the text belongs to a token or to a gap of
whitespace and line splices, and the pieces put back together are the text,
character for character (`reassembles`).

What a caller gets
------------------
``lex(text)`` returns a `Lexed`: a tuple of `Tok`, with ``.cannot_tell``, the
regions where structure cannot be trusted (an unterminated literal, a raw
string, a trigraph that could change structure, invalid UTF-8) and why, in
a sentence a user can read. It never raises on content: a caller that
touches such a region answers "cannot tell" itself. `lex_strict` raises
`Unreadable` for the first such region instead.

A `Tok` carries its exact spelling (``text``, splices included), its
offsets into the ORIGINAL text, ``logical`` (the spelling with line
splices removed -- compare identifiers and punctuators on that, never on
``text``), the physical line it starts on, and ``live``: ``False`` inside a
group that a constant ``#if 0`` / ``#if 1`` makes dead (the nested and
``#elif`` / ``#else`` chains of constants included), ``None`` inside a group
that depends on anything else, ``True`` otherwise. Dead tokens are still
returned, so the text reassembles; ``include_dead=False`` drops them.

A directive is ONE token, from its ``#`` to the end of its logical line (a
block comment inside it, or a splice, extends the line). Its text is not
lexed further, so ``#error can't`` and ``#include <a'b>`` are not
unterminated literals. `directive_parts` and `define_of` read it.

Offsets are character positions in the original ``str``. This module imports
nothing from jm but `_perprocess` (stdlib only), which declares its cache.

>>> toks = lex("int f(void) { return 0; } /* done */")
>>> [t.text for t in toks][:4], toks.cannot_tell
(['int', 'f', '(', 'void'], ())
>>> reassembles(toks)
True

A comment inside a skipped group is still a comment, and an apostrophe in
its text is not a literal:

>>> src = "#if 0\\nwe don't free here\\n#endif\\nint x;"
>>> [(t.text, t.live) for t in lex(src) if t.kind == "ident"]
[('we', False), ('don', False), ('t', False), ('free', False), \
('here', False), ('int', True), ('x', True)]
>>> [t.text for t in lex(src, include_dead=False)]
['#if 0', '#endif', 'int', 'x', ';']
"""

from __future__ import annotations

import bisect
import re
from typing import NamedTuple

from ._perprocess import Bounded, per_process

__all__ = [
    "Tok",
    "Lexed",
    "Span",
    "Group",
    "Unreadable",
    "lex",
    "lex_strict",
    "reassembles",
    "directive_parts",
    "define_of",
    "groups",
    "spelled",
    "string_value",
    "concat_values",
]


class Unreadable(Exception):
    """The text cannot be read exactly: *reason*, at *line* and *offset*."""

    def __init__(self, reason: str, line: int, offset: int):
        super().__init__(f"{reason} (line {line})")
        self.reason = reason
        self.line = line
        self.offset = offset


class Span(NamedTuple):
    """A region of the text that cannot be trusted, and why."""

    start: int
    end: int
    reason: str


#: The three answers of `Tok.live`, named: a token is in text that is read
#: in every configuration (`_LIVE`), in text a constant condition makes
#: dead (`_DEAD`), or in text that depends on the configuration (None).
_LIVE = True
_DEAD = False

#: A line splice: a backslash, optional blanks (gcc joins these), a newline.
_SPLICE_RE = re.compile(r"\\[ \t]*(?:\r\n|\n|\r)")

_DIGRAPH = {
    "<:": "[",
    ":>": "]",
    "<%": "{",
    "%>": "}",
    "%:": "#",
    "%:%:": "##",
}


class Tok(NamedTuple):
    """One token: its exact spelling and where it sits in the original text."""

    kind: str
    text: str
    start: int
    end: int
    line: int
    live: "bool | None"

    @property
    def spelling(self) -> str:
        """The exact original slice (alias of ``text``)."""
        return self.text

    @property
    def logical(self) -> str:
        """``text`` with backslash-newline splices removed."""
        return _SPLICE_RE.sub("", self.text)

    @property
    def canonical(self) -> str:
        """`logical`, a digraph spelled as the punctuator it stands for."""
        return _DIGRAPH.get(self.logical, self.logical)

    @property
    def dead(self) -> bool:
        """Inside a group a constant condition makes dead."""
        return self.live is _DEAD


class Lexed(tuple):
    """The tokens of a text (a tuple of `Tok`), and what could not be read."""

    text: str
    cannot_tell: "tuple[Span, ...]"

    def __new__(cls, toks, text: str, cannot_tell):
        self = super().__new__(cls, toks)
        self.text = text
        self.cannot_tell = tuple(cannot_tell)
        return self


class Group(NamedTuple):
    """A conditional group, by token index: ``#if`` .. ``#endif``."""

    open: int
    branches: "tuple[int, ...]"  # #elif / #else directives, in order
    close: "int | None"
    kind: str  # "if", "ifdef" or "ifndef"


# -- the character classes ----------------------------------------------------

_NEWLINE_RE = re.compile(r"\r\n|\r|\n")
_WS = " \t\r\n\f\v"
_IDENT_START = re.compile(r"[A-Za-z_$]|[^\x00-\x7f]")
_IDENT_REST = re.compile(r"[A-Za-z0-9_$]|[^\x00-\x7f]")
_PPNUM = re.compile(
    r"\.?[0-9](?:[eEpP][+-]|'[A-Za-z0-9_]|[A-Za-z0-9_.]|[^\x00-\x7f])*"
)
_STR_PREFIX = re.compile(r"u8|u|U|L")
_RAW_STRING = re.compile(r"(?:u8|u|U|L)?R\"")
_UCN = re.compile(r"\\u[0-9A-Fa-f]{4}|\\U[0-9A-Fa-f]{8}")
#: Maximal-munch punctuators, longest first (digraphs included).
_PUNCT = sorted(
    [
        "...", "<<=", ">>=", "%:%:", "->", "++", "--", "<<", ">>", "<=",
        ">=", "==", "!=", "&&", "||", "*=", "/=", "%=", "+=", "-=", "&=",
        "^=", "|=", "##", "::", "<:", ":>", "<%", "%>", "%:",
    ],
    key=len,
    reverse=True,
)  # fmt: skip
#: ``??x`` trigraphs, by their third character.
_TRIGRAPH_RE = re.compile(r"\?\?[=/'()!<>\-]")
_LONE_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_DIRECTIVE_HEAD = re.compile(
    r"(?:#|%:)(?:[ \t\f\v]|/\*.*?\*/)*([A-Za-z_]\w*)?", re.S
)

_COND = frozenset(
    {"if", "ifdef", "ifndef", "elif", "elifdef", "elifndef", "else", "endif"}
)


def _strip_comments(s: str) -> str:
    """*s* with each block comment replaced by one space, line comments cut.

    A string or character literal that ends on the line is skipped, so a
    ``/*`` inside one is not a comment; a quote that does not end is an
    ordinary character, as in ``#error can't``.
    """
    out: "list[str]" = []
    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if c == "/" and s.startswith("/*", i):
            j = s.find("*/", i + 2)
            out.append(" ")
            if j < 0:
                break
            i = j + 2
            continue
        if c == "/" and s.startswith("//", i):
            break
        if c in "\"'":
            j = i + 1
            while j < n and s[j] != c:
                j += 2 if s[j] == "\\" else 1
            if j < n:
                out.append(s[i : j + 1])
                i = j + 1
                continue
        out.append(c)
        i += 1
    return "".join(out)


def _const(cond: str) -> "bool | None":
    """``True`` / ``False`` for a condition that is the constant 1 / 0."""
    s = _strip_comments(cond).strip()
    while len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        s = s[1:-1].strip()
    if re.fullmatch(r"0[uUlL]*", s):
        return False
    if re.fullmatch(r"1[uUlL]*", s):
        return True
    return None


def directive_parts(tok: Tok) -> "tuple[str, str]":
    r"""``(name, rest)`` of a directive token.

    *name* is ``if``, ``ifdef``, ``elif``, ``else``, ``define``,
    ``include``, ... (``""`` for the null directive). *rest* is what follows
    it, as logical text with comments removed and whitespace runs collapsed.
    ``#  if``, ``# if``, comments between the ``#`` and the name, line
    splices and the digraph ``%:`` are all read.

    >>> t = lex("#  if /* c */ FOO > 1 \\\n  && BAR\n")[0]
    >>> directive_parts(t)
    ('if', 'FOO > 1 && BAR')
    >>> directive_parts(lex("%:define X 1")[0])
    ('define', 'X 1')
    """
    body = _strip_comments(re.sub(r"^(?:#|%:)", "", tok.logical, count=1))
    m = re.match(r"\s*([A-Za-z_]\w*)?(.*)\Z", body, re.S)
    return (m.group(1) or ""), " ".join(m.group(2).split())


def define_of(tok: Tok) -> "tuple[str, tuple[str, ...] | None, tuple]":
    """``(name, params | None, replacement_tokens)`` of a ``#define`` token.

    *params* is ``None`` for an object-like macro, a tuple (``...`` kept as
    spelled) for a function-like one.

    >>> define_of(lex("#define F(a, b) ((a)+(b))")[0])[:2]
    ('F', ('a', 'b'))
    >>> [t.text for t in define_of(lex("#define N 3")[0])[2]]
    ['3']
    """
    name, rest = directive_parts(tok)
    if name != "define":
        raise Unreadable("not a #define", tok.line, tok.start)
    m = re.match(r"([A-Za-z_$][\w$]*)(\(([^)]*)\))?\s*(.*)\Z", rest, re.S)
    if not m:
        raise Unreadable("an unreadable #define", tok.line, tok.start)
    params = (
        tuple(p.strip() for p in m.group(3).split(",") if p.strip())
        if m.group(2)
        else None
    )
    return m.group(1), params, tuple(lex(m.group(4)))


def spelled(tokens) -> "tuple[tuple[str, str], ...]":
    """The exact-spelling stream of *tokens*, for a DIGEST.

    No string is joined and no comment normalised: ``"ab"`` and ``"a" "b"``
    differ, and a comment is its text. Layout between tokens is the one
    thing a digest ignores. Decoded values (`string_value`) are for
    comparing VALUES, never for showing who wrote a body.

    >>> spelled(lex('f("a" "b");')) == spelled(lex('f( "a"  "b" ) ;'))
    True
    >>> spelled(lex('f("ab");')) == spelled(lex('f("a" "b");'))
    False
    """
    return tuple((t.kind, t.text) for t in tokens)


_ESC = {
    "n": 10, "t": 9, "r": 13, "a": 7, "b": 8, "f": 12, "v": 11,
    "\\": 92, "'": 39, '"': 34, "?": 63, "e": 27,
}  # fmt: skip
_HEX = "0123456789abcdefABCDEF"


def string_value(tok: Tok) -> "bytes | None":
    r"""The DECODED value of a narrow string or character literal, or None.

    For comparing VALUES (a message, an exception name) -- never to show who
    wrote a body (`spelled`). ``\x`` takes every hex digit that follows, as C
    does, so ``"\x1" "2"`` and ``"\x12"`` differ once concatenated
    (`concat_values`). A wide or unknown-prefix literal answers None.

    >>> string_value(lex('"a\\n\\x41"')[0])
    b'a\nA'
    >>> string_value(lex("'x'")[0])
    b'x'
    >>> string_value(lex('L"x"')[0]) is None
    True
    """
    if tok.kind not in ("string", "char"):
        return None
    s = tok.logical
    prefix = re.match(r"(u8|u|U|L)?", s).group(0)
    if prefix in ("u", "U", "L"):
        return None
    q = s[len(prefix)]
    if not s.endswith(q) or len(s) < len(prefix) + 2:
        return None
    body = s[len(prefix) + 1 : -1]
    out = bytearray()
    i = 0
    while i < len(body):
        c = body[i]
        if c != "\\":
            out += c.encode("utf-8", "surrogateescape")
            i += 1
            continue
        i += 1
        if i >= len(body):
            return None
        e = body[i]
        if e in _ESC:
            out.append(_ESC[e])
            i += 1
        elif e == "x":
            j = i + 1
            while j < len(body) and body[j] in _HEX:
                j += 1
            if j == i + 1:
                return None
            out.append(int(body[i + 1 : j], 16) & 0xFF)
            i = j
        elif e in "01234567":
            j = i
            while j < len(body) and j < i + 3 and body[j] in "01234567":
                j += 1
            out.append(int(body[i:j], 8) & 0xFF)
            i = j
        elif e in "uU":
            width = 4 if e == "u" else 8
            digits = body[i + 1 : i + 1 + width]
            if len(digits) != width or any(d not in _HEX for d in digits):
                return None
            try:
                out += chr(int(digits, 16)).encode("utf-8")
            except (ValueError, UnicodeEncodeError):
                return None
            i += 1 + width
        else:
            return None
    return bytes(out)


def concat_values(toks) -> "bytes | None":
    r"""The value of adjacent string literals as C concatenates them.

    >>> concat_values(lex('"\\x1" "2"')) == string_value(lex('"\\x12"')[0])
    False
    >>> concat_values(lex('"a" "b"'))
    b'ab'
    """
    out = b""
    for t in toks:
        v = string_value(t) if t.kind == "string" else None
        if v is None:
            return None
        out += v
    return out


# -- the lexer ----------------------------------------------------------------


class _Frame:
    """One open conditional group: what its branches so far make of liveness."""

    __slots__ = ("parent", "seen_true", "seen_unknown", "now")

    def __init__(self, parent: "bool | None", now: "bool | None"):
        self.parent = parent  # liveness of the enclosing text
        self.seen_true = now is _LIVE
        self.seen_unknown = now is None
        self.now = now  # value of the CURRENT branch

    def live(self) -> "bool | None":
        """Liveness of the text in the current branch."""
        if self.parent is _DEAD or self.now is _DEAD:
            return False
        if self.parent is None or self.now is None:
            return None
        return True

    def branch(self, cond: "bool | None") -> None:
        """Enter an ``#elif`` (*cond* its constant) or ``#else`` (True)."""
        if self.seen_true or cond is _DEAD:
            self.now = False
        elif cond is _LIVE and not self.seen_unknown:
            self.now = True
        else:
            self.now = None
        if self.now is _LIVE:
            self.seen_true = True
        elif self.now is None:
            self.seen_unknown = True


def _directive_name(logical: str) -> str:
    m = _DIRECTIVE_HEAD.match(logical)
    return (m.group(1) or "") if m else ""


def _directive_end(s: str, i: int) -> int:
    """The end of the directive at *i*: its logical line, comments included.

    -1 when a block comment in it never ends. A literal that ends on the
    line is skipped, so a ``/*`` in it is not a comment; one that does not
    is an ordinary character (``#error can't``). An ``#include`` name,
    ``<...>``, holds no comment.
    """
    n = len(s)
    name = _directive_name(s[i : i + 200])
    j = i
    while j < n and s[j] not in "\n\r":
        c = s[j]
        if c == "/" and s.startswith("/*", j):
            k = s.find("*/", j + 2)
            if k < 0:
                return -1
            j = k + 2
            continue
        if c == "/" and s.startswith("//", j):
            while j < n and s[j] not in "\n\r":
                j += 1
            break
        if c == "<" and name in ("include", "include_next", "import"):
            k = j + 1
            while k < n and s[k] not in ">\n\r":
                k += 1
            if k < n and s[k] == ">":
                j = k + 1
                continue
        if c in "\"'":
            k = j + 1
            while k < n and s[k] != c and s[k] not in "\n\r":
                k += 2 if s[k] == "\\" else 1
            if k < n and s[k] == c:
                j = k + 1
                continue
        j += 1
    return j


def _conditional(
    name: str,
    rest: str,
    stack: "list[_Frame]",
    cur: "bool | None",
    bad: "list[Span]",
    tok: Tok,
) -> "bool | None":
    """Apply conditional directive *name*; the liveness of what follows."""
    if name in ("if", "ifdef", "ifndef"):
        fr = _Frame(cur, _const(rest) if name == "if" else None)
        stack.append(fr)
        return fr.live()
    if not stack:
        bad.append(Span(tok.start, tok.end, f"#{name} with no #if"))
        return cur
    fr = stack[-1]
    if name == "endif":
        stack.pop()
        return stack[-1].live() if stack else True
    if name == "else":
        fr.branch(True)
    else:
        fr.branch(_const(rest) if name == "elif" else None)
    return fr.live()


#: `_lex`'s answers by text: a pure function, asked once per text per command.
#: Declared per process so `run_cli` empties it between commands, and bounded
#: so a process that never does (a pytest worker) holds a few texts only.
_CACHE: "dict[str, Lexed]" = per_process(Bounded(64))


def _lex(text: str) -> Lexed:
    got = _CACHE.get(text)
    if got is None:
        got = _CACHE[text] = _lex_uncached(text)
    return got


def _lex_uncached(text: str) -> Lexed:
    # Phase 2 first: splice lines, remembering where every logical character
    # came from, so each token keeps its offsets into the ORIGINAL text.
    pieces: "list[str]" = []
    omap: "list[int]" = []
    pos = 0
    for m in _SPLICE_RE.finditer(text):
        pieces.append(text[pos : m.start()])
        omap.extend(range(pos, m.start()))
        pos = m.end()
    pieces.append(text[pos:])
    omap.extend(range(pos, len(text)))
    omap.append(len(text))
    s = "".join(pieces)
    n = len(s)

    line_starts = [0] + [m.end() for m in _NEWLINE_RE.finditer(text)]
    toks: "list[Tok]" = []
    bad: "list[Span]" = [
        Span(m.start(), m.end(), "invalid UTF-8")
        for m in _LONE_SURROGATE_RE.finditer(text)
    ]
    stack: "list[_Frame]" = []
    cur: "bool | None" = True  # liveness of the text being lexed

    def emit(kind: str, a: int, b: int, live="cur") -> None:
        oa, ob = omap[a], omap[b - 1] + 1
        line = bisect.bisect_right(line_starts, oa)
        toks.append(
            Tok(
                kind, text[oa:ob], oa, ob, line, cur if live == "cur" else live
            )
        )

    def fail(a: int, b: int, why: str) -> None:
        bad.append(Span(omap[a], omap[max(a, b - 1)] + 1, why))

    i = 0
    has_token = False  # a token (a comment is not one) is on this line already
    while i < n:
        c = s[i]
        if c in "\n\r":
            has_token = False
            i += 1
            continue
        if c in _WS:
            i += 1
            continue
        if c == "/" and s.startswith("/*", i):
            j = s.find("*/", i + 2)
            if j < 0:
                emit("comment", i, n)
                fail(i, n, "unterminated comment")
                break
            emit("comment", i, j + 2)
            i = j + 2
            continue
        if c == "/" and s.startswith("//", i):
            j = i
            while j < n and s[j] not in "\n\r":
                j += 1
            emit("comment", i, j)
            i = j
            continue
        if not has_token and (c == "#" or s.startswith("%:", i)):
            if not s.startswith("%:%:", i):
                j = _directive_end(s, i)
                if j < 0:
                    emit("directive", i, n)
                    fail(i, n, "unterminated comment")
                    break
                logical = s[i:j]
                name = _directive_name(logical)
                # A directive is as live as the text around it.
                around = cur
                if name in ("elif", "elifdef", "elifndef", "else", "endif"):
                    around = stack[-1].parent if stack else cur
                emit("directive", i, j, around)
                if name in _COND:
                    rest = " ".join(
                        _strip_comments(
                            re.sub(r"^(?:#|%:)\s*\w*", "", logical)
                        ).split()
                    )
                    cur = _conditional(name, rest, stack, cur, bad, toks[-1])
                if re.search(r"[\f\v]", logical):
                    bad.append(
                        Span(
                            toks[-1].start,
                            toks[-1].end,
                            "form feed in a directive",
                        )
                    )
                i = j
                continue
        has_token = True
        if _RAW_STRING.match(s, i):
            fail(i, i + 2, "raw string literal")
        pm = _STR_PREFIX.match(s, i)
        k = pm.end() if pm else i
        if k < n and s[k] in "\"'":
            q = s[k]
            j = k + 1
            while j < n and s[j] != q and s[j] not in "\n\r":
                j += 2 if s[j] == "\\" else 1
            if j < n and s[j] == q:
                emit("string" if q == '"' else "char", i, j + 1)
                i = j + 1
                continue
            if cur is _DEAD:
                # Skipped text is not translated: gcc reads a stray quote
                # there as one character and says nothing.
                emit("punct", i, k + 1)
                i = k + 1
                continue
            emit("string" if q == '"' else "char", i, j)
            fail(
                i,
                j,
                "unterminated string literal"
                if q == '"'
                else "unterminated character literal",
            )
            if cur is None:
                fail(i, j, "an unmatched quote in a conditional group")
            i = j
            continue
        if c.isdigit() or (c == "." and i + 1 < n and s[i + 1].isdigit()):
            m = _PPNUM.match(s, i)
            emit("number", i, m.end())
            i = m.end()
            continue
        u = _UCN.match(s, i)
        if _IDENT_START.match(c) or u:
            j = u.end() if u else i + 1
            while j < n:
                u = _UCN.match(s, j)
                if u:
                    j = u.end()
                elif _IDENT_REST.match(s[j]):
                    j += 1
                else:
                    break
            emit("ident", i, j)
            i = j
            continue
        for p in _PUNCT:
            if s.startswith(p, i):
                emit("punct", i, i + len(p))
                i += len(p)
                break
        else:
            if c == "\\":
                fail(i, i + 1, "stray backslash")
            emit("punct", i, i + 1)
            i += 1
    if stack:
        bad.append(
            Span(len(text), len(text), "an unterminated conditional directive")
        )
    # Trigraphs are read before anything else, so one outside a comment or a
    # literal is code this lexer did not see; inside one it matters only as
    # a line splice (`??/` and a newline).
    starts = [t.start for t in toks]
    for m in _TRIGRAPH_RE.finditer(text):
        k = bisect.bisect_right(starts, m.start()) - 1
        inside = k >= 0 and toks[k].start <= m.start() < toks[k].end
        if inside and toks[k].kind in ("comment", "string", "char"):
            if not (
                m.group() == "??/"
                and text[m.end() : m.end() + 1] in ("\r", "\n")
            ):
                continue
        bad.append(
            Span(m.start(), m.end(), "trigraph that could change the code")
        )
    return Lexed(toks, text, sorted(set(bad)))


def lex(text: str, include_dead: bool = True) -> Lexed:
    """Tokenise *text* exactly (see the module docstring).

    >>> [t.kind for t in lex("a += 0x1p-3; // c")]
    ['ident', 'punct', 'number', 'punct', 'comment']
    >>> lex('int s = "a;').cannot_tell[0].reason
    'unterminated string literal'
    """
    lx = _lex(text)
    if include_dead:
        return lx
    return Lexed([t for t in lx if t.live is not _DEAD], text, lx.cannot_tell)


def lex_strict(text: str, include_dead: bool = True) -> Lexed:
    """`lex`, raising `Unreadable` for the first region it cannot read."""
    lx = lex(text, include_dead)
    if lx.cannot_tell:
        sp = lx.cannot_tell[0]
        line = 1 + len(_NEWLINE_RE.findall(text, 0, sp.start))
        raise Unreadable(sp.reason, line, sp.start)
    return lx


_GAP_RE = re.compile(r"(?:[ \t\r\n\f\v]|\\[ \t]*(?:\r\n|\n|\r))*\Z")


def reassembles(lx: Lexed) -> bool:
    """Whether the tokens and the gaps between them are exactly the text.

    The invariant everything else stands on: every token is the slice its
    offsets name, the tokens do not overlap, and what lies between them is
    only whitespace and line splices.
    """
    text, pos = lx.text, 0
    for t in lx:
        if t.start < pos or text[t.start : t.end] != t.text:
            return False
        if not _GAP_RE.match(text, pos, t.start):
            return False
        pos = t.end
    return bool(_GAP_RE.match(text, pos, len(text)))


def groups(lx: Lexed) -> "tuple[Group, ...]":
    """The conditional groups of *lx*, by token index, outermost first.

    >>> lx = lex("#if A\\nx\\n#else\\ny\\n#endif\\n")
    >>> groups(lx)
    (Group(open=0, branches=(2,), close=4, kind='if'),)
    """
    out: "list[Group]" = []
    open_: "list[list]" = []
    for idx, t in enumerate(lx):
        if t.kind != "directive":
            continue
        name = directive_parts(t)[0]
        if name in ("if", "ifdef", "ifndef"):
            open_.append([idx, [], name])
        elif name in ("elif", "elifdef", "elifndef", "else") and open_:
            open_[-1][1].append(idx)
        elif name == "endif" and open_:
            o, br, kind = open_.pop()
            out.append(Group(o, tuple(br), idx, kind))
    for o, br, kind in open_:
        out.append(Group(o, tuple(br), None, kind))
    return tuple(sorted(out, key=lambda g: g.open))
