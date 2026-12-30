"""_docstring.py — derive Python docstrings from C header Doxygen comments.

The sacred ``<obj>_core.h`` carries hand-written Doxygen (``@brief``,
``@param``, ``@return``, plus free-text body paragraphs). jm treats that
header as the single source of truth for documentation: this module parses
those comment blocks and the binding/stub generators turn them into
numpy-style Python docstrings.

Two responsibilities:

1. :func:`extract_doc_blocks` — map each declared C function name in a header
   to the raw ``/** ... */`` block nearest above it (see ``_DOC_GAP``).
   Shared by ``apply`` (which re-derives on every run) and ``bind``.
2. :func:`parse_doxygen_block` — turn one raw block into a structured
   :class:`DoxyBlock` (summary, body, params, return), tolerant of partial or
   malformed tags. Returns ``None`` when the block carries no real content
   (e.g. the trivial ``@brief <name>.`` template jm itself scaffolds), so the
   generators fall back to their name-based stubs until a human writes docs.

The renderers (:func:`render_numpy_method_doc` etc.) emit only prose — the
caller owns Python type annotations and the synthesized doctest ``Examples``
block, so type mapping stays in ``_stubs``/``_context`` where it already lives.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field, replace as dc_replace
from typing import Collection, Iterator, NamedTuple, Sequence


def extract_doctests(text: str) -> list[str]:
    """Return every triple-quoted docstring in *text* that contains a doctest.

    Used by the doctest gate to harvest the synthesized ``Examples`` blocks
    from a generated ``.pyi`` (or any source) so they can be validated and,
    against a built extension, executed. A "doctest" here is any docstring
    containing a ``>>>`` prompt.
    """
    out: list[str] = []
    # Triple-double-quoted docstrings (what the stub generator emits).
    for m in re.finditer(r"\"\"\"(.*?)\"\"\"", text, re.DOTALL):
        body = m.group(1)
        if ">>>" in body:
            out.append(body)
    return out


# Inline markup that reduces to its argument. Both Doxygen command prefixes
# are accepted (``@p`` and ``\p`` are the same command). The trailing
# whitespace requirement is what keeps ``@parameter`` from being read as
# ``@p`` + ``arameter``.
_INLINE_TAG_RE = re.compile(r"[@\\](?:ref|[pcaeb])[ \t]+")


def _strip_doxy_inline(text: str) -> str:
    """Drop Doxygen inline reference markers, keeping their argument.

    ``@p name`` / ``@c name`` / ``@a name`` / ``@e name`` / ``@b name`` and
    ``@ref name`` are parameter/code/emphasis references that read as noise in
    a Python docstring (``"length @p code_len"`` → ``"length code_len"``).

    The marker is removed whatever follows it (gh-641). The previous form
    matched only a bare ``\\w+`` argument, so every idiomatic non-word usage
    survived verbatim into the rendered docstring — ``@c -1``, ``@c "A"``
    (doppler's BLUE-keyword idiom), ``@c +/-10^(clip_db/20)``. Doxygen's own
    rule is "mark the next *token* as code", which has never been restricted
    to identifiers.
    """
    return _INLINE_TAG_RE.sub("", text)


@dataclass
class DoxyBlock:
    """Structured contents of one Doxygen ``/** ... */`` comment.

    Attributes
    ----------
    brief : str
        One-line summary (from ``@brief``, or the lead text of a single-line
        block, or the first body line when neither is present).
    body : list of str
        Extended-description paragraphs that follow the brief and precede the
        first ``@param``/``@return`` tag. Blank-line separated.
    params : list of tuple(str, str)
        ``(name, description)`` in declaration order. Descriptions may have
        been joined from continuation lines.
    returns : str
        ``@return`` / ``@returns`` text (empty if absent).
    examples : list of str
        Verbatim interior lines of every ``@code`` / ``@endcode`` block, in
        order, ready to render as a doctest ``Examples`` section.
    param_dirs : dict
        ``{name: direction}`` for any ``@param[in]`` / ``@param[out]`` /
        ``@param[in,out]`` that carried a direction specifier (gh-650).
        Absent from the mapping when the ``@param`` had no bracket group.
    tags : list of tuple(str, str)
        ``(command, text)`` for every recognised command with no structured
        destination — ``@note``, ``@warning``, ``@see``, ``@retval``, and the
        rest. Quarantined here rather than discarded (gh-641): holding them
        keeps them out of the rendered prose today, and leaves gh-652 a
        rendering-only change when they gain numpy sections.
    verbatim : list of str
        An authored docstring that IS the whole text, as
        `authored_doc_lines` lays it out (gh-2498). Non-empty only on a
        block `verbatim_block` built, which a view puts over its parent's
        header block for a member whose ``doc`` it overrides. Both
        renderers return it as written: no section from any other field,
        no generated ``Parameters`` / ``Returns`` / ``Raises``, and no
        synthesized example after it.
    """

    brief: str = ""
    body: list[str] = field(default_factory=list)
    params: list[tuple[str, str]] = field(default_factory=list)
    returns: str = ""
    examples: list[str] = field(default_factory=list)
    param_dirs: dict[str, str] = field(default_factory=dict)
    tags: list[tuple[str, str]] = field(default_factory=list)
    verbatim: list[str] = field(default_factory=list)

    def param_desc(self, name: str) -> str | None:
        """Return the description for parameter *name*, or ``None``.

        Descriptions are already cleaned of Doxygen inline word-references at
        parse time (see ``_strip_doxy_inline``).
        """
        for pname, desc in self.params:
            if pname == name:
                return desc
        return None


# jm's own scaffolder emits "@param name  Initial name (default: X)." — the
# canonical shape (see _context/_state.py) a hand-edited header is expected
# to preserve or update in place (gh-442).
_HEADER_DEFAULT_RE = re.compile(r"\(default:\s*([^)]+?)\)\.?\s*$")


def class_import_path(pkg: str, module_dir: str = "") -> str:
    """The dotted, importable path a generated class lives at.

    A **standalone** object lands at ``<pkg>/<obj>.so`` and imports as
    ``from <pkg> import <Component>``; a **module** object is re-exported by
    its module's package and needs that segment. *module_dir* is that
    package's directory below ``src/<pkg>/`` -- always
    `_config.module_package_resolved`'s answer, ``""`` for a standalone
    object -- and ``/`` separates a nested one (``dsp/filters``).

    Never pass the module **id**. It names the class's package only while
    the module declares no ``package`` (gh-523); with one, every import jm
    wrote from the id named a module that does not hold the class
    (gh-2054).

    This exists because thirteen call sites built the line inline and only
    one of them asked the question (gh-1208): every synthesized doctest in a
    module component's ``_ext`` fragment named ``from <pkg> import <C>`` and
    could not import, while the ``.pyi`` for the same methods was right.

    Examples
    --------
    >>> class_import_path("commz")
    'commz'
    >>> class_import_path("commz", "dsp")
    'commz.dsp'
    >>> class_import_path("commz", "dsp/filters")
    'commz.dsp.filters'
    >>> class_import_path("", "dsp/filters")
    'dsp.filters'
    """
    seg = (module_dir or "").replace("/", ".").strip(".")
    if pkg and seg:
        return f"{pkg}.{seg}"
    return pkg or seg


def class_import_line(pkg: str, Component: str, module_dir: str = "") -> str:
    """``from <path> import <Component>`` — a synthesized doctest's first line.

    The one spelling, so the ``.pyi`` and the runtime ``__doc__`` faces of the
    same method cannot disagree about where the class is importable from.
    *module_dir* is as for :func:`class_import_path`.

    Examples
    --------
    >>> class_import_line("commz", "Counter")
    'from commz import Counter'
    >>> class_import_line("commz", "Counter", "dsp")
    'from commz.dsp import Counter'
    """
    return f"from {class_import_path(pkg, module_dir)} import {Component}"


def import_demo_lines(import_line: str, indent: str = "    ") -> list[str]:
    """A doctest's ``>>> from <path> import <Class>``, held to 79 columns.

    *import_line* is :func:`class_import_line`'s. gh-2514: a long package
    path and class name put the doctest's import line past 79 columns in a
    ``.pyi``. Past it, the import is parenthesised and continued with
    ``...``, which a doctest runs as one statement -- the same wrapped form
    the scaffold's own imports take (:func:`_object._fmt_from_import`).

    >>> import_demo_lines("from p import Fir")
    ['    >>> from p import Fir']
    >>> long = import_demo_lines("from p.m import " + "X" * 70)
    >>> [ln.strip()[:3] for ln in long]
    ['>>>', '...', '...']
    >>> long[0].endswith("import (") and long[2].endswith(")")
    True
    """
    line = f"{indent}>>> {import_line}"
    if len(line) <= STUB_TARGET_WIDTH:
        return [line]
    head, _, name = import_line.rpartition(" import ")
    return [
        f"{indent}>>> {head} import (",
        f"{indent}...     {name},",
        f"{indent}... )",
    ]


_NP_USE_RE = re.compile(r"\bnp\.")
_NP_IMPORT_LINE = "    >>> import numpy as np"


def ensure_np_import(lines: list[str]) -> list[str]:
    """Add ``>>> import numpy as np`` to a synthesized demo that needs it.

    gh-2844. A constructor example for an object with an array init-param
    spells ``W(h=np.zeros(1, dtype=np.float32))``, but each demo builder
    decided on its own whether to import numpy -- by whether the METHOD
    took an array, not by whether the example USED ``np``. ``step`` of a
    scalar object read ``NameError: name 'np' is not defined`` as a
    doctest. This is the one answer: when any line of the demo reads
    ``np.`` and nothing imports it first, the import goes in once, just
    before the first statement that uses it (so after a package import,
    and never between a ``>>>`` line and its ``...`` continuation).

    Parameters
    ----------
    lines : list of str
        Doctest lines at the docstring's 4-space indent; prose lines
        without a prompt are ignored.

    Returns
    -------
    list of str
        *lines* unchanged when no ``np.`` is used or numpy is already
        imported ahead of its first use; otherwise a copy with the import.

    Examples
    --------
    >>> ensure_np_import(["    >>> obj = W(h=np.zeros(1))"])
    ['    >>> import numpy as np', '    >>> obj = W(h=np.zeros(1))']
    >>> ensure_np_import(["    >>> x = 1"])
    ['    >>> x = 1']
    >>> ok = ["    >>> import numpy as np", "    >>> np.zeros(1)"]
    >>> ensure_np_import(ok) == ok
    True
    """
    start = None  # index of the ">>>" line opening the current statement
    for i, ln in enumerate(lines):
        body = ln.lstrip()
        if body.startswith(">>>"):
            start = i
            if body == ">>> import numpy as np":
                return lines
        elif not body.startswith("..."):
            continue
        if _NP_USE_RE.search(body) and start is not None:
            return [*lines[:start], _NP_IMPORT_LINE, *lines[start:]]
    return lines


def ctor_demo_lines(Component: str, py_create_args: str) -> list[str]:
    """The ``>>> obj = Component(...)`` demo, wrapped if it does not fit.

    gh-744. A component with many init-params produced a 257-column example
    line (doppler's ``MpskReceiver``). Unlike an author's ``@code`` block --
    which jm preserves byte-for-byte, trailing comment alignment and all --
    this line is jm's own, so jm owns its width.

    A doctest continues with ``...``, so the wrapped form is still a runnable
    example and still one statement. Shown here with the prompts spelled out
    rather than as a live block, since this illustrates the *output* and is
    not itself an example to run::

        [PS1] obj = Thing(
        [PS2]     alpha=1,
        [PS2]     beta=2,
        [PS2] )

    where ``[PS1]`` is ``>>>`` and ``[PS2]`` is ``...``.

    Parameters
    ----------
    Component : str
        Class name to construct.
    py_create_args : str
        Rendered keyword arguments, comma-separated.

    Returns
    -------
    list of str
        Doctest lines at the class docstring's 4-space indent.

    gh-2514: every synthesized doctest that constructs the object -- the
    class docstring's and each method's -- goes through this one.
    """
    from ._pyfmt import _split_top_level

    flat = f"    >>> obj = {Component}({py_create_args})"
    if len(flat) <= STUB_TARGET_WIDTH:
        return [flat]
    parts = _split_top_level(py_create_args)
    if not parts:
        # One argument goes on a line of its own when that fits (gh-2514):
        # a long class and parameter name passed 79 columns with just one.
        # One too long even there is left readable on the one line.
        if len(f"    ...     {py_create_args},") > STUB_TARGET_WIDTH:
            return [flat]
        parts = [py_create_args]
    return (
        [f"    >>> obj = {Component}("]
        + [f"    ...     {p}," for p in parts]
        + ["    ... )"]
    )


def header_default(desc: str | None) -> str | None:
    """Extract the trailing ``(default: X)`` value from a ``@param`` description.

    Returns ``None`` when *desc* is absent or carries no recognizable
    ``(default: ...)`` suffix — best-effort by design (gh-442): a header
    that documents its default in some other shape is silently skipped
    rather than misparsed.
    """
    if not desc:
        return None
    m = _HEADER_DEFAULT_RE.search(desc)
    return m.group(1).strip() if m else None


# A body line whose line break carries meaning: a markdown bullet or numbered
# list item, a table row, or a `@li`/`@arg` list entry. Joining these into a
# flowing paragraph destroys the structure the author wrote (gh-653).
_STRUCTURED_RE = re.compile(
    r"^(?:[-*+]\s+"  # - bullet   * bullet   + bullet
    r"|\d+[.)]\s+"  # 1. numbered   2) numbered
    r"|\|"  # | table | row |
    r"|[@\\](?:li|arg)\b)"  # @li / @arg list entry
)


# A numbered marker specifically. Bullets, tables and `@li` can only ever be
# markers; `N.` / `N)` at line-start is ambiguous, because 79-col wrapping in
# a C header lands one there whenever a sentence closes a parenthetical
# (gh-717): "…the carrier phase restart at\n0) and clears…".
_NUMBERED_RE = re.compile(r"^\d+[.)]\s")


def is_structured_line(line: str) -> bool:
    """True when *line*'s break is load-bearing and must not be re-flowed.

    Shape only — whether a *numbered* marker really starts a list also
    depends on what precedes it, which is :func:`starts_list_item`'s job.

    >>> [is_structured_line(s) for s in ("- a", "1. b", "| c |", "prose")]
    [True, True, True, False]
    """
    return bool(_STRUCTURED_RE.match(line.strip()))


def starts_list_item(stripped: str, prose: list[str], in_block: bool) -> bool:
    """True when *stripped* opens a list item here, given what came before.

    gh-717. ``is_structured_line`` answers "does this look like a marker?".
    That is enough for a bullet, a table row or a ``@li``, none of which
    occurs mid-sentence. It is *not* enough for ``N.`` / ``N)``: a C header
    wrapped to 79 columns puts a numbered marker at line-start every time a
    sentence closes a parenthetical, and jm was splitting the sentence in
    half around it --

        Zeroes both sample clocks (so `elapsed_s` and the carrier phase
        restart at
        0) and clears the resampler's delay line and fractional accumulator.

    So a numbered marker counts only where a list could actually begin: at
    the start of the body, after a blank line, immediately after a lead-in
    line ending in ``:``, or continuing a numbered run already open. Prose
    that merely happens to wrap onto a digit does none of those.

    The ``:`` lead-in clause is what keeps the common authored shape working
    without demanding a blank line the author never wrote::

        Modes:
        1. fast
        2. slow

    Parameters
    ----------
    stripped : str
        The candidate line, already stripped.
    prose : list of str
        Prose lines accumulated since the last break; empty means the
        candidate is at a paragraph boundary.
    in_block : bool
        Whether a structured block is already open.

    Examples
    --------
    >>> starts_list_item("- fast", ["Modes are:"], False)
    True
    >>> starts_list_item("1. fast", [], False)
    True
    >>> starts_list_item("1. fast", ["Modes:"], False)
    True
    >>> starts_list_item("0) and clears the delay line.", ["restart at"], False)
    False
    """
    if not is_structured_line(stripped):
        return False
    if not _NUMBERED_RE.match(stripped):
        return True  # a bullet/table/@li marker is never mid-sentence
    if in_block or not prose:
        return True
    return prose[-1].rstrip().endswith(":")


def group_paragraphs(lines: list[str]) -> list[str]:
    """Join a list of body *lines* into paragraphs, preserving structure.

    Consecutive non-blank prose lines become one space-joined paragraph; blank
    lines separate paragraphs. That is what makes multi-line Doxygen prose
    render as flowing text rather than one short line per source line.

    **Structured lines are exempt** (gh-653). A markdown bullet list, a
    numbered list, a pipe table or a ``@li``/``@arg`` entry carries meaning in
    its line breaks, and joining them produced
    ``"- fast: low quality - slow: high quality"`` — one run-on line that reads
    as neither prose nor a list. doppler measured **28** headers with bullet
    lists and **5** with tables, the lists typically enumerating modes or flags
    for an enum-valued parameter, which is exactly where a reader most needs
    the structure.

    A structured run is returned as a single paragraph with its newlines
    intact; the renderers emit any paragraph containing a newline verbatim
    rather than re-wrapping it, so the two halves cannot disagree about what
    counts as structure.

    Examples
    --------
    >>> group_paragraphs(["one", "two"])
    ['one two']
    >>> group_paragraphs(["- fast: low", "- slow: high"])
    ['- fast: low\\n- slow: high']
    >>> group_paragraphs(["Modes:", "- fast", "- slow"])
    ['Modes:', '- fast\\n- slow']
    """
    paras: list[str] = []
    prose: list[str] = []
    block: list[str] = []
    item_indent: int | None = None  # indent of the open list item, if any

    def _flush() -> None:
        nonlocal item_indent
        if prose:
            paras.append(" ".join(prose))
            prose.clear()
        if block:
            paras.append("\n".join(block))
            block.clear()
        item_indent = None

    for ln in lines:
        stripped = ln.strip()
        indent = len(ln) - len(ln.lstrip())
        if not stripped:
            _flush()
            continue
        if starts_list_item(stripped, prose, bool(block)):
            if prose:  # prose then a list: separate paragraphs
                paras.append(" ".join(prose))
                prose.clear()
            block.append(stripped)
            item_indent = indent
        elif block and item_indent is not None and indent > item_indent:
            # gh-717: a more-indented, marker-less line is the previous
            # item's own wrapped text (commonmark calls this a lazy
            # continuation). Emitting it as a standalone paragraph tore one
            # bullet into a bullet plus an orphan, which is what a 79-col
            # header guarantees for any item longer than a line.
            block[-1] = f"{block[-1]} {stripped}"
        else:
            if block:  # list then prose: the list ends here
                paras.append("\n".join(block))
                block.clear()
                item_indent = None
            prose.append(stripped)
    _flush()
    return paras


# A C declaration line we can attribute a preceding comment to. Captures the
# function name from ``[qualifiers] ret  name(...)``. Deliberately loose: we
# only need the identifier immediately before the '('. The terminator is `;`
# (a prototype) OR `{` (an inline definition in the header, e.g. a
# JM_FORCEINLINE step()/execute body) — gh-385.
_DECL_NAME_RE = re.compile(
    r"^[^/{}#]*?\b([A-Za-z_][A-Za-z0-9_]*)\s*\([^;{]*\)\s*[;{]",
    re.MULTILINE | re.DOTALL,
)

# What may sit BETWEEN a doc comment and the declaration it documents
# (gh-2653). Doxygen's rule, and the one place jm states it: whitespace,
# ORDINARY comments and preprocessor directives are skipped; anything else
# ends the binding. Every doc binder concatenates this string rather than restating it,
# so the function binders and the struct binder cannot disagree.
#
# Before, only whitespace was skipped. A preprocessor line was tolerated by
# accident -- the declaration match swallowed it -- and an ordinary comment
# was not tolerated at all, so this header, made includable from C++, lost
# its docstring with no message and turned doppler's drift-check red:
#
#     /** @brief Square-clip a complex sample. */
#     #ifdef __cplusplus
#       /* From C++ this calls the out-of-line copy. */
#       float _Complex dp_square_clip (float _Complex y, float lin);
#     #else
#
# Each alternative is one whole item, and they begin with distinct characters
# (whitespace, `/*`, `//`, `#`, `extern`), so the repetition cannot split one item into
# two. That matters: Python 3.9 has no atomic groups, and an ambiguous gap
# would backtrack exponentially on a header where the binding then fails.
#
# - An ordinary block comment is `/*` NOT followed by `*` or `!`; `/**/` is
#   the one `/**` spelling that is ordinary (it is empty), so it is listed.
# - An ordinary line comment is `//` not followed by `!` or by exactly one
#   more `/`. A `////` ruler is allowed through: it is not documentation
#   (see `_RULER_ONLY_RE`). The `(?=\n|\Z)` pins the comment to the end of
#   its line, so a `#` inside it can never be re-read as a directive.
# - A directive runs to the end of its line, with backslash continuations.
#   `#define` is NOT skipped: a macro is a documentable entity in its own
#   right, so Doxygen gives the block to the macro and the function after it
#   gets nothing. Skipping it would hand a macro's docs to that function --
#   which is what the old incidental tolerance did.
# - A linkage-spec opener, `extern "C" {`, is skipped: Doxygen ignores it
#   when binding a doc to the declaration after it, and it is the C++
#   half of the same "includable from C++" shape. The braced form only --
#   `extern "C" int f(void);` is a declaration and the decl match keeps it.
#   The `#ifdef __cplusplus` guard around it is a directive, already above.
#
# A doc comment (`/**`, `/*!`, `///`, `//!`) is none of these, so a SECOND
# doc block still ends the binding and the nearest block wins (gh-666).
_DOC_GAP = (
    r"(?:\s"
    r"|/\*(?![*!])(?:(?!\*/)[\s\S])*\*/"
    r"|/\*\*/"
    r"|//(?!!|/(?!/))[^\n]*(?=\n|\Z)"
    r"|\#(?![ \t]*define\b)(?:[^\n\\]|\\[\s\S])*(?=\n|\Z)"
    r'|extern[ \t]*"C"\s*\{'
    r")*"
)

# A SINGLE comment block (the inner pattern forbids ``*/`` so it can't bridge
# across an intervening block — e.g. the file-level ``@file`` header) that is
# followed by a function declaration *or* an inline definition, with only a
# `_DOC_GAP` between (the decl must not itself start a comment). The
# trailing `[;{]` matches a prototype's `;` or an inline body's opening `{`
# (gh-385); the `(…)` requirement before it keeps `typedef struct { … }` and
# other brace blocks without a parameter list from matching.
#
# The decl body excludes `/` so the run cannot cross into a *following*
# comment, and its first character excludes whitespace so it starts on a real
# token. Without both, two adjacent blocks bound the FIRST one to the
# declaration: the decl could begin with the newline after `*/` and then
# swallow the whole second comment, which contains no `;{}` to stop it. That
# made a hand-written block placed above jm's scaffold skeleton silently lose
# to the skeleton (gh-666) — the exact authored-prose-dropped failure the
# derivation contract exists to prevent. Doxygen binds the NEAREST preceding
# block; so does this now. `*` must stay allowed — every pointer parameter
# has one.
#
# gh-654: the opener accepts `/*!` as well as `/**`. Doxygen treats the two as
# the same construct, and a header written with `/*!` derived NOTHING — no
# error, no warning, just a member documented in C and undocumented in Python.
#
# `(?!<)` is a fix, not a widening: `/**<` is a *trailing member doc* (gh-671),
# and the opener matched it. A member doc separated from a following
# declaration by whitespace alone was therefore extracted as that function's
# block, so `int taps; /**< Number of filter taps. */` above a declaration gave
# it the brief `< Number of filter taps.` — the stray `<` reaching both faces.
#
# The decl's first character also excludes `#` (gh-2653): a directive is the
# gap's to skip or to stop at, never the start of a declaration. That is what
# makes `#define` end the binding instead of being swallowed into the decl.
_DECL_TAIL = r"(?P<decl>[^;{}/*\s#][^;{}/]*?\([^;{}/]*\)\s*[;{])"
_DOC_BLOCK = r"(?P<raw>/\*[*!](?!<)(?:(?!\*/)[\s\S])*?\*/)"
_BLOCK_THEN_DECL_RE = re.compile(
    _DOC_BLOCK + _DOC_GAP + _DECL_TAIL,
    re.DOTALL,
)

# A doc block and the gap after it, with nothing required to follow: its end
# is where the documented construct must begin. The struct binder looks a
# definition's start up in these ends (gh-2653), so it skips exactly what
# the function binders skip.
_BLOCK_THEN_GAP_RE = re.compile(_DOC_BLOCK + _DOC_GAP, re.DOTALL)

# The line-comment spelling of the same thing: a run of `///` or `//!` lines
# immediately above a declaration. `(?!<)` again excludes the trailing
# member-doc forms, which belong to whatever is declared on their own line and
# must not be read as a block for the NEXT one.
#
# A run is consecutive lines with no blank between them, matching how Doxygen
# reads them; the run then binds to the declaration the same way a block does.
_LINE_RUN_THEN_DECL_RE = re.compile(
    r"(?P<raw>(?:^[ \t]*//[/!](?!<)[^\n]*\n)+)" + _DOC_GAP + _DECL_TAIL,
    re.MULTILINE | re.DOTALL,
)

# A run of nothing but slashes is a section ruler, not documentation. The
# block forms cannot produce this shape, so it arrives only with the line
# forms -- and `////////` sitting above a declaration is a common enough C
# house style that taking it literally would give that function a brief made
# of punctuation.
_RULER_ONLY_RE = re.compile(r"^[/\s]*$")


def _decl_name(decl: str) -> str | None:
    """Extract the function identifier from a C declaration fragment."""
    terminated = decl if decl[-1:] in ";{" else decl + ";"
    m = _DECL_NAME_RE.search(terminated)
    return m.group(1) if m else None


def extract_doc_blocks(header_text: str) -> dict[str, str]:
    r"""Map each documented C function name to its raw ``/** ... */`` block.

    A declaration is documented by the NEAREST doc comment above it, the
    way Doxygen binds one. Between the two, whitespace, ordinary (non-doc)
    comments and preprocessor directives other than ``#define`` are skipped
    (``_DOC_GAP``, gh-2653); anything else -- a second doc comment, a
    ``#define``, another declaration -- ends the binding, and the
    declaration is left out. The raw block text retains the ``/** ... */``
    delimiters so callers can hand it straight to
    :func:`parse_doxygen_block`.

    Parameters
    ----------
    header_text : str
        Full contents of a ``<obj>_core.h``.

    Returns
    -------
    dict
        ``{c_function_name: raw_block_including_delimiters}``.

    Examples
    --------
    An ordinary comment and a C++ guard between the block and the
    prototype do not break the binding -- the header shape gh-2653 reported:

    >>> h = (
    ...     "/** @brief Clip. */\n"
    ...     "#ifdef __cplusplus\n"
    ...     "  /* From C++ this calls the out-of-line copy. */\n"
    ...     "  float clip (float y);\n"
    ...     "#endif\n"
    ... )
    >>> extract_doc_blocks(h)
    {'clip': '/** @brief Clip. */'}

    A ``#define`` is documentable itself, so the block is the macro's and
    the function after it is undocumented:

    >>> extract_doc_blocks("/** @brief Max. */\n#define M 1\nint f(void);")
    {}
    """
    out: dict[str, str] = {}
    for pattern in (_BLOCK_THEN_DECL_RE, _LINE_RUN_THEN_DECL_RE):
        for m in pattern.finditer(header_text):
            if _RULER_ONLY_RE.match(m.group("raw")):
                continue
            name = _decl_name(m.group("decl"))
            # A declaration can be preceded by only one comment, so the two
            # patterns cannot disagree about the same name -- but keep the
            # block form authoritative if a header ever manages both.
            if name and name not in out:
                out[name] = m.group("raw")
    return out


# A trailing member doc: the declaration, then `///<` or `/**< ... */` on the
# SAME line. Doxygen calls these "after the member" comments and they are where
# a C author naturally documents a struct field or an enum value. Both opener
# spellings are accepted, as are the `//!<` / `/*!<` variants.
_MEMBER_DOC_RE = re.compile(
    r"^[^/\n]*?\b(?P<name>[A-Za-z_]\w*)\s*"  # the declared name...
    r"(?:\[[^\]]*\])?\s*"  # ...an optional array bound
    r"(?:=[^,;/]*)?\s*"  # ...an optional initialiser (enum values)
    r"[,;]?[ \t]*"  # ...its terminator
    r"(?://[/!]<[ \t]*(?P<line>[^\n]*)"  # `///<` to end of line
    r"|/\*[*!]<[ \t]*(?P<block>.*?)\*/)",  # or `/**< ... */`
    re.MULTILINE | re.DOTALL,
)


def extract_member_docs(header_text: str) -> dict[str, str]:
    """Map each ``///<`` / ``/**<`` trailing member doc to its declared name.

    gh-671. These are "after the member" comments — the form a C author reaches
    for when documenting a struct field or an enum value:

        double phase;      /**< Current phase, radians. */
        int    taps;       ///< Number of filter taps.

    jm turns struct fields into Python properties, so this text is the most
    plausible place a property's documentation already exists. It was invisible
    to derivation, which meant the same sentence had to be re-stated in a
    manifest ``doc=`` or on a getter ``@brief`` and then maintained twice.
    doppler measured 700 of these, ~518 on struct fields, against 369
    properties documented the redundant way.

    Deliberately shallow: the key is the identifier immediately preceding the
    comment on that line, so it works for a field, an enum value, or anything
    else declared one-per-line, without needing to know which construct it sits
    in. Ambiguity is resolved by the caller, which knows whether it is asking
    about a field or an enumerator.

    Returns
    -------
    dict
        ``{name: description}``. A name documented more than once keeps the
        first occurrence, matching the "first declaration wins" reading a
        human would apply.

    Examples
    --------
    >>> extract_member_docs("    double phase;  /**< Phase in radians. */")
    {'phase': 'Phase in radians.'}
    >>> extract_member_docs("    int taps;  ///< Tap count.")
    {'taps': 'Tap count.'}
    >>> extract_member_docs("    FIR_LOW = 0,  ///< Lowpass.")
    {'FIR_LOW': 'Lowpass.'}
    >>> extract_member_docs("    double gain;  /* not a member doc */")
    {}
    """
    out: dict[str, str] = {}
    for m in _MEMBER_DOC_RE.finditer(header_text):
        raw = m.group("line")
        if raw is None:
            raw = m.group("block")
        # A block form may wrap; join it the way the block parser joins prose.
        text = " ".join(
            ln.strip().lstrip("*").strip() for ln in (raw or "").splitlines()
        )
        text = _strip_doxy_inline(text).strip()
        if text:
            out.setdefault(m.group("name"), text)
    # gh-1167: the PRECEDING form, filled in second so a trailing comment on
    # the same member still wins — it is the more specific of the two, and
    # gh-671's behaviour must not change.
    for name, text in _leading_member_docs(header_text).items():
        out.setdefault(name, text)
    return out


#: A doc-comment block that is NOT the trailing form. `(?!<)` is what keeps
#: `/**<` out: that is `extract_member_docs`' other half, and matching it here
#: too would attribute a member's own trailing comment to whatever is declared
#: on the NEXT line.
_LEADING_DOC_RE = re.compile(r"/\*[*!](?!<)(?P<block>.*?)\*/", re.DOTALL)

#: One member declared on one line, ending in `;`. Deliberately refuses any
#: line containing `(` — that excludes function declarations (whose Doxygen is
#: already parsed as a block, and whose parameter name would otherwise be
#: recorded as a struct field) and function-pointer members, whose name is not
#: where this pattern would find it.
_LEADING_DECL_RE = re.compile(
    r"^[ \t]*[A-Za-z_][\w \t*]*?\b(?P<name>[A-Za-z_]\w*)\s*"
    r"(?:\[[^\]]*\])?\s*;[ \t]*$"
)


def _leading_member_docs(header_text: str) -> dict[str, str]:
    """``{name: summary}`` for ``/** ... */`` blocks ABOVE a struct member.

    gh-671 read the trailing form only:

        int span;   /**< Coalescing window, in samples. */

    which is the natural spelling for one short sentence. The moment a field
    needs more than that, a C author writes the block above it instead:

        /** Filter width, in taps.
         *
         * Extended detail that does not fit on the declaration line.
         */
        int width;

    That form was invisible, so a `field = true` property whose documentation
    already existed in the sacred header still fell through to the name stub
    ("Width.") on both faces — and the only way to document it was to restate
    the sentence in a manifest ``doc``, maintained twice and drifting.

    Only the **summary** is taken (the ``@brief``, else the first paragraph).
    That is not a shortcut: a property docstring is rendered as one flowing
    paragraph, so a multi-paragraph block cannot be carried whole by either
    face regardless of where it is written (gh-1154/gh-1164). Taking the
    summary is the whole of what the format can hold.

    Examples
    --------
    >>> _leading_member_docs("/** Tap count. */\\n    int taps;")
    {'taps': 'Tap count.'}
    >>> _leading_member_docs("/** @brief Phase, radians. */\\n  double p;")
    {'p': 'Phase, radians.'}
    >>> _leading_member_docs("/** Sum.\\n *\\n * More. */\\n  int n;")
    {'n': 'Sum.'}

    A function is not a member, and its parameter is not a field:

    >>> _leading_member_docs("/** @brief Maps. */\\nint fmap(int b);")
    {}

    A blank line between the block and its member is ordinary formatting, and
    does not break the association:

    >>> _leading_member_docs("/** Tap count. */\\n\\n    int taps;")
    {'taps': 'Tap count.'}

    An empty block documents nothing, and the member keeps its name stub:

    >>> _leading_member_docs("/** */\\n    int taps;")
    {}
    """
    out: dict[str, str] = {}
    for m in _LEADING_DOC_RE.finditer(header_text):
        rest = header_text[m.end() :]
        # The next non-blank line is the thing this block documents.
        for line in rest.split("\n"):
            if not line.strip():
                continue
            decl = _LEADING_DECL_RE.match(line)
            if decl and "(" not in line:
                blk = parse_doxygen_block(m.group("block"))
                # `parse_doxygen_block` returns None for a block with nothing
                # in it -- an empty `/** */` is legal C and reaching through
                # it raised AttributeError. Found by covering this branch
                # after codecov flagged it as untaken, which is the whole
                # argument for chasing a coverage signal rather than waiving
                # it: the untested path was not merely untested.
                paras = group_paragraphs(blk.body) if blk else []
                summary = (blk.brief if blk else "") or (
                    paras[0] if paras else ""
                )
                # Nothing documented leaves the member to its name stub,
                # which is the right answer.
                if summary:
                    out.setdefault(decl.group("name"), summary.strip())
            break
    return out


# Member docs ride in the same `{name: DoxyBlock}` map the doc-block loaders
# already thread through every generator, under a key a C identifier cannot
# produce. Seven call sites build that map and it reaches the property path
# through several layers; a parallel dict would have to be threaded through all
# of them, and the two are always loaded from the same header at the same time.
_MEMBER_KEY_PREFIX = "<member>"


def inherit_ctor_params(
    doc_blocks: "dict | None", view_ctor: str, parent_ctor: str
) -> dict:
    """*doc_blocks* with the parent's ``@param``s filled into a view's ctor.

    gh-1177. A view's PARAMS inherit from the parent's ``create()``; its
    SUMMARY does not. The asymmetry is the rule and it is not arbitrary: the
    two constructors take the same argument list -- that is what makes a view
    a view -- so the parent's ``@param`` prose describes the view's parameters
    exactly. What differs is what the class IS, which is why gh-648/gh-1160
    give the summary its own source.

    This exists as one function because BOTH faces need it and they are built
    by different modules: `_stubs` renders the `.pyi` from an overlay cfg,
    `_object._make_view_ctx` renders `tp_doc` from the raw blocks. Applying
    the merge in only one of them is how the first cut of this fix left the
    stub carrying the inherited prose and the runtime still showing
    ``<name> constructor parameter.`` -- the two-faces-disagree bug gh-642
    exists to prevent, reintroduced by its own repair.

    A parameter the view's own constructor documents is left alone: the
    specific block wins, exactly as a trailing member doc beats a leading one.
    When the view's constructor carries no Doxygen at all, the merged block
    holds params and NOTHING else, so `authored_class_brief` still finds no
    brief and the summary does not fall back to the parent's.

    Returns *doc_blocks* unchanged (same object) when there is nothing to
    inherit, so the common case allocates nothing.

    Examples
    --------
    >>> par = DoxyBlock(brief="Parent.", params=[("m", "Order M.")])
    >>> out = inherit_ctor_params({"o_create": par}, "o_create_r", "o_create")
    >>> out["o_create_r"].params
    [('m', 'Order M.')]
    >>> out["o_create_r"].brief
    ''
    >>> own = DoxyBlock(brief="Own.", params=[("m", "Mine.")])
    >>> out = inherit_ctor_params(
    ...     {"o_create": par, "o_create_r": own}, "o_create_r", "o_create")
    >>> out["o_create_r"].params
    [('m', 'Mine.')]
    >>> inherit_ctor_params({}, "o_create_r", "o_create")
    {}
    """
    blocks = doc_blocks or {}
    parent = blocks.get(parent_ctor)
    if parent is None:
        return blocks
    own = blocks.get(view_ctor)
    have = {n for n, _ in (own.params if own else ())}
    inherited = [(n, d) for n, d in parent.params if n not in have]
    if not inherited:
        return blocks
    base = own if own is not None else DoxyBlock()
    return {
        **blocks,
        view_ctor: dc_replace(base, params=list(base.params) + inherited),
    }


def name_summary(name: str) -> str:
    """The summary sentence for a member nothing documents: ``Tune gain.``.

    One spelling for every face. It was written out seven times, and the
    copies disagreed in the only way they could -- capitalisation: an
    undocumented method read ``tune.`` in ``help()`` and ``Tune.`` in both
    stubs, and a free function the same (gh-867, then gh-1292 one shape
    over). numpydoc wants the summary capitalised and terminated.

    Examples
    --------
    >>> name_summary("tune_gain")
    'Tune gain.'
    """
    return name.replace("_", " ").capitalize() + "."


def property_doc(
    component: str,
    prop: dict,
    doc_blocks: "dict | None",
    *,
    csym: str,
    enums: "dict | None" = None,
) -> tuple[str, bool]:
    """A property's documentation, and whether it is only its name.

    ONE chain, because there are two readers of it: the binding that emits
    `PyGetSetDef`'s doc slot, and `jm status --docs`, which reports the
    members that fell back to the name. A second copy of the precedence
    would let the report disagree with what jm actually generates -- the
    report's only value is that it does not (gh-1394).

    Precedence: the manifest's ``doc`` > the getter's ``@brief`` > the
    field's own trailing ``/**<`` in this component's state struct > the
    name. gh-1300: the field's OWN struct, never a same-named field in
    whatever the header includes -- that inheritance gave doppler's
    `IMDMeasure.rbw_hz` a different record's formula.

    gh-2388: for a property bound to an ``[[enum]]`` (*enums* is
    ``C.enums(cfg)``) the struct member's comment is not used: it describes
    the C ``int`` (``0 little, 1 big.``) beside a ``Literal["le", "be"]``
    return, which is the defect gh-2379 closed for a parameter. The choices
    take that rung -- the same sentence, from `enum_param_desc` -- and the
    manifest ``doc`` and the getter's ``@brief``, both authored for the
    property, still outrank it. Such a property is still reported as
    undocumented (the second element), since the choices are generated, not
    written: ``jm status --docs`` keeps asking for a ``doc``.

    Returns
    -------
    tuple of (str, bool)
        The text, and ``True`` when it is the name-derived stub -- i.e.
        nothing documents this property yet.

    Examples
    --------
    >>> property_doc("psd", {"name": "nfft", "doc": "Transform length."}, {},
    ...              csym="psd")
    ('Transform length.', False)
    >>> property_doc("psd", {"name": "nfft"}, {}, csym="psd")
    ('Nfft.', True)
    >>> blocks = {struct_members_key(): {"psd_state_t": {"n": "Frame len."}}}
    >>> property_doc("psd", {"name": "n"}, blocks, csym="psd")
    ('Frame len.', False)
    >>> blocks = {struct_members_key(): {"psd_state_t": {"e": "0 le, 1 be."}}}
    >>> property_doc("psd", {"name": "e", "enum": "end"}, blocks, csym="psd",
    ...              enums={"end": ["le", "be"]})
    ('One of ``"le"``, ``"be"``.', True)
    """
    from ._csym import property_getter

    name = str(prop.get("name") or "")
    # The one spelling `_csym.renames` moves with a c_prefix (gh-1670).
    block = (doc_blocks or {}).get(property_getter(csym, name))
    # gh-1499: the manifest `doc` through the one rule (gh-1493). It was
    # returned raw, so the runtime getset kept an indented TOML table's
    # continuation indent while the stub beside it did not -- found when
    # the gh-1493 gate learned to compare indentation.
    authored = "\n".join(authored_doc_lines(str(prop.get("doc") or "")))
    brief = block.brief if (block and block.brief) else ""
    choices = (enums or {}).get(prop.get("enum") or "") or []
    if choices and not (authored or brief):
        # gh-2388: generated, not written -- see above.
        return enum_param_desc(choices), True
    text = (
        authored
        or brief
        or struct_member_doc(doc_blocks, f"{csym}_state_t", name)
    )
    return (text, False) if text else (name_summary(name), True)


def method_doc(
    component: str,
    method: dict,
    doc_blocks: "dict | None",
    *,
    csym: str,
) -> tuple[str, bool]:
    """A method's summary, and whether it is only its name (gh-1396).

    Precedence: the manifest's ``doc`` > the header block's ``@brief`` > the
    name. The block is keyed on the **C symbol**, so an ``fn``-overridden
    method (``name = "emit"``, ``fn = "dp_tlm_emit_checked"``) finds the
    Doxygen written above the function actually declared.

    jm's own scaffold boilerplate is not documentation -- deriving from it
    would be no richer than the name and would break idempotence (gh-666) --
    so a scaffold block answers like no block at all. `_load_doc_blocks`
    already drops those on the way in; this repeats the test for blocks that
    arrive another way, which is what the `.pyi` writer has always done.

    Examples
    --------
    >>> method_doc("psd", {"name": "sfdr", "doc": "Spur-free range."}, {},
    ...            csym="psd")
    ('Spur-free range.', False)
    >>> method_doc("psd", {"name": "sfdr"}, {}, csym="psd")
    ('Sfdr.', True)
    """
    from ._config import method_c_symbol

    name = str(method.get("name") or "")
    # ONE derivation of "which symbol does this bind", imported rather than
    # respelled: a view signature override is DEFINED by having a different
    # one, so a second spelling here would decide that differently.
    block = (doc_blocks or {}).get(method_c_symbol(csym, method)) or (
        doc_blocks or {}
    ).get(f"{csym}_{name}")
    if block is not None and is_scaffold_doc(block, name):
        block = None
    text = str(method.get("doc") or "") or (
        block.brief if (block and block.brief) else ""
    )
    return (text, False) if text else (name_summary(name), True)


def function_doc(fn: dict, doc_blocks: "dict | None") -> tuple[str, bool]:
    """A module free function's summary, and whether it is only its name.

    gh-1396. Precedence: the manifest's ``doc`` > the module header's block
    for this function > the name. Keyed on the bare function name, which is
    what a module header declares and what `_load_module_doc_blocks` returns.

    Examples
    --------
    >>> function_doc({"name": "magnitude_db", "doc": "In dB."}, {})
    ('In dB.', False)
    >>> function_doc({"name": "magnitude_db"}, {})
    ('Magnitude db.', True)
    """
    name = str(fn.get("name") or "")
    block = (doc_blocks or {}).get(name)
    if block is not None and is_scaffold_doc(block, name):
        block = None
    text = str(fn.get("doc") or "").split("\n")[0] or (
        block.brief if (block and block.brief) else ""
    )
    return (text, False) if text else (name_summary(name), True)


def member_doc_key(name: str) -> str:
    """The reserved key a struct field's or enum value's doc rides under."""
    return f"{_MEMBER_KEY_PREFIX}{name}"


def member_doc(doc_blocks: "dict | None", name: str) -> str:
    """The trailing ``///<`` / ``/**<`` doc for *name*, or ``""`` (gh-671)."""
    blk = (doc_blocks or {}).get(member_doc_key(name))
    return blk.brief if blk is not None else ""


# gh-1300: the member docs above are keyed by bare NAME, which is right for an
# enumerator (C makes those unique in their scope) and wrong for a struct
# field: two unrelated structs routinely share a field name, and the first one
# read won. The per-struct map rides the same doc-block map under one more key
# a C identifier cannot produce.
_STRUCT_MEMBERS_KEY = "<struct_members>"

#: `struct` with an optional tag, opening a body. `typedef` is looked for
#: separately, because it decides whether the identifier after the body names
#: a TYPE or declares a variable.
_STRUCT_OPEN_RE = re.compile(
    r"\b(?P<td>typedef\s+)?struct\s+(?P<tag>\w+)?\s*\{"
)

#: What follows a typedef'd body: the type name, then `;` or `,`. A macro
#: template's `dp_##name##_t` stops at `##` and does not match, which is the
#: point -- that is a type jm cannot name, so it can be nobody's donor.
_STRUCT_TYPEDEF_NAME_RE = re.compile(r"\s*(?P<name>\w+)\s*[;,]")

#: `typedef struct tag name;`, the forward form jm's own state struct uses.
_STRUCT_ALIAS_RE = re.compile(r"\btypedef\s+struct\s+(\w+)\s+(\w+)\s*;")


def extract_struct_member_docs(
    header_text: str,
) -> "dict[str, dict[str, str]]":
    r"""``{struct: {field: doc}}`` for every struct body *header_text* defines.

    gh-1300. :func:`extract_member_docs` answers "is there a doc for this
    NAME anywhere", which let doppler's ``DsssBurstReceiver.dropped`` be
    documented as "Overrun ctr." -- the field comment on a ring buffer's
    ``dropped`` in an unrelated, transitively included header. A field doc
    is a fact about ONE struct, so it is keyed by that struct.

    A struct is known by its tag and, when typedef'd, by its type name; the
    forward form ``typedef struct tag name;`` aliases the name to the tag's
    fields. Structural scanning runs on a comment/string mask, so a brace in
    a Doxygen comment cannot end a body early. A nested struct's fields are
    also attributed to the enclosing one -- the enclosing struct is still the
    only one that can be asked for, so no stranger can reach them.

    Examples
    --------
    >>> h = (
    ...     "typedef struct {\n"
    ...     "    size_t dropped; /**< Overrun ctr. */\n"
    ...     "} ring_t;\n"
    ...     "struct rx_state {\n"
    ...     "    size_t dropped; /**< One lost burst each. */\n"
    ...     "};\n"
    ...     "typedef struct rx_state rx_state_t;\n"
    ... )
    >>> docs = extract_struct_member_docs(h)
    >>> docs["ring_t"]["dropped"]
    'Overrun ctr.'
    >>> docs["rx_state_t"]["dropped"]
    'One lost burst each.'
    >>> sorted(docs)
    ['ring_t', 'rx_state', 'rx_state_t']
    """
    out: dict[str, dict[str, str]] = {}
    for names, _start, body in _struct_bodies(header_text):
        fields = extract_member_docs(body)
        for name in names:
            out.setdefault(name, fields)
    return _alias_structs(header_text, out)


def _struct_bodies(
    header_text: str,
) -> "Iterator[tuple[list[str], int, str]]":
    """``(names, start, body)`` for every struct body *header_text* defines.

    The one structural walk both struct readers share: *names* is the tag and,
    when typedef'd, the type name; *start* is where the ``struct`` (or its
    ``typedef``) keyword begins; *body* is the text between the braces.
    Scanned on a comment/string mask, so a brace in a comment cannot end a
    body early.
    """
    from ._docsync import _code_mask, _match_brace

    mask = _code_mask(header_text)
    for m in _STRUCT_OPEN_RE.finditer(mask):
        open_idx = m.end() - 1
        close_idx = _match_brace(mask, open_idx)
        if close_idx < 0:
            continue
        names = [m.group("tag")] if m.group("tag") else []
        if m.group("td"):
            t = _STRUCT_TYPEDEF_NAME_RE.match(mask, close_idx + 1)
            if t:
                names.append(t.group("name"))
        yield names, m.start(), header_text[open_idx + 1 : close_idx]


def _alias_structs(header_text: str, out: dict) -> dict:
    """*out* with each ``typedef struct tag name;`` naming *tag*'s entry."""
    from ._docsync import _code_mask

    for tag, name in _STRUCT_ALIAS_RE.findall(_code_mask(header_text)):
        if tag in out:
            out.setdefault(name, out[tag])
    return out


def extract_struct_doc_blocks(header_text: str) -> "dict[str, str]":
    r"""``{struct: raw_block}`` -- the Doxygen block a struct opens with.

    gh-2283. :func:`extract_doc_blocks` binds a block to a FUNCTION
    declaration, and a struct definition has no parameter list, so the
    ``@brief`` above ``typedef struct { ... } wfm_source_t;`` reached
    nothing. This is the same struct walk :func:`extract_struct_member_docs`
    makes (:func:`_struct_bodies`), asking for the comment that ends where
    the definition starts instead of the comments inside it. The raw block
    keeps its delimiters, ready for :func:`parse_doxygen_block`.

    Examples
    --------
    >>> h = (
    ...     "/** @brief One clip. */\n"
    ...     "typedef struct {\n"
    ...     "    double gain; /**< Linear gain. */\n"
    ...     "} clip_t;\n"
    ...     "typedef struct { int n; } bare_t;\n"
    ... )
    >>> extract_struct_doc_blocks(h)
    {'clip_t': '/** @brief One clip. */'}
    """
    out: dict[str, str] = {}
    # Where each doc block's binding reach ends: the block, then the same
    # `_DOC_GAP` the function binders skip (gh-2653), so an ordinary
    # comment or a `#if` between a block and its struct no longer drops
    # the struct's doc either. A struct starting exactly there is the one
    # the block documents -- Doxygen binds the nearest preceding block.
    # `_DOC_BLOCK` already refuses a `/**<` trailing member doc.
    bound = {
        m.end(): m.group("raw")
        for m in _BLOCK_THEN_GAP_RE.finditer(header_text)
    }
    for names, start, _body in _struct_bodies(header_text):
        raw = bound.get(start)
        if raw is None:
            continue
        for name in names:
            out.setdefault(name, raw)
    return _alias_structs(header_text, out)


def struct_members_key() -> str:
    """The reserved key the per-struct field-doc map rides under (gh-1300)."""
    return _STRUCT_MEMBERS_KEY


def merge_doc_blocks(*maps: "dict | None") -> dict:
    """Merge doc-block maps, later wins -- except the per-struct field map.

    gh-1300. Every other key is one C function's block, so later-wins is a
    choice between two answers to one question. The struct map is the answer
    to MANY questions under one key, and a plain ``{**a, **b}`` replaced all
    of *a*'s structs with *b*'s: a module stub merging its objects' maps kept
    only the last object's structs, and every record declared by an earlier
    object lost its field docs. Unioned per struct instead.

    Examples
    --------
    >>> k = struct_members_key()
    >>> a = {"f": "A", k: {"s_t": {"x": "from a"}}}
    >>> b = {"f": "B", k: {"r_t": {"y": "from b"}}}
    >>> m = merge_doc_blocks(a, b)
    >>> m["f"], sorted(m[k])
    ('B', ['r_t', 's_t'])
    """
    out: dict = {}
    structs: dict = {}
    for m in maps:
        for key, val in (m or {}).items():
            if key == _STRUCT_MEMBERS_KEY:
                structs.update(val)
            else:
                out[key] = val
    if structs:
        out[_STRUCT_MEMBERS_KEY] = structs
    return out


def struct_member_doc(
    doc_blocks: "dict | None", struct: str, name: str
) -> str:
    """The doc of field *name* of *struct*, or ``""`` (gh-1300).

    The field-doc lookup every struct-field face goes through. Asking with no
    *struct* answers ``""``: a field with no known owner has no documentation
    jm can attribute, and an undocumented member is a gap the coverage meter
    counts, where a stranger's sentence is a wrong answer nothing counts.

    Examples
    --------
    >>> blocks = {struct_members_key(): {"rx_t": {"dropped": "Lost bursts."}}}
    >>> struct_member_doc(blocks, "rx_t", "dropped")
    'Lost bursts.'
    >>> struct_member_doc(blocks, "ring_t", "dropped")
    ''
    >>> struct_member_doc(blocks, "", "dropped")
    ''
    """
    if not struct:
        return ""
    return (
        (doc_blocks or {})
        .get(_STRUCT_MEMBERS_KEY, {})
        .get(struct, {})
        .get(name, "")
    )


# gh-761: the arity of each `*_max_out` prototype, riding the same map for the
# same reason the member docs above do — it is loaded from the same header at
# the same moment, and the alternative is threading a parallel dict through
# the seven `make_methods_ctx` call sites and the module stub path.
_MAX_OUT_KEY = "<max_out_state_only>"

# `size_t <name> ( <params> );` — the declaration jm emits and the user then
# implements. Deliberately tolerant of the formatting a project's own
# clang-format may have applied to it. Which names are capacity functions is
# `_is_max_out`'s question, not the regex's (gh-2680).
_MAX_OUT_ARITY_RE = re.compile(
    r"\bsize_t\s+(\w+)\s*\(([^)]*)\)\s*;", re.MULTILINE
)


def _max_out_decls(header_text: str, named: "frozenset[str]"):
    """The capacity-function declarations in *header_text*.

    Which names are capacity functions is the manifest's answer, not their
    spelling: *named* is every symbol the object's methods resolve to
    (`_config.max_out_symbols`), derived or named with ``max_out_fn``
    (gh-2680). Yields the regex matches: group 1 the name, group 2 the
    parameter list.

    >>> text = "size_t a_max_out(s *x);\\nsize_t a_cap(s *x, size_t n);"
    >>> [m.group(1) for m in _max_out_decls(text, frozenset({"a_cap"}))]
    ['a_cap']
    """
    for m in _MAX_OUT_ARITY_RE.finditer(header_text):
        if m.group(1) in named:
            yield m


def scan_max_out_arity(
    header_text: str, named: "frozenset[str]"
) -> "frozenset[str]":
    """C function names whose ``_max_out`` takes **only** the state pointer.

    gh-761. jm assumed every ``*_max_out`` takes a trailing count (gh-607),
    but for most kernels the bound is a property of the state, not of the
    block about to be passed: the generated binding requires
    ``capacity >= max(max_out(state), L)``, so when a method cannot emit more
    than it is given, ``0`` is the exact and complete bound and there is
    nothing about the block for the function to know. doppler has 65 of these
    and they split 26 state-only / 39 length-bearing along exactly that line.

    The header is the source of truth because it is where the contract is
    actually written — the manifest records the *method's* shape, which says
    nothing about what its ``_max_out`` sibling needs.

    Returns the full C names (``ddcr_execute_max_out``), so a caller looks
    up `_config.method_max_out_symbol`'s answer without re-deriving the
    spelling. *named* is the capacity functions the manifest's methods
    resolve to (`_config.max_out_symbols`, gh-2680).
    """
    out: set[str] = set()
    for m in _max_out_decls(header_text, named):
        params = m.group(2)
        # One parameter and no comma → state only. A `void` parameter list
        # cannot occur here (every `_max_out` takes at least the state).
        if "," not in params:
            out.add(m.group(1))
    return frozenset(out)


def declared_max_outs(
    header_text: str, named: "frozenset[str]"
) -> "frozenset[str]":
    """Every ``*_max_out`` the header declares, whatever its arity (gh-761).

    `_apply._refresh_core_h_decls` protects these from being re-declared: the
    author owns the signature, and jm now *reads* it to decide both the
    binding and the stub. Overwriting it would revert the contract and make
    the derivation unstable — the next apply would read jm's own rewrite back
    and flip both faces to match it.
    """
    return frozenset(m.group(1) for m in _max_out_decls(header_text, named))


def max_out_prototypes(
    header_text: str, named: "frozenset[str]"
) -> "dict[str, str]":
    """``{name: full declaration text}`` for every ``*_max_out`` (gh-903).

    `declared_max_outs` answers "which of these does the author own", which is
    all `_apply` needs — it edits a header that is still on disk. `jm
    regenerate` **deletes** the header and rebuilds it, so by the time apply
    runs there is nothing left to read the contract off, and the author's
    prototype is silently replaced by jm's default. Preserving it needs the
    declaration itself, not just its name.

    Returns the matched text verbatim, including the trailing semicolon, so
    restoring is a substitution rather than a re-render.
    """
    return {m.group(1): m.group(0) for m in _max_out_decls(header_text, named)}


def restore_max_out_prototypes(
    header_text: str, saved: "dict[str, str]"
) -> "tuple[str, list[str]]":
    """Put author-owned ``*_max_out`` declarations back (gh-903).

    The counterpart of :func:`max_out_prototypes`, for the regenerate cycle:
    capture before the header is deleted, restore after it is rebuilt.

    Only a declaration that actually differs is rewritten, and its name is
    reported — the caller needs to know, because the glue beside it was
    already generated against jm's default and has to be re-derived. Silently
    fixing the header alone would leave a binding that calls the restored
    prototype at the wrong arity, which is a compile error rather than a
    disagreement.

    Returns
    -------
    tuple
        ``(text, changed_names)``. ``changed_names`` is empty for the common
        case where jm's re-render already matches, so the caller can skip the
        second pass entirely.
    """
    changed: list[str] = []
    out = header_text
    for name, decl in saved.items():
        for m in _max_out_decls(header_text, frozenset(saved)):
            if m.group(1) != name or m.group(0) == decl:
                continue
            out = out.replace(m.group(0), decl, 1)
            changed.append(name)
    return out, changed


def max_out_arity_key() -> str:
    """The reserved key `scan_max_out_arity`'s result rides under."""
    return _MAX_OUT_KEY


# gh-2184: every `*_max_out` the header declares, whatever its arity -- the
# `declared_max_outs` set, riding the same map as the arity set above and
# for the same reason. A `variable_output` method always has one (jm declares
# it), so for that shape the arity is the only question. A list-of-records
# method has none unless the AUTHOR declared it, and whether they did is
# what decides how its binding sizes the result buffer.
_MAX_OUT_DECLARED_KEY = "<max_out_declared>"


def max_out_declared_key() -> str:
    """The reserved key `declared_max_outs`'s result rides under (gh-2184)."""
    return _MAX_OUT_DECLARED_KEY


# gh-3171: how many parameters each `*_max_out` declaration has, for the
# methods whose `max_out_args` say how many it must have.
_MAX_OUT_COUNTS_KEY = "<max_out_param_counts>"


def max_out_counts_key() -> str:
    """The reserved key `max_out_param_counts`' result rides under."""
    return _MAX_OUT_COUNTS_KEY


def max_out_param_counts(
    header_text: str, named: "frozenset[str]"
) -> "dict[str, int]":
    """``{name: number of parameters}`` for every ``*_max_out`` declared.

    The state counts as one (gh-3171).

    >>> text = "size_t a_max_out(s *x, size_t n, double c);"
    >>> max_out_param_counts(text, frozenset({"a_max_out"}))
    {'a_max_out': 3}
    """
    return {
        m.group(1): m.group(2).count(",") + 1
        for m in _max_out_decls(header_text, named)
    }


def max_out_is_state_only(doc_blocks: "dict | None", c_name: str) -> bool:
    """True when *c_name*'s declaration takes only the state (gh-761).

    False when the header declares a count parameter **and** when there is no
    declaration at all — a method jm is scaffolding for the first time has no
    prototype to read, and keeps gh-607's count-bearing default.
    """
    return c_name in ((doc_blocks or {}).get(_MAX_OUT_KEY) or frozenset())


def max_out_is_declared(doc_blocks: "dict | None", c_name: str) -> bool:
    """True when the header declares *c_name* at all, at any arity (gh-2184).

    The question a list-of-records method asks before sizing its result
    buffer: jm declares no ``<c>_<m>_max_out`` for that shape, so one in the
    header is the author's statement that the method's capacity is known
    before the call. :func:`max_out_is_state_only` then answers which of the
    two spellings to call, exactly as it does for ``variable_output``.

    False with no header read (a method being scaffolded for the first time),
    which keeps the fixed ``max_results`` buffer.

    Examples
    --------
    >>> max_out_is_declared(None, "w_push_max_out")
    False
    >>> blocks = {max_out_declared_key(): frozenset({"w_push_max_out"})}
    >>> max_out_is_declared(blocks, "w_push_max_out")
    True
    >>> max_out_is_declared(blocks, "w_pull_max_out")
    False
    """
    return c_name in (
        (doc_blocks or {}).get(_MAX_OUT_DECLARED_KEY) or frozenset()
    )


def _strip_comment(raw: str) -> list[str]:
    """Strip a doc comment's delimiters and per-line decoration.

    Handles every spelling :func:`extract_doc_blocks` can hand back: the
    ``/** … */`` and ``/*! … */`` block forms, and a run of ``///`` or ``//!``
    lines. Returns the interior lines with leading decoration removed but
    otherwise preserving relative content (blank lines kept for paragraph
    splitting).

    gh-654: the ``/*!`` opener used to fall through to the two-character
    ``/*`` branch, leaving a literal ``!`` at the front of the brief.

    Examples
    --------
    >>> _strip_comment("/** @brief One. */")
    ['@brief One.']
    >>> _strip_comment("/*! @brief One. */")
    ['@brief One.']
    >>> _strip_comment("/// @brief One.\\n/// More.")
    ['@brief One.', 'More.']
    >>> _strip_comment("//! @brief One.\\n//!\\n//! Second paragraph.")
    ['@brief One.', '', 'Second paragraph.']
    >>> _strip_comment("////////\\n/// @brief One.\\n////////")
    ['@brief One.']
    """
    body = raw.strip()
    if body.startswith("///") or body.startswith("//!"):
        # A line-comment run: the marker is the whole decoration, and a bare
        # `///` is a blank line, which is what separates paragraphs. A line of
        # nothing but slashes is a ruler and reads as the same blank -- taking
        # it literally would put punctuation in the middle of a brief.
        lines: list[str] = []
        for ln in body.splitlines():
            s = ln.strip()[3:]
            if _RULER_ONLY_RE.match(s):
                s = ""
            elif s.startswith(" "):
                s = s[1:]
            lines.append(s.rstrip())
        return _trim_blank_ends(lines)
    if body.startswith("/**") or body.startswith("/*!"):
        body = body[3:]
    elif body.startswith("/*"):
        body = body[2:]
    if body.endswith("*/"):
        body = body[:-2]
    lines = []
    for ln in body.splitlines():
        s = ln.strip()
        if s.startswith("*"):
            s = s[1:]
        # drop exactly one leading space left by the "* " decoration
        if s.startswith(" "):
            s = s[1:]
        lines.append(s.rstrip())
    return _trim_blank_ends(lines)


def _trim_blank_ends(lines: list[str]) -> list[str]:
    """Drop leading and trailing blank lines, keeping interior ones."""
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


# Any Doxygen command at the head of a line: either prefix (``@brief`` and
# ``\brief`` are the same command — gh-650), an identifier, an optional
# ``[direction]`` group for ``@param[out]``, then whitespace or end-of-line.
#
# That trailing requirement is load-bearing. Without it ``@f$ 20\log(g) @f$``
# reads as a command named ``f`` with the argument ``$ 20\log(g)``, and inline
# math at the head of a line would be quarantined out of the prose.
_CMD_RE = re.compile(r"^[@\\]([A-Za-z]+)(?:\[([^\]]*)\])?(?=\s|$)\s*(.*)$")

# Commands with a structured destination on DoxyBlock. Everything else that
# _CMD_RE recognises is quarantined into `tags`.
_BLOCK_CMDS = frozenset({"brief", "param", "return", "returns"})

# Inline markup handled by _strip_doxy_inline, never a block command. A line
# that happens to *start* with one ("@ref demo_reset is the counterpart")
# is prose, and must not be swallowed as a tag.
_INLINE_CMDS = frozenset({"p", "c", "a", "e", "b", "ref"})

# @code / @endcode, in either prefix. Kept separate from _CMD_RE because
# `@code{.py}` puts a brace where _CMD_RE requires whitespace.
_CODE_OPEN_RE = re.compile(r"^[@\\]code\b")
_CODE_CLOSE_RE = re.compile(r"^[@\\]endcode\b")

# One ``@param`` argument: a name, or Doxygen's comma-separated group of
# names sharing one description (``@param a, b, c  Desc.``, spaces after the
# commas optional -- gh-2223), then whitespace and the description. Group 1
# is the name list as written; `_param_names` splits it. A comma that is
# not between two identifiers (``@param gain Scale, roughly.``) is prose,
# so the group cannot swallow a description.
_PARAM_NAMES = r"[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*"
_PARAM_RE = re.compile(rf"^({_PARAM_NAMES})\s+(.*)$")


#: Python argument name -> the C name jm gives the same argument in the
#: prototype it writes, where the two differ. A block method's input is
#: the Python ``x`` and the C ``const T *in`` (`_method`'s ``step_param``
#: lowering), so a header documents it as ``@param in``. This is the one
#: name-to-name bridge :func:`render_numpy_method_doc` has: an argument
#: takes the ``@param`` of its own name or of its entry here, never one
#: chosen by position (gh-2223).
C_PARAM_NAMES: "dict[str, str]" = {"x": "in"}


def _param_names(group: str) -> "list[str]":
    """The names a ``@param`` name list documents, in order.

    Doxygen documents every name of a comma-separated group with the one
    description that follows it (gh-2223), so a group is as many params.

    Examples
    --------
    >>> _param_names("state, x,x_len")
    ['state', 'x', 'x_len']
    >>> _param_names("gain")
    ['gain']
    """
    return [n.strip() for n in group.split(",")]


def _norm_brief(text: str) -> str:
    """Fold a brief to the form the scaffold templates are compared in."""
    return text.strip().rstrip(".").replace("_", " ").strip().lower()


def _fold(text: str) -> str:
    """Reduce a brief to letters and digits, for template comparison.

    jm's own scaffolds do not agree with themselves about how to spell the
    object: ``create``/``destroy`` interpolate the component id
    (``Create a my_filter instance.``) while ``reset`` interpolates the class
    name (``Reset MyFilter to its post-create state.``). Comparing on
    :func:`_norm_brief` alone therefore matched one and missed the other --
    ``my_filter`` folds to ``my filter``, ``MyFilter`` folds to ``myfilter``.

    Dropping the separators makes the comparison indifferent to that, which is
    the right call: both spellings are jm writing about the same object, and a
    human writing either one verbatim is writing jm's boilerplate.
    """
    return re.sub(r"[^a-z0-9]", "", text.lower())


# jm's own scaffold @brief for the built-in step()/steps() methods, by I/O
# shape. Normalized by _norm_brief.
_STEP_SCAFFOLD_BRIEFS = frozenset(
    {
        "advance state by one tick (no i/o)",
        "consume one input sample (sink; no output)",
        "generate a block of output samples",
        "generate one output sample from internal state",
        "process a block of input samples (no output)",
        "process a block of samples",
        "process n iterations (no scalar output)",
        "process one input buffer and return a result",
        "process one input buffer (no scalar output)",
        "process one input sample",
    }
)


def delegator_note(csym: str, *, returns: bool) -> "list[str]":
    """The body paragraph of jm's gh-208 delegating ``step()`` scaffold.

    ``--step-delegates-to-steps`` scaffolds a ``step()`` that forwards to
    ``steps()``, and its Doxygen block carries one sentence of body prose
    saying so -- the only jm scaffold that writes any. It is returned as the
    lines the header lays it out in, so the emitter (``_context._step``)
    writes it from here and :func:`scaffold_bodies` recognises the same
    text: what jm emits and what it refuses to derive are one definition
    (gh-666), and this sentence was the one that escaped it (gh-2071).

    Parameters
    ----------
    csym : str
        The object's C symbol stem; the sentence names its ``steps()``.
    returns : bool
        Whether ``step()`` returns a value. The value-returning shapes say
        why the delegation exists; the ``void`` ones only that it does.

    Returns
    -------
    list of str
        The paragraph's lines, without the `` * `` comment prefix.

    Examples
    --------
    >>> delegator_note("fir", returns=False)
    ['Thin delegator to fir_steps() (gh-208).']
    >>> for line in delegator_note("fir", returns=True):
    ...     print(line)
    Thin delegator to fir_steps() so the per-sample algorithm
    exists once and step() == steps(.., 1) byte-for-byte (gh-208).
    """
    if not returns:
        return [f"Thin delegator to {csym}_steps() (gh-208)."]
    return [
        f"Thin delegator to {csym}_steps() so the per-sample algorithm",
        "exists once and step() == steps(.., 1) byte-for-byte (gh-208).",
    ]


def scaffold_bodies(member: str, csym: str = "") -> "set[str]":
    """Folded body paragraphs jm itself scaffolds for *member* (gh-2071).

    The counterpart of :func:`scaffold_briefs` for the body. Only the
    delegating ``step()`` has one (:func:`delegator_note`), and it names the
    object's ``steps()`` symbol, so without *csym* nothing can match.

    Parameters
    ----------
    member : str
        Bare member name, as it appears after the ``<owner>_`` prefix.
    csym : str, optional
        The object's C symbol stem.

    Returns
    -------
    set of str
        Every body jm could have written here, folded by :func:`_fold`.

    Examples
    --------
    >>> note = " ".join(delegator_note("fir", returns=True))
    >>> _fold(note) in scaffold_bodies("step", "fir")
    True
    >>> scaffold_bodies("step"), scaffold_bodies("steps", "fir")
    (set(), set())
    """
    if member != "step" or not csym:
        return set()
    return {
        _fold(" ".join(delegator_note(csym, returns=r))) for r in (False, True)
    }


def scaffold_create_note(destroy_fn: str) -> str:
    """The ``@note`` jm once scaffolded on every constructor (gh-3080).

    ``Caller must call <stem>_destroy() when done.`` is true of the C API
    and false of the Python class, whose object frees itself. jm no longer
    writes it into ``create()``'s block -- the header's file comment states
    the lifecycle -- but every header scaffolded before that still carries
    it, and a dtype-dispatch or optional-array constructor still does
    (``_context._state``, which writes it from here). The sentence names the
    destroy symbol, so it is recognised exactly, never by its shape: an
    author's own note, about destroy or anything else, is theirs.

    Parameters
    ----------
    destroy_fn : str
        The C function that frees the object: ``<stem>_destroy`` for an
        object, a handle's ``close_fn``.

    Returns
    -------
    str
        The note's text, without the ``@note`` command.

    Examples
    --------
    >>> scaffold_create_note("fir_destroy")
    'Caller must call fir_destroy() when done.'
    """
    return f"Caller must call {destroy_fn}() when done."


def scaffold_destroy_fns(csym: str, name: str = "") -> "tuple[str, ...]":
    """Every destroy symbol jm's constructor note may name (gh-3080).

    The object's ``<stem>_destroy``, and ``<name>_destroy``: the stem a
    header had before ``[project] c_prefix`` (gh-1591). `jm upgrade`
    respells that prefix in code only, never in a comment (gh-1382), so a
    header scaffolded before it still names the bare symbol in its note.

    Examples
    --------
    >>> scaffold_destroy_fns("pp_fir", "fir")
    ('pp_fir_destroy', 'fir_destroy')
    >>> scaffold_destroy_fns("fir", "fir")
    ('fir_destroy',)
    >>> scaffold_destroy_fns("")
    ()
    """
    stems = dict.fromkeys(s for s in (csym, name) if s)
    return tuple(f"{s}_destroy" for s in stems)


def authored_tags(
    tags: "Sequence[tuple[str, str]]", destroy_fns: "Collection[str]" = ()
) -> "list[tuple[str, str]]":
    """*tags* without jm's own :func:`scaffold_create_note` (gh-3080).

    The one filter between a constructor's block tags and a class
    docstring, and the one :func:`is_scaffold_doc` asks whether a tag is
    authorship. A note's jm sentence is the one naming one of *destroy_fns*
    (`scaffold_destroy_fns` for an object), matched exactly at the start of
    the note: that sentence is removed, and a note with nothing after it is
    dropped, while text an author wrote after it in the same note stays.
    Without *destroy_fns* nothing is jm's, the safe direction: an author's
    note is never dropped.

    Examples
    --------
    >>> tags = [("note", "Caller must call fir_destroy() when done."),
    ...         ("note", "One instance per thread.")]
    >>> authored_tags(tags, ["fir_destroy"])
    [('note', 'One instance per thread.')]
    >>> len(authored_tags(tags))
    2
    >>> authored_tags([("note", "Caller must call fir_destroy() when done.  "
    ...                          "Taps are copied.")], ["fir_destroy"])
    [('note', 'Taps are copied.')]
    """
    jm_notes = [scaffold_create_note(fn) for fn in destroy_fns]
    out: list[tuple[str, str]] = []
    for cmd, text in tags:
        if cmd == "note":
            lead = text.lstrip()
            jm = next((n for n in jm_notes if lead.startswith(n)), None)
            if jm is not None:
                # An author who kept jm's sentence and went on writing in the
                # same note: the sentence is jm's, the rest is theirs.
                text = lead[len(jm) :].strip()
                if not text:
                    continue
        out.append((cmd, text))
    return out


def scaffold_briefs(member: str, owner: str = "", cls: str = "") -> set[str]:
    """Normalized briefs jm itself scaffolds for *member* of *owner*.

    These are jm's **specific** template strings — ``Get current gain.``,
    ``Reset fir to its post-create state.`` — not the generic ``<member>.``
    sentinel, which :func:`is_scaffold_doc` handles separately because it is
    much weaker evidence (see there).

    *member* is the bare verb (``execute``, ``get_gain``, ``create``), not the
    ``<owner>_``-prefixed C name. *owner* is the component or module; the
    lifecycle templates interpolate it, so omitting it simply drops those
    entries rather than matching the wrong thing. *cls* is the class name
    the header was rendered with, when a ``class_name`` overrides the default
    (gh-1651): ``reset``'s template interpolates the CLASS, so a
    ``--class-name Renamed`` object's header says ``Reset Renamed ...``,
    which no spelling of ``named`` folds to.

    Parameters
    ----------
    member : str
        Bare member name, as it appears after the ``<owner>_`` prefix.
    owner : str, optional
        Component/module name. Required for the lifecycle templates.

    Returns
    -------
    set of str
        Every brief jm's own scaffolds could have written here, normalized by
        :func:`_norm_brief` so a caller compares like with like.

    Examples
    --------
    >>> sorted(scaffold_briefs("set_gain"))
    ['set gain', 'set gain from src']
    >>> "create a fir instance" in scaffold_briefs("create", "fir")
    True
    >>> scaffold_briefs("tune")
    set()
    """
    out: set[str] = set()
    if owner:
        out |= {
            _norm_brief(f"Create a {owner} instance"),
            _norm_brief(f"Destroy a {owner} instance and release all memory"),
            _norm_brief(f"Reset {owner} to its post-create state"),
        }
    if cls:
        out.add(_norm_brief(f"Reset {cls} to its post-create state"))
    if member.startswith("get_"):
        field = member[4:]
        out |= {
            _norm_brief(f"Get current {field}"),
            _norm_brief(f"Get a read-only pointer to {field}"),
            _norm_brief(f"Return a read-only pointer to {field}"),
        }
    if member.startswith("set_"):
        field = member[4:]
        out |= {
            _norm_brief(f"Set {field}"),
            _norm_brief(f"Set {field} from src"),
        }
    if member in ("step", "steps"):
        out |= _STEP_SCAFFOLD_BRIEFS
    return out


def is_scaffold_doc(
    block: DoxyBlock,
    member: str = "",
    owner: str = "",
    cls: str = "",
    *,
    csym: str = "",
) -> bool:
    """True when *block* is jm's own scaffold boilerplate, not authored doc.

    **The** scaffold-sentinel test (gh-666). Deriving Python docs from jm's
    own template output would (a) be no richer than the name-based fallback
    and (b) break idempotence — a manifest-only rebuild has no header to read,
    so it must produce what a fresh scaffold produces.

    The signal is the **brief**, in two strengths.

    A brief matching one of jm's specific templates (:func:`scaffold_briefs` —
    ``Get current gain.``) is conclusive on its own. Those scaffolds emit
    boilerplate ``@param``/``@return`` alongside the brief (``@param state
    Must be non-NULL.``), so matching the brief means the whole block is
    boilerplate; trying to also match the generated ``@param`` prose would be a
    second, fragile copy of the templates that turns every wording tweak into a
    silent behaviour change.

    A brief that is merely the member's own name (``@brief tune.``) is much
    weaker — it is equally what a terse author writes — so it counts only when
    nothing else in the block was filled in. That way a half-filled skeleton
    (``@brief tune.`` left alone, ``@param hz  Tuning frequency in Hz.``
    written) keeps the prose the author did write instead of discarding it.

    Body prose and ``@code`` examples are the escape hatch in both strengths:
    no jm scaffold emits an example (the skeleton deliberately carries no
    runnable one — a placeholder ``>>> TODO`` would be executed by the
    generated project's doctest gate), and one emits body prose -- the
    delegating ``step()``'s sentence, :func:`scaffold_bodies` -- so anything
    else there proves an author has been here. That one sentence used to
    count as authorship too, so `apply` derived jm's own note into the
    ``step()`` docstring that `jm object` had just rendered without it
    (gh-2071).

    Parameters
    ----------
    block : DoxyBlock
        The parsed block to classify.
    member : str, optional
        Bare member name. Without it nothing can match.
    owner : str, optional
        Component/module name, for the lifecycle templates.
    cls : str, optional
        The class name the header was rendered with (gh-1651).
    csym : str, optional
        The owner's C symbol stem, for the body jm scaffolds
        (:func:`scaffold_bodies`) and the constructor note it once did
        (:func:`scaffold_create_note`). Without it a body or a block tag
        always counts as authored, which is the safe direction.

    Returns
    -------
    bool
        True when the block carries nothing an author wrote.

    Examples
    --------
    >>> bare = parse_doxygen_block("@brief tune.")
    >>> is_scaffold_doc(bare, "tune")
    True
    >>> half = parse_doxygen_block("@brief tune.\\n@param hz  In Hz.")
    >>> is_scaffold_doc(half, "tune")
    False
    >>> why = parse_doxygen_block(
    ...     "@brief tune.\\n@param hz\\n@param why  " + WHY_PARAM_DOC)
    >>> is_scaffold_doc(why, "tune")
    True
    >>> tmpl = parse_doxygen_block("@brief Get current g.\\n@param state  X.")
    >>> is_scaffold_doc(tmpl, "get_g")
    True
    >>> note = "\\n".join(delegator_note("fir", returns=False))
    >>> dlg = parse_doxygen_block(
    ...     "@brief Process one input sample.\\n\\n" + note)
    >>> is_scaffold_doc(dlg, "step"), is_scaffold_doc(dlg, "step", csym="fir")
    (False, True)
    """
    if block.examples:
        return False
    # gh-3080: a block tag is authorship too -- `@note one instance per
    # thread.` under jm's own `create()` brief is the author's, and judging
    # the block jm's dropped it. jm's own constructor note is not.
    if authored_tags(
        block.tags, scaffold_destroy_fns(csym, owner) if csym else ()
    ):
        return False
    if block.body and _fold(" ".join(block.body)) not in scaffold_bodies(
        member, csym
    ):
        return False
    brief = _norm_brief(block.brief)
    if not brief or not member:
        return False
    if _fold(brief) in {_fold(s) for s in scaffold_briefs(member, owner, cls)}:
        return True
    if _fold(brief) != _fold(member):
        return False
    # Generic ``@brief <member>.`` — only an untouched skeleton counts.
    # gh-2788: jm's own ``why`` description (gh-1722) is jm's text, not the
    # author's, so it leaves the skeleton untouched. Counted as filled in,
    # adding ``why`` to an existing method made `apply`'s refreshed block
    # read as authored and its placeholder ``@brief stat.`` the docstring.
    return not block.returns.strip() and not any(
        desc.strip()
        for n, desc in block.params
        if not (n == "why" and _fold(desc) == _fold(WHY_PARAM_DOC))
    )


# One parameter of a C prototype, reduced to its declared name: the last
# identifier before an optional `[]` / bit-width. `void` alone and a lone
# ellipsis have no name and yield nothing.
_PARAM_NAME_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:\[[^\]]*\])?\s*$")


