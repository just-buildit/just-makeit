"""One exact lexer for C text: the single way jm reads where C code is.

gh-3014 / gh-3004. jm read C three ways -- a regex mask that blanks comments
and literals (`_docsync._code_mask`), brace counting on raw text, and a
token regex over the mask -- and each was wrong where the others were right.
This module is the one answer. Every character of the text belongs to a
token or to a gap of whitespace and line splices, and the pieces put back
together are the text, character for character (`reassembles`).

Which C it reads
----------------
jm builds with gcc's ``-std=gnu99`` by default (its make backend uses
``c99``), and a project may ask for ``gnu11`` or ``gnu17``. The lexer reads
the text the way gcc does under EVERY one of those four, and where any of
them reads a span differently from the others it does not pick one: the
span is "cannot tell". The readings that differ are ``-std=c99``'s
trigraphs, the raw strings and ``u`` / ``U`` / ``u8`` prefixes the GNU
modes read, and ``#elifdef`` / ``#elifndef``, which c99 does not know. C23
is never applied: ``1'000`` is the number ``1`` and a character literal, as
every supported standard reads it, and is reported as a C23 digit
separator.

What a caller gets
------------------
``lex(text)`` returns a `Lexed`, an immutable sequence of `Tok`, with
``.cannot_tell``: the regions whose reading could differ between the
supported standards (or between gcc and clang), or that a compiler
rejects, each with a sentence a user can read. A region runs until every
reading agrees again (or to the end of the text), covers every token it
touches, and is never empty. Lexing never raises on content: a caller asks
`Lexed.overlaps_cannot_tell` about the span it needs, and answers "cannot
tell" itself. `lex_strict` raises `Unreadable` for the first region.

A `Tok` carries its exact spelling (``text``, splices included), its offsets
into the ORIGINAL text, its ``index`` in the whole stream, the physical line
it starts on, ``logical`` (the spelling with line splices removed), and
``live``: ``False`` in a group a constant ``#if`` chain makes dead, ``None``
in a group that depends on anything else, ``True`` otherwise.

A directive is ONE token, from its ``#`` to its last token on its logical
line (a block comment inside it, or a splice, extends the line). Its own
tokens are ``Tok.parts``, read by the same scanner, with their original
offsets; `directive_parts` and `define_of` read them.

The interface changed in gh-3014's review, from the first draft that
lane-3014-record and the gh-3004 finder were written against: `Lexed` is
no longer a tuple and cannot be changed; ``include_dead=False`` keeps each
token's ``index``; `directive_parts` returns a `Directive` of tokens, not
collapsed text; `define_of` returns a `Define` of tokens; a `Group` holds a
`Branch` per branch (its constant value, its liveness, its condition
tokens) and its parent; ``spelled`` is gone, because a digest is the exact
text (`digest`); `string_value` answers None where the standards disagree;
``Tok.spelling`` is gone (``text`` is the spelling); `Lexed.token_at` and
`Lexed.overlaps_cannot_tell` are new.

Offsets are character positions in the original ``str``. This module imports
nothing from jm but `_perprocess` (stdlib only), which declares its cache.

>>> lx = lex("int f(void) { return 0; } /* done */")
>>> [t.text for t in lx][:4], lx.cannot_tell
(['int', 'f', '(', 'void'], ())
>>> reassembles(lx)
True

A quote in a skipped group ends at the end of its line, as gcc reads it, so
a ``/*`` after it starts no comment:

>>> src = "#if 0\\nwe don't use /* here\\n#endif\\nint x;"
>>> [(t.text, t.live) for t in lex(src) if t.kind != "directive"]
[('we', False), ('don', False), ("'t use /* here", False), \
('int', True), ('x', True), (';', True)]
>>> [t.index for t in lex(src, include_dead=False)]
[0, 4, 5, 6, 7]
"""

from __future__ import annotations

import bisect
import hashlib
import re
from collections.abc import Sequence
from typing import NamedTuple

from ._perprocess import Bounded, per_process

__all__ = [
    "Tok",
    "Lexed",
    "Span",
    "Branch",
    "Group",
    "Directive",
    "Define",
    "Unreadable",
    "lex",
    "lex_strict",
    "reassembles",
    "directive_parts",
    "define_of",
    "groups",
    "digest",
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
    """A region ``[start, end)`` of the text that cannot be told, and why."""

    start: int
    end: int
    reason: str


#: A line splice as gcc reads it: a backslash, then any run of the blanks
#: gcc skips there (space, tab, form feed, vertical tab, NUL), a newline.
#: clang does not skip a NUL, which is why a NUL is "cannot tell".
_SPLICE_RE = re.compile(r"\\[ \t\f\v\x00]*(?:\r\n|\n|\r)")

_DIGRAPH = {
    "<:": "[",
    ":>": "]",
    "<%": "{",
    "%>": "}",
    "%:": "#",
    "%:%:": "##",
}


class Tok(NamedTuple):
    """One token: its exact spelling and where it sits in the original text.

    *index* is its position in the whole stream (None for a directive's
    part); *parts* are a directive's own tokens, empty for any other.
    """

    kind: str
    text: str
    start: int
    end: int
    line: int
    live: "bool | None"
    index: "int | None" = None
    parts: "tuple[Tok, ...]" = ()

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
        return self.live is False


class Branch(NamedTuple):
    """One branch of a conditional group.

    *directive* is the token index of its ``#if`` / ``#elif`` / ``#else``;
    *cond* its condition tokens (comments left out; empty for ``#else``);
    *value* the condition's constant value -- True or False when it is one
    integer constant, True for ``#else``, None when it depends on anything
    -- and *live* the liveness of the text in the branch.
    """

    directive: int
    name: str
    cond: "tuple[Tok, ...]"
    value: "bool | None"
    live: "bool | None"


class Group(NamedTuple):
    """A conditional group: its branches, its ``#endif``, its parent.

    *close* is the ``#endif``'s token index, None when the group never
    closes; *parent* the index in `groups` of the enclosing group and
    *parent_branch* which of its branches holds this one (both None at the
    top level).
    """

    branches: "tuple[Branch, ...]"
    close: "int | None"
    parent: "int | None"
    parent_branch: "int | None"

    @property
    def open(self) -> int:
        """The token index of the opening ``#if`` / ``#ifdef``."""
        return self.branches[0].directive

    @property
    def kind(self) -> str:
        """``if``, ``ifdef`` or ``ifndef``."""
        return self.branches[0].name


class Directive(NamedTuple):
    """A directive's tokens: its ``#``, its name (None for none), the rest.

    Every token keeps its exact spelling and original offsets; *rest* keeps
    comments.
    """

    hash: Tok
    name: "Tok | None"
    rest: "tuple[Tok, ...]"


class Define(NamedTuple):
    """A ``#define``: its name, its parameters, its replacement tokens.

    *params* is None for an object-like macro. Every token keeps its exact
    spelling and original offsets; the replacement keeps comments.
    """

    name: Tok
    params: "tuple[Tok, ...] | None"
    replacement: "tuple[Tok, ...]"


class Lexed(Sequence):  # type: ignore[type-arg]
    """The tokens of a text, and what cannot be told. Immutable.

    A sequence of `Tok`. A slice is a `Lexed` over the same text, with the
    same `cannot_tell` and `groups`; each token keeps its ``index`` in the
    whole stream (`all`). Setting an attribute raises.

    >>> lx = lex("a b c")
    >>> lx[1:].cannot_tell, [t.index for t in lx[1:]]
    ((), [1, 2])
    >>> lx.cannot_tell = ()
    Traceback (most recent call last):
    ...
    AttributeError: Lexed is immutable
    """

    __slots__ = ("_toks", "_all", "_text", "_bad", "_groups", "_starts")

    def __init__(self, toks, text, cannot_tell, groups_, all_=None):
        put = object.__setattr__
        put(self, "_toks", tuple(toks))
        put(self, "_all", self._toks if all_ is None else all_)
        put(self, "_text", text)
        put(self, "_bad", tuple(cannot_tell))
        put(self, "_groups", tuple(groups_))
        put(self, "_starts", None)

    def __setattr__(self, name, value):
        raise AttributeError("Lexed is immutable")

    def __delattr__(self, name):
        raise AttributeError("Lexed is immutable")

    def __len__(self) -> int:
        return len(self._toks)

    def __getitem__(self, i):
        if isinstance(i, slice):
            return Lexed(
                self._toks[i], self._text, self._bad, self._groups, self._all
            )
        return self._toks[i]

    def __iter__(self):
        return iter(self._toks)

    def __eq__(self, other):
        if isinstance(other, Lexed):
            return self._toks == other._toks and self._text == other._text
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return f"Lexed({list(self._toks)!r}, cannot_tell={self._bad!r})"

    @property
    def text(self) -> str:
        """The original text."""
        return self._text

    @property
    def cannot_tell(self) -> "tuple[Span, ...]":
        """The regions that cannot be told: sorted, disjoint, non-empty."""
        return self._bad

    @property
    def groups(self) -> "tuple[Group, ...]":
        """The conditional groups, outermost first (see `groups`)."""
        return self._groups

    @property
    def all(self) -> "tuple[Tok, ...]":
        """Every token of the text, dead ones included, by index."""
        return self._all

    def token_at(self, offset: int) -> "Tok | None":
        """The token of the whole stream holding *offset*, None in a gap.

        >>> lx = lex("ab  cd")
        >>> lx.token_at(4).text, lx.token_at(2)
        ('cd', None)
        """
        if self._starts is None:
            object.__setattr__(self, "_starts", [t.start for t in self._all])
        k = bisect.bisect_right(self._starts, offset) - 1
        if k >= 0 and offset < self._all[k].end:
            return self._all[k]
        return None

    def overlaps_cannot_tell(self, start: int, end: int) -> bool:
        """Whether ``[start, end)`` touches a region that cannot be told.

        An empty range asks about the one position *start*.

        >>> lx = lex('int a; int s = "x;')
        >>> lx.overlaps_cannot_tell(0, 6), lx.overlaps_cannot_tell(7, 18)
        (False, True)
        """
        for sp in self._bad:
            if start == end:
                if sp.start <= start < sp.end:
                    return True
            elif sp.start < end and start < sp.end:
                return True
        return False


# -- the character classes ----------------------------------------------------

_NEWLINE_RE = re.compile(r"\r\n|\r|\n")
_UCN = r"\\u[0-9A-Fa-f]{4}|\\U[0-9A-Fa-f]{8}"
_PUNCT = (
    r"%:%:|\.\.\.|<<=|>>=|->|\+\+|--|<<|>>|<=|>=|==|!=|&&|\|\||\*=|/=|%=|"
    r"\+=|-=|&=|\^=|\|=|##|<:|:>|<%|%>|%:|[\[\](){}.&*+\-~!/%<>^|?:;=,#]"
)
_IDCHAR = r"[A-Za-z0-9_$]|[^\x00-\x7f]|" + _UCN
#: The scanner's one table: the blanks at a position, then what starts
#: after them, by its first match. Only ASCII digits start a number; a NUL
#: is a blank, as gcc reads it.
_TOKEN_RE = re.compile(
    r"[ \t\f\v\x00]*(?:"
    r"(?P<nl>\r\n|\r|\n)"
    r"|(?P<bc>/\*)"
    r"|(?P<lc>//[^\r\n]*)"
    r"|(?P<num>\.?[0-9](?:[eEpP][+-]|\.|" + _IDCHAR + r")*)"
    r"|(?P<id>(?:[A-Za-z_$]|[^\x00-\x7f]|" + _UCN + r")(?:" + _IDCHAR + r")*)"
    r"|(?P<q>[\"'])"
    r"|(?P<p>" + _PUNCT + r")"
    r"|(?P<o>[^ \t\f\v\x00]))",
    re.S,
)
#: A literal's body after its opening quote. An escape takes the next
#: character but never a newline; the literal ends at its quote or before
#: the end of its line, wherever it is, as gcc reads it. (A backslash
#: right before a newline is a splice phase 2 has already removed, so the
#: newline an escape could meet is gone by now; the fuzz invariants check
#: that no literal holds one.)
_BODY = {
    '"': re.compile(r'(?:[^"\\\r\n]|\\[^\r\n]?)*"?'),
    "'": re.compile(r"(?:[^'\\\r\n]|\\[^\r\n]?)*'?"),
}
#: An ``#include`` name: no escapes and no comments inside.
_HEADER = {"<": re.compile(r"<[^>\r\n]*>"), '"': re.compile(r'"[^"\r\n]*"')}
#: What an ``#include`` name may hold that a skipped group, which reads it
#: as ordinary tokens, would read differently: a comment or a quote in
#: ``<...>``, an escape in ``"..."``.
_HEADER_RISK = {"<": re.compile(r"/[*/]|['\"]"), '"': re.compile(r"\\")}
_INCLUDES = frozenset({"include", "include_next", "import"})
_RAW_DELIM = re.compile(r'[^ ()\\\t\v\f\r\n"]{0,16}\(')
_TRIGRAPH_RE = re.compile(r"\?\?[=/'()!<>\-]")
_TRIGRAPH = dict(zip("=/'()!<>-", "#\\^[]|{}~"))
_NON_ASCII_RE = re.compile(r"[^\x00-\x7f]")
_UCN_RE = re.compile(_UCN)
_INT_RE = re.compile(
    r"(0[xX][0-9a-fA-F]+|0[0-7]*|[1-9][0-9]*)"
    r"(?:[uU](?:ll|LL|[lL])?|(?:ll|LL|[lL])[uU]?)?"
)
#: A C23 digit separator after a number: earlier standards read a
#: character literal there.
_SEPARATOR_RE = re.compile(r"'[0-9A-Za-z_]")

#: Non-ASCII characters every supported standard and both compilers take
#: in an identifier, first or later: the Latin, Greek and Cyrillic letters
#: C99 Annex D and C11 D.1 share. Any other one is "cannot tell".
_IDENT_SAFE = (
    (0xC0, 0xD6),
    (0xD8, 0xF6),
    (0xF8, 0x1F5),
    (0x1FA, 0x217),
    (0x388, 0x38A),
    (0x38C, 0x38C),
    (0x38E, 0x3A1),
    (0x3A3, 0x3CE),
    (0x401, 0x40C),
    (0x40E, 0x44F),
    (0x451, 0x45C),
    (0x45E, 0x481),
)


def _safe_ident_char(cp: int) -> bool:
    return any(a <= cp <= b for a, b in _IDENT_SAFE)


class _Reading(NamedTuple):
    """How one standard reads what the others may not."""

    name: str
    trigraphs: bool
    raw: bool
    str_prefixes: "frozenset[str]"
    chr_prefixes: "frozenset[str]"
    conditionals: "frozenset[str]"


_OPENERS = frozenset({"if", "ifdef", "ifndef"})
_COND_C99 = frozenset({"if", "ifdef", "ifndef", "elif", "else", "endif"})
#: gcc's gnu99, gnu11 and gnu17 read every one of these alike.
_GNU = _Reading(
    "gnu99",
    trigraphs=False,
    raw=True,
    str_prefixes=frozenset({"L", "u", "U", "u8"}),
    chr_prefixes=frozenset({"L", "u", "U"}),
    conditionals=_COND_C99 | {"elifdef", "elifndef"},
)
_C99 = _Reading(
    "c99",
    trigraphs=True,
    raw=False,
    str_prefixes=frozenset({"L"}),
    chr_prefixes=frozenset({"L"}),
    conditionals=_COND_C99,
)
_RAW_PREFIXES = frozenset({"R", "LR", "uR", "UR", "u8R"})


def _phases_1_2(text: str, trigraphs: bool):
    """The logical text after trigraphs (when read) and line splices.

    Returns ``(s, ostart, oend)``: for each character of *s*, the original
    offsets it spans, or two Nones when *s* is *text* itself. Linear.
    """
    if trigraphs and "??" in text:
        out: "list[str]" = []
        m1s: "list[int] | None" = []
        m1e: "list[int] | None" = []
        pos = 0
        for m in _TRIGRAPH_RE.finditer(text):
            out.append(text[pos : m.start()])
            m1s.extend(range(pos, m.start()))
            m1e.extend(range(pos + 1, m.start() + 1))
            out.append(_TRIGRAPH[m.group()[2]])
            m1s.append(m.start())
            m1e.append(m.end())
            pos = m.end()
        out.append(text[pos:])
        m1s.extend(range(pos, len(text)))
        m1e.extend(range(pos + 1, len(text) + 1))
        t1 = "".join(out)
    else:
        t1, m1s, m1e = text, None, None
    if "\\" not in t1 or not _SPLICE_RE.search(t1):
        return t1, m1s, m1e
    pieces: "list[str]" = []
    keep: "list[int]" = []
    pos = 0
    for m in _SPLICE_RE.finditer(t1):
        pieces.append(t1[pos : m.start()])
        keep.extend(range(pos, m.start()))
        pos = m.end()
    pieces.append(t1[pos:])
    keep.extend(range(pos, len(t1)))
    if m1s is None or m1e is None:
        return "".join(pieces), keep, [k + 1 for k in keep]
    return "".join(pieces), [m1s[k] for k in keep], [m1e[k] for k in keep]


def _int_const(toks: "list[Tok]") -> "bool | None":
    """True / False for a condition that is one integer constant.

    Parentheses around it are read; anything else -- a macro, an operator,
    a binary literal (a GNU and C23 extension) -- is None.
    """
    while (
        len(toks) >= 2
        and toks[0].canonical == "("
        and toks[-1].canonical == ")"
        and _closes_at_end(toks)
    ):
        toks = toks[1:-1]
    if len(toks) != 1 or toks[0].kind != "number":
        return None
    m = _INT_RE.fullmatch(toks[0].logical)
    if not m:
        return None
    digits = m.group(1)
    if digits[:2] in ("0x", "0X"):
        return int(digits, 16) != 0
    return int(digits, 8 if digits.startswith("0") else 10) != 0


def _closes_at_end(toks: "list[Tok]") -> bool:
    """Whether the ``(`` that opens *toks* is closed by its last token."""
    depth = 0
    for k, t in enumerate(toks):
        c = t.canonical
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0 and k != len(toks) - 1:
                return False
    return depth == 0


def _branch_live(values: "list[bool | None]") -> "bool | None":
    """Liveness of the last branch of a chain whose conditions are *values*.

    A branch is taken when every earlier condition is false and its own is
    true: dead once any earlier one is constantly true or its own is
    constantly false, live when all of that is known, None otherwise.
    """
    *before, v = values
    if any(b is True for b in before) or v is False:
        return False
    if v is True and all(b is False for b in before):
        return True
    return None


def _and_live(parent: "bool | None", here: "bool | None") -> "bool | None":
    if parent is False or here is False:
        return False
    if parent is None or here is None:
        return None
    return True


class _Scan(NamedTuple):
    toks: "list[Tok]"
    groups: "list[Group]"
    bad: "list[Span]"
    #: whether this reading used something only the gnu modes read (a
    #: raw string, a u / U / u8 prefix, #elifdef): only then can the c99
    #: reading differ, short of a trigraph
    gnu_only: bool


_new = tuple.__new__


class _Frame:
    """One open conditional group while scanning."""

    __slots__ = ("group", "values", "parent_live", "else_seen")

    def __init__(self, group: int, value, parent_live):
        self.group = group
        self.values: "list[bool | None]" = [value]
        self.parent_live = parent_live
        self.else_seen = False


def _scan(text: str, rd: _Reading) -> _Scan:  # noqa: C901
    """Read *text* as one standard does: tokens, groups, what it rejects.

    ONE scanner for code, comments, literals, directives and skipped
    groups alike: the same table reads them all, so a quote or a comment
    means the same thing wherever it is.
    """
    s, ostart, oend = _phases_1_2(text, rd.trigraphs)
    n = len(s)
    line_starts = [0] + [m.end() for m in _NEWLINE_RE.finditer(text)]
    toks: "list[Tok]" = []
    bad: "list[Span]" = []
    frames: "list[_Frame]" = []
    # per group: [branches, close, parent, parent_branch, bad structure]
    gdata: "list[list]" = []

    def org(a: int) -> int:
        if ostart is None:
            return a
        return ostart[a] if a < n else len(text)

    def orgend(b: int) -> int:
        return b if oend is None else oend[b - 1]

    def make(kind, a, b, live, index=None, parts=()):
        oa, ob = org(a), orgend(b)
        line = bisect.bisect_right(line_starts, oa)
        return _new(Tok, (kind, text[oa:ob], oa, ob, line, live, index, parts))

    def flag(a: int, b: int, why: str) -> None:
        bad.append(Span(org(a), orgend(b), why))

    cur: "bool | None" = True  # liveness of the text being read
    has_token = False  # a token (no comment) is on this line already
    in_dir = False
    dir_start = dir_end = 0
    parts: "list[Tok]" = []
    dir_name: "str | None" = None
    after_name = 0  # tokens after the directive's name, comments left out
    gnu_only = False

    def finish_directive() -> None:
        nonlocal cur, gnu_only
        name = dir_name or ""
        if name in ("elifdef", "elifndef"):
            gnu_only = True
        around = live_after = cur
        idx = len(toks)
        if name in rd.conditionals:
            rest = tuple(p for p in parts[1:] if p.kind != "comment")[1:]
            if name in _OPENERS:
                value = _int_const(list(rest)) if name == "if" else None
                live = _and_live(cur, _branch_live([value]))
                parent = frames[-1].group if frames else None
                pbranch = (
                    len(gdata[frames[-1].group][0]) - 1 if frames else None
                )
                frames.append(_Frame(len(gdata), value, cur))
                gdata.append(
                    [[(idx, name, rest, value, live)], None, parent, pbranch]
                )
                live_after = live
            elif not frames:
                bad.append(
                    Span(0, orgend(dir_end), f"#{name} with no #if before it")
                )
            else:
                fr = frames[-1]
                g = gdata[fr.group]
                around = fr.parent_live
                if name == "endif":
                    g[1] = idx
                    frames.pop()
                    live_after = fr.parent_live
                else:
                    if fr.else_seen:
                        g.append("after #else")
                    if name == "else":
                        value: "bool | None" = True
                        fr.else_seen = True
                    elif name == "elif":
                        value = _int_const(list(rest))
                    else:
                        value = None
                    fr.values.append(value)
                    live = _and_live(fr.parent_live, _branch_live(fr.values))
                    g[0].append((idx, name, rest, value, live))
                    live_after = live
        toks.append(
            make("directive", dir_start, dir_end, around, idx, tuple(parts))
        )
        cur = live_after

    i = 1 if s.startswith("\ufeff") else 0  # a BOM at the start is a gap
    while i < n:
        m = _TOKEN_RE.match(s, i)
        if m is None:
            break  # only blanks are left
        kind = m.lastgroup
        i, j = m.start(kind), m.end()
        if kind == "nl":
            if in_dir:
                finish_directive()
                in_dir = False
            has_token = False
            i = j
            continue
        if kind == "bc":
            k = s.find("*/", i + 2)
            j = n if k < 0 else k + 2
            tok = make("comment", i, j, cur, None if in_dir else len(toks))
            if k < 0:
                flag(i, j, "an unterminated comment")
        elif kind == "lc":
            tok = make("comment", i, j, cur, None if in_dir else len(toks))
        elif (
            kind == "p"
            and not in_dir
            and not has_token
            and m.group(kind) in ("#", "%:")
        ):
            in_dir, dir_start, dir_end = True, i, j
            dir_name, after_name = None, 0
            parts = [make("punct", i, j, cur)]
            has_token = True
            i = j
            continue
        else:
            has_token = True
            tkind = "other"
            if (
                in_dir
                and dir_name in _INCLUDES
                and after_name == 0
                and s[i] in '<"'
                and cur is not False
            ):
                # gcc reads an #include name only where it includes: not
                # in a skipped group, where the name is ordinary tokens
                hm = _HEADER[s[i]].match(s, i)
                if hm:
                    j, tkind = hm.end(), "header"
                    risk = _HEADER_RISK[s[i]].search(s, i + 1, j - 1)
                    if cur is None and risk:
                        # read as tokens, a comment in it may run on
                        end = j
                        if risk.group() == "/*":
                            k = s.find("*/", risk.end())
                            end = n if k < 0 else max(j, k + 2)
                        flag(
                            i,
                            end,
                            "an #include name that a skipped "
                            "group reads as other tokens",
                        )
            if tkind == "header":
                pass
            elif kind == "num":
                tkind = "number"
                if "$" in m.group(kind):
                    flag(
                        i,
                        j,
                        "a number holding `$`: gcc reads one token, clang two",
                    )
                if _SEPARATOR_RE.match(s, j):
                    flag(
                        i,
                        j + 1,
                        "a C23 digit separator: every supported "
                        "standard reads a character literal here",
                    )
            elif kind == "id":
                tkind = "ident"
                word = m.group(kind)
                q = s[j] if j < n else ""
                if q == '"' and rd.raw and word in _RAW_PREFIXES:
                    j = _raw_string(s, j, n, ostart, i, flag)
                    tkind = "string"
                    gnu_only = True
                elif (q == '"' and word in rd.str_prefixes) or (
                    q == "'" and word in rd.chr_prefixes
                ):
                    open_ = j
                    gnu_only = gnu_only or word != "L"
                    j = _BODY[q].match(s, j + 1).end()
                    tkind = "string" if q == '"' else "char"
                    if j == open_ + 1 or s[j - 1] != q:
                        _unterminated(flag, i, j, q, in_dir, cur)
                else:
                    _check_ident(word, i, j, flag)
            elif kind == "q":
                q = s[i]
                j = _BODY[q].match(s, i + 1).end()
                tkind = "string" if q == '"' else "char"
                if j == i + 1 or s[j - 1] != q:
                    _unterminated(flag, i, j, q, in_dir, cur)
            elif kind == "p":
                tkind = "punct"
                if s.startswith("::", i):
                    flag(
                        i,
                        i + 2,
                        "`::`: gcc reads two colons before C23, "
                        "clang one token",
                    )
            elif s[i] == "\\":
                if not in_dir and cur is not False:
                    flag(i, j, "a stray backslash")
            tok = make(tkind, i, j, cur, None if in_dir else len(toks))
        if in_dir:
            if tok.kind != "comment":
                if dir_name is None:
                    dir_name = tok.logical if tok.kind == "ident" else ""
                else:
                    after_name += 1
            parts.append(tok)
            dir_end = j
        else:
            toks.append(tok)
        i = j
    if in_dir:
        finish_directive()
    for fr in frames:
        bad.append(
            Span(
                toks[gdata[fr.group][0][0][0]].start,
                len(text),
                "an #if that is never closed",
            )
        )
    out: "list[Group]" = []
    for g in gdata:
        branches = tuple(Branch(*b) for b in g[0])
        out.append(Group(branches, g[1], g[2], g[3]))
        if len(g) > 4:
            bad.append(
                Span(
                    toks[branches[0].directive].start,
                    toks[g[1]].end if g[1] is not None else len(text),
                    "an #else or #elif after the #else of its group",
                )
            )
    return _Scan(toks, out, bad, gnu_only)


def _unterminated(flag, a, b, q, in_dir, cur) -> None:
    """Flag a literal a compiler rejects; text it skips is no error."""
    if in_dir or cur is False:
        return
    flag(
        a,
        b,
        "an unterminated string literal"
        if q == '"'
        else "an unterminated character literal",
    )


def _check_ident(word: str, a: int, b: int, flag) -> None:
    """Flag an identifier holding a character the standards read apart."""
    if word.isascii() and "\\" not in word:
        return
    for c in _NON_ASCII_RE.findall(word):
        cp = ord(c)
        if 0xD800 <= cp <= 0xDFFF:
            flag(a, b, "invalid UTF-8")
            return
        if not _safe_ident_char(cp):
            flag(
                a,
                b,
                "a character the supported standards read "
                "differently in an identifier",
            )
            return
    for u in _UCN_RE.findall(word):
        if not _safe_ident_char(int(u[2:], 16)):
            flag(
                a,
                b,
                "a universal character name the supported "
                "standards read differently in an identifier",
            )
            return


def _raw_string(s, j, n, ostart, a, flag) -> int:
    """The end of the raw string whose quote is at *j* (gnu modes).

    c99 reads no raw string, so `_differences` marks every one, to the end
    of the text when it never closes or its delimiter is invalid (it runs
    there). gcc undoes a splice inside a raw string, so one that holds a
    splice may end elsewhere than the spliced text says: that is flagged
    to the end of the text here.
    """
    dm = _RAW_DELIM.match(s, j + 1)
    if not dm:
        return n
    close = ")" + dm.group()[:-1] + '"'
    k = s.find(close, dm.end())
    end = n if k < 0 else k + len(close)
    if ostart is not None and ostart[end - 1] - ostart[a] != end - 1 - a:
        flag(a, n, "a raw string holding a line splice")
    return end


def _differences(a: "list[Tok]", b: "list[Tok]") -> "list[Span]":
    """Spans of the tokens two readings do not share."""

    def key(t: Tok):
        return (
            t.start,
            t.end,
            t.kind,
            t.live,
            tuple((p.start, p.end, p.kind) for p in t.parts),
        )

    ka = {key(t) for t in a}
    kb = {key(t) for t in b}
    out = []
    for toks, other in ((a, kb), (b, ka)):
        for t in toks:
            if key(t) not in other:
                out.append(Span(t.start, t.end, _why_differ(t.text)))
    return out


def _why_differ(spelling: str) -> str:
    if _TRIGRAPH_RE.search(spelling):
        return "a trigraph: c99 reads it, gnu99 does not"
    if "elifdef" in spelling or "elifndef" in spelling:
        return "#elifdef / #elifndef: gnu99 reads it, c99 does not"
    if 'R"' in spelling:
        return "a raw string literal: gnu99 reads one, c99 does not"
    if re.search(r"(?:u8|u|U)[\"']", spelling):
        return "a u, U or u8 prefix: gnu99 reads one, c99 does not"
    return "c99 and gnu99 read this differently"


def _nul_spans(text: str) -> "list[Span]":
    """A NUL, its line and the next: gcc splices across it, clang not."""
    out = []
    for m in re.finditer("\x00", text):
        a = max(text.rfind("\n", 0, m.start()), text.rfind("\r", 0, m.start()))
        nl = _NEWLINE_RE.search(text, m.start())
        nl2 = _NEWLINE_RE.search(text, nl.end()) if nl else None
        b = nl2.start() if nl2 else len(text)
        out.append(Span(a + 1, max(b, m.end()), "a NUL character"))
    return out


def _settle(spans, toks: "list[Tok]", n: int) -> "tuple[Span, ...]":
    """Merge *spans*, each widened over every token it touches."""
    if not spans or n == 0:
        return ()
    starts = [t.start for t in toks]
    ends = [t.end for t in toks]
    cur = sorted(spans)
    while True:
        wide = []
        for sp in cur:
            # every span starts from a token, a line or a directive, so
            # none is empty (the fuzz invariants hold it)
            a, b = sp.start, min(sp.end, n)
            k = bisect.bisect_right(ends, a)  # first token ending after a
            if k < len(toks) and toks[k].start < b:
                a = min(a, toks[k].start)
            k = bisect.bisect_left(starts, b) - 1  # last starting before b
            if k >= 0 and toks[k].end > a:
                b = max(b, toks[k].end)
            wide.append(Span(a, b, sp.reason))
        wide.sort()
        merged: "list[list]" = []
        for sp in wide:
            # one region until every reading agrees again: two spans with
            # no token between them are one
            if merged and (
                sp.start <= merged[-1][1]
                or bisect.bisect_left(starts, merged[-1][1])
                == bisect.bisect_left(starts, sp.start)
            ):
                merged[-1][1] = max(merged[-1][1], sp.end)
                if sp.reason not in merged[-1][2]:
                    merged[-1][2].append(sp.reason)
            else:
                merged.append([sp.start, sp.end, [sp.reason]])
        out = [Span(a, b, "; ".join(r)) for a, b, r in merged]
        if out == cur:
            return tuple(out)
        cur = out


#: `_lex`'s answers by exact text: a pure function, asked once per text
#: per command. Declared per process so `run_cli` empties it between
#: commands, and bounded by the UTF-8 size of the texts it holds, not their
#: number, so a few large texts cannot hold unbounded memory.
_CACHE_BYTES = 8 << 20
_CACHE: "dict[str, Lexed]" = per_process(
    Bounded(_CACHE_BYTES, weigh=lambda t: len(t.encode("utf-8", "replace")))
)


def _lex(text: str) -> Lexed:
    got = _CACHE.get(text)
    if got is None:
        got = _lex_uncached(text)
        _CACHE[text] = got
    return got


def _lex_uncached(text: str) -> Lexed:
    gnu = _scan(text, _GNU)
    bad = list(gnu.bad)
    if gnu.gnu_only or "??" in text:
        c99 = _scan(text, _C99)
        bad += c99.bad
        bad += _differences(gnu.toks, c99.toks)
    if "\x00" in text:
        bad += _nul_spans(text)
    return Lexed(gnu.toks, text, _settle(bad, gnu.toks, len(text)), gnu.groups)


def lex(text: str, include_dead: bool = True) -> Lexed:
    """Tokenize *text* exactly (see the module docstring).

    With ``include_dead=False`` the tokens a constant condition makes dead
    are left out; every other token keeps its ``index``.

    >>> [t.kind for t in lex("a += 0x1p-3; // c")]
    ['ident', 'punct', 'number', 'punct', 'comment']
    >>> lex('int s = "a;').cannot_tell[0].reason
    'an unterminated string literal'
    """
    lx = _lex(text)
    if include_dead:
        return lx
    return Lexed(
        [t for t in lx if t.live is not False],
        text,
        lx.cannot_tell,
        lx.groups,
        lx.all,
    )


def lex_strict(text: str, include_dead: bool = True) -> Lexed:
    """`lex`, raising `Unreadable` for the first region it cannot tell."""
    lx = lex(text, include_dead)
    if lx.cannot_tell:
        sp = lx.cannot_tell[0]
        line = 1 + len(_NEWLINE_RE.findall(text, 0, sp.start))
        raise Unreadable(sp.reason, line, sp.start)
    return lx


_GAP_RE = re.compile(r"(?:[ \t\r\n\f\v\x00]|\\[ \t\f\v\x00]*(?:\r\n|\n|\r))*")


def reassembles(lx: Lexed) -> bool:
    """Whether the tokens and the gaps between them are exactly the text.

    The invariant everything else stands on, over the whole stream: every
    token is the slice its offsets name, starts on the line it says, has
    the index it says, and ends before the next begins; a directive's parts
    do the same inside it, from its first character to its last; and what
    lies between is only whitespace and line splices (and a byte order mark
    at the very start).
    """
    text = lx.text
    line_starts = [0] + [m.end() for m in _NEWLINE_RE.finditer(text)]

    def run(toks, pos: int, end: int, indexed: bool) -> bool:
        for k, t in enumerate(toks):
            if not pos <= t.start < t.end <= end:
                return False
            if text[t.start : t.end] != t.text:
                return False
            if t.line != bisect.bisect_right(line_starts, t.start):
                return False
            if indexed and t.index != k:
                return False
            if _GAP_RE.match(text, pos, t.start).end() != t.start:
                return False
            if t.parts and (
                t.parts[0].start != t.start
                or t.parts[-1].end != t.end
                or not run(t.parts, t.start, t.end, False)
            ):
                return False
            pos = t.end
        return _GAP_RE.match(text, pos, end).end() == end

    start = 1 if text.startswith("\ufeff") else 0
    return run(lx.all, start, len(text), True)


def groups(lx: Lexed) -> "tuple[Group, ...]":
    """The conditional groups of *lx*, by token index, outermost first.

    >>> src = "#if A\\nx\\n#elif 1\\ny\\n#else\\nz\\n#endif\\n"
    >>> (g,) = groups(lex(src))
    >>> [(b.name, b.value, b.live) for b in g.branches], g.close
    ([('if', None, None), ('elif', True, None), ('else', True, False)], 6)
    """
    return lx.groups


def directive_parts(tok: Tok) -> Directive:
    r"""The ``#``, the name and the other tokens of a directive token.

    Every token keeps its exact spelling and original offsets; comments
    stay in *rest*. The name is read through spacing, comments, splices and
    the digraph ``%:``; it is None for the null directive and for a line
    whose first token is no identifier (``# 1 "f.c"``).

    >>> d = directive_parts(lex("#  if /* c */ FOO > 1 \\\n  && BAR\n")[0])
    >>> d.name.text, [t.text for t in d.rest]
    ('if', ['/* c */', 'FOO', '>', '1', '&&', 'BAR'])
    >>> directive_parts(lex("%:define X 1")[0]).name.text
    'define'
    """
    if tok.kind != "directive":
        raise Unreadable("not a directive", tok.line, tok.start)
    rest = list(tok.parts[1:])
    for k, t in enumerate(rest):
        if t.kind == "comment":
            continue
        if t.kind == "ident":
            return Directive(tok.parts[0], t, tuple(rest[:k] + rest[k + 1 :]))
        break
    return Directive(tok.parts[0], None, tuple(rest))


def define_of(tok: Tok) -> Define:
    """The name, parameters and replacement tokens of a ``#define`` token.

    *params* is None for an object-like macro -- one whose name is not
    followed at once by ``(`` -- and the parameter tokens (``...``
    included) for a function-like one. Every token keeps its exact
    spelling and offsets; the replacement keeps comments, and a ``#`` in
    it is the stringizing operator, never a directive. Raises `Unreadable`
    for no ``#define`` or a parameter list gcc rejects.

    >>> d = define_of(lex("#define F(a, b) ((a)+(b))")[0])
    >>> d.name.text, [p.text for p in d.params]
    ('F', ['a', 'b'])
    >>> d = define_of(lex("#define S(x) #x /* s */")[0])
    >>> [t.text for t in d.replacement]
    ['#', 'x', '/* s */']
    >>> define_of(lex("#define F (a)")[0]).params is None
    True
    """
    d = directive_parts(tok)
    if d.name is None or d.name.logical != "define":
        raise Unreadable("not a #define", tok.line, tok.start)
    rest = [t for t in d.rest if t.start > d.name.start]
    while rest and rest[0].kind == "comment":
        rest.pop(0)
    if not rest or rest[0].kind != "ident":
        raise Unreadable("a #define with no name", tok.line, tok.start)
    name, rest = rest[0], rest[1:]
    between = (
        tok.text[name.end - tok.start : rest[0].start - tok.start]
        if (rest)
        else " "
    )
    if not rest or rest[0].canonical != "(" or _SPLICE_RE.sub("", between):
        return Define(name, None, tuple(rest))
    params: "list[Tok]" = []
    want_param = True
    for k in range(1, len(rest)):
        t = rest[k]
        if t.kind == "comment":
            continue
        if t.canonical == ")" and (not want_param or not params):
            return Define(name, tuple(params), tuple(rest[k + 1 :]))
        if want_param and (t.kind == "ident" or t.canonical == "..."):
            params.append(t)
            want_param = False
        elif (
            not want_param
            and t.canonical == ","
            and params[-1].canonical != "..."
        ):
            want_param = True
        else:
            break
    raise Unreadable(
        "an unreadable #define parameter list", tok.line, tok.start
    )


def digest(lx: Lexed, start: int, end: int) -> "str | None":
    r"""The sha256 of the exact text ``[start, end)``, or None.

    gh-3014's record: the characters as spelled, with CRLF read as LF (jm
    always writes LF) and nothing else normalized, so a digest matches
    only the very text it was taken from. None when the span touches a
    region that cannot be told.

    >>> crlf = "int f(void) {\r\n  return 0;\r\n}"
    >>> lf = crlf.replace("\r\n", "\n")
    >>> digest(lex(crlf), 0, len(crlf)) == digest(lex(lf), 0, len(lf))
    True
    >>> digest(lex('f() { "x; }'), 0, 11) is None
    True
    """
    if lx.overlaps_cannot_tell(start, end):
        return None
    body = lx.text[start:end].replace("\r\n", "\n")
    return hashlib.sha256(body.encode("utf-8", "surrogatepass")).hexdigest()


_ESC = {
    "n": 10, "t": 9, "r": 13, "a": 7, "b": 8, "f": 12, "v": 11,
    "\\": 92, "'": 39, '"': 34, "?": 63,
}  # fmt: skip
_HEX = "0123456789abcdefABCDEF"


def string_value(tok: Tok) -> "bytes | None":  # noqa: C901
    r"""The DECODED value of an unprefixed string or character literal.

    For comparing VALUES (a message, an exception name) -- never to show
    who wrote a body (`digest`). None wherever the supported standards
    disagree or a compiler rejects the literal: a prefix (``u8`` is none to
    c99), a raw string, a trigraph, an unknown or GNU-only escape
    (``\e``), an escape out of a byte's range, a universal character name
    below U+00A0 (but ``$``, ``@`` and a backquote) or a surrogate, a
    character literal that is not exactly one byte, an unterminated
    literal. ``\x`` takes every hex digit that follows, so ``"\x1" "2"``
    and ``"\x12"`` differ (`concat_values`).

    >>> string_value(lex('"a\\n\\x41"')[0])
    b'a\nA'
    >>> string_value(lex("'x'")[0])
    b'x'
    >>> [string_value(lex(s)[0]) for s in ('L"x"', "'ab'", '"\\777"')]
    [None, None, None]
    """
    if tok.kind not in ("string", "char"):
        return None
    s = tok.logical
    q = s[0]
    if q not in "\"'" or len(s) < 2 or not s.endswith(q):
        return None
    if _TRIGRAPH_RE.search(s):
        return None
    body = s[1:-1]
    out = bytearray()
    i = 0
    while i < len(body):
        c = body[i]
        if c != "\\":
            try:
                out += c.encode("utf-8")
            except UnicodeEncodeError:
                return None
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
            if j == i + 1 or int(body[i + 1 : j], 16) > 0xFF:
                return None
            out.append(int(body[i + 1 : j], 16))
            i = j
        elif e in "01234567":
            j = i
            while j < len(body) and j < i + 3 and body[j] in "01234567":
                j += 1
            v = int(body[i:j], 8)
            if v > 0xFF:
                return None
            out.append(v)
            i = j
        elif e in "uU":
            width = 4 if e == "u" else 8
            digits = body[i + 1 : i + 1 + width]
            if len(digits) != width or any(d not in _HEX for d in digits):
                return None
            cp = int(digits, 16)
            if (cp < 0xA0 and cp not in (0x24, 0x40, 0x60)) or (
                0xD800 <= cp <= 0xDFFF or cp > 0x10FFFF
            ):
                return None
            out += chr(cp).encode("utf-8")
            i += 1 + width
        else:
            return None
    if q == "'" and len(out) != 1:
        return None
    return bytes(out)


def concat_values(toks) -> "bytes | None":
    r"""The value of adjacent unprefixed string literals, as C joins them.

    Comments between them are skipped; anything else, a literal
    `string_value` cannot read, or no literal at all answers None.

    >>> concat_values(lex('"\\x1" "2"')) == string_value(lex('"\\x12"')[0])
    False
    >>> concat_values(lex('"a" /* c */ "b"')), concat_values([])
    (b'ab', None)
    """
    out = b""
    seen = False
    for t in toks:
        if t.kind == "comment":
            continue
        v = string_value(t) if t.kind == "string" else None
        if v is None:
            return None
        out += v
        seen = True
    return out if seen else None