def _decl_signature(decl: str) -> tuple[str, list[str], bool] | None:
    """Split a generated C prototype into ``(fn, param_names, returns_value)``.

    Reads the declaration jm is about to write rather than re-deriving the
    signature from the manifest, so the skeleton cannot describe a parameter
    the prototype does not have — a mismatched ``@param`` is precisely what
    Doxygen's ``WARN_NO_PARAMDOC`` companion warning reports.

    Returns ``None`` for anything that is not a plain prototype (a function
    pointer parameter, a macro, a multi-declarator line), so an unusual shape
    gets no skeleton rather than a wrong one.
    """
    body = decl.strip().rstrip(";").strip()
    open_paren = body.find("(")
    if open_paren < 0 or not body.endswith(")"):
        return None
    head, args = body[:open_paren], body[open_paren + 1 : -1]
    # A nested paren means a function-pointer or attribute shape; skip it.
    if "(" in args or ")" in args:
        return None
    m = _PARAM_NAME_RE.search(head.replace("*", " "))
    if m is None:
        return None
    fn = m.group(1)
    ret = head[: head.rfind(fn)].strip()
    returns_value = ret.replace("*", " ").split() != ["void"]

    names: list[str] = []
    for raw_arg in args.split(","):
        arg = raw_arg.strip()
        if not arg or arg == "void" or arg == "...":
            continue
        pm = _PARAM_NAME_RE.search(arg)
        if pm is None:
            return None
        names.append(pm.group(1))
    return fn, names, returns_value


def scaffold_doc_block(decl: str, member: str, indent: str = "") -> str:
    """Return jm's prose-free Doxygen skeleton for the prototype *decl*.

    The counterpart of :func:`is_scaffold_doc`, kept beside it deliberately:
    what jm emits and what jm refuses to derive have to stay the same thing,
    and they drifted apart once already (gh-666).

    The skeleton supplies **structure only** — the ``@brief`` sentinel and one
    ``@param`` per parameter, in signature order, with a ``@return`` when the
    function returns a value. It deliberately writes **no descriptions**:

    * an invented description (``@param hz  double parameter.``) is not
      documentation, and once it is in a header jm can no longer tell it from
      prose a human wrote, so the block starts deriving into the ``.pyi`` as
      if authored;
    * a bare ``@param hz`` still satisfies Doxygen's ``WARN_NO_PARAMDOC``
      (verified against Doxygen 1.15), so a fresh scaffold is not noisy under
      the flag a project may have on, while *omitting* a parameter still
      warns — the signal that flag exists for is untouched;
    * no ``@code`` block, because a placeholder example would be executed by
      the generated project's doctest gate.

    Parameters
    ----------
    decl : str
        The C prototype the comment will sit above.
    member : str
        Bare member name, used for the ``@brief`` sentinel.
    indent : str, optional
        Prefix for every emitted line.

    Returns
    -------
    str
        The comment block with no trailing newline, or ``""`` when *decl* is
        not a shape the skeleton can describe faithfully.

    Examples
    --------
    >>> print(scaffold_doc_block("double fir_tune(fir_state_t *s, double hz);",
    ...                          "tune"))
    /**
     * @brief tune.
     *
     * @param s
     * @param hz
     * @return
     */
    >>> scaffold_doc_block("void (*cb)(int);", "cb")
    ''
    """
    sig = _decl_signature(decl)
    if sig is None:
        return ""
    _fn, names, returns_value = sig
    lines = [f"{indent}/**", f"{indent} * @brief {member}."]
    if names or returns_value:
        lines.append(f"{indent} *")
    lines += [f"{indent} * @param {n}" for n in names]
    if returns_value:
        lines.append(f"{indent} * @return")
    lines.append(f"{indent} */")
    return "\n".join(lines)


def ctor_demo_label(init_params: "list | None" = None) -> str:
    """The heading above jm's synthesised construction example.

    gh-1105. ``"Create with defaults:"`` is accurate when every constructor
    argument has one, which was true of every object that reached this block
    — a required init-param with no default made the ctor unseedable and the
    whole Examples section was suppressed, so the label was never seen over a
    call that had no defaults in it.

    ``example_value`` makes exactly that object documentable, so the label
    started appearing above ``Allocator(capacity=1024, slots=4)`` — a
    construction with two mandatory arguments and no default anywhere in it.

    Derived rather than passed as a literal at the two emit sites, which held
    the same string and would have been a third copy waiting to disagree.

    Examples
    --------
    >>> ctor_demo_label()
    'Create with defaults:'
    >>> ctor_demo_label([("gain", "float", "0.0f")])
    'Create with defaults:'

    A required param with no default is what changes it:

    >>> ctor_demo_label([("cap", "size_t", "", "", "", "", False, "", True)])
    'Create:'
    """
    for p in init_params or []:
        required = len(p) > 8 and p[8]
        has_default = len(p) > 2 and p[2]
        if required and not has_default:
            return "Create:"
    return "Create with defaults:"


#: What jm's trailing ``const char **why`` parameter means (gh-1706), for the
#: ``@param why`` line jm adds to an authored docblock (gh-1722).
WHY_PARAM_DOC = "Set to a static reason on refusal; may be NULL."

#: The ``const char **why`` parameter as jm renders it, in any spacing.
_WHY_DECL_RE = re.compile(r"\bconst\s+char\s*\*\s*\*\s*why\s*[,)]")


def reconcile_param_docs(block: str, decl: str, indent: str = "") -> str:
    """*block* with its ``@param`` set matched to *decl*'s parameters.

    gh-1098. jm injects the ``create()`` declaration into the sacred header and
    refreshes it whenever the manifest changes, but never touched the Doxygen
    above it — so adding an ``init_param`` to an existing object left the
    header documenting ``@param gain`` for a parameter no longer in the
    signature, and documenting none of the three that were.

    **Prose is never rewritten.** ``_init._inject_decls_into_core_h`` documents
    why ("re-running a command never re-stamps a skeleton over authored
    prose"), and that reasoning is right: the header is the author's, and its
    ``@brief`` is read back as the Python class docstring. So this reconciles
    the *set* and nothing else — a ``@param`` whose name still appears keeps
    its description exactly, a name with no line gets a **bare** one for the
    author to fill (:func:`scaffold_doc_block`'s rule, and for its reasons),
    and a line naming a parameter that is gone is dropped.

    The kept lines are re-emitted in signature order as one contiguous group,
    positioned where the first ``@param`` already was — so a parameter added
    in the middle appears in the middle rather than at the end.

    Everything that is not a ``@param`` line — ``@brief``, ``@return``,
    ``@note``, blank lines, free prose — is left in place untouched.

    Returns
    -------
    str
        The reconciled block, or *block* unchanged when *decl* is not a shape
        :func:`_decl_signature` can read.

    Examples
    --------
    A parameter that is gone goes; the two that are new arrive bare; the one
    that survives keeps its prose:

    >>> block = '''/**
    ...  * @brief Create a corr instance.
    ...  *
    ...  * @param gain  Initial gain (default: 0.0f).
    ...  * @param dwell  Dwell time, in samples. AUTHORED.
    ...  * @return Heap-allocated state, or NULL on allocation failure.
    ...  */'''
    >>> print(reconcile_param_docs(
    ...     block, "corr_state_t *corr_create(const float *ref, size_t ny,"
    ...            " size_t dwell);"))
    /**
     * @brief Create a corr instance.
     *
     * @param ref
     * @param ny
     * @param dwell  Dwell time, in samples. AUTHORED.
     * @return Heap-allocated state, or NULL on allocation failure.
     */

    A block with no ``@param`` at all gains the group before ``@return``:

    >>> print(reconcile_param_docs(
    ...     '''/**
    ...  * @brief Make one.
    ...  * @return state.
    ...  */''', "s_t *s_create(int n);"))
    /**
     * @brief Make one.
     * @param n
     * @return state.
     */

    jm's own trailing ``why`` arrives documented, since jm defines it:

    >>> print(reconcile_param_docs(
    ...     "/**\\n * @brief Parse.\\n */",
    ...     "size_t f(const char *s, const char **why);"))
    /**
     * @brief Parse.
     * @param s
     * @param why  Set to a static reason on refusal; may be NULL.
     */

    A comma group documents each name it lists, so it is kept, once, while
    any of them survives (gh-2223):

    >>> print(reconcile_param_docs(
    ...     "/**\\n * @brief Make.\\n * @param a, b  Bounds.\\n */",
    ...     "s_t *s_create(int a, int b, int c);"))
    /**
     * @brief Make.
     * @param a, b  Bounds.
     * @param c
     */

    Already correct is left byte-identical, so this is idempotent and a
    freshly scaffolded project does not report drift against itself:

    >>> b = "/**\\n * @brief x.\\n *\\n * @param n\\n */"
    >>> reconcile_param_docs(b, "void x(int n);") == b
    True
    """
    sig = _decl_signature(decl)
    if sig is None:
        return block
    _fn, names, _returns = sig
    lines = block.splitlines()
    # gh-2223: the name list is `parse_doxygen_block`'s -- one name or a
    # comma group (`@param a, b  Shared.`), after an optional `[in]` -- so a
    # line documenting several parameters is one line documenting each.
    param_re = re.compile(
        rf"^\s*\*\s*@param(?:\[[^\]]*\])?\s+({_PARAM_NAMES})\b(.*)$"
    )
    # gh-1261: a description that wraps onto a following physical line (the
    # 79-column style makes this common) is not itself a `@param` line, so a
    # PURE line-based capture -- one dict entry per matched line -- silently
    # drops it into "everything else" at its OLD position, orphaned from the
    # `@param` that owns it once the group is re-emitted elsewhere. Doxygen's
    # own rule for where a description ends is what these two decide: a line
    # continues the most recent `@param` unless it is blank or starts a new
    # tag of its own, so that is also the rule for what travels WITH it here.
    continuation_re = re.compile(r"^\s*\*\s*(\S.*)$")
    tag_re = re.compile(r"^\s*\*\s*@\w")
    # The closing `*/` of the block itself: `\S.*` above happily matches its
    # `/`, which -- with no `@return` after the last `@param` -- swallowed
    # the terminator into that param's "continuation" and deleted it from
    # `kept` outright, moving `*/` earlier in the rebuilt block and leaving
    # everything originally after it (frequently the next declaration)
    # inside an unterminated `/**` comment.
    close_re = re.compile(r"^\s*\*/\s*$")

    # Every name of a group maps to the SAME list of lines, so the group is
    # kept while any name it documents survives, and emitted once.
    existing: dict[str, list[str]] = {}
    first_idx = None
    kept: list[str] = []
    current: list[str] | None = None
    for line in lines:
        m = param_re.match(line)
        if m:
            if first_idx is None:
                first_idx = len(kept)
            current = [line]
            for n in _param_names(m.group(1)):
                existing[n] = current
            continue
        if (
            current is not None
            and continuation_re.match(line)
            and not tag_re.match(line)
            and not close_re.match(line)
        ):
            current.append(line)
            continue
        current = None
        kept.append(line)

    if first_idx is None:
        # No `@param` anywhere: put the group just before `@return`, else just
        # before the closing `*/`. Both keep Doxygen's conventional order.
        first_idx = next(
            (
                j
                for j, ln in enumerate(kept)
                if re.match(r"^\s*\*\s*@return\b", ln)
            ),
            max(len(kept) - 1, 0),
        )

    # gh-1722: the trailing `const char **why` is jm's parameter, not the
    # author's (gh-1706), so jm knows what it means and says so; a bare line
    # left the author to document a contract they did not write.
    jm_why = bool(_WHY_DECL_RE.search(decl))

    def _bare(n: str) -> str:
        if n == "why" and jm_why:
            return f"{indent} * @param why  {WHY_PARAM_DOC}"
        return f"{indent} * @param {n}"

    # A group's lines go out once, at its first surviving name. Compared by
    # identity against the groups already out, never by `id()` of a list
    # that may have been freed and its id reused.
    rebuilt: list[str] = []
    emitted: list[list[str]] = []
    for n in names:
        group = existing.get(n)
        if group is None:
            rebuilt.append(_bare(n))
        elif not any(g is group for g in emitted):
            emitted.append(group)
            rebuilt += group
    return "\n".join(kept[:first_idx] + rebuilt + kept[first_idx:])


def authored_class_brief(
    doc_blocks: "dict | None",
    create_fn: str,
    manifest_doc: str = "",
) -> str:
    """The authored summary for a wrapped type, or ``""`` if there is none.

    One definition of the precedence every regeneration path uses for the
    runtime class docstring (``tp_doc``): manifest ``doc=`` outranks the
    header's ``@brief`` on the constructor, and jm's own scaffold boilerplate
    counts as neither (``_object._load_doc_blocks`` has already filtered it).

    Returning ``""`` rather than a fallback is deliberate. The fallback differs
    by caller -- a standalone object's template seeds "``<C>`` component. Wraps
    ``<c>_state_t``." while the module aggregator uses "``<C>`` type." -- and a
    caller that overwrote its own seeded default unconditionally would make a
    freshly scaffolded project report STALE against itself, because
    ``jm object`` renders the binding without doc blocks and ``jm apply``
    renders it with them.

    Parameters
    ----------
    doc_blocks : dict or None
        ``{c_function_name: DoxyBlock}`` from ``_object._load_doc_blocks``.
    create_fn : str
        The constructor's C name -- ``<obj>_create``, or the ``create_fn``
        override, which is what ``tp_init`` actually calls (gh-602).
    manifest_doc : str, optional
        The object's manifest ``doc=``, which outranks the header.

    Returns
    -------
    str
        The authored summary, or ``""`` when nothing was authored.

    Examples
    --------
    >>> blk = parse_doxygen_block("@brief Log-domain AGC.")
    >>> authored_class_brief({"agc_create": blk}, "agc_create")
    'Log-domain AGC.'
    >>> authored_class_brief({"agc_create": blk}, "agc_create", "From TOML.")
    'From TOML.'
    >>> authored_class_brief({}, "agc_create")
    ''
    """
    if manifest_doc:
        return manifest_doc
    blk = (doc_blocks or {}).get(create_fn)
    return blk.brief if (blk and blk.brief) else ""


def parse_doxygen_block(raw: str, name: str | None = None) -> DoxyBlock | None:
    """Parse one raw ``/** ... */`` block into a :class:`DoxyBlock`.

    Tolerant of missing or partial tags. Continuation lines (no ``@tag``
    prefix) extend the most recent ``@brief``/``@param``/``@return``.

    Parameters
    ----------
    raw : str
        The comment text, with or without ``/** */`` delimiters.
    name : str, optional
        If given, a block whose only content is the trivial template brief
        ``<name>.`` (jm's own scaffold output, ignoring ``_``/space and case)
        is treated as empty and ``None`` is returned — so a freshly
        scaffolded header keeps the name-based fallback until real docs exist.

    Returns
    -------
    DoxyBlock or None
        ``None`` when the block has no usable content.
    """
    lines = _strip_comment(raw)
    if not lines:
        return None

    brief_parts: list[str] = []
    body_lines: list[str] = []
    # (names, description parts) per `@param` line -- gh-2223: one line
    # may name several.
    params: list[tuple[list[str], list[str]]] = []
    param_dirs: dict[str, str] = {}
    return_parts: list[str] = []
    example_lines: list[str] = []
    tags: list[list[str]] = []
    # current target: "brief" | "body" | "param" | "return" | "tag"
    target = "brief"
    saw_brief_tag = False
    in_code = False

    for ln in lines:
        stripped = ln.strip()
        # @code ... @endcode delimits a verbatim doctest example. Capture the
        # interior lines (the `* ` decoration is already stripped) so they
        # render into a numpy ``Examples`` block / runnable doctest.
        if in_code:
            if _CODE_CLOSE_RE.match(stripped):
                in_code = False
                target = "body"
            else:
                example_lines.append(ln)
            continue
        if _CODE_OPEN_RE.match(stripped):
            in_code = True
            continue

        cmd_m = _CMD_RE.match(stripped)
        cmd = cmd_m.group(1) if cmd_m else ""
        if cmd_m and cmd not in _INLINE_CMDS:
            direction, rest = cmd_m.group(2), cmd_m.group(3).strip()
            if cmd == "brief":
                target, saw_brief_tag = "brief", True
                if rest:
                    brief_parts.append(rest)
            elif cmd == "param":
                pm = _PARAM_RE.match(rest)
                if pm:
                    # gh-2223: one entry per `@param` LINE, holding every
                    # name its comma group lists, so a continuation line
                    # extends the one description they share; the entry is
                    # expanded to one param per name below.
                    names = _param_names(pm.group(1))
                    params.append((names, [pm.group(2).strip()]))
                    if direction:
                        param_dirs.update(
                            dict.fromkeys(names, direction.strip())
                        )
                    target = "param"
                else:
                    target = "body"  # malformed @param: ignore tag, keep text
            elif cmd in _BLOCK_CMDS:  # return / returns
                target = "return"
                if rest:
                    return_parts.append(rest)
            else:
                # gh-641: a command with no structured destination is held
                # here, NOT appended to whatever field happened to be open.
                # The old behaviour made the damage depend on position — the
                # same @note landed in the summary, the body, or the Returns
                # description depending only on which tag preceded it.
                tags.append([cmd, rest])
                target = "tag"
            continue

        if not stripped:
            # blank line ends the brief (the summary is a single paragraph,
            # whether tagged @brief or untagged lead text), ends a quarantined
            # tag's paragraph, and separates body paragraphs.
            if target == "brief" and brief_parts:
                target = "body"
            if target == "tag":
                target = "body"
            if target == "body" and body_lines and body_lines[-1] != "":
                body_lines.append("")
            continue

        if target == "brief":
            brief_parts.append(stripped)
        elif target == "param":
            params[-1][1].append(stripped)
        elif target == "return":
            return_parts.append(stripped)
        elif target == "tag":
            tags[-1][1] = (tags[-1][1] + " " + stripped).strip()
        else:
            # gh-717: body lines keep their own indentation. A wrapped
            # list-item continuation is distinguishable from a new paragraph
            # *only* by being more indented than its item, and
            # `group_paragraphs` cannot recover that once it is stripped.
            # Every other target still stores the stripped form — they are
            # single logical values, not layout.
            body_lines.append(ln.rstrip())

    # If there was no @brief tag, the first body paragraph is the brief.
    if not saw_brief_tag and not brief_parts and body_lines:
        first: list[str] = []
        while body_lines and body_lines[0].strip():
            # The brief is one sentence, not layout — strip the indentation
            # gh-717 now preserves, or a wrapped line embeds it mid-sentence.
            first.append(body_lines.pop(0).strip())
        brief_parts = first
        while body_lines and not body_lines[0].strip():
            body_lines.pop(0)

    brief = " ".join(brief_parts).strip()
    # collapse body into paragraphs (strip trailing blank)
    while body_lines and not body_lines[-1].strip():
        body_lines.pop()
    returns = " ".join(return_parts).strip()
    # trim trailing blank lines from the captured example
    while example_lines and not example_lines[-1].strip():
        example_lines.pop()
    # Reduce Doxygen inline word-references (@p/@c/@ref name) to the bare word
    # so the synthesized Python docstrings read cleanly. Examples are left as-is
    # (they are verbatim @code blocks).
    block = DoxyBlock(
        # gh-652: `@f$ ... @f$` -> `:math:` alongside the inline-marker strip,
        # so every consumer of a parsed block gets it — the tag sections are
        # not the only place an author writes math (a `@param` description is
        # the commonest).
        brief=_clean(brief),
        body=[_clean(b) for b in body_lines],
        params=[
            (n, _clean(" ".join(parts)))
            for names, parts in params
            for n in names
        ],
        returns=_clean(returns),
        examples=example_lines,
        param_dirs=param_dirs,
        tags=[(c, _clean(t)) for c, t in tags],
    )

    # gh-3080: block tags are content. gh-652 gave them numpy sections, and
    # this test was to gain `or block.tags` then; a block carrying only an
    # `@note` dropped it.
    if not (
        brief
        or block.body
        or block.params
        or returns
        or example_lines
        or block.tags
    ):
        return None
    # jm's own scaffold output (e.g. "@brief myverb." over generated @params)
    # reads as empty, so the name-based fallback stands until an author writes
    # something. `name` is the bare member; the owner-dependent lifecycle
    # templates are matched by the caller that knows the owner (_object).
    if name and is_scaffold_doc(block, name):
        return None
    return block


# gh-744: every generated docstring line has to fit the same 79-column rule as
# every other file in a jm project, so the widths below are *derived* from that
# target rather than guessed. They used to be three unrelated literals (72, 69,
# 68) chosen without the caller's indent in the budget, which is why "wrapped"
# prose still landed on column 80.
STUB_TARGET_WIDTH = 79

# The deepest indent a docstring is emitted at: 8 for a class member, 4 for a
# module-level function. Both faces of a member share `_numpy_sections`, and
# the runtime face (`render_runtime_doc`) carries no indent at all, so a width
# derived from the caller's `indent` would have to be threaded onto the runtime
# API as well -- and any call site that got it wrong would make the two faces
# wrap differently, which is exactly the drift `test_gh642_runtime_doc_parity`
# exists to forbid. Budgeting for the deepest case keeps one width for both
# faces. The cost is that a module-level function wraps four columns narrower
# than it strictly must, which reads as a consistent prose width across the
# file rather than as a defect.
_MEMBER_INDENT = 8

# Body prose sits at the section indent; a numpy description is indented four
# further; the summary shares its line with the opening `"""`; a
# `.. deprecated::` note is indented three, as reST requires.
DOC_WIDTH = STUB_TARGET_WIDTH - _MEMBER_INDENT
DESC_WIDTH = DOC_WIDTH - 4
SUMMARY_HEAD_WIDTH = DOC_WIDTH - 3


# A *class* docstring sits one level shallower than a member's: 4 spaces, with
# its numpy descriptions at 8. Two producers emit one -- `_stubs` for a
# component and `_composer` for the composer's OO types -- so the budgets live
# here with the rest rather than being re-derived in each.
CLASS_INDENT = 4
CLASS_DOC_WIDTH = STUB_TARGET_WIDTH - CLASS_INDENT
CLASS_DESC_WIDTH = CLASS_DOC_WIDTH - 4


def _wrap(text: str, width: int = DOC_WIDTH) -> list[str]:
    """Soft-wrap *text* to *width* columns; never splits a long token."""
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    cur = words[0]
    for w in words[1:]:
        if len(cur) + 1 + len(w) <= width:
            cur += " " + w
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    return lines


def authored_doc_lines(text: str) -> "list[str]":
    r"""The lines an authored docstring renders as: exactly its own (gh-1493).

    A manifest ``doc`` -- or any text a caller hands the builders as
    ``override`` rather than a header's ``@brief`` -- is the author's layout,
    and the one normalisation applied is ``inspect.cleandoc``, Python's own
    docstring rule and the one ``help()`` uses. It drops leading and trailing
    blank lines and removes common indentation IGNORING the first line, so a
    doc whose text starts on the opening ``\"\"\"`` line renders the same as
    one that starts on the next -- ``textwrap.dedent`` would keep the indent
    of an indented TOML table's continuation lines.

    No reflow, no joining of wrapped lines, no flattening of paragraphs, no
    truncation. It was all four, by face: the same ``doc`` was kept whole on
    a module, flattened on an object, a method and a property's stub, cut to
    its first LINE in a module function's stub, and dropped on a state field
    and a param. Width is the author's too: a line too wide is theirs to
    rewrap, never jm's.

    Examples
    --------
    >>> authored_doc_lines("First.\n    Second.\n\n    Third.\n    ")
    ['First.', 'Second.', '', 'Third.']
    >>> authored_doc_lines("\nThis is an example.\nIt has two lines.\n")
    ['This is an example.', 'It has two lines.']
    >>> authored_doc_lines("   ")
    []
    """
    import inspect

    text = inspect.cleandoc(text or "")
    return text.split("\n") if text else []


def authored_param_docs(entry: dict) -> "dict[str, str]":
    """``{param name: its manifest doc}`` for a method or function entry.

    gh-1493: `doc` on a param was accepted by `_keys` and read by nothing.
    ``extra_args``, the synonym `_cli` documents for ``params``, reaches here
    as ``params``: `_config.load` reads it so (gh-2208).

    Examples
    --------
    >>> authored_param_docs({"params": [{"name": "k", "doc": "Gain."},
    ...                                 {"name": "x"}]})
    {'k': 'Gain.'}
    """
    rows = list(entry.get("params") or [])
    return {
        str(r["name"]): str(r["doc"])
        for r in rows
        if isinstance(r, dict) and r.get("name") and r.get("doc")
    }


def authored_docstring(lines: "Sequence[str]", indent: int) -> "list[str]":
    """A docstring, delimiters included, laid out from authored *lines*.

    The one layout for text `authored_doc_lines` produced (gh-1493): each
    line as written, indented, with a blank line left blank rather than
    padded. One line keeps the one-line shape ``\"\"\"text\"\"\"`` that
    `summary_docstring` gives a summary that fits -- so a one-line manifest
    ``doc`` renders exactly as it did -- but is never wrapped, because an
    authored line's width is its author's.

    The one line jm adds is a blank one before the closing quotes, and only
    when the text ends inside a doctest (gh-2176). A text-mode ``.pyi``
    doctest reads an example's expected output up to the next blank line, so
    without it the last example swallows the closing quotes and the
    declaration after them, and can never match: gh-691's failure, which
    jm fixed for a class's authored ``@code`` and which an ``extra_methods``
    row's numpy ``doc`` reached once gh-2059 allowed one. The author cannot
    write the line: `authored_doc_lines` drops trailing blank lines.

    Examples
    --------
    >>> authored_docstring(["One."], 4)
    ['    \"\"\"One.\"\"\"']
    >>> authored_docstring(["One.", "", "Two."], 4)
    ['    \"\"\"One.', '', '    Two.', '    \"\"\"']
    >>> authored_docstring(["Two.", "", ">>> 1 + 1", "2"], 4)[-2:]
    ['', '    \"\"\"']
    """
    pad = " " * indent
    if len(lines) == 1:
        return [pad + docstring_literal(lines[0])]
    return docstring_lines(
        [
            lines[0],
            *(f"{pad}{ln}" if ln else "" for ln in lines[1:]),
            *([""] if _ends_in_doctest(lines) else []),
            pad,
        ],
        pad,
    )


def verbatim_block(text: str) -> DoxyBlock:
    r"""A block whose docstring is exactly *text*, whatever the member.

    gh-2498. A view over a shared core may document a member its own way --
    ``Corr.execute`` describing the 1-D frame its parent ``Corr2D`` does not
    -- and that text REPLACES the member's docstring on both faces. The
    member's header block is the parent's, so merging the view's ``doc`` into
    it (what a manifest ``doc`` on the parent does, gh-1493) kept the
    parent's prose, sections and ``Examples`` under the view's.

    Expressed as a block rather than as a flag on each renderer because every
    face of every member already looks its doc up by C name in one map:
    a declared method, a built-in such as ``reset``, a generated
    ``<m>_max_out`` accessor. Putting this block at that name is the one
    move that reaches all of them, and :func:`render_numpy_doc` /
    :func:`render_runtime_doc` are the two places that honour it.

    ``brief`` is the first line, for a reader that asks only "is anything
    authored here"; ``examples`` stays empty, because the view's own
    ``Examples``, if it wrote one, is already in *text*.

    Examples
    --------
    >>> b = verbatim_block("One.\n\nProse.")
    >>> b.brief, b.verbatim[-1]
    ('One.', 'Prose.')
    """
    lines = authored_doc_lines(text)
    return DoxyBlock(brief=lines[0] if lines else "", verbatim=lines)


def _ends_in_doctest(lines: "Sequence[str]") -> bool:
    """Whether *lines* end inside a doctest: no blank line after the last
    ``>>>`` prompt, so its example runs to the end of the text.

    >>> _ends_in_doctest([">>> 1 + 1", "2"])
    True
    >>> _ends_in_doctest([">>> 1 + 1", "2", "", "Prose after it."])
    False
    >>> _ends_in_doctest(["No example."])
    False
    """
    prompts = [
        i for i, ln in enumerate(lines) if ln.lstrip().startswith(">>>")
    ]
    return bool(prompts) and all(ln.strip() for ln in lines[prompts[-1] :])


def docstring_body(lines: "Sequence[str]", indent: int) -> "list[str]":
    """The text of a stub docstring, as the runtime ``__doc__`` carries it.

    *lines* is a docstring as the ``.pyi`` builders emit it -- delimiters
    included, every line indented by *indent* -- and the result is its body:
    no delimiters, no indent, trailing blank lines dropped. It is what lets a
    runtime face be *derived from* the stub face rather than rebuilt beside it
    (gh-642's rule), so the two cannot say different things; gh-1499 needed it
    for three module kinds at once, and `_stubs.class_runtime_doc` had the one
    inline copy.

    The dedent is safe because the builders fix the shape: line 0 opens with
    ``\"\"\"`` at *indent*, and every other non-blank line carries at least
    *indent*. A one-line ``\"\"\"text\"\"\"`` docstring is its text.

    Examples
    --------
    >>> docstring_body(['    \"\"\"One.\"\"\"'], 4)
    ['One.']
    >>> docstring_body(['    \"\"\"One.', '', '      Two.', '    \"\"\"'], 4)
    ['One.', '', '  Two.']
    >>> docstring_body(['r\"\"\"A \\\\b.\"\"\"'], 0)
    ['A \\\\b.']
    """
    first = lines[0][indent:]
    first = first[1:] if first.startswith("r") else first
    first = first[3:]
    if len(lines) == 1:
        return [first[:-3]]
    out = [first] + [ln[indent:] for ln in lines[1:-1]]
    while out and not out[-1].strip():
        out.pop()
    return out


def authored_c_doc(text: str) -> str:
    """A manifest ``doc`` as the C literal a runtime docstring slot takes.

    gh-1499: the handle, capsule and composer generators each had their own
    way of pasting a ``doc`` into a ``PyMethodDef`` / ``PyGetSetDef`` /
    ``m_doc`` slot -- or none. One of them (a composer ``computed`` property)
    pasted it raw, so a two-line ``doc`` was an unterminated string literal
    and a module that did not compile. The layout is `authored_doc_lines`'s,
    the escaping is `_context._parse._build_ml_doc`'s (which splits and
    escapes every line), and an empty ``doc`` is ``NULL``, which is what
    every one of those slots means by "no docstring".

    Examples
    --------
    >>> authored_c_doc("")
    'NULL'
    >>> print(authored_c_doc('Say "hi".'))
    "Say \\"hi\\".\\n"
    """
    from ._context._parse import _build_ml_doc

    lines = authored_doc_lines(text)
    return _build_ml_doc(lines) if lines else "NULL"


def wrap_summary(text: str, width: int = DOC_WIDTH) -> list[str]:
    """Soft-wrap a docstring summary, paying for the opening ``\"\"\"``.

    gh-744. The summary was the one section spliced in unwrapped, so a long
    ``@brief`` became a single enormous line -- 1396 columns at the worst
    measured case. It cannot simply go through :func:`_wrap`, because its
    first line is three columns shorter than the rest: the caller
    concatenates it onto the opening delimiter, and only that line pays for
    it.

    Parameters
    ----------
    text : str
        The summary sentence, already resolved from ``@brief``/``doc=``.
    width : int, optional
        Budget for the continuation lines. The first line gets ``width - 3``.

    Returns
    -------
    list of str
        One entry per line, unindented. Never empty for non-empty *text*, so
        the caller can keep splicing ``result[0]`` onto its delimiter.

    Examples
    --------
    >>> wrap_summary("Short.")
    ['Short.']
    >>> lines = wrap_summary("word " * 30)
    >>> len(lines[0]) <= DOC_WIDTH - 3
    True
    >>> max(len(x) for x in lines[1:]) <= DOC_WIDTH
    True
    """
    head = _wrap(text, width - 3)
    if len(head) <= 1:
        return head
    # Only line 0 is short; re-flow everything after it at the full width so
    # the delimiter does not narrow the whole paragraph.
    return [head[0]] + _wrap(" ".join(head[1:]), width)


def _leave_room_for_the_closer(lines: list[str], budget: int) -> list[str]:
    """Re-wrap so a formatter can pull the closing ``\"\"\"`` up safely.

    gh-746. jm emits a compliant block whose closing delimiter sits alone::

        \"\"\"Bonferroni per-cell false-alarm probability over the cells.
        \"\"\"

    `ruff format` joins those two lines. It enforces ``line-length`` on code,
    not on string *content*, so it does not check what the joined line
    measures — and at 79 columns exactly, the join lands on 82. The result is
    that pointing a formatter at the stubs (which is what gh-746 asks for)
    silently undoes gh-744 in a six-column window.

    jm cannot stop ruff joining, so it stops producing the shape ruff wants
    to join badly: the final content line is kept three columns short, so
    pulling the delimiter up stays within the target whether or not anything
    ever does it. The output is compliant either way; this only makes it a
    *fixed point* of the formatter rather than merely correct today.

    Moving the last word down is enough — and is the smallest edit that
    restores the invariant — because the width lost is one word, not one
    line.

    Examples
    --------
    >>> _leave_room_for_the_closer(["aaa bbb"], 8)
    ['aaa', 'bbb']
    >>> _leave_room_for_the_closer(["aa", "bb"], 8)
    ['aa', 'bb']
    """

    def _emitted(seq: list[str]) -> int:
        """Columns the final line will actually occupy once rendered.

        Line 0 carries the opening delimiter as well, which is exactly the
        case the first version of this missed: a summary short enough to be
        the *only* content line is still three columns longer than it looks.
        """
        return len(seq[-1]) + (3 if len(seq) == 1 else 0)

    while lines and _emitted(lines) > budget - 3:
        words = lines[-1].split()
        if len(words) < 2:
            break  # a single unsplittable token: leave it rather than lie
        lines = lines[:-1] + [" ".join(words[:-1]), words[-1]]
    return lines


#: The delimiter a generated docstring opens and closes with. A reader that
#: looks for one spells it through this name; a WRITER never does -- it calls
#: :func:`docstring_literal`, the one place a docstring literal is spelled
#: (tests/test_docstring_literal_one_writer.py refuses any other).
TRIPLE_QUOTE = '"""'

#: Characters a source file cannot hold as written: a raw literal would
#: change them (a CR is read as a newline), so they force the escaped form.
_DOC_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def docstring_literal(content: str) -> str:
    r"""The Python literal whose value is exactly *content*.

    The one writer of a generated docstring's delimiters. Every layout --
    one-line or multi-line, a summary, a numpy block, an authored ``doc`` --
    builds the text it wants the docstring to READ BACK as (continuation
    lines already indented, the closer's indent as the last line) and hands
    it here, so no text can end the literal early or come out changed.

    The rule, in order:

    1. Nothing to escape -- no backslash, no triple quote, no closing
       quote, no control character: the plain literal, byte-identical to
       what every layout wrote before.
    2. A backslash, and the raw form can hold the text (no triple quote, no
       closing quote, no unpaired closing backslash, no control character):
       a raw literal, so the markup reads as written (gh-652: ``\log`` in a
       ``:math:`` role, a ``C:\tmp`` path, a doctest's ``"\n"``).
    3. Otherwise the escaped literal: each backslash doubled, a control
       character as ``\xNN``, a triple quote as three escaped quotes, a
       closing quote escaped.

    Examples
    --------
    >>> import ast
    >>> q, b = chr(34), chr(92)
    >>> for text in ["Plain.", "C:" + b + "tmp", q * 3 + "x" + q * 3,
    ...              "ends " + q, "ends " + b, "a" + b + "l " + q * 3]:
    ...     lit = docstring_literal(text)
    ...     assert ast.literal_eval(lit) == text, (text, lit)
    >>> docstring_literal("Plain.") == q * 3 + "Plain." + q * 3
    True
    >>> docstring_literal("C:" + b + "tmp")[:2]
    'r"'
    """
    trail = len(content) - len(content.rstrip("\\"))
    plain = (
        '"""' not in content
        and not content.endswith('"')
        and trail % 2 == 0
        and not _DOC_CTRL.search(content)
    )
    if plain and "\\" not in content:
        return '"""' + content + '"""'
    if plain:
        return 'r"""' + content + '"""'
    body = content.replace("\\", "\\\\")
    body = _DOC_CTRL.sub(lambda m: f"\\x{ord(m.group()):02x}", body)
    body = body.replace('"""', '\\"\\"\\"')
    if body.endswith('"'):
        # Escaped already when an odd run of backslashes precedes it.
        run = len(body[:-1]) - len(body[:-1].rstrip("\\"))
        if run % 2 == 0:
            body = body[:-1] + '\\"'
    return '"""' + body + '"""'


def docstring_lines(content: "Sequence[str]", pad: str) -> "list[str]":
    """:func:`docstring_literal` as the physical lines of a ``.pyi``.

    *content* is the docstring's lines as they READ BACK: the first is the
    text after the opener, each later one already carries its indent (a
    blank stays blank), and a closer on a line of its own is the last line,
    *pad* alone. The opener gets *pad*.

    >>> docstring_lines(["One.", "", "    Two.", "    "], "    ")[0]
    '    \"\"\"One.'
    """
    return (pad + docstring_literal("\n".join(content))).split("\n")


def summary_docstring(
    text: str, indent: int = 8, width: int = STUB_TARGET_WIDTH
) -> list[str]:
    """Render a summary-only docstring block, wrapped to the column target.

    gh-744. A property's ``.pyi`` docstring is a bare summary with no numpy
    sections, so it does not go through :func:`render_numpy_doc` -- it had its
    own one-line emitter in ``_context/_methods``, which meant a long
    ``@brief`` came out at whatever length it was written (358 columns in the
    measured case). This is that emitter, with the wrap the rest of the module
    already applies.

    A summary that fits stays on one line, ``\"\"\"like this.\"\"\"``, because
    that is what every existing stub looks like and reflowing the short ones
    would churn every project's diff for nothing. The one-line budget has to
    pay for *both* delimiters, which is why it is six narrower rather than
    three.

    Parameters
    ----------
    text : str
        The summary sentence.
    indent : int, optional
        Leading spaces. 8 for a property inside a class.
    width : int, optional
        Column target; defaults to the project-wide 79.

    Returns
    -------
    list of str
        Complete docstring lines, delimiters included.

    Examples
    --------
    >>> summary_docstring("Sample rate in Hz.", indent=4)
    ['    \"\"\"Sample rate in Hz.\"\"\"']
    >>> block = summary_docstring("Sample rate in hertz. " * 5, indent=4)
    >>> len(block), max(len(ln) for ln in block) <= STUB_TARGET_WIDTH
    (3, True)
    >>> block[-1]
    '    \"\"\"'
    """
    pad = " " * indent
    budget = width - indent
    text = text.strip()
    one = pad + docstring_literal(text)
    if len(one) <= width:
        return [one]
    lines = _leave_room_for_the_closer(wrap_summary(text, budget), budget)
    return docstring_lines(
        [lines[0], *(f"{pad}{ln}" for ln in lines[1:]), pad], pad
    )


class ClassParam(NamedTuple):
    """One entry in a class docstring's numpy ``Parameters`` block.

    Attributes
    ----------
    type_line : str
        The ``name : annotation, default X`` line, **unindented**. Built by
        the caller, because deriving it is the one genuinely producer-specific
        step: a component reads init-params, a handle reads ``create_args``,
        the composer reads field dicts, and each renders defaults its own way.
    notes : tuple of str
        Free prose beneath the type line — the parameter description, an enum
        choice list, or both. Each is wrapped independently at
        `CLASS_DESC_WIDTH` and indented to the numpy hanging indent, so the
        caller never does its own wrapping.
    """

    type_line: str
    notes: tuple[str, ...] = ()


def class_docstring(
    summary: str,
    *,
    authored: "Sequence[str]" = (),
    body: "Sequence[str]" = (),
    params: "Sequence[ClassParam]" = (),
    raises: "Sequence[tuple[str, str]]" = (),
    warns: "Sequence[tuple[str, str]]" = (),
    tags: "Sequence[tuple[str, str]]" = (),
    trailer: "Sequence[str]" = (),
    blank_before_close: bool = False,
) -> list[str]:
    """Lay out a numpy-style class docstring, wrapped to the column target.

    gh-747. jm had **three** hand-written builders emitting
    ``["    Parameters", "    ----------"]`` — ``_stubs``, ``_composer``, and
    ``_handle`` — and gh-744 fixed the wrapping in two of them. The third kept
    a hard-coded ``_wrap(para, 72)`` and emitted parameter descriptions at
    whatever length they were written, which is how a 108-column line reached
    doppler's ``wfm_sink.pyi`` after gh-744 was declared done. Patching the
    third copy would only have reset the clock; this is the one layout, and
    the three callers now supply content to it rather than re-deriving it.

    What is shared is the *layout*: the widths, the 4-space class indent, the
    8-space numpy hanging indent, the blank-line rules, and the delimiters.
    What stays with each caller is deriving the content — see `ClassParam`.

    Parameters
    ----------
    summary : str
        The summary sentence, spliced onto the opening ``\"\"\"``.
    body : sequence of str, optional
        Extended-description paragraphs between the summary and the
        ``Parameters`` block. Each is wrapped at `CLASS_DOC_WIDTH` and
        followed by a blank line.
    params : sequence of ClassParam, optional
        The ``Parameters`` block. Omitted entirely when empty — an empty
        numpy section header is worse than none.
    raises : sequence of tuple(str, str), optional
        ``(exception_class, description)`` the constructor may raise, from the
        manifest's ``create_error``/``create_error_message`` (gh-805 §F).
    warns : sequence of tuple(str, str), optional
        ``(warning_category, description)`` construction may emit, from
        ``[[<obj>.warnings]]`` (gh-805 §F). Rendered like *raises* and placed
        after it, which is numpydoc's order.
    tags : sequence of tuple(str, str), optional
        The constructor block's `DoxyBlock.tags` (gh-3080), through the
        sections a member's tags fill (`_tag_sections`): ``@note`` to
        ``Notes``, ``@warning`` to ``Warnings``, ``@see`` to ``See Also``,
        ``@throws`` to ``Raises`` ahead of *raises*, ``@deprecated`` to a
        directive under the summary. A ``@retval`` is dropped, as
        ``@return`` is: a class has no ``Returns``. The caller drops jm's
        own constructor note first (`authored_tags`).
    authored : sequence of str, optional
        A manifest ``doc`` as `authored_doc_lines` renders it (gh-1493). When
        given it replaces the summary and is laid out line for line -- never
        wrapped, joined or flattened -- because its layout is the author's.
        A single line that fits renders exactly as a *summary* would, so a
        one-line ``doc`` does not churn.
    trailer : sequence of str, optional
        Ready-indented lines appended before the closing delimiter, for a
        section this function does not model (``_stubs``'s ``Examples``, whose
        doctests must not be wrapped or re-indented).
    blank_before_close : bool, optional
        Emit a blank line after the ``Parameters`` block even when *trailer*
        is empty. ``_stubs`` has always done so and the other two never have;
        the difference is preserved rather than normalised, because changing
        it would churn the stub of every existing project for no gain.

    Returns
    -------
    list of str
        Complete docstring lines, delimiters included, indented ready to
        splice into a class body.

    Examples
    --------
    >>> class_docstring("Short.")
    ['    \"\"\"Short.\"\"\"']
    >>> class_docstring("A thing.", params=[ClassParam("n : int")])
    ['    \"\"\"A thing.', '', '    Parameters', '    ----------', '    n : int', '    \"\"\"']
    >>> block = class_docstring(
    ...     "A thing.",
    ...     params=[ClassParam("n : int", ("word " * 40,))],
    ... )
    >>> max(len(ln) for ln in block) <= STUB_TARGET_WIDTH
    True
    >>> class_docstring("A thing.", tags=[("note", "Not thread-safe.")])[1:]
    ['', '    Notes', '    -----', '    Not thread-safe.', '    \"\"\"']
    """
    pad = " " * CLASS_INDENT
    # gh-805 §F / gh-3080: every section after Parameters, in numpydoc's
    # order, from the one layout a member's sections use. A header
    # `@throws` reads before a manifest-declared failure, as on a member.
    # Built once so the "is there anything to emit" test below and the
    # emission itself read the same list — the shape where a section is
    # added to one and forgotten in the other.
    tag_secs, _retvals = _tag_sections(tags)
    for _cls, _desc in raises:
        tag_secs.setdefault("Raises", []).append(f"{_cls} {_desc}")
    for _cls, _desc in warns:
        tag_secs.setdefault("Warns", []).append(f"{_cls} {_desc}")
    deprecated = _deprecated_lines(tag_secs, CLASS_DOC_WIDTH)
    diagnostics = _tag_section_blocks(
        tag_secs, CLASS_DOC_WIDTH, CLASS_DESC_WIDTH
    )
    # Nothing but a summary: this is exactly `summary_docstring`'s job,
    # including keeping a short one on a single line so existing stubs do not
    # churn, and leaving room for a formatter to pull the closer up (gh-746).
    if authored:
        summary = authored[0]
    only_summary = not (body or params or trailer or diagnostics or deprecated)
    if only_summary:
        if authored:
            return authored_docstring(authored, CLASS_INDENT)
        return summary_docstring(summary, indent=CLASS_INDENT)

    head = list(authored) or wrap_summary(summary, CLASS_DOC_WIDTH)
    lines = [head[0]]
    lines += [f"{pad}{ln}" if ln else "" for ln in head[1:]]
    lines += [f"{pad}{ln}".rstrip() for ln in deprecated]
    lines += [""]

    for para in body:
        lines += [
            f"{pad}{w}".rstrip()
            for w in _paragraph_lines(para, CLASS_DOC_WIDTH)
        ] + [""]

    if params:
        lines += [f"{pad}Parameters", f"{pad}----------"]
        for p in params:
            lines.append(f"{pad}{p.type_line}")
            for note in p.notes:
                # gh-901: a note carrying newlines is a preserved structure —
                # an enum's choice list is the case that introduced it — so
                # each line wraps within itself instead of being re-flowed
                # into one paragraph: the rule a member's body follows.
                lines += [
                    f"{pad}    {w}".rstrip()
                    for w in _paragraph_lines(note, CLASS_DESC_WIDTH)
                ]
        if blank_before_close or trailer or diagnostics:
            lines += [""]

    # Each section opens with its own blank separator, so it is dropped when
    # the block above already left one — two blanks between numpy sections is
    # a paragraph break, and numpydoc reads it as the section body ending.
    for sec in diagnostics:
        if lines and lines[-1] == "":
            sec = sec[1:]
        lines += [f"{pad}{ln}".rstrip() for ln in sec]
        if blank_before_close or trailer:
            lines += [""]

    lines += list(trailer)
    return docstring_lines([*lines, pad], pad)


def example_budget(indent: int, width: int = STUB_TARGET_WIDTH) -> int:
    """Content columns an authored ``@code`` line may use at *indent*.

    gh-752. An author writes ``@code`` inside a C comment, where the visible
    margin is the header's own 79 columns minus the ``` * ``` decoration. jm
    strips that decoration and re-indents the line to sit inside a docstring,
    so the budget the author must actually hit is ``79 - indent`` — 71 for a
    class member, 75 for a module-level function.

    Neither number is visible from the header, and which applies depends on
    where the documented function ends up in the generated stub. That is why
    this lives in jm: a downstream gate can see the overflow but cannot
    compute the budget, so it cannot tell the author what to aim for.
    """
    return width - indent


def example_overflows(
    examples: list[str],
    indent: int,
    width: int = STUB_TARGET_WIDTH,
) -> list[tuple[str, int]]:
    """``(line, emitted_columns)`` for each ``@code`` line too wide to fit.

    Reports rather than repairs, deliberately. These lines are the author's:
    they are doctests, so re-wrapping a ``>>>`` changes what runs, and the
    overflow is overwhelmingly a trailing aligned comment whose column is a
    deliberate choice. jm's job is to say which line, by how much, and what
    the target is — the edit belongs in the header.

    Parameters
    ----------
    examples : list of str
        Verbatim ``@code`` interior lines, as parsed.
    indent : int
        Leading spaces the renderer will add. 8 inside a class, 4 for a
        module-level function.
    width : int, optional
        Column target; defaults to the project-wide 79.

    Returns
    -------
    list of tuple(str, int)
        One entry per overflowing line, in order, with the column count it
        will actually occupy.

    Examples
    --------
    >>> example_overflows([">>> x = 1"], 8)
    []
    >>> line = ">>> obj.step(1.0)" + " " * 4 + "# " + "a" * 60
    >>> example_overflows([line], 8)[0][1]
    91
    """
    out: list[tuple[str, int]] = []
    for ex in examples:
        text = ex.rstrip()
        if not text:
            continue
        cols = indent + len(text)
        if cols > width:
            out.append((text, cols))
    return out


def wrap_structured_line(line: str, width: int = DOC_WIDTH) -> list[str]:
    """Wrap one list item, hanging-indenting its continuations.

    gh-653 emits a structured paragraph verbatim, on the principle that its
    line breaks are the author's. gh-717 then folds a wrapped continuation
    back into its item — which is correct, and which makes the item longer
    than the line it has to fit: doppler's ``nearest:`` bullet comes back at
    118 columns, undoing gh-744 for exactly the shape gh-653 exists to
    protect.

    Both rules survive if the item is re-wrapped *within itself*::

        - nearest: the floor or the next index, whichever `point` is
          closer to (an exact 0.5 tie selects the floor index)

    The break moves, the structure does not, and the reader sees a list. The
    hanging indent is the marker's own width, so continuations line up under
    the item text the way every markdown renderer draws them.

    **A table row is returned untouched.** Its columns *are* its meaning, and
    a wrapped ``| a | b |`` is not a narrower table — it is a broken one. A
    table wider than the target stays wide, and the gh-744 gate reports it,
    which is the honest outcome for something jm cannot fix without
    destroying it.

    Examples
    --------
    >>> for ln in wrap_structured_line("- alpha beta gamma delta", 16):
    ...     print(repr(ln))
    '- alpha beta'
    '  gamma delta'
    >>> wrap_structured_line("| a | b |", 4)
    ['| a | b |']
    """
    stripped = line.strip()
    if len(stripped) <= width:
        # Already fits: return it byte-identical. Re-flowing a line that did
        # not need it would collapse the author's own intra-item alignment —
        # `- floor:   nearest index…` lines its descriptions into a column,
        # and `_wrap` splits on whitespace, so it cannot preserve that. Only
        # an item that overflows pays the cost, which keeps gh-653's promise
        # intact for every list short enough to keep it.
        return [line]
    if stripped.startswith("|"):
        return [line]
    m = _STRUCTURED_RE.match(stripped)
    if not m:
        return _wrap(stripped, width) or [line]
    hang = " " * len(m.group(0))
    head, *rest = _wrap(stripped, width) or [stripped]
    if not rest:
        return [head]
    return [head] + [
        hang + w for w in _wrap(" ".join(rest), width - len(hang))
    ]


def render_numpy_doc(
    block: DoxyBlock | None,
    name: str,
    py_params: list[tuple[str, str]],
    ret_ann: str,
    override: str = "",
    *,
    indent: int = 8,
    skeleton_fallback: bool = False,
    param_fallback: str = "Input.",
    param_defaults: "dict[str, str] | None" = None,
    param_docs: "dict[str, str] | None" = None,
    authored_doc: str = "",
    return_fallback: str = "Output.",
    raises: "list[tuple[str, str]] | None" = None,
    none_when: str = "",
    ret_fields: "list[str] | None" = None,
) -> list[str]:
    """Return `.pyi` numpy-docstring lines for one method or free function.

    **The** renderer for a member docstring (gh-651). Every generator that
    turns a :class:`DoxyBlock` into numpy text routes through here — the
    module-aggregated ``.pyi`` (``_stubs``), a standalone object's methods
    (``_context/_methods``), free functions, and ``jm handle`` methods — so
    the layout cannot drift between them. It previously had two hand-written
    implementations that disagreed on three things at once: whether the
    extended description appeared at all, whether a ``Parameters`` entry
    carried its type, and whether the blank line between sections was blank
    or eight spaces.

    Parameters
    ----------
    block : DoxyBlock or None
        Parsed header comment; ``None`` when the header documents nothing.
    name : str
        Member name, used for the summary fallback.
    py_params : list of tuple(str, str)
        ``(name, annotation)`` for the Python-facing arguments to document,
        in order. Only these appear in ``Parameters``; since gh-1042 they
        include the binding's own ``count`` / ``out=`` where it has them.
    ret_ann : str
        Python return annotation; ``"None"`` suppresses the ``Returns``
        section entirely.
    override : str, optional
        Manifest ``doc=``, which outranks the header ``@brief``.
    indent : int, optional
        Leading spaces. 8 inside a class, 4 for a module-level function.
    skeleton_fallback : bool, optional
        What to emit when there is nothing to derive from — no *block* and no
        *override*. ``False`` (the default, and what the aggregated ``.pyi``
        has always done) collapses to the one-line name stub. ``True`` keeps
        the full section skeleton with ``Input.``/``Output.`` placeholders,
        which is what a standalone object's ``.pyi`` has always done.

        Settled by gh-1292: every method face -- both stubs and both
        runtime docs -- passes ``True``, because gh-1042's rule is that every
        parameter in the signature has an entry, and a module object's stub
        alone breaking it made ``help()`` list parameters the stub did not.
        ``False`` remains for the faces that collapse on BOTH sides alike (an
        undocumented module free function), where emitting the skeleton on
        one face would open a divergence rather than close one.
    raises : list of tuple(str, str), optional
        ``(exception_class, description)`` the *manifest* declares this member
        raises, rendered as a numpy ``Raises`` section (gh-869). Distinct from
        a header ``@throws``, which the block carries and which is merged with
        these; both end up in the one section.
    param_defaults : dict, optional
        `_gluedoc.binding_param_docs`: jm's description of each binding
        argument this member synthesized, used when the header has none.
    none_when : str, optional
        The sentence saying when an optional return is ``None``, appended
        to the ``Returns`` description -- `_diagnostics.empty_is_none_doc`
        for a method (gh-2183). Both faces take it, as they take *raises*.
    ret_fields : list of str, optional
        `_record.returns_fields`: the columns of a structured result, laid
        out below the ``Returns`` description (gh-2539). Given, they replace
        *return_fallback* -- a header ``@return`` still reads first. Both
        faces take it, as they take *none_when*.

    Returns
    -------
    list of str
        Complete docstring lines, opening and closing ``\"\"\"`` included.
    """
    pad = " " * indent
    if block is not None and block.verbatim:
        return authored_docstring(block.verbatim, indent)  # gh-2498
    if (
        block is None
        and not override
        and not skeleton_fallback
        and not raises
        and not authored_doc
        and not param_docs
    ):
        return [pad + docstring_literal(name_summary(name))]

    lines, examples = _numpy_sections(
        block,
        name,
        py_params,
        ret_ann,
        override,
        skeleton_fallback=skeleton_fallback,
        param_fallback=param_fallback,
        param_defaults=param_defaults,
        param_docs=param_docs,
        authored_doc=authored_doc,
        return_fallback=return_fallback,
        raises=raises,
        none_when=none_when,
        ret_fields=ret_fields,
    )
    # gh-652: a backslash in a plain triple-quoted string is an invalid escape
    # sequence — `\l` in `:math:`20\log_{10}(g)`` is the common case — and
    # that is a SyntaxWarning on 3.12+ *in the generated project*. Emitting the
    # docstring raw fixes it while preserving the markup for a docs build;
    # escaping would render `\\log`. Only docstrings containing a backslash
    # change, so this is invisible everywhere else.
    # gh-877: a skeleton with nothing to put in it collapses to the one-line
    # form. The renderer omits a section it cannot fill, so a member with no
    # parameters and no return value (`reset`) reaches here with the summary
    # alone — and the two-line spelling of that summary carries exactly as much
    # information as the one-line spelling.
    #
    # That matters because `jm status --check` compares byte-for-byte: emitting
    # the long form would report drift in every existing project, for every
    # such member, in exchange for a newline. "Skeleton everywhere" is a rule
    # about what gets *documented*, not a licence to reformat what does not.
    # `override` is deliberately NOT part of this condition: a built-in always
    # supplies its canned summary as the override, so requiring its absence
    # would mean this never fires for the members it exists for.
    if (
        block is None
        and skeleton_fallback
        and not raises
        and not examples
        and len(lines) == 1
    ):
        return [pad + docstring_literal(lines[0])]

    # gh-652's raw literal for a backslash is `docstring_literal`'s rule.
    out = [lines[0]]
    # Blank separators must stay genuinely blank: `pad` on an empty line is
    # trailing whitespace, which is what one of the two pre-gh-651 renderers
    # used to emit (eight spaces) and the other did not.
    out += [f"{pad}{ln}".rstrip() for ln in lines[1:]]
    if examples:  # @code ... @endcode -> runnable doctest
        out += ["", f"{pad}Examples", f"{pad}--------"]
        out += [f"{pad}{ex}".rstrip() for ex in examples]
    # Trailing blank: under pytest --doctest-glob the .pyi is parsed as a
    # text file, where expected output runs until a blank line — without
    # this the closing `"""` is swallowed into the last example's output.
    # Whether the example came from `@code` or is the end of an authored
    # `doc` (a handle method's, gh-2176): `_ends_in_doctest` is the one rule
    # `authored_docstring` applies too.
    if examples or _ends_in_doctest(lines):
        out.append("")
    return docstring_lines([*out, pad], pad)


# gh-652: where each quarantined Doxygen block tag lands in numpy's standard.
# Largely a mapping table rather than a design problem — numpydoc already has a
# section for nearly every one. Two calls are worth stating outright:
#
# * ``@pre``/``@post``/``@invariant`` go to ``Notes``, not a section of their
#   own. numpydoc has no precondition section, and inventing one puts
#   non-standard headings into every downstream docs build.
# * ``@retval`` merges into ``Returns`` (handled separately below), because a
#   C function returning 0/-1 becomes a Python method that raises or returns —
#   the per-value rows still read correctly there and have no other home.
_TAG_SECTION = {
    "note": "Notes",
    "attention": "Notes",
    "remark": "Notes",
    "remarks": "Notes",
    "pre": "Notes",
    "post": "Notes",
    "invariant": "Notes",
    "par": "Notes",
    "warning": "Warnings",
    "see": "See Also",
    "sa": "See Also",
    "throws": "Raises",
    "exception": "Raises",
}

# C-side metadata with no Python meaning. Dropped deliberately, and named here
# so "dropped" is a decision a reader can audit rather than an omission.
_TAG_DROPPED = frozenset(
    {
        "todo",
        "bug",
        "since",
        "version",
        "ingroup",
        "tparam",
        "copydoc",
        "copybrief",
        "file",
        "author",
    }
)

# numpydoc's section order. Anything jm emits must follow it, or tooling that
# parses by section (griffe, numpydoc's own validator) mis-associates the body.
#
# gh-805 §F: ``Warns`` sits between ``Raises`` and ``See Also`` in numpydoc's
# standard, and it is not the same section as ``Warnings`` further down —
# ``Warns`` is the structured list of warning *categories* a call may emit,
# ``Warnings`` is free cautionary prose. Both appear here because jm emits
# both, from different inputs, and the near-identical names are exactly the
# pair a future edit would collapse.
_SECTION_ORDER = ("Raises", "Warns", "See Also", "Notes", "Warnings")

#: Sections whose entries are ``(type, description)`` rather than free prose:
#: the type alone on its line, the description indented under it. numpydoc
#: renders `Raises` and `Warns` identically, so they share one layout.
TYPED_SECTIONS = ("Raises", "Warns")


def typed_section(
    heading: str,
    entries: "Sequence[tuple[str, str]]",
    desc_width: int,
    fallback: str = "Raised.",
) -> list[str]:
    """Lay out a ``Raises``/``Warns`` section, unindented.

    numpydoc wants the exception or warning class on a line of its own with an
    indented description beneath — not one run-on line. Both faces need that
    layout and both used to be candidates for writing it out: the method face
    had it inline in `_numpy_sections`, and gh-805 §F needed the same thing for
    the class docstring, at a different width. A second copy is how the two
    would come to disagree about the fallback text or the hanging indent, so
    the layout lives here and the callers supply content and width.

    Parameters
    ----------
    heading : str
        ``"Raises"`` or ``"Warns"``. Underlined to its own length.
    entries : sequence of tuple(str, str)
        ``(class_name, description)`` pairs, in the order they should read.
    desc_width : int
        Column budget for the wrapped description, already net of its own
        four-space hanging indent. The class face and the member face differ
        here because their base indents differ.
    fallback : str, optional
        Description for an entry that carries none.

    Returns
    -------
    list of str
        Lines with no base indent, opening with a blank separator so the
        caller can splice without tracking whether one is needed.

    Examples
    --------
    >>> typed_section("Raises", [("ValueError", "If n < 0.")], 60)
    ['', 'Raises', '------', 'ValueError', '    If n < 0.']
    >>> typed_section("Warns", [("UserWarning", "")], 60, "Emitted.")
    ['', 'Warns', '-----', 'UserWarning', '    Emitted.']
    """
    out = ["", heading, "-" * len(heading)]
    for cls, desc in entries:
        out.append(cls)
        out += [
            f"    {w}" for w in _wrap(desc.strip() or fallback, desc_width)
        ]
    return out


# ``@f$ ... @f$`` is Doxygen's inline math. Mapped to reST ``:math:`` so a docs
# build renders it — and, just as importantly, so the backslashes inside it are
# handled deliberately rather than landing in a plain Python string literal
# (see `_needs_raw_string`).
_MATH_RE = re.compile(r"[@\\]f\$(.+?)[@\\]f\$", re.DOTALL)


def _map_math(text: str) -> str:
    """Rewrite Doxygen inline math to reST ``:math:`` (gh-652).

    >>> _map_math("Gain in dB: @f$ 20\\\\log_{10}(g) @f$.")
    'Gain in dB: :math:`20\\\\log_{10}(g)`.'
    """
    return _MATH_RE.sub(lambda m: f":math:`{m.group(1).strip()}`", text)


def _clean(text: str) -> str:
    """Inline-marker strip plus math mapping, applied to every parsed field."""
    return _map_math(_strip_doxy_inline(text))


def _tag_sections(
    tags: "Sequence[tuple[str, str]]",
) -> tuple[dict[str, list[str]], list[str]]:
    """Group a block's quarantined *tags* into numpy sections (gh-652).

    A member's block and a class's constructor block both come through
    here (gh-3080), so a tag lands in the same section on either.

    Returns
    -------
    tuple
        ``(sections, retvals)`` — ``sections`` maps a numpy heading to its
        entry lines, ``retvals`` are the ``@retval`` rows the caller folds
        into ``Returns``.
    """
    sections: dict[str, list[str]] = {}
    retvals: list[str] = []
    for cmd, raw in tags:
        text = raw.strip()  # already cleaned at parse time
        if not text or cmd in _TAG_DROPPED:
            continue
        if cmd == "retval":
            retvals.append(text)
            continue
        if cmd == "deprecated":
            # reST directive rather than a section: numpydoc renders it as an
            # admonition wherever it appears, and it reads as part of the
            # description rather than as trailing metadata.
            sections.setdefault("__deprecated__", []).append(text)
            continue
        dest = _TAG_SECTION.get(cmd)
        if dest is None:
            continue  # unrecognised -> still quarantined, still dropped
        sections.setdefault(dest, []).append(text)
    return sections, retvals


def _paragraph_lines(para: str, width: int) -> list[str]:
    """One extended-description paragraph, wrapped to *width*.

    gh-653: a paragraph carrying newlines is a preserved structure -- a
    bullet list or a table -- so its line breaks are the author's and
    `group_paragraphs`'s, not this function's to re-flow. gh-717/gh-744:
    each *item* is still wrapped within itself, because folding a wrapped
    continuation back into its bullet makes the bullet longer than the 79
    columns everything else is held to. A table row is the one thing left
    verbatim -- see `wrap_structured_line`. A member's body and a class's
    (gh-3080) are laid out by this one rule.

    >>> _paragraph_lines("- one\\n- two", 40)
    ['- one', '- two']
    """
    if "\n" not in para:
        return _wrap(para, width)
    out: list[str] = []
    for sline in para.split("\n"):
        out += wrap_structured_line(sline, width)
    return out


def _deprecated_lines(tag_secs: dict[str, list[str]], width: int) -> list[str]:
    """Pop ``@deprecated`` from *tag_secs* as reST directives.

    A directive rather than a section: numpydoc renders it as an admonition
    wherever it appears, and it reads as part of the description rather than
    as trailing metadata. Each directive opens with a blank separator.
    """
    out: list[str] = []
    for note in tag_secs.pop("__deprecated__", []):
        out += ["", ".. deprecated::"] + [
            f"   {w}" for w in _wrap(note, width - 3)
        ]
    return out


def _tag_section_blocks(
    tag_secs: dict[str, list[str]], doc_width: int, desc_width: int
) -> list[list[str]]:
    """The numpy sections a block's tags fill, in numpydoc's order.

    The one layout of ``Raises`` / ``Warns`` / ``See Also`` / ``Notes`` /
    ``Warnings`` for a member docstring and a class docstring alike
    (gh-3080: the class dropped all but the manifest's ``Raises`` and
    ``Warns``). Each section is its own list of unindented lines, opening
    with a blank separator, so a caller can drop that separator when the
    line above it is already blank.

    Examples
    --------
    >>> _tag_section_blocks({"Notes": ["A.", "B."]}, 40, 36)
    [['', 'Notes', '-----', 'A.', '', 'B.']]
    """
    blocks: list[list[str]] = []
    for heading in _SECTION_ORDER:
        entries = tag_secs.get(heading)
        if not entries:
            continue
        if heading in TYPED_SECTIONS:
            # numpydoc wants `ExceptionType` then an indented description, not
            # one run-on line. `@throws ValueError if n < 0` carries the type
            # as its first token, which is the convention Doxygen users already
            # follow — so splitting on the first space recovers the pair the
            # shared layout wants.
            blocks.append(
                typed_section(
                    heading,
                    [
                        (e.partition(" ")[0], e.partition(" ")[2])
                        for e in entries
                    ],
                    desc_width,
                )
            )
            continue
        sec = ["", heading, "-" * len(heading)]
        for i, entry in enumerate(entries):
            # Notes and Warnings are free prose, so consecutive entries must be
            # blank-line separated — otherwise two `@note`s render as one
            # run-on paragraph, which is what the reader would blame on jm.
            if i and heading in ("Notes", "Warnings"):
                sec.append("")
            sec += _wrap(entry, doc_width)
        blocks.append(sec)
    return blocks


def _numpy_sections(
    block: DoxyBlock | None,
    name: str,
    py_params: list[tuple[str, str]],
    ret_ann: str,
    override: str = "",
    *,
    skeleton_fallback: bool = False,
    param_fallback: str = "Input.",
    param_defaults: "dict[str, str] | None" = None,
    param_docs: "dict[str, str] | None" = None,
    authored_doc: str = "",
    return_fallback: str = "Output.",
    raises: "list[tuple[str, str]] | None" = None,
    none_when: str = "",
    ret_fields: "list[str] | None" = None,
) -> tuple[list[str], list[str]]:
    """Unindented numpy section lines, with ``Examples`` kept separate.

    The shared core of both faces (gh-642). The ``.pyi`` face
    (:func:`render_numpy_doc`) indents these, wraps them in ``\"\"\"`` and
    appends the ``Examples`` block; the runtime face
    (:func:`render_runtime_doc`) takes them as-is and drops ``Examples``.
    Keeping ``Examples`` out of the returned lines is what lets the runtime
    face discard it without having to recognise where the section starts.

    Returns
    -------
    tuple
        ``(section_lines, example_lines)``. ``section_lines[0]`` is the
        summary, never blank — the caller splices it onto its own opening
        delimiter.
    """
    if block is not None:
        summary, body, descs, ret, examples = render_numpy_method_doc(
            block, py_params
        )
    else:
        summary, body, descs, ret, examples = "", [], {}, "", []
    # gh-1493: a manifest `doc` is rendered as the author laid it out and
    # outranks everything; a header's `@brief` -- and any other `override`,
    # which callers also use for a header brief -- is still jm's to wrap
    # (gh-744). Two sources, two rules, two inputs.
    authored = authored_doc_lines(authored_doc)
    summary = authored[0] if authored else (override or summary)
    if not summary:
        # gh-867: capitalised on BOTH faces. `skeleton_fallback` used to
        # decide this too, so one flag answered two questions -- "emit the
        # section skeleton?" and "how is a name-derived summary spelled?" --
        # and the answers had no reason to travel together. The cost was that
        # the same undocumented member read `Close.` in a module-aggregated
        # stub and `close.` in a standalone one, and `steps.` at runtime.
        #
        # A capitalised sentence is also simply the right answer: numpydoc
        # wants the summary capitalised and terminated, and gh-685 already
        # pinned that spelling as a deliberate guarantee for views. The flag
        # now controls the skeleton alone, which is what its name says.
        summary = name_summary(name)
    # gh-652: quarantined block tags become real numpy sections. Rendered here
    # rather than in either face, so both get them from the one builder.
    tag_secs, retvals = _tag_sections(block.tags if block else ())
    # gh-869: an exception the *manifest* declares. A header ``@throws`` is
    # the same section reached from the other direction, so it is merged into
    # the same list rather than rendered beside it — two ``Raises`` headings
    # in one docstring is not a numpy document. Declared entries come last:
    # a header that documents the failure in the author's own words should
    # read first.
    for _cat, _desc in raises or []:
        tag_secs.setdefault("Raises", []).append(f"{_cat} {_desc}")
    # gh-744: the summary wraps like every other section. It used to be the
    # single exception, spliced in at whatever length the header wrote it.
    out = authored or wrap_summary(summary)
    out += _deprecated_lines(tag_secs, DOC_WIDTH)
    # `body` arrives already grouped into paragraphs by
    # render_numpy_method_doc, so re-group would be a no-op — wrap only.
    for para in body:
        out += [""] + _paragraph_lines(para, DOC_WIDTH)
    # gh-678: descriptions wrap on the same rule as the body. They used to be
    # emitted verbatim however long they were, so one docstring could carry a
    # wrapped summary directly above a 110-column parameter description. The
    # continuation indent is four deeper than the section, so the budget is
    # four narrower; `_wrap` still never splits a token, so a lone URL or long
    # identifier overflows rather than being broken.
    if py_params:
        out += ["", "Parameters", "----------"]
        for pname, ann in py_params:
            out.append(f"{pname} : {ann}")
            # gh-1493: a manifest `doc` on the param, as written. It outranks
            # the header `@param` -- the order `init_param` has always had
            # (`_state._pdoc`) -- and was otherwise accepted and dropped.
            authored = authored_doc_lines((param_docs or {}).get(pname, ""))
            if authored:
                out += [f"    {ln}" if ln else "" for ln in authored]
                # gh-2379: an enum-backed parameter's choices follow the
                # author's text, as they do on an init parameter.
                # gh-2399: through the wrapper the no-doc path below uses,
                # directly under the author's text, as an init parameter's
                # are -- not a blank line and one unwrapped line.
                if isinstance(ann, EnumAnn) and ann.choices:
                    out += [
                        f"    {w}"
                        for w in _wrap(
                            enum_param_desc(ann.choices), DESC_WIDTH
                        )
                    ]
                continue
            # gh-1042: precedence is header > jm's per-name default >
            # the generic fallback. The middle rung exists because `count`
            # and `out=` are jm's own arguments and "Input." is wrong for
            # both -- but an author who documents them still outranks jm.
            desc = (
                descs.get(pname)
                or (param_defaults or {}).get(pname)
                or param_fallback
            )
            out += [f"    {w}" for w in _wrap(desc, DESC_WIDTH)]
    if ret_ann != "None":
        out += ["", "Returns", "-------", ret_ann]
        # gh-2539: a structured result's columns say what it is, so they
        # stand in for the generic fallback; a header `@return` still
        # leads, the columns below it.
        _ret_desc = ret or ("" if ret_fields else return_fallback)
        if none_when:
            # gh-2183: WHEN the optional annotation above is None, after
            # what the value is. A description without a closing stop gets
            # one, so the two read as two sentences rather than one.
            _ret_desc = _ret_desc.rstrip()
            if _ret_desc and _ret_desc[-1] not in ".!?":
                _ret_desc += "."
            _ret_desc = f"{_ret_desc} {none_when}".strip()
        if _ret_desc:
            out += [f"    {w}" for w in _wrap(_ret_desc, DESC_WIDTH)]
        if ret_fields:
            # Laid out by `_record.returns_fields`, one entry per column,
            # so they are indented rather than re-wrapped into a paragraph.
            out += [""] if _ret_desc else []
            out += [f"    {ln}" if ln else "" for ln in ret_fields]
        # gh-652: `@retval <v> <desc>` rows read as additional Returns entries.
        # A C function returning 0/-1 becomes a Python method that raises or
        # returns a value, and numpy has no other home for the per-value rows.
        for rv in retvals:
            head, _, rest = rv.partition(" ")
            out.append(head)
            out += [
                f"    {w}"
                for w in _wrap(rest.strip() or "Return value.", DESC_WIDTH)
            ]
    for sec in _tag_section_blocks(tag_secs, DOC_WIDTH, DESC_WIDTH):
        out += sec
    return out, examples


def render_runtime_doc(
    block: DoxyBlock | None,
    name: str,
    py_params: list[tuple[str, str]],
    ret_ann: str,
    override: str = "",
    *,
    param_fallback: str = "Input.",
    param_defaults: "dict[str, str] | None" = None,
    param_docs: "dict[str, str] | None" = None,
    authored_doc: str = "",
    return_fallback: str = "Output.",
    raises: "list[tuple[str, str]] | None" = None,
    none_when: str = "",
    ret_fields: "list[str] | None" = None,
) -> list[str]:
    """Return runtime ``__doc__`` lines for one method, class or property.

    The numpy block the ``.pyi`` already builds, minus only the parts that
    mean nothing outside a stub file: no indentation and no ``\"\"\"``
    delimiters (gh-642). Callers splice the result into a C string literal via
    ``_context._parse._build_ml_doc``, between their signature line and the
    synthesized doctest they already emit.

    Because this shares :func:`_numpy_sections` with the stub face, the
    returned text *is* the stub's text with the indent and delimiters removed.
    That is the invariant, and it is what makes the two faces unable to drift;
    see ``tests/test_gh642_runtime_doc_parity.py``.

    **On ``Examples``.** doppler's answer in doppler-dsp/doppler#568 was to
    leave them out of the runtime face: their coverage meter scores a callable
    runtime-FULL once *an* example is present, the synthesized doctest each
    caller appends already satisfies that, and ``Examples`` is the bulkiest
    section — so on their metric it is pure ``.so`` weight. They are rendered
    anyway, because that metric is not the reason the section exists.
    ``help(obj.method)`` at a REPL is where someone asks "how do I actually
    use this?", and answering it with less than a stub file they will never
    open is the exact complaint gh-642 was filed about. A rule with no
    exceptions is also worth more than the bytes: "the runtime block is the
    stub block" needs no caveat re-derived by every future reader.

    A member whose header carries no ``@code`` is unaffected — the section is
    only emitted when there is something real to put in it, and the
    synthesized doctest stays below this block either way.

    Parameters
    ----------
    block : DoxyBlock or None
        Parsed header comment; ``None`` when the header documents nothing.
    name : str
        Member name, used only for the summary fallback.
    py_params : list of tuple(str, str)
        ``(name, annotation)`` for the documented arguments, in order. Must be
        the *same* list handed to :func:`render_numpy_doc` for this member —
        passing a different one is precisely the drift this exists to prevent.
    ret_ann : str
        Python return annotation; ``"None"`` suppresses ``Returns``.
    override : str, optional
        Summary that outranks the header ``@brief`` — the manifest ``doc=``,
        or the caller's own shape-specific default sentence.
    none_when : str, optional
        When an optional return is ``None``; see :func:`render_numpy_doc`.
        Must be the same sentence the stub face is given (gh-2183).
    ret_fields : list of str, optional
        A structured result's columns; see :func:`render_numpy_doc`. Must
        be the same lines the stub face is given (gh-2539).

    Returns
    -------
    list of str
        Section lines, summary first, with no trailing blank line.

    Examples
    --------
    >>> blk = DoxyBlock(brief="Filter a block.", returns="Filtered output.")
    >>> render_runtime_doc(blk, "run", [("x", "ndarray")], "ndarray")
    ['Filter a block.', '', 'Parameters', '----------', 'x : ndarray', \
'    Input.', '', 'Returns', '-------', 'ndarray', '    Filtered output.']
    """
    if block is not None and block.verbatim:
        return list(block.verbatim)  # gh-2498: the stub face's text
    lines, examples = _numpy_sections(
        block,
        name,
        py_params,
        ret_ann,
        override,
        skeleton_fallback=True,
        param_fallback=param_fallback,
        param_defaults=param_defaults,
        param_docs=param_docs,
        authored_doc=authored_doc,
        return_fallback=return_fallback,
        raises=raises,
        none_when=none_when,
        ret_fields=ret_fields,
    )
    if examples:  # @code ... @endcode -> runnable doctest
        lines += ["", "Examples", "--------", *(e.rstrip() for e in examples)]
    return lines


class EnumAnn(str):
    """The annotation of an enum-backed parameter, with its choices.

    gh-2379. An enum-backed parameter is a C ``int`` and, in Python, one of a
    set of strings. The header's ``@param`` prose describes the C ``int`` --
    ``0 little, 1 big.`` -- so a docstring that repeated it told the caller
    to pass a number the binding refuses. Every face already computes the
    parameter's annotation; carrying the choices on that same object lets
    the ONE place that picks a description, `render_numpy_method_doc`,
    document the choices instead, without a parallel argument threaded
    through every renderer.

    gh-2736: the annotation is ``Literal[...]`` of the choices, spelled by
    :func:`~just_makeit._types.enum_literal` -- the spelling an init param's
    ``string_enum:`` has always had. It was ``str`` here, so the same enum
    read ``Literal`` on a constructor and ``str`` on a method, and a caller
    deriving values from the stub (doppler's mutator gate) could not find
    the legal ones. Every face that builds one -- a method parameter in both
    ``.pyi`` producers, a module function's, a handle's -- now says it.

    gh-2679: a ``Parameters`` type line also carries the parameter's default
    (``Literal[...], default 'rs'``, :func:`defaulted_ann`). *spelled* is
    that line, and the choices ride along with it; a signature never gets
    one.

    Examples
    --------
    >>> a = EnumAnn(["le", "be"])
    >>> a, a.choices
    ('Literal["le", "be"]', ('le', 'be'))
    >>> EnumAnn([])
    'str'
    """

    choices: "tuple[str, ...]"

    def __new__(
        cls, choices: "Collection[str]", spelled: str = ""
    ) -> "EnumAnn":
        from ._types import enum_literal

        obj = super().__new__(cls, spelled or enum_literal(choices))
        obj.choices = tuple(choices)
        return obj


def defaulted_ann(ann: str, default: str) -> str:
    """A ``Parameters`` type line with the parameter's default appended.

    gh-2679. numpydoc spells an optional parameter's default on its type
    line -- ``gain : float, default 1.0`` -- and that is how a constructor
    parameter has always read. A method's and a module function's
    parameters had no such clause on either docstring face, so a default
    reached a caller only through the stub signature, and a default the
    signature cannot spell (a header constant, ``...`` there) reached it
    nowhere. *default* is the text to show, already spelled for Python or
    named in C (:func:`~just_makeit._context._types.doc_default`); empty
    leaves *ann* as it is. An :class:`EnumAnn` keeps its choices.

    Examples
    --------
    >>> defaulted_ann("int", "LIMIT_NONE")
    'int, default LIMIT_NONE'
    >>> defaulted_ann("float", "")
    'float'
    >>> a = defaulted_ann(EnumAnn(["le", "be"]), "'le'")
    >>> print(a, a.choices)
    Literal["le", "be"], default 'le' ('le', 'be')
    """
    if not default:
        return ann
    spelled = f"{ann}, default {default}"
    if isinstance(ann, EnumAnn):
        return EnumAnn(ann.choices, spelled)
    return spelled


def enum_param_desc(choices: "Collection[str]") -> str:
    """What documents an enum-backed parameter: the strings it takes.

    The header's ``@param`` prose is not used (gh-2379): it describes the C
    ``int`` the choice is looked up to. The one sentence is the one the
    handle face has said since gh-2228.

    Examples
    --------
    >>> enum_param_desc(["le", "be"])
    'One of ``"le"``, ``"be"``.'
    >>> enum_param_desc([])
    ''
    """
    if not choices:
        return ""
    return "One of " + ", ".join(f'``"{c}"``' for c in choices) + "."


def render_numpy_method_doc(
    block: DoxyBlock,
    py_params: list[tuple[str, str]],
) -> tuple[str, list[str], dict[str, str], str, list[str]]:
    """Resolve a method's prose fields from *block* for numpy rendering.

    This returns the *pieces* (not a fully formatted docstring) so each
    generator can splice them into its own indentation and combine them with
    the synthesized ``Examples`` block it already builds.

    Parameters
    ----------
    block : DoxyBlock
        Parsed header comment for this method.
    py_params : list of tuple(str, str)
        ``(name, type_annotation)`` for the *Python-facing* arguments only,
        in order. Each takes the ``@param`` of its own name, or of the C
        name jm gives it in the prototype (:data:`C_PARAM_NAMES`: the block
        input ``x`` is ``in``), and nothing else (gh-2223). A C-only
        ``@param`` (``state``, ``x_len``, ``max_out``) documents no Python
        argument, and an argument with no ``@param`` of its name gets ``""``
        -- never the prose of whichever ``@param`` shares its position.

        Since gh-1042 the caller includes the binding's own ``count`` /
        ``out=`` here when the shape offers them, so they are documented and
        — because this list is the filter — documentABLE. ``out`` used to be
        listed above as C-only, which it is not: it is Python-facing, and
        treating it as C-only is what silently discarded an authored
        ``@param out``.

    Returns
    -------
    tuple
        ``(summary, body_paragraphs, param_desc_by_name, return_desc,
        example_lines)`` where ``body_paragraphs`` is the extended description
        grouped into flowing paragraphs, ``param_desc_by_name`` maps each Python
        arg name to its description (possibly empty), and ``example_lines`` are
        the verbatim ``@code`` doctest lines (empty if none).

    Examples
    --------
    The header documents the block input by its C name, ``in``; the Python
    argument is ``x``, and ``out`` is the binding's own buffer:

    >>> b = DoxyBlock(brief="Run.", params=[("in", "Samples."),
    ...                                     ("gain", "Scale.")])
    >>> py = [("x", "ndarray"), ("gain", "float"), ("out", "ndarray")]
    >>> render_numpy_method_doc(b, py)[2]
    {'x': 'Samples.', 'gain': 'Scale.', 'out': ''}

    Documenting C-only parameters takes nothing from a Python argument
    without a ``@param`` of its own (gh-2223):

    >>> b = DoxyBlock(brief="Run.", params=[("state", "The state."),
    ...                                     ("max_out", "Capacity.")])
    >>> render_numpy_method_doc(b, [("x", "ndarray")])[2]
    {'x': ''}
    """
    # gh-2223: by NAME only. Each Python argument takes the `@param` of its
    # own name, or of the C name jm itself gives that argument in the
    # prototype (`C_PARAM_NAMES`). Nothing else: the positional zip that
    # used to pair leftover `@param`s with leftover arguments handed `x`
    # the prose of whatever C-only parameter (`out`, `max_out`, `status`)
    # happened to share its slot, the moment the counts agreed.
    desc_by_name: dict[str, str] = {}
    for n, _ in py_params:
        d = block.param_desc(n)
        if d is None and n in C_PARAM_NAMES:
            d = block.param_desc(C_PARAM_NAMES[n])
        desc_by_name[n] = d or ""
    # gh-2379: an enum-backed parameter is documented by its choices.
    for n, ann in py_params:
        if isinstance(ann, EnumAnn) and ann.choices:
            desc_by_name[n] = enum_param_desc(ann.choices)
    return (
        block.brief,
        group_paragraphs(block.body),
        desc_by_name,
        block.returns,
        list(block.examples),
    )


#: The reST/numpydoc section underline. A line of three or more dashes under
#: a non-empty line is what `group_paragraphs` reflows into prose, and it is
#: the rule rather than the heading word that makes the result nonsense --
#: so the trigger is the construct, not a list of blessed section names that
#: would miss `Notes`, `Warnings` or anything numpydoc adds later.
_SECTION_RULE_RE = re.compile(r"^[ \t]*-{3,}[ \t]*$")


def has_section_rule(text: str) -> bool:
    """True when *text* carries a reST section underline.

    A non-empty, non-rule line immediately followed by a line of three or more
    dashes -- the ``Parameters`` / ``----------`` construct. This is the shape
    that survives `group_paragraphs` as wreckage rather than as prose.

    Examples
    --------
    >>> has_section_rule("Sum.\\n\\nParameters\\n----------\\nb : int\\n    A.")
    True
    >>> has_section_rule("Sum.\\n\\nJust two plain paragraphs, no headings.")
    False
    >>> has_section_rule("A rule with nothing above it.\\n\\n---")
    False
    """
    return bool(section_headings(text))


def section_headings(text: str) -> "list[str]":
    """The reST section headings in *text*, in order.

    Each is the non-empty, non-rule line immediately above a line of three
    or more dashes -- the construct :func:`has_section_rule` asks about.

    Examples
    --------
    >>> section_headings("Sum.\\n\\nNotes\\n-----\\nA.\\n\\nReturns\\n---\\nB.")
    ['Notes', 'Returns']
    >>> section_headings("---\\nA rule with nothing above it.")
    []
    """
    lines = text.replace("\r\n", "\n").split("\n")
    return [
        lines[i - 1].strip()
        for i in range(1, len(lines))
        if _SECTION_RULE_RE.match(lines[i])
        and lines[i - 1].strip()
        and not _SECTION_RULE_RE.match(lines[i - 1])
    ]


class ManifestDoc(NamedTuple):
    """A manifest ``doc`` the renderer mangles, and how."""

    #: Dotted path to the entry, as a reader would name it (``eng.methods.exec``).
    where: str
    #: The first paragraph — for ``truncated``, the only part that survives.
    summary: str
    #: ``"duplicated"``: a numpy section jm also generates (gh-1493).
    #: ``"shadowed"``: a composer field's ``doc`` that disagrees with its
    #: struct member's Doxygen, which is what renders (gh-1703); *summary*
    #: is then ``<struct>.<member>: <the header's text>``.
    #: Defaulted so a caller naming an entry by hand needs only the two facts
    #: that identify it.
    kind: str = "duplicated"


#: Per-shape wording, in one table. `status` prints ``line`` under a heading
#: and one shared closing paragraph; `apply` prints ``advice`` per entry. Two
#: reporters saying the same thing from two literals is the peer pair this
#: repo has paid for repeatedly, so both read from here.
_DOC_KINDS = {
    "duplicated": (
        "it carries a numpy section heading, and jm generates the numpy "
        "sections itself -- the `doc` renders verbatim (gh-1493), so the "
        "author's section and jm's generated Parameters/Returns both appear"
    ),
    "shadowed": (
        "it disagrees with the struct member's doc in the header, which is "
        "what renders (gh-1703) -- {summary}"
    ),
}

#: The remedy per shape, shared by both reporters.
_DOC_REMEDIES = {
    "duplicated": (
        "Write the full docstring as Doxygen above the declaration in the "
        "component's `_core.h` instead: @brief, prose, @param, @return and "
        "@code render to a complete numpy docstring, doctest included, and "
        "survive `apply`"
    ),
    "shadowed": (
        "Delete the manifest `doc` -- the header is the field's "
        "documentation, and the manifest's is only the fallback for a member "
        "with none. If the manifest's sentence is the better one, move it "
        "onto the member in the header"
    ),
}


#: The tables whose ``doc`` is a member's WHOLE docstring, on every face,
#: keyed by the owner's kind (``"object"`` for a component, else the
#: module's ``kind``) and then by the table's key path below the owner. Each
#: renderer here writes the ``doc`` as written and generates no numpy section
#: beside it (gh-2059), so a ``Parameters`` block in one duplicates nothing:
#:
#: - ``extra_methods``: `_extramethods.pyi_member` is the stub body and
#:   `_extramethods.method_def_row` the ``ml_doc`` -- for an object and a
#:   composer alike (gh-1997). jm does not know the hand-written function's
#:   signature (``args`` / ``returns`` are raw text), so it has none to
#:   document.
#: - an object's ``properties`` (and a view's): a getset's doc and a bare
#:   ``@property`` stub, never `render_numpy_doc` (gh-744).
#: - a capsule's ``methods`` and ``properties``: `_capsule._fn_doc_lines`.
#: - a handle's ``getters`` and their ``fields``: each field is a getset.
#: - a composer's ``serializers`` and ``source.computed``: a method row and a
#:   read-only getset, each carrying the ``doc`` alone.
#:
#: A table missing from here is one where jm generates a section beside the
#: ``doc`` -- or nests the ``doc`` inside one, as a parameter's description.
#: Tables that generate one only for SOME rows (a module function with no
#: Doxygen and no documented param, a handle method with no params) are not
#: here: whether a row gets a section is the renderer's per-row decision,
#: and a copy of it here would drift -- `_row_docstring` asks the renderer
#: instead (gh-2103). tests/test_gh2059_doc_stands_alone.py
#: renders a sectioned ``doc`` in every position and fails when this table
#: and the artefacts disagree, in either direction.
DOC_STANDS_ALONE: "dict[str, frozenset[tuple[str, ...]]]" = {
    "object": frozenset(
        {("extra_methods",), ("properties",), ("views", "properties")}
    ),
    "capsule": frozenset({("methods",), ("properties",)}),
    "handle": frozenset({("getters",), ("getters", "fields")}),
    "composer": frozenset(
        {("extra_methods",), ("serializers",), ("source", "computed")}
    ),
}


def _row_docstring(
    cfg: dict, root, owner_kind: str, owner: str, table: tuple, row: dict
) -> "str | None":
    """One *row*'s docstring, from the renderer that decides PER ROW.

    gh-2103: four tables generate a numpy section beside a `doc` for some
    rows and not for others, so neither :data:`DOC_STANDS_ALONE` nor
    "always" can say which. Each renderer already makes that decision when
    it writes the row; this asks it to write the row, and the caller reads
    the answer off the text. Restating each rule here would be a second
    implementation of it, which drifts. None for every other table: its
    renderer decides for the whole table.

    The stub face is the one asked. The runtime face of each of these takes
    the same branch (`_render`'s function table and `_handle.render_ext`
    each say so where they make it), and tests/test_gh2059_doc_stands_alone
    .py measures both faces against this answer.
    """
    if owner_kind == "module" and table == ("functions",):
        from ._stubs import function_stub

        return function_stub(cfg, root, owner, row)
    if owner_kind == "handle" and table == ("methods",):
        from ._handle import _backing_doc_blocks, method_doc_lines

        blocks = _backing_doc_blocks(cfg, owner, root)
        from ._config import enums as _enums

        return "\n".join(method_doc_lines(row, blocks, _enums(cfg)))
    if owner_kind == "handle" and table == ("factories",):
        from ._handle import _factory_doc_lines

        return "\n".join(_factory_doc_lines(cfg, owner, row))
    if owner_kind == "object" and table == ("views", "methods"):
        from ._config import is_view_override

        # gh-2498 / gh-2528: a view method's `doc` IS the member's whole
        # docstring (`_stubs.view_doc_blocks` places a `verbatim_block`),
        # whether it overrides a parent member or adds one. An added
        # method with no `doc` is rendered like any other, sections and all.
        if row.get("doc") or is_view_override(cfg, owner, row):
            return str(row.get("doc") or "")
        return None
    if owner_kind == "object" and table == ("methods",):
        from . import _codec
        from ._config import codecs

        # The dispatch both method stub writers make: a codec-pack row is
        # `_codec`'s, every other row the method renderer's, which always
        # generates sections.
        cdc = codecs(cfg).get(row.get("codec"))
        if _codec.is_codec_method(row) and cdc is not None:
            return "\n".join(_codec.render_method_pyi(row, cdc))
    return None


def manifest_docs_with_sections(cfg: dict, root=None) -> "list[ManifestDoc]":
    """Manifest ``doc`` values carrying a numpy section heading jm duplicates.

    History, because it decides what is left to report. gh-1154 gated on a
    doc holding more than one paragraph; gh-1164 measured three renderer
    shapes -- a module doc kept whole, a module function's stub TRUNCATED to
    its first paragraph, everything else FLATTENED into one -- and gated on
    the two defects. gh-1493 then removed both: every face renders a ``doc``
    verbatim (`authored_doc_lines`), so nothing is truncated or flattened
    and a multi-paragraph doc is simply the author's text.

    One thing survives, and it is not a rendering defect. jm GENERATES the
    numpy sections (``Parameters``, ``Returns``, ``Examples``) from the
    manifest and the header, so a ``doc`` that writes its own
    ``Parameters`` / ``----------`` block now renders correctly -- and jm's
    generated section follows it. Two sections, one heading. That is what
    this reports:

    - A **module** doc is never a finding: jm generates no sections for a
      module, so a heading there duplicates nothing.
    - A doc in a :data:`DOC_STANDS_ALONE` table is never a finding either:
      it is the member's whole docstring, with nothing generated beside it
      (gh-2059 -- an ``extra_methods`` row, a property).
    - A doc in a table whose renderer decides per row is a finding only on
      a row the renderer writes a section beside (gh-2103): the row is
      rendered (`_row_docstring`) and its headings compared with the
      doc's. A module function's answer depends on its header's Doxygen,
      so *root* -- the project, as both reporters pass it -- is where the
      header is read from; without one the function is asked as if it had
      none.
    - Every other ``doc`` is a finding when it carries a **section rule**.

    Reporting rather than repairing is unchanged, and so is the remedy: jm
    **generates** the numpy sections from the manifest, so an author-written
    block does not merge with them, it duplicates them. The sacred header is
    where a full docstring goes.

    The walk stays generic — any key named ``doc``, anywhere — so a table that
    gains one is covered on the day it does. Keys starting with ``_`` are
    skipped: they are jm's own transients (``_doc_blocks``), not authored
    values.

    Examples
    --------
    >>> mangled = "One.\\n\\nParameters\\n----------\\nb : int\\n    A bin."
    >>> [d.where for d in manifest_docs_with_sections({"eng": {"doc": mangled}})]
    ['eng.doc']
    >>> manifest_docs_with_sections({"eng": {"doc": "One.\\n\\nTwo."}})
    []
    >>> cfg = {"module": {"dsp": {"doc": mangled}}}
    >>> manifest_docs_with_sections(cfg)
    []
    >>> fn = {"module": {"dsp": {"functions": [{"name": "f", "doc": "A.\\n\\nB."}]}}}
    >>> manifest_docs_with_sections(fn)
    []

    A row whose ``doc`` is the whole docstring is not a finding, and the
    same heading on a generated method still is (gh-2059):

    >>> obj = {"eng": {"extra_methods": [{"name": "h", "doc": mangled}],
    ...                "methods": [{"name": "m", "doc": mangled}]}}
    >>> [d.where for d in manifest_docs_with_sections(obj)]
    ['eng.methods.m.doc']
    """
    from ._config import RESERVED_SECTIONS, module_kind

    found: "list[ManifestDoc]" = []

    def owner_at(keys: "tuple[str, ...]") -> "tuple[str, str, tuple] | None":
        """``(owner kind, owner name, table)`` for a ``doc`` under *keys*.

        *keys* is the table path with list rows left out --
        ``("eng", "extra_methods")`` for any row of that table -- so it
        names the TABLE. None for a ``doc`` under no component or module.
        """
        if keys[:1] == ("module",) and len(keys) >= 2:
            kind = module_kind(cfg, keys[1]) or "module"
            return kind, keys[1], keys[2:]
        if keys and keys[0] not in RESERVED_SECTIONS:
            return "object", keys[0], keys[1:]
        return None

    def kind_at(keys: "tuple[str, ...]", row: dict, body: str) -> str:
        """Which renderer shape the ``doc`` *body* of *row* belongs to.

        ``""`` means the renderer carries the value whole, with nothing
        generated beside it, so there is nothing to report.
        """
        # A module's own doc: jm generates no sections for a module, so a
        # heading there duplicates nothing. (gh-1493 retired the other two
        # shapes: no face truncates or flattens a `doc` any more.)
        if keys[:1] == ("module",) and len(keys) == 2:
            return ""
        at = owner_at(keys)
        if at is None:
            return "duplicated"
        kind, owner, table = at
        # gh-2059: the member's whole docstring -- nothing generated beside.
        if table in DOC_STANDS_ALONE.get(kind, ()):
            return ""
        # gh-2103: a table whose renderer decides per row. A heading in the
        # row's docstring that the doc does not carry is jm's; none means
        # the doc stands alone there too.
        text = _row_docstring(cfg, root, kind, owner, table, row)
        if text is not None and not (
            Counter(section_headings(text)) - Counter(section_headings(body))
        ):
            return ""
        # Everywhere else jm appends its own Parameters/Returns/Examples.
        return "duplicated"

    def walk(
        node: object, path: "tuple[str, ...]", keys: "tuple[str, ...]"
    ) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(key, str) and key.startswith("_"):
                    continue
                if key == "doc" and isinstance(value, str):
                    body = value.replace("\r\n", "\n").strip("\n")
                    # The section rule first: asking a renderer to write a
                    # row costs a render, and almost no `doc` carries one.
                    hit = has_section_rule(body)
                    kind = kind_at(keys, node, body) if hit else ""
                    if kind and hit:
                        found.append(
                            ManifestDoc(
                                ".".join(path + ("doc",)),
                                body.strip().split("\n\n", 1)[0].strip(),
                                kind,
                            )
                        )
                    continue
                walk(value, path + (str(key),), keys + (str(key),))
        elif isinstance(node, list):
            for item in node:
                # Name the entry by its own `name` where it has one — an
                # index tells a reader nothing about which method it is.
                label = (
                    str(item.get("name"))
                    if isinstance(item, dict) and item.get("name")
                    else str(node.index(item))
                )
                walk(item, path + (label,), keys)

    walk(cfg, (), ())
    return found


def manifest_doc_reason(entry: "ManifestDoc") -> str:
    """The mechanism clause for *entry* — what the renderer does to it.

    Short, because `status` prints one per entry and a tree can carry dozens.
    """
    return _DOC_KINDS[entry.kind].format(summary=entry.summary)


def manifest_doc_advice(entry: "ManifestDoc") -> str:
    """The one sentence both reporters build on for *entry*.

    Built here rather than at each call site because `apply` and `status` both
    say it, and a message duplicated across two reporters is a peer pair that
    drifts — this repo has paid for that shape repeatedly. The advice is the
    whole point of the finding, so it is the part that must not diverge.

    Kept generic about *which* header on purpose. Deriving the path means
    knowing a module's cname (a dotted id like ``dsp.filters`` lives under
    ``native/inc/dsp_filters/``), and a hint that is wrong for the nested case
    is worse than one that names the file by its shape.
    """
    return (
        f"{entry.where}: {manifest_doc_reason(entry)}. "
        f"{manifest_doc_remedy(entry.kind)}"
    )


def manifest_doc_remedy(kind: str) -> str:
    """What to do about a :class:`ManifestDoc` of shape *kind*.

    >>> manifest_doc_remedy("shadowed").startswith("Delete the manifest")
    True
    """
    return _DOC_REMEDIES[kind]
