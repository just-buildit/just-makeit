"""_docsync.py — refresh runtime ``__doc__`` in per-object binding fragments.

jm derives numpy docstrings from each sacred ``<obj>_core.h`` Doxygen and
writes them into the ``.pyi`` stubs on every ``jm apply`` (0.14.6). The C
**runtime** docstrings — the ``PyMethodDef`` doc slot, the ``PyGetSetDef`` doc
field, and ``tp_doc`` — live instead in the per-object
``native/src/<mod>/<mod>_ext_<obj>.c`` fragments, which are *sacred* and never
re-rendered by apply (to protect hand-written bindings). So a header Doxygen
edit reaches the stub yet ``help(Obj.method)`` keeps the stale scaffold
fallback.

jm 0.14.8/0.14.9 closed that gap by re-rendering the whole fragment from the
manifest; that silently dropped hand-written bindings the manifest can't
express (custom getters, list accessors, bespoke constructors) and was reverted
in 0.14.10. This module takes the safe route: render a *reference* fragment in
memory (the form jm would generate, carrying the derived docs) and transplant
**only the docstring string-literals** into the existing fragment, matched by
entry name. Every function body and every binding whose name is not in the
reference (i.e. every hand-written non-manifest binding) is left byte-for-byte
identical — preservation is a structural guarantee, not a body-splice.

The transplant edits three slots, all keyed by the Python name jm already
emits:

* ``PyMethodDef <X>_methods[]`` — field index 3 (``{name, meth, flags, DOC}``).
* ``PyGetSetDef <X>_getset[]``  — field index 3 (``{name, get, set, DOC, clo}``).
* ``.tp_doc = <literal>,`` in the ``PyTypeObject``.

Idempotent: once a slot equals the reference, the replacement is an identity and
the file is left untouched, so a second ``jm apply`` produces no diff.
"""

from __future__ import annotations

from . import _textio
from . import _incpath as INC

import functools
import re
from pathlib import Path
from typing import NamedTuple

from . import _coerce
from . import _config as C
from . import _gluedoc
from . import _inflight
from . import _enumc
from . import _record
from . import _report
from . import _retain
from . import _render as R
from ._context._destroy import PARK_FIELD
from ._context._diagnostics import WHY_LOCAL
from ._context._parse import INT_RANGE_GUARD_RE, REQUIRED_CAPSULE_RE

# PyMethodDef / PyGetSetDef doc field is the 4th element (0-based index 3) in
# both ``{name, meth, flags, DOC}`` and ``{name, get, set, DOC, closure}``.
_DOC_FIELD = 3

# The OBJECT's member tables. A streamable object's fragment also defines
# its iterator type's (`<Obj>StreamIter_methods`), which is fixed glue and
# may come first: every first-match reader -- the splices, the drops, the
# audits -- reached the iterator's table instead (gh-2918).
_METHODS_RE = re.compile(
    r"static\s+PyMethodDef\s+(?!\w*StreamIter_)\w+\s*\[\s*\]\s*=\s*\{"
)
_GETSET_RE = re.compile(
    r"static\s+PyGetSetDef\s+(?!\w*StreamIter_)\w+\s*\[\s*\]\s*=\s*\{"
)
# gh-1267: the two tables `_record.descriptor_c` emits. Both carry their doc
# in field 1 -- `{name, DOC}` for a field row, `{qualname, DOC, fields, n}`
# for the descriptor -- rather than at `_DOC_FIELD` like the two above.
_SS_FIELDS_RE = re.compile(
    r"static\s+PyStructSequence_Field\s+(\w+)_fields\s*\[\s*\]\s*=\s*\{"
)
_SS_DESC_RE = re.compile(
    r"static\s+PyStructSequence_Desc\s+(\w+)_desc\s*=\s*\{"
)
_SS_DOC_FIELD = 1
_TP_DOC_RE = re.compile(r"\.tp_doc\s*=\s*")
# The object's type, not its stream iterator's (gh-2918, as for the tables).
_TYPE_RE = re.compile(r"static\s+PyTypeObject\s+(?!\w*StreamIter)\w+\s*=\s*\{")
# The PyTypeObject slot each array kind is wired into. A freshly spliced array
# is inert until the type points at it (gh-627).
_ARRAY_SLOT = {"PyMethodDef": "tp_methods", "PyGetSetDef": "tp_getset"}


# What `_code_mask` blanks, as one pattern: a string or char literal (its
# quotes kept apart from its body), a `//` comment, a `/* */` comment. The
# text between matches is code and is copied untouched. An escape is a
# backslash and the character after it, so an escaped quote never closes the
# literal. A literal ends at the first newline that is not part of a line
# splice (a backslash, optional blanks, the newline), because C does not
# allow one to run past its line: an unmatched quote -- `don't` inside an
# `#if 0`, `#error can't` -- hides only the rest of its line, not everything
# up to the next quote (gh-3018). A `//` comment runs on past a splice, as C
# reads it. A `/* */` comment left open runs to the end of the text.
_SPLICE = r"\\[ \t]*(?:\r\n|\n|\r)"
_MASK_RE = re.compile(
    rf"""
      (?P<sq>")(?P<sb>(?:{_SPLICE}|\\[^\r\n]?|[^"\\\r\n])*)(?P<se>"?)
    | (?P<cq>')(?P<cb>(?:{_SPLICE}|\\[^\r\n]?|[^'\\\r\n])*)(?P<ce>'?)
    | (?P<line>//(?:{_SPLICE}|[^\n])*)
    | (?P<block>/\*[\s\S]*?(?:\*/|\Z))
    """,
    re.X,
)
_NOT_NEWLINE = re.compile(r"[^\n]")


def _mask_token(m: "re.Match[str]") -> str:
    if m.group("sq"):
        return '"' + _NOT_NEWLINE.sub(" ", m.group("sb")) + m.group("se")
    if m.group("cq"):
        return "'" + _NOT_NEWLINE.sub(" ", m.group("cb")) + m.group("ce")
    if m.group("line"):
        return _NOT_NEWLINE.sub(" ", m.group("line"))
    return _NOT_NEWLINE.sub(" ", m.group("block"))


def _code_mask(text: str) -> str:
    """Return *text* with string/char-literal contents and comments blanked.

    Same length as *text*. Characters inside ``"..."`` / ``'...'`` literals and
    inside ``//`` / ``/* */`` comments become spaces (newlines kept), while the
    delimiting quotes themselves survive. Structural scans (braces, commas) run
    on the mask so punctuation hidden inside strings or comments is invisible;
    content is sliced from the original at offsets the mask reveals.

    Newlines are kept everywhere: in a block comment, and in a literal or a
    ``//`` comment continued by a line splice. A literal ends at the first
    newline that is not part of a splice (gh-3018), so a quote that never
    closes -- ``don't`` in a skipped group, ``#error can't`` -- hides the rest
    of its line and nothing more. The mask is the length of *text*, with the
    same lines.

    >>> _code_mask("#error can't\\nint f(void);")
    "#error can' \\nint f(void);"
    >>> _code_mask('s = "a\\\\\\nb";\\nint x;')
    's = "  \\n ";\\nint x;'
    >>> _code_mask("// a \\\\\\nstill a comment\\nint x;")
    '      \\n               \\nint x;'

    One regex pass (gh-1374). It was a per-character state machine, the
    single largest cost in the test suite on every interpreter: ~20% of a
    serial session's CPU, from ~45 call sites. The rewrite is output-identical
    except at one point where the old loop broke its own contract: a lone
    backslash as the very last character of an open literal emitted two
    spaces for one character, so the mask came out one longer than *text*.

    >>> _code_mask('f("a;b", c); // x;y')
    'f("   ", c);       '
    >>> _code_mask("a /* {\\n} */ b")
    'a     \\n     b'
    """
    return _MASK_RE.sub(_mask_token, text)


def _match_brace(mask: str, open_idx: int) -> int:
    """Index of the ``}`` matching the ``{`` at *open_idx* in *mask* (or -1)."""
    depth = 0
    for i in range(open_idx, len(mask)):
        ch = mask[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _entry_spans(mask: str, body_start: int, body_end: int) -> list[tuple]:
    """Top-level ``{...}`` entry spans within an initializer-list body.

    *body_start* / *body_end* bound the inner text (exclusive of the array's
    own outer braces). Each returned ``(start, end)`` brackets one entry from
    its ``{`` to its matching ``}`` inclusive.
    """
    spans: list[tuple] = []
    i = body_start
    while i < body_end:
        if mask[i] == "{":
            end = _match_brace(mask, i)
            if end == -1 or end > body_end:
                break
            spans.append((i, end))
            i = end + 1
        else:
            i += 1
    return spans


def _field_spans(mask: str, start: int, end: int) -> list[tuple]:
    """Spans of the top-level comma-separated fields inside one entry.

    *start* / *end* are the entry's ``{`` and ``}`` indices. Commas nested in
    parens/brackets/braces (or hidden in strings/comments via the mask) do not
    split. Each ``(s, e)`` excludes the surrounding commas/braces.
    """
    fields: list[tuple] = []
    depth = 0
    fs = start + 1
    for i in range(start + 1, end):
        ch = mask[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            fields.append((fs, i))
            fs = i + 1
    fields.append((fs, end))
    return fields


def _entry_name(text: str, mask: str, start: int, end: int) -> str | None:
    """First string literal inside an entry, as plain text (or ``None``)."""
    q1 = mask.find('"', start, end)
    if q1 == -1:
        return None
    q2 = mask.find('"', q1 + 1, end)
    if q2 == -1:
        return None
    return text[q1 + 1 : q2]


def _doc_slots(text: str, mask: str, array_re: re.Pattern) -> dict[str, tuple]:
    """Map entry name -> ``(field_start, field_end, field_text)`` for an array.

    Locates the first ``static PyMethodDef``/``PyGetSetDef`` array *array_re*
    matches, then for every entry that has a name and a doc field returns the
    absolute span and current text of that doc field. Sentinel ``{NULL}`` rows
    (no name) are skipped.
    """
    m = array_re.search(mask)
    if not m:
        return {}
    open_idx = m.end() - 1  # the '{' the regex ends on
    close_idx = _match_brace(mask, open_idx)
    if close_idx == -1:
        return {}
    out: dict[str, tuple] = {}
    for s, e in _entry_spans(mask, open_idx + 1, close_idx):
        name = _entry_name(text, mask, s, e)
        if name is None:
            continue
        fields = _field_spans(mask, s, e)
        if len(fields) <= _DOC_FIELD:
            continue
        fs, fe = fields[_DOC_FIELD]
        out[name] = (fs, fe, text[fs:fe])
    return out


def _record_doc_slots(text: str, mask: str) -> "dict[tuple, tuple]":
    """Map ``(sid, field)`` -> ``(start, end, cur)`` for every structseq doc.

    gh-1267. ``_record.descriptor_c`` writes the record type's own doc and each
    field's doc into two file-scope tables, and both were frozen at the moment
    the fragment was first generated -- these fragments are *sacred* and never
    re-rendered, and the doc transplant knew only about ``PyMethodDef`` /
    ``PyGetSetDef`` / ``tp_doc``. Documenting the struct in the sacred header
    (or declaring ``record_doc`` in the manifest) afterwards therefore reached
    the ``.pyi`` on the next ``apply`` and stopped there: the ``.pyi`` grew a
    full ``Attributes`` table while ``help()`` on the built type showed
    nothing, which is the two-faces-disagree bug gh-646 exists to prevent,
    arriving through the one path that skips the renderer.

    *field* is the field's own name for a row of ``<sid>_fields[]``, and ``""``
    for the record type's doc in ``<sid>_desc``. A file carries one pair of
    tables per ``single = true`` method, so both are keyed by *sid* rather than
    found once like the arrays above.
    """
    out: dict[tuple, tuple] = {}
    for m in _SS_FIELDS_RE.finditer(mask):
        sid = m.group(1)
        open_idx = m.end() - 1
        close_idx = _match_brace(mask, open_idx)
        if close_idx == -1:
            continue
        for s, e in _entry_spans(mask, open_idx + 1, close_idx):
            name = _entry_name(text, mask, s, e)
            if name is None:  # the {NULL, NULL} sentinel
                continue
            fields = _field_spans(mask, s, e)
            if len(fields) <= _SS_DOC_FIELD:
                continue
            fs, fe = fields[_SS_DOC_FIELD]
            out[(sid, name)] = (fs, fe, text[fs:fe])
    for m in _SS_DESC_RE.finditer(mask):
        sid = m.group(1)
        open_idx = m.end() - 1
        close_idx = _match_brace(mask, open_idx)
        if close_idx == -1:
            continue
        fields = _field_spans(mask, open_idx, close_idx)
        if len(fields) <= _SS_DOC_FIELD:
            continue
        fs, fe = fields[_SS_DOC_FIELD]
        out[(sid, "")] = (fs, fe, text[fs:fe])
    return out


def _docless_entries(
    text: str, mask: str, array_re: re.Pattern
) -> "dict[str, int]":
    """Map entry name -> the index of its closing ``}``, for entries that have
    NO doc field at all.

    gh-1183. :func:`_doc_slots` skips a short entry (``len(fields) <=
    _DOC_FIELD``) because there is no span to replace — which is right for
    replacing and is exactly what made the omission permanent. A
    ``{"reset", (PyCFunction)O_reset, METH_NOARGS}`` row is valid C, gives
    the method an empty ``__doc__``, and no `apply` would ever put one back.

    Returning the closing brace rather than a span says what the caller may
    do: INSERT before it. Nothing is overwritten, because an absent slot has
    no content to overwrite — which is why this does not weaken the
    preservation guarantee this module is built on.
    """
    m = array_re.search(mask)
    if not m:
        return {}
    open_idx = m.end() - 1
    close_idx = _match_brace(mask, open_idx)
    if close_idx == -1:
        return {}
    out: dict[str, int] = {}
    for s_, e_ in _entry_spans(mask, open_idx + 1, close_idx):
        name = _entry_name(text, mask, s_, e_)
        if name is None:
            continue
        if len(_field_spans(mask, s_, e_)) > _DOC_FIELD:
            continue
        out[name] = e_
    return out


#: A designated-initializer field, e.g. ``.tp_methods =``. Used only to name
#: the field that FOLLOWS ``.tp_doc`` in jm's own render, so a re-inserted
#: slot lands where jm would have put it rather than at the end.
_DESIGNATOR_RE = re.compile(r"\.(\w+)\s*=")


def _insert_tp_doc(
    existing: str, ex_mask: str, reference: str, ref_mask: str
) -> "tuple | None":
    """An ``(at, at, text)`` edit adding a missing ``.tp_doc`` to *existing*.

    gh-1183, the ``PyTypeObject`` half. doppler hand-wrote a view's ``tp_doc``
    while gh-1160 was open, then deleted the block when the fix shipped — and
    `apply` never put one back, because the transplant only ever *replaces* a
    slot and there was none. The class shipped with ``__doc__ == ''``, and
    `status` called the fragment author-owned, so ``--check`` stayed 0.

    Not view-specific: measured identically on a parent object's own
    fragment.

    The whole designator is taken from the reference verbatim, and it is
    anchored on the field that follows it there, so the result reads as if
    jm had rendered it — which, apart from the anchoring, it did.

    Returns ``None`` when the reference has no ``tp_doc`` either, when the
    anchor field is absent from *existing* (a binding restructured far enough
    that guessing a position would be worse than leaving it), or when there
    is no ``PyTypeObject`` to insert into.
    """
    m = _TP_DOC_RE.search(ref_mask)
    span = _tp_doc_span(reference, ref_mask)
    if not m or not span or not _norm(span[2]):
        return None
    designator = reference[m.start() : span[1] + 1]
    nxt = _DESIGNATOR_RE.search(ref_mask, span[1] + 1)
    if not nxt:
        return None
    tm = _TYPE_RE.search(ex_mask)
    if not tm:
        return None
    open_idx = tm.end() - 1
    close_idx = _match_brace(ex_mask, open_idx)
    if close_idx == -1:
        return None
    at_m = re.compile(r"\." + re.escape(nxt.group(1)) + r"\s*=").search(
        ex_mask, open_idx, close_idx
    )
    if at_m is None:
        return None
    at = at_m.start()
    indent = existing[existing.rfind("\n", 0, at) + 1 : at]
    return (at, at, designator + "\n" + indent)


def _tp_doc_span(text: str, mask: str) -> tuple | None:
    """Span and text of the object type's ``.tp_doc`` value, up to its
    terminating comma -- searched from the object's `_TYPE_RE`, so a stream
    iterator type defined earlier in the fragment is not read (gh-2918)."""
    t = _TYPE_RE.search(mask)
    m = _TP_DOC_RE.search(mask, t.start() if t else 0)
    if not m:
        return None
    start = m.end()
    depth = 0
    for i in range(start, len(mask)):
        ch = mask[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif ch == "," and depth == 0:
            return (start, i, text[start:i])
    return None


_STR_LIT_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')


def _norm(field_text: str) -> str:
    """Normalize a doc-field's *content* for format-tolerant comparison.

    Concatenates the field's C string-literal contents and drops escapes and
    whitespace, so ``"DDC type."`` and ``"DDC type.\\n"`` compare equal and a
    ``NULL`` slot (no literals) normalizes to the empty string. This lets the
    refresh recognise a scaffold-form slot regardless of cosmetic newline /
    indentation drift between the jm version that generated the fragment and
    the one running now.
    """
    text = "".join(_STR_LIT_RE.findall(field_text))
    return re.sub(r"\s+", "", text.replace("\\n", "").replace("\\t", ""))


# jm's generated method doc always opens with a synopsis line — ``step(x) ->
# float``, ``configure(up, dn) -> None``. It is the one part of the shape that
# has been stable across every jm version that emitted these literals.
_SYNOPSIS_RE = re.compile(r"^\w+\([^)]*\)(?:\s*->\s*\S.*)?$")


def _head(field_text: str) -> list[str]:
    """The first two non-blank logical lines of a doc field's literals.

    For a generated method doc that is the synopsis and the summary — the two
    lines jm derives and a reader would recognise.
    """
    text = "".join(_STR_LIT_RE.findall(field_text))
    lines = [ln.strip() for ln in text.split("\\n") if ln.strip()]
    return lines[:2]


def _same_synopsis(cur_line: str, der_line: str) -> bool:
    """Two synopsis lines that differ by at most a trailing period, or by
    an optional return's ``| None``.

    jm has spelled the line both ways. gh-1039's canned single-record literal
    was a complete sentence — ``find(x) -> Hit record (found, offset).`` —
    while the rendered synopsis above a numpy block is not, since a heading
    follows it. Comparing them literally reads one jm version's output as
    another author's writing, which is exactly the misclassification that
    keeps a slot frozen.

    gh-2183: a ``none_on_empty`` method's synopsis gained ``| None``, so the
    line every earlier jm wrote for it ends without one. Compared literally,
    that froze the very slot the fix was for: the runtime doc of every
    existing module object kept saying the array is always there.

    Examples
    --------
    >>> _same_synopsis("run(x) -> float.", "run(x) -> float")
    True
    >>> _same_synopsis("run(x) -> float", "run(x, gain) -> float")
    False
    >>> _same_synopsis("peek(n) -> ndarray", "peek(n) -> ndarray | None")
    True
    """

    def _bare(line: str) -> str:
        return line.rstrip(".").removesuffix(" | None")

    return _bare(cur_line) == _bare(der_line)


def _is_jm_shaped(cur: str, der: str, fb: str | None) -> bool:
    """True when *cur*'s synopsis **and** summary are still jm's own.

    The scaffold-form comparison in :func:`_refresh_slot` asks "is this
    byte-for-byte the text *today's* jm would scaffold?" — which is
    version-sensitive by construction, and that turned out to be a real defect
    rather than a conservative choice (gh-703). A fragment generated by an
    earlier release holds text matching neither today's derived form nor
    today's fallback, so it was classified hand-written and its docs froze
    **permanently**. Every doc improvement jm shipped after sacred fragments
    existed was therefore invisible to every existing project: the only way to
    pick one up was to delete the fragment and lose the hand-written C it
    exists to protect.

    Two lines are checked, and the second one is load-bearing. The synopsis
    (``name(args) -> ret``) is the version-independent anchor — jm has always
    emitted it first — but it is **not sufficient on its own**: a downstream
    that hand-writes a richer summary typically keeps jm's synopsis line above
    it, which is exactly the RateConverter case the original gating was built
    for (``tests/test_apply_fragment_docs.py``). Matching on the synopsis alone
    silently clobbers that prose.

    So the summary must also still be one jm would produce — either the
    header-derived one or the no-Doxygen fallback. That is what separates "an
    older jm wrote this from the same header" (reclaim) from "a human wrote
    this under jm's signature line" (preserve). Everything below those two
    lines is jm's rendering and may be rebuilt freely.

    Deliberately narrow: it requires *der* to carry a synopsis at all, which
    leaves the prose-only slots (``reset``, the glue methods, ``tp_doc``,
    getset entries) on the strict scaffold-equality rule. Those have no
    version-stable anchor, so widening them would be guessing.
    """
    if not der:
        return False
    der_head = _head(der)
    if not der_head or not _SYNOPSIS_RE.match(der_head[0]):
        return False
    cur_head = _head(cur)
    if not cur_head or not _same_synopsis(cur_head[0], der_head[0]):
        return False  # different synopsis -> not this member's generated doc
    # gh-1045: *cur* is the synopsis and nothing else, so there is no human
    # prose for the two-line rule below to protect. Requiring a summary froze
    # every doc jm had ever emitted as a bare one-liner -- gh-1039's
    # single-record literal among them, which meant that fix could not reach
    # a single existing fragment and was shipped unreachable.
    #
    # This is gh-871's lesson in mirror. There, a "single logical line" bound
    # on the GLUE path was drawn as a cheap safety margin and instead froze
    # the feature shut; here a two-line floor did the same to authored
    # members. A bound on how much text a slot holds is not a proxy for
    # whether a person wrote it.
    #
    # A human who deleted jm's prose and kept only its synopsis gets it
    # rebuilt. That is the intended reading: they have written nothing.
    if len(cur_head) == 1:
        return True
    fb_head = _head(fb) if fb is not None else []
    # gh-2183: the synopsis was matched above, by `_same_synopsis`'s rules;
    # what is left to separate jm's text from an author's is the summary.
    # Comparing the whole head again re-asked the synopsis literally, and
    # undid every spelling that function tolerates.
    return cur_head[1:] == der_head[1:] or (
        bool(fb_head) and cur_head[1:] == fb_head[1:]
    )


#: jm's generic `tp_doc`, from `_object.py`'s ``[f"{Component} type."]``
#: else-branch, matched against `_norm`'s whitespace-stripped form (so the
#: space before ``type`` is gone by the time this runs). Anchored end to end:
#: a docstring that merely *opens* this way carries prose underneath that a
#: human wrote, and this predicate is a licence to overwrite.
_GENERIC_TP_DOC_RE = re.compile(r"^\w+type\.$")


def _is_generic_tp_doc(cur: str) -> bool:
    """True when *cur* is jm's own placeholder class docstring.

    The `tp_doc` counterpart of :func:`_is_reclaimable_glue`, and it rests on
    the same argument: there is nothing of the author's here to protect. jm
    emits ``"<Component> type."`` precisely when it had no header ``@brief``
    and no declaration to build a class block from, so a fragment still
    carrying it has never had a real class docstring at all.

    *cur* is a raw field slot — C string literals, quotes included — because
    that is what `_tp_doc_span` yields and what `_norm` knows how to read.

    Examples
    --------
    >>> _is_generic_tp_doc('"W type.\\\\n"')
    True
    >>> _is_generic_tp_doc('"Resampler type."')
    True
    >>> _is_generic_tp_doc('"W type.\\\\n" "\\\\n" "Hand-written prose.\\\\n"')
    False
    >>> _is_generic_tp_doc('"Resamples a signal.\\\\n"')
    False
    >>> _is_generic_tp_doc("NULL")
    False
    """
    return bool(_GENERIC_TP_DOC_RE.match(_norm(cur)))


#: The class-docstring sections the diagnostic keys write (gh-805 §F):
#: ``create_error`` the ``Raises``, ``[[<obj>.warnings]]`` the ``Warns``.
_DIAGNOSTIC_SECTIONS = frozenset({"Raises", "Warns"})


def _sans_sections(
    field_text: str, sections: "frozenset[str]" = _DIAGNOSTIC_SECTIONS
) -> str:
    """*field_text*'s docstring without its *sections*, `_norm`ed.

    A numpy section is a heading line over a rule of dashes, and runs to the
    next one. *field_text* is a raw slot, as `_norm` reads it.

    Examples
    --------
    >>> doc = ('"A type.\\\\n" "\\\\n" "Raises\\\\n" "------\\\\n"'
    ...        ' "ValueError\\\\n" "    old\\\\n" "\\\\n"'
    ...        ' "Examples\\\\n" "--------\\\\n" ">>> 1\\\\n"')
    >>> _sans_sections(doc)
    'Atype.Examples-------->>>1'
    """
    text = "".join(_STR_LIT_RE.findall(field_text)).replace("\\n", "\n")
    lines = text.split("\n")
    keep: list[str] = []
    skip = False
    for i, line in enumerate(lines):
        rule = lines[i + 1].strip() if i + 1 < len(lines) else ""
        if line.strip() and re.fullmatch(r"-{3,}", rule):
            skip = line.strip() in sections
        if not skip:
            keep.append(line)
    return re.sub(r"\s+", "", "\n".join(keep).replace("\\t", ""))


def _diagnostics_only(cur: str, der: str, fb: "str | None") -> bool:
    """Whether class doc *cur* is jm's render but for its diagnostics.

    gh-2555: the ``Raises`` and ``Warns`` sections are the manifest's
    diagnostic keys and nothing else, so a ``tp_doc`` that is the derived
    (*der*) or scaffold (*fb*) render apart from them is jm's render for an
    older declaration. Without this a ``create_error_message`` edited in
    the manifest reached the ``.pyi`` while ``help(Obj)`` kept the old one:
    the text matched neither render and read as hand-written.
    """
    if _norm(cur) == _norm(der):
        return False
    sans = _sans_sections(cur)
    return sans == _sans_sections(der) or (
        fb is not None and sans == _sans_sections(fb)
    )


#: The class-doc sections that describe the constructor: its keyword
#: arguments, and the example that calls it with them.
_CONSTRUCTOR_SECTIONS = frozenset({"Parameters", "Examples"})


def refresh_constructor_doc(text: str, reference: str) -> "tuple[str, bool]":
    """*text*'s ``tp_doc`` from *reference*, when only the constructor's
    sections tell them apart (gh-2918).

    The peer of `_diagnostics_only` (gh-2555) for the ``Parameters`` and
    ``Examples`` sections, which document the constructor's keyword
    arguments. Called only by a verb that has just moved those arguments
    and re-rendered the constructor (`_object._fragment_in_place`): there
    a class block that is the render but for them is jm's, for the old
    arguments. `jm apply` does not call it -- it has not moved anything,
    and an author's own example there is theirs.

    Returns ``(text, changed)``.
    """
    ex = _tp_doc_span(text, _code_mask(text))
    ref = _tp_doc_span(reference, _code_mask(reference))
    if not ex or not ref or _norm(ex[2]) == _norm(ref[2]):
        return text, False
    sections = _CONSTRUCTOR_SECTIONS | _DIAGNOSTIC_SECTIONS
    if _sans_sections(ex[2], sections) != _sans_sections(ref[2], sections):
        return text, False
    return text[: ex[0]] + ref[2] + text[ex[1] :], True


def _is_reclaimable_glue(name: str, cur: str, der: str) -> bool:
    """True when *name* is jm-owned glue whose slot still holds jm's old text.

    gh-707. For a glue slot the derived and fallback renders are **identical**
    by construction — ``_gluedoc`` never consults ``doc_blocks``, so rendering
    the fragment with the header and without it produces the same text. That
    defeats every other branch of :func:`_refresh_slot`: it is not "already
    current", not equal to the scaffold form, carries no synopsis for
    :func:`_is_jm_shaped`, and cannot satisfy the empty-slot rule because that
    one requires ``nder != nfb`` — a test for *header*-derived content, which
    jm-authored prose can never pass. So a glue slot could never be refreshed
    at all, and doppler measured 394 of them still carrying pre-gh-647
    one-liners (or, for ``__enter__``, nothing).

    The licence to be more permissive here is that these methods have **no
    authoring path**: a downstream cannot document ``state_bytes`` with
    Doxygen, because there is no declaration to attach a comment to. `der ==
    fb` on a glue slot therefore means "jm owns this text outright", not
    "there is nothing to say".

    gh-871: **unconditional**, where it used to stop at a slot that was empty
    or a single logical line.

    That bound was drawn for gh-707's reported population, which was entirely
    pre-gh-647 one-liners, and it read as a cheap safety margin: "a rich
    hand-written glue doc has more than one line and is left alone." What it
    actually did was freeze the feature shut. *Every* gh-647 glue docstring is
    multi-paragraph, so the moment a project picked one up its glue prose
    became unrevisable by any later jm — and the three fixes that followed all
    landed in that dead zone:

    ===========  ==========================================================
    issue        what could not reach an existing fragment
    ===========  ==========================================================
    gh-805 §H    ``__exit__`` saying "finalizing" instead of "releasing"
    gh-864       ``destroy`` naming the inherited exception class
    gh-869       the ``Raises`` section itself
    ===========  ==========================================================

    Each rendered correctly into a *fresh* fragment and into the ``.pyi``, so
    every test passed while the runtime face of every existing module object
    stayed wrong. `tests/test_body_vs_doc_gate.py` caught it only once it
    started reading the ``PyMethodDef`` literal.

    The licence is the paragraph above, applied honestly: there is **no
    authoring path** for these members. A downstream cannot document
    ``__exit__`` with Doxygen — there is no declaration to attach a comment
    to — so `der == fb` on a glue slot means jm owns the text outright. That
    is true of a five-paragraph glue docstring exactly as much as a one-line
    one; line count was never evidence of authorship, only a proxy for "how
    much would we destroy if we were wrong".

    So the reclaim is now total and, in exchange, **loud**: every reclaimed
    member is reported by name (see `refresh_module_fragment_docs`), the way
    `refresh_glue_bindings` already reports a repaired arity. A hand-edited
    glue docstring is no longer silently preserved *or* silently overwritten —
    it is overwritten and named, and `git diff` on a sacred fragment is a
    thing this workflow already expects a human to read.
    """
    return name in _gluedoc.glue_method_names() and bool(der)


def _refresh_slot(
    cur: str,
    der: str | None,
    fb: str | None,
    name: str = "",
    *,
    authored: bool = False,
) -> str | None:
    """Decide a slot's new doc text, or ``None`` to leave it untouched.

    *cur* / *der* / *fb* are the existing, header-derived, and scaffold-form
    (no-Doxygen) field texts. A slot is refreshed to *der* when it is safe —
    when *cur* still holds the untouched scaffold form, when *cur* opens with
    the synopsis line jm derives for it (see :func:`_is_jm_shaped`), or when it
    is empty and the derived form carries real Doxygen content. A hand-written
    doc — *cur* matching none of those — is preserved.

    *authored* (gh-1191) says the MANIFEST declares a ``doc`` for this member,
    and then the slot is refreshed whatever it holds. Not a weakening of the
    preservation rule but the boundary of it: the four tests above ask "did jm
    write this", which is unanswerable once jm's own earlier manifest-derived
    render is on disk — it matches neither the header-derived form nor the
    scaffold one, so an *edit* to a manifest ``doc`` was classified
    hand-written and dropped. Asking instead "did the author declare this
    text" is answerable, and its answer is in the manifest.

    The `.pyi` beside the fragment has always treated a manifest ``doc`` as
    authoritative and rewritten it, which is what made the two faces disagree
    — the corrected text on one and the disproved text on the other. A member
    with no manifest ``doc`` is preserved exactly as before.
    """
    if der is None:
        return None
    ncur, nder = _norm(cur), _norm(der)
    if nder == ncur:
        return None  # already current (or both scaffold) — nothing to do
    if authored:
        return der  # the manifest says what this doc is
    nfb = _norm(fb) if fb is not None else None
    if nfb is not None and ncur == nfb:
        return der  # stale scaffold text -> refresh to derived
    if _is_jm_shaped(cur, der, fb):
        return der  # jm's own output from some earlier release -> refresh
    if _is_reclaimable_glue(name, cur, der):
        return der  # jm-owned glue still holding jm's old one-liner
    if nfb is not None and nder != nfb:
        # gh-1288: the HEADER declares this doc, and the header is the
        # author's. `fb` is this same fragment rendered with the Doxygen
        # ignored, so `der != fb` says the difference came from prose the
        # author wrote -- exactly the question `authored` asks of the
        # manifest, asked of the other place a doc can be declared.
        #
        # This is gh-1191's reasoning one source over, and its own docstring
        # is the argument: the tests above ask "did jm write this", which is
        # unanswerable once jm's own earlier HEADER-derived render is on disk
        # -- it matches neither the new derived form nor the scaffold, so an
        # EDIT to a `@brief` was classified hand-written and dropped, forever.
        # Filling an empty slot worked (gh-1192) and editing an occupied one
        # never did, which is the case a user meets when they go back to
        # improve prose.
        #
        # It subsumes the empty-slot branch this replaces: "fill when the
        # header has content" was always the special case of "write what the
        # header declares", restricted to the one slot state where doing so
        # could not overwrite anything.
        #
        # The cost is real and is paid loudly rather than hidden: a runtime
        # docstring hand-tuned to differ from its header is replaced, and
        # `transplant_docs` names every member it took. Same trade gh-871
        # made, for the same reason -- the alternative is two faces of one
        # object disagreeing with nothing able to say so.
        return der
    return None  # hand-written -> preserve


def transplant_docs(
    existing: str,
    reference: str,
    fallback: str,
    reclaimed: "list[str] | None" = None,
    authored: "frozenset[str]" = frozenset(),
    authored_tp_doc: bool = False,
) -> str:
    """Return *existing* with refreshable doc slots updated from *reference*.

    For each ``PyMethodDef`` / ``PyGetSetDef`` entry whose name appears in both
    *existing* and *reference*, and for ``tp_doc``, the slot is refreshed to
    the *reference* (header-derived) text **only** when it still holds the
    scaffold form — determined by *fallback*, the same fragment rendered with
    the header Doxygen ignored — or is empty with real derived content.
    Hand-written docstrings and every non-manifest binding pass through
    untouched. Edits apply right-to-left so earlier spans stay valid.

    Parameters
    ----------
    authored : frozenset of str, optional
        Member names the MANIFEST declares a ``doc`` for (gh-1191). Their
        slots are refreshed whatever they hold — see :func:`_refresh_slot`.
    authored_tp_doc : bool, optional
        The same for the class docstring, which has no entry name to key on.
    reclaimed : list of str, optional
        Sink for the names of **glue** members whose prose was overwritten
        (gh-871). Since that reclaim became unconditional it can now replace a
        hand-edited glue docstring, so the caller reports what it took rather
        than doing it silently — the trade the issue's decision rests on. Left
        ``None`` by callers that only want the text.
    """
    ex_mask = _code_mask(existing)
    ref_mask = _code_mask(reference)
    fb_mask = _code_mask(fallback)

    edits: list[tuple] = []  # (start, end, new_text)
    for array_re in (_METHODS_RE, _GETSET_RE):
        ex_slots = _doc_slots(existing, ex_mask, array_re)
        ref_slots = _doc_slots(reference, ref_mask, array_re)
        fb_slots = _doc_slots(fallback, fb_mask, array_re)
        for name, (fs, fe, cur) in ex_slots.items():
            ref = ref_slots.get(name)
            fb = fb_slots.get(name)
            new_text = _refresh_slot(
                cur,
                ref[2] if ref else None,
                fb[2] if fb else None,
                name,
                authored=name in authored,
            )
            if new_text is not None:
                edits.append((fs, fe, new_text))
                # gh-871 reported glue only, on the reasoning that "every
                # other refresh already required the slot to hold jm's own
                # scaffold or synopsis, so nothing a human wrote was at stake
                # there". gh-1288 ends that: a header-declared doc is written
                # over whatever the slot holds, so the population at stake is
                # every slot jm cannot PROVE it wrote.
                #
                # It cannot be proved for exactly the text that is neither the
                # scaffold nor jm-shaped -- which is jm's own older
                # header-derived render AND a hand edit, indistinguishable by
                # construction. So both are reported, and the diff says which.
                if (
                    reclaimed is not None
                    and _norm(cur)
                    and not (
                        (fb is not None and _norm(cur) == _norm(fb[2]))
                        or _is_jm_shaped(
                            cur, ref[2] if ref else "", fb[2] if fb else None
                        )
                    )
                ):
                    reclaimed.append(name)
        # gh-1183: the entries with no doc field to refresh. Replacing cannot
        # reach them by construction, so they were frozen without one forever
        # — a row jm generated, missing a string jm owns, that no `apply`
        # would restore and `status` reported as the author's doing.
        for name, entry_end in _docless_entries(
            existing, ex_mask, array_re
        ).items():
            ref = ref_slots.get(name)
            if ref is None or not _norm(ref[2]):
                continue
            # The reference's doc field carries its own leading whitespace, so
            # reusing it verbatim reproduces jm's layout without this file
            # holding a second opinion about what that layout is. Back up over
            # the entry's own trailing padding first — a `PyGetSetDef` row ends
            # `NULL }`, and inserting at the brace put the comma after that
            # space (`NULL , "…"}`).
            at = entry_end
            while at > 0 and existing[at - 1] in " \t":
                at -= 1
            edits.append((at, at, "," + ref[2]))

    # gh-1267: the structseq descriptor's docs. Unlike a `PyMethodDef` row,
    # these slots have no hand-written variant to protect: `descriptor_c`
    # generates the whole table from `record_doc` / `result_fields[].doc` /
    # the header's `/**<` member docs, and the `.pyi` beside it is rendered
    # from the SAME `_record.fields` call — so a slot that disagrees with the
    # reference is stale by construction, and leaving it is what let the two
    # faces diverge. The author's channel for this prose is the manifest or
    # the sacred header, both of which the reference already reflects.
    ex_rec = _record_doc_slots(existing, ex_mask)
    ref_rec = _record_doc_slots(reference, ref_mask)
    for key, (fs, fe, cur) in ex_rec.items():
        ref = ref_rec.get(key)
        if ref is None or _norm(ref[2]) == _norm(cur):
            continue
        edits.append((fs, fe, ref[2]))

    ex_tp = _tp_doc_span(existing, ex_mask)
    ref_tp = _tp_doc_span(reference, ref_mask)
    fb_tp = _tp_doc_span(fallback, fb_mask)
    if ex_tp:
        new_tp = _refresh_slot(
            ex_tp[2],
            ref_tp[2] if ref_tp else None,
            fb_tp[2] if fb_tp else None,
            authored=authored_tp_doc,
        )
        # gh-805 §F: `tp_doc` is one of the prose-only slots `_is_jm_shaped`
        # deliberately leaves on strict scaffold equality — it has no synopsis
        # line to anchor on. That rule silently froze this slot the moment the
        # *fallback* moved: declaring `create_error` on an existing object made
        # jm render the full class block in both the derived and the scaffold
        # form, so the fragment's `"<Component> type."` matched neither and was
        # classified hand-written. The `.pyi` gained a `Raises` section that
        # `help(Obj)` did not, and `jm status` reported up to date — the exact
        # gh-871 shape, one slot over.
        #
        # `"<Component> type."` is not a hand-written docstring. It is jm's own
        # literal from `_object.py`'s else-branch, emitted when there was
        # nothing to build a block from, and matching it costs a downstream
        # only a one-line summary jm wrote itself.
        if new_tp is None and _is_generic_tp_doc(ex_tp[2]) and ref_tp:
            if _norm(ref_tp[2]) != _norm(ex_tp[2]):
                new_tp = ref_tp[2]
        # gh-2555: and the class block jm rendered for an older diagnostic
        # declaration -- its `Raises` / `Warns` the only difference.
        if (
            new_tp is None
            and ref_tp
            and _diagnostics_only(
                ex_tp[2], ref_tp[2], fb_tp[2] if fb_tp else None
            )
        ):
            new_tp = ref_tp[2]
        if new_tp is not None:
            edits.append((ex_tp[0], ex_tp[1], new_tp))
    else:
        # gh-1183: no slot to replace. Insert jm's own, rather than ship a
        # type whose `__doc__` is `''`.
        ins = _insert_tp_doc(existing, ex_mask, reference, ref_mask)
        if ins is not None:
            edits.append(ins)

    if not edits:
        return existing
    out = existing
    for start, end, new_text in sorted(edits, reverse=True):
        out = out[:start] + new_text + out[end:]
    return out


def transplant_state_triplet(
    existing: str, c_funcs: list[str], pmd_rows: str
) -> str:
    """Inject the serializable state triplet into a sacred fragment (gh-404).

    When a `serializable` object's per-object `_ext_<obj>.c` fragment is
    hand-owned (created once, never regenerated), the `state_bytes`/`get_state`/
    `set_state` wrappers + ``PyMethodDef`` rows are missing.  Inject them:
    *c_funcs* (the three wrapper bodies) before the ``static PyMethodDef``
    array, and *pmd_rows* before the array's ``{NULL}`` sentinel.

    Idempotent: if the array already has a ``"state_bytes"`` entry, return
    *existing* unchanged.  Hand-written bindings are never touched — only the
    two insertions are made.  Both *c_funcs*/*pmd_rows* come from
    :func:`_context._methods.serializable_triplet_parts`, so the injected glue
    is byte-identical to the regenerate path.
    """
    mask = _code_mask(existing)
    m = _METHODS_RE.search(mask)
    if not m:
        return existing
    open_brace = m.end() - 1
    close_brace = _match_brace(mask, open_brace)
    if close_brace == -1:
        return existing
    # Idempotent: the triplet row is present iff "state_bytes" appears as an
    # entry-name string inside the array body (quotes survive in the source).
    if '"state_bytes"' in existing[open_brace:close_brace]:
        return existing
    # Insert rows before the {NULL ...} sentinel (scan the mask so a brace
    # hidden in a string/comment can't be mistaken for it). At the start of
    # its LINE (gh-2006): *pmd_rows* carry their own indent and newline, so
    # at the `{` they sat at two indents and left the sentinel at none.
    sent = re.search(r"\{\s*NULL", mask[open_brace:close_brace])
    rows_at = (
        existing.rfind("\n", 0, open_brace + sent.start()) + 1
        if sent
        else open_brace + 1
    )
    funcs_text = "\n\n".join(c_funcs) + "\n\n"
    # Apply right-to-left so the earlier (funcs) offset stays valid.
    out = existing[:rows_at] + pmd_rows + existing[rows_at:]
    out = out[: m.start()] + funcs_text + out[m.start() :]
    return out


_ROW_FN_RE = re.compile(r"(\w+)\s*$")


def _array_names(
    text: str, mask: str, array_re: re.Pattern
) -> dict[str, tuple[int, int]]:
    """entry name -> (start, end) span for every named entry in the first
    *array_re* match in *text* (``{}`` if the array itself is absent)."""
    m = array_re.search(mask)
    if not m:
        return {}
    open_idx = m.end() - 1
    close_idx = _match_brace(mask, open_idx)
    if close_idx == -1:
        return {}
    names: dict[str, tuple[int, int]] = {}
    for s, e in _entry_spans(mask, open_idx + 1, close_idx):
        name = _entry_name(text, mask, s, e)
        if name is not None:
            names[name] = (s, e)
    return names


def _splice_rows(
    target: str,
    array_re: re.Pattern,
    order: "list[str | None]",
    rows: "dict[str, str]",
    *,
    after: bool = False,
) -> str:
    """Insert *rows* into *target*'s *array_re* table where *order* puts them.

    gh-2006. *order* is the entry keys of the table the rows come from, in
    that table's order -- an entry's name, ``None`` for an unnamed one (the
    ``{NULL}`` sentinel) -- and *rows* maps each name to splice to its entry
    text, ``{`` to ``}``. Each row goes immediately before the first entry
    after it in *order* that *target*'s table holds, at that entry's indent:
    the table it came from is the one statement of where it goes, so it is
    read rather than restated as an anchor. A row nothing follows goes
    before *target*'s sentinel.

    Every splice used to put its rows before the sentinel, as
    ``"    {row},\\n"`` at the sentinel's ``{`` -- the first row at two
    indents, the sentinel at none, and a row a render puts ahead of jm's
    trailing built-ins (``destroy``, ``__enter__``, ``__exit__``) after them.
    So `jm adopt --check` reported ``differs: table:PyMethodDef`` on a table
    only jm had touched.

    With *after* (gh-2918), a row goes instead immediately after the last
    entry before it in *order* that *target* holds, and before the first
    after it only when none precedes it. That is how jm's own rows go into
    the author's file: a row the author put before ``destroy`` stays right
    before it, and jm's new one lands beside the jm row it follows.

    >>> t = '''static PyMethodDef T_methods[] = {
    ...     {"a", A, METH_NOARGS, NULL},
    ...     {"z", Z, METH_NOARGS, NULL},
    ...     {NULL, NULL, 0, NULL}
    ... };'''
    >>> print(_splice_rows(t, _METHODS_RE, ["a", "b", "z", "y", None],
    ...       {"b": '{"b", B, METH_NOARGS, NULL}',
    ...        "y": '{"y", Y, METH_NOARGS, NULL}'}))
    static PyMethodDef T_methods[] = {
        {"a", A, METH_NOARGS, NULL},
        {"b", B, METH_NOARGS, NULL},
        {"z", Z, METH_NOARGS, NULL},
        {"y", Y, METH_NOARGS, NULL},
        {NULL, NULL, 0, NULL}
    };
    """
    # Both callers hold a balanced table here: jm's own render, or a
    # fragment whose table they have already matched.
    mask = _code_mask(target)
    open_idx = array_re.search(mask).end() - 1
    close_idx = _match_brace(mask, open_idx)
    held: "dict[str | None, int]" = {}
    ends: "dict[str | None, int]" = {}
    for s, e in _entry_spans(mask, open_idx + 1, close_idx):
        name = _entry_name(target, mask, s, e)
        held.setdefault(name, s)
        ends.setdefault(name, e)
    at_rows: "dict[int, list[str]]" = {}
    after_rows: "dict[int, list[str]]" = {}
    for i, key in enumerate(order):
        if key not in rows:
            continue
        prev = next(
            (k for k in reversed(order[:i]) if k is not None and k in ends),
            None,
        )
        if after and prev is not None:
            # The start of the line after the predecessor's own line.
            nl = target.find("\n", ends[prev])
            at = len(target) if nl == -1 else nl + 1
            # Past a blank separator: a render's empty slot sits after its
            # predecessor, and the slot's rows come after that blank.
            while target.startswith("\n", at):
                at += 1
            # At the indent the predecessor's entry opens at.
            lead = target[target.rfind("\n", 0, held[prev]) + 1 : held[prev]]
            indent = lead[: len(lead) - len(lead.lstrip())]
            after_rows.setdefault(at, []).append(f"{indent}{rows[key]}")
            continue
        # With neither a successor nor a sentinel -- a table CPython would
        # read past -- the closing brace is all there is to stand before.
        at = next(
            (held[k] for k in order[i + 1 :] if k in held),
            held.get(None, close_idx),
        )
        at_rows.setdefault(at, []).append(rows[key])
    # Right to left, so each offset still names the entry it was read from.
    out = target
    for at in sorted({*at_rows, *after_rows}, reverse=True):
        if at in after_rows:
            text = "".join(f"{r},\n" for r in after_rows[at])
            out = out[:at] + text + out[at:]
        if at in at_rows:
            lead = out[out.rfind("\n", 0, at) + 1 : at]
            indent = lead[: len(lead) - len(lead.lstrip())]
            text = "".join(f"{r},\n{indent}" for r in at_rows[at])
            out = out[:at] + text + out[at:]
    return out


def _row_fn_names(
    text: str, mask: str, entry_span: tuple[int, int]
) -> list[str]:
    """Function-pointer identifiers referenced by an entry's non-name
    fields: field[1] for a ``PyMethodDef`` row, fields[1:3] (getter and
    setter) for a ``PyGetSetDef`` row. A ``NULL`` setter (read-only
    property) contributes nothing."""
    s, e = entry_span
    names: list[str] = []
    for fs, fe in _field_spans(mask, s, e)[1:3]:
        field_text = text[fs:fe].strip()
        if field_text in ("NULL", "0"):
            continue
        m = _ROW_FN_RE.search(field_text)
        if m:
            names.append(m.group(1))
    return names


_METH_FLAGS_RE = re.compile(r"METH_[A-Z_]+(?:\s*\|\s*METH_[A-Z_]+)*")
_PYARG_FMT_RE = re.compile(r'PyArg_Parse\w*\s*\((?:[^;{}]|\n)*?"([^"]*)"')


def _row_bodies(text: str) -> dict:
    """Map each ``PyMethodDef`` name to ``(wrapper body, row span)``.

    The row's first function field that resolves to a real definition wins.
    Shared by the calling-convention and return-shape fingerprints below so
    both walk the table the same way and cannot disagree about which body
    belongs to which member.
    """
    from ._object import _extract_c_function_bodies

    mask = _code_mask(text)
    m = _METHODS_RE.search(mask)
    if m is None:
        return {}
    open_idx = m.end() - 1
    close_idx = _match_brace(mask, open_idx)
    if close_idx == -1:
        return {}
    funcs = _extract_c_function_bodies(text)
    out: dict = {}
    for s, e in _entry_spans(mask, open_idx + 1, close_idx):
        name = _entry_name(text, mask, s, e)
        if name is None:
            continue
        body = ""
        for fn in _row_fn_names(text, mask, (s, e)):
            if funcs.get(fn):
                body = funcs[fn]
                break
        out[name] = (body, (s, e))
    return out


def _method_signatures(text: str) -> dict:
    """Map each ``PyMethodDef`` name to its binding's *calling signature*.

    The fingerprint is the pair that decides what Python may pass: the
    ``METH_*`` flags on the row (``METH_NOARGS`` vs ``METH_VARARGS`` vs
    ``METH_VARARGS | METH_KEYWORDS``) and the ``PyArg_Parse*`` format string
    inside the wrapper (its arity and types). Both are jm-generated; the body
    around them is the user's and is deliberately *not* compared, so a
    hand-written implementation never reads as drift.

    Scoped to methods: a property getter takes no arguments by construction,
    so there is no signature for a manifest change to invalidate.
    """
    out: dict = {}
    for name, (body, (s, e)) in _row_bodies(text).items():
        flags = _METH_FLAGS_RE.search(_code_mask(text[s : e + 1]))
        fmt = ""
        if body:
            fmt_m = _PYARG_FMT_RE.search(_code_mask(body))
            if fmt_m:
                # Mask offsets line up with the real text.
                fmt = body[fmt_m.start(1) : fmt_m.end(1)]
        out[name] = (flags.group(0).replace(" ", "") if flags else "", fmt)
    return out


class _Feature(NamedTuple):
    """One per-member marker: how to see it, what to say, and its severity.

    The sentence travels WITH the spellings rather than being composed at
    the report site, because the two can disagree -- and did. Every marker
    was reported as "the manifest declares <label>", which is true of
    `strict` and `releases` and false of an `out=` guard: that one is jm's
    own, and a fragment lacking it predates it rather than contradicting a
    manifest. doppler was sent looking for a `strict` key that was not in
    the file (gh-1432).

    ``safety`` is the severity, and it lives HERE, on the one row that
    names the marker, so `apply`'s warning and `status`'s ``GUARD`` finding
    read the same answer (gh-2581). A marker is safety when a fragment
    lacking it lets a call touch freed or out-of-range memory, or return a
    wrong result with no exception -- a guard. Everything else (a calling
    convention, a result's Python type, holding the GIL, a conversion that
    copies) is advisory: the stub and the binding disagree, and the call
    either still does the right thing or fails loudly. The field has no
    default, so a new marker cannot be added without deciding.
    """

    spellings: tuple
    why: str
    safety: bool
    #: jm's own spelling of a safety guard, as ``GUARD`` shows it: what
    #: clears the finding, since the marker recognises only this form
    #: (gh-2581; an equivalent written another way is gh-2589).
    form: str = ""


#: The jm-emitted constructs that decide what a binding hands back, and the
#: manifest key each one is the signature of. Measured from the rendered
#: fragment for every shape rather than assumed:
#:
#: ===================== ==========================================
#: marker                emitted for
#: ===================== ==========================================
#: ``Py_RETURN_NONE``    ``status_return`` — the int is status only
#: ``PyErr_Format``      ``status_return`` / ``error_negative``
#: ``PyStructSequence_`` ``single`` — one record, by value
#: ``PyArray_NewFrom``   ``record_dtype`` — a structured ndarray
#: ``PyList_New``        the list-of-records shape
#: ===================== ==========================================
#:
#: Each marker lists the spellings that satisfy it, because the fragment being
#: checked may be **hand-written**: a body returning ``Py_None`` after its own
#: ``Py_INCREF`` implements the same shape as the ``Py_RETURN_NONE`` macro jm
#: emits, and flagging it would be a false positive on correct code.
#:
#: Every shape is advisory (gh-2581): a binding returning another shape than
#: the ``.pyi`` says fails at the caller's first use of the result, loudly.
#: The raise below is the exception -- it is a declared refusal.
_RETURN_SHAPE_MARKERS = {
    "Py_RETURN_NONE": _Feature(
        ("Py_RETURN_NONE", "Py_None"),
        "the manifest's status_return result is None, and this fragment "
        "returns the status",
        safety=False,
    ),
    "PyStructSequence_New": _Feature(
        ("PyStructSequence_New",),
        "the manifest's single result is one record, absent here",
        safety=False,
    ),
    "PyArray_NewFromDescr": _Feature(
        ("PyArray_NewFromDescr", "PyArray_SimpleNewFromDescr"),
        "the manifest's record_dtype result is a structured ndarray, "
        "absent here",
        safety=False,
    ),
    "PyList_New": _Feature(
        ("PyList_New",),
        "the manifest's result is a list of records, absent here",
        safety=False,
    ),
}

#: The error-translation axis, kept separate because it cannot be a plain
#: substring test. It is what separates ``error_negative`` from a plain scalar
#: return — both end in ``PyLong_FromLong``, and only the raise branch differs
#: — but **every** wrapper already carries one ``PyErr_SetString`` for the
#: liveness guard, so testing for that spelling would match everything and
#: neuter the axis. A body raises if it uses a spelling the guard does not, or
#: uses the guard's spelling more than once.
_RAISE_MARKER = "raises"
_RAISE_SPELLINGS = ("PyErr_Format", "PyErr_SetObject", "PyErr_SetFromErrno")
#: Its row in the shape table: no spellings (`_raises` reads it), and safety
#: -- the manifest declares a refusal (`status_return`, `error_negative`),
#: and a fragment without the raise hands the failure back as a value.
_RETURN_SHAPE_MARKERS[_RAISE_MARKER] = _Feature(
    (),
    "the manifest declares a refusal for this result (status_return or "
    "error_negative) and this fragment does not raise it, so a failed "
    "call returns its code as a value",
    safety=True,
    form="PyErr_Format(<error>, ...) on the declared failure",
)


def _raises(code: str) -> bool:
    """Whether a masked wrapper body translates a failure into an exception."""
    return any(s in code for s in _RAISE_SPELLINGS) or (
        code.count("PyErr_SetString") > 1
    )


#: Constructs a DECLARED FEATURE puts in a wrapper, which the three axes
#: above cannot see: `status_errors`, `strict` and `releases` all leave the
#: METH flags, the PyArg format and the return shape identical while
#: changing what the binding does (gh-1432).
#:
#: Measured: adding a `status_errors` row to the manifest and re-applying
#: printed "Project already matches just-makeit.toml — nothing to do", the
#: binding kept none of it, and `jm status --check` exited 0.
#:
#: Same rule as `_RETURN_SHAPE_MARKERS` -- presence of a construct, so a
#: hand-written wrapper implementing the same feature carries the same
#: marker and never reads as drift.
#: The contiguity half of jm's own ``out=`` buffer guard. Anchored on the
#: ``out_obj`` OPERAND on purpose: that is the only thing telling this
#: guard apart from the strict input refusal, which spells the same macro
#: against the input's own ``<param>_obj``.
#:
#: A pattern rather than a literal because the fragment is clang-formatted
#: in the project's own style: the operand may be wrapped away from the
#: macro at a narrow column, and a literal that stopped matching would
#: hand the `out=` guard's contiguity test straight back to `strict-input`
#: -- the exact misattribution this exists to end.
#: `\s*` after the macro NAME as well as inside the parens. GNU style --
#: which is what `c_style = "clang-format"` gives doppler -- writes
#: `PyArray_IS_C_CONTIGUOUS (` with a space, and the first version of this
#: pattern allowed whitespace everywhere EXCEPT there. Every fragment in a
#: GNU-formatted project then read as missing the guard it visibly
#: contains: 76 warnings on doppler, 74 of them false (gh-1448 review).
#:
#: The rewrap test that was supposed to cover this wrapped AFTER the open
#: paren, because that is the shape I imagined rather than the one a
#: formatter produces.
_OUT_CONTIG_RE = re.compile(
    r"PyArray_IS_C_CONTIGUOUS\s*\(\s*\(\s*PyArrayObject\s*\*\s*\)"
    r"\s*out_obj\s*\)"
)


#: jm's own output-size guard (gh-1710, `_coerce.output_size_c`): the
#: ``OverflowError`` it raises for a size past ``NPY_MAX_INTP``. Strings are
#: masked, so the CALL is the marker. It is jm's guard, not a result shape
#: the manifest asked for, so it is removed before the raise axis is read:
#: every fragment rendered before gh-1710 lacks it, and reading it as a
#: raise told each of them "the manifest's result shape needs raises" for
#: a manifest nobody changed. gh-2144's range guard (`INT_RANGE_GUARD_RE`)
#: raises the same way and is jm's too, so this removes its raise as well.
_OUT_SIZE_RE = re.compile(r"PyErr_Format\s*\(\s*PyExc_OverflowError\s*,")

#: The output-size guard's own test, ``<var>_need > (size_t)<limit>``: what
#: says THAT guard is present. The raise above is not enough since gh-2144,
#: whose range guard raises ``OverflowError`` the same way -- read as this
#: one, every fragment predating it was told it lacked the output-size
#: guard it visibly has.
_OUT_SIZE_GUARD_RE = re.compile(r"\b[A-Za-z_]\w*_need\s*>\s*\(\s*size_t\s*\)")

#: jm's one array-argument converter (gh-1700, `_coerce.ARRAY_ARG_C`), CALLED
#: for a one-byte element type. Every generated acquisition of an array
#: argument calls it, where a fragment rendered before gh-1700 calls a bare
#: ``PyArray_FROM_OTF``. Since gh-1824 the two differ only for ``NPY_UINT8``
#: / ``NPY_INT8``: the helper reads a byte buffer as its bytes, while numpy
#: parses a ``bytes`` as one text scalar -- and the ``.pyi`` beside it says
#: the param takes ``bytes``. For any other element type, and for a ``str``
#: on a param declaring no ``str_hint``, the helper IS ``PyArray_FROM_OTF``,
#: so a bare call there has no consequence to name and is not reported. A
#: declared ``str_hint`` is its own marker, below.
#:
#: The CALL is the marker, on the masked body: the helper's name in a
#: comment or docstring is erased by the mask, and the helper's own
#: definition is not a ``PyMethodDef`` row body. A member with no byte
#: array argument has no such call in the reference either, so it is never
#: reported (gh-1734). Both entry points count -- a hinted call (gh-1756)
#: is the same helper -- and the typenum is read as the call's second
#: argument, in any layout a formatter gives it.
_ARRAY_ARG_RE = re.compile(
    rf"\b(?:{_coerce.ARRAY_ARG_FN}|{_coerce.ARRAY_ARG_HINT_FN})\s*\("
    r"\s*[^,()]+,\s*NPY_U?INT8\b"
)

#: The hinted entry point alone (gh-1756): a ``str_hint`` the manifest declares
#: and a fragment rendered before it lacks.
_ARRAY_ARG_HINT_RE = re.compile(rf"\b{_coerce.ARRAY_ARG_HINT_FN}\s*\(")

#: A returned count's declared refusal value (gh-2012, gh-2559), as
#: `_context/_methods._count_refusal_c` tests it: a signed count's
#: ``_rc < 0``, or ``if (<count> == <sentinel>)`` -- the count being
#: ``n_out`` (a ``variable_output`` method) or the result local an ``out=``
#: method returns (`_builtins.result_local`: ``y``, or ``_y``). Read as the
#: VALUE tested, so a fragment testing some other value (``y == 0``) is not
#: taken for the declared sentinel: `_refusal_values`. The exact-fill test
#: every ``variable_output`` wrapper carries, ``(size_t)n_out == _cap``,
#: is not one: its cast puts it outside ``if (<count> ==``. Whitespace
#: anywhere, for a fragment formatted in the
#: project's own style.
_REFUSAL_VALUE_RE = re.compile(
    r"\b_rc\s*<\s*0\b"
    r"|\bif\s*\(\s*(?:n_out|_?y)\s*==\s*(?P<v>[^{;]*?)\)\s*\{"
    r"|\bif\s*\(\s*_?y\s*<\s*(?P<len>\w+_len)\s*\)"
)


def _refusal_values(code: str) -> "set[str]":
    """The refusal values *code* tests a returned count against (gh-2559).

    ``<0`` for a signed count's ``_rc < 0``; ``<x_len`` for a
    ``short_count``'s test against its input (gh-3207); otherwise the sentinel's C, its
    whitespace and enclosing parentheses removed, so ``(SIZE_MAX)`` and
    ``SIZE_MAX`` are one value and ``(size_t)-1`` keeps its cast.

    >>> sorted(_refusal_values("if (y == (SIZE_MAX)) {"))
    ['SIZE_MAX']
    >>> sorted(_refusal_values("if (n_out == ( (size_t)-1 )) {"))
    ['(size_t)-1']
    >>> sorted(_refusal_values("if ((size_t)n_out == _cap) {"))
    []
    >>> sorted(_refusal_values("if (_rc < 0) {"))
    ['<0']
    >>> sorted(_refusal_values("if (y < x_len) {"))
    ['<x_len']
    """
    out = set()
    for m in _REFUSAL_VALUE_RE.finditer(code):
        v = m.group("v")
        if v is None:
            out.add(f"<{m.group('len') or 0}")
            continue
        v = re.sub(r"\s+", "", v)
        while v.startswith("(") and v.endswith(")"):
            depth = 0
            for i, ch in enumerate(v):
                depth += {"(": 1, ")": -1}.get(ch, 0)
                if depth == 0:
                    break
            if i != len(v) - 1:
                break  # `(size_t)-1`: the first paren closes early
            v = v[1:-1]
        out.add(v)
    return out


#: The reason asked of a ``why_fn`` after a failed call (gh-3208): `WHY_LOCAL`
#: declared with a call's answer, where a ``why`` kernel declares it NULL.
_WHY_FN_RE = re.compile(rf"\b{WHY_LOCAL}\s*=\s*\w+\s*\(")

#: A list-of-records result sized by its capacity function (gh-2184): the
#: capacity CALL assigned to the bound `_records_buffer_c` declares
#: (``_cap_need = (size_t)(<fn>(...))``, through `_coerce.output_size_c`),
#: and the ``PyList_New`` only that shape's wrapper builds among the
#: ``PyMethodDef`` rows. Both halves, because a ``variable_output`` wrapper
#: asks its capacity too and returns an ndarray -- a hand-written one that
#: sizes some other way must not be told about records. Code, not text:
#: read on the masked body, in any layout. In either order: a body that
#: re-offers its input (gh-2204) creates the list before the loop that asks
#: the capacity of each call.
#:
#: gh-2680: the call is recognised by the local it lands in, never by its
#: name. A capacity function named with ``max_out_fn`` need not end in
#: ``_max_out``, and the suffix test read such a wrapper's guard as an
#: ndarray's ``output-size``.
_RECORDS_CAPACITY_RE = re.compile(
    r"^(?=[\s\S]*\b_cap_need\s*=\s*\(size_t\)\s*\(\s*\w+\s*\()"
    r"(?=[\s\S]*\bPyList_New\s*\()"
)

#: The legacy spelling, a second alternative: a hand-written wrapper that
#: sizes its list by a derived ``<c>_<m>_max_out(...)`` call into a local of
#: its own (what this marker read before gh-2680). It can only widen what
#: is accepted -- a named capacity function is recognised by the local
#: above, never wrongly missed here -- so a fragment that passed keeps
#: passing.
_RECORDS_CAPACITY_LEGACY_RE = re.compile(
    r"^(?=[\s\S]*\b\w+_max_out\s*\()(?=[\s\S]*\bPyList_New\s*\()"
)


#: Constructs a DECLARED FEATURE puts in a wrapper, which the three axes
#: above cannot see: `status_errors`, `strict` and `releases` all leave the
#: METH flags, the PyArg format and the return shape identical while
#: changing what the binding does (gh-1432).
#:
#: Measured: adding a `status_errors` row to the manifest and re-applying
#: printed "Project already matches just-makeit.toml — nothing to do", the
#: binding kept none of it, and `jm status --check` exited 0.
#:
#: Same rule as `_RETURN_SHAPE_MARKERS` -- presence of a construct, so a
#: hand-written wrapper implementing the same feature carries the same
#: marker and never reads as drift.
#:
#: Matched against the body with `_OUT_CONTIG` REMOVED, so a contiguity
#: test that survives is one applied to something other than `out=`.
_FEATURE_MARKERS = {
    # gh-2259: a manifest declaration -- `nogil` -- that every shape jm
    # writes now honours, and that a batch or fixed-size-result fragment
    # rendered before it never did. Named for its consequence, which is
    # silent: the call runs, holding the GIL.
    "nogil": _Feature(
        ("Py_BEGIN_ALLOW_THREADS", "PyEval_SaveThread"),
        "the manifest declares nogil and this fragment calls the kernel "
        "holding the GIL, so no other thread runs while it does",
        # Advisory (gh-2581): holding the GIL is slower, never unsafe.
        safety=False,
    ),
    # gh-2272: jm's own guard, which a fragment rendered before it lacks --
    # including one that does release the GIL. Named for its consequence:
    # nothing tells the teardown a call is running.
    "nogil-counted": _Feature(
        ("jm_inflight_enter",),
        "the manifest declares nogil and this fragment does not count the "
        "released call, so a close()/destroy() on another thread frees the "
        "state under it (gh-2272); delete the fragment and re-run apply",
        safety=True,
        form="jm_inflight_enter(&self->_jm_inflight) before "
        "Py_BEGIN_ALLOW_THREADS, jm_inflight_leave(...) after",
    ),
    # gh-3174: jm's own check as well. Advisory: it matters only to a kernel
    # that waits and runs PyErr_CheckSignals() itself, and none did before
    # there was a check to catch what that leaves set.
    "nogil-error": _Feature(
        (_inflight.PENDING_ERROR_RE,),
        "jm looks for a Python error once a released call has the GIL back "
        "and this fragment does not, so a Ctrl-C the kernel noticed reaches "
        "the caller as SystemError, or as a status row's exception "
        "(gh-3174)",
        safety=False,
        form="if (PyErr_Occurred()) {...return NULL;} after "
        "jm_inflight_leave(&self->_jm_inflight)",
    ),
    # gh-3073: an `exclusive = true` object's refusal, which a fragment
    # rendered before the key -- or a hand-owned one -- lacks. Named for its
    # consequence: two threads run a stateful kernel at once, silently.
    "nogil-exclusive": _Feature(
        (_inflight.BUSY_BLOCK_RE,),
        "the manifest declares exclusive and this fragment does not refuse "
        "a second call while one is running, so two threads run the "
        "kernel on one object at once (gh-3073); delete the fragment and "
        "re-run apply",
        safety=True,
        form="if (self->_jm_inflight.n > 0) {...RuntimeError...} before "
        "jm_inflight_enter(&self->_jm_inflight)",
    ),
    "teardown-waits": _Feature(
        ("jm_inflight_wait",),
        "this object releases the GIL and this fragment's teardown frees "
        "without waiting for a call still running (gh-2272); delete the "
        "fragment and re-run apply",
        safety=True,
        form="if (jm_inflight_wait(&self->_jm_inflight) < 0) {...} "
        "before the free",
    ),
    # gh-1426 A: the record a release defaults its count from.
    "borrow-release": _Feature(
        ("_jm_borrowed",),
        "the manifest declares a borrow release, absent here",
        # Safety (gh-2581): without the record a bare release frees a count
        # nobody borrowed -- the old hand-written body consumed 0 silently.
        safety=True,
        form="n = self->_jm_borrowed for an omitted count; "
        "self->_jm_borrowed = 0;",
    ),
    # gh-1426 B: a strict input is REFUSED rather than converted. The
    # contiguity test is the marker -- but only once the `out=` guard's
    # own contiguity test is out of the way. It is not, on its own, "the
    # spelling no coercing wrapper has": every `variable_output` method
    # offering `out=` carries one, which is how 15 fragments with no
    # `strict` anywhere in their manifest were reported as declaring it.
    "strict-input": _Feature(
        ("PyArray_IS_C_CONTIGUOUS",),
        "the manifest declares strict, so the input is refused rather "
        "than converted; this fragment converts it",
        # Safety (gh-2581): a refusal the manifest declares. Converted, a
        # wrong dtype or rank reaches the kernel as a silent cast or a
        # flattened copy -- and the refusal's raise is what the shape axis
        # would otherwise name as a missing `raises`.
        safety=True,
        form="if (!PyArray_IS_C_CONTIGUOUS((PyArrayObject *)<p>_obj) "
        "...) {...refuse...}",
    ),
    # gh-1432 / doppler#1440: NOT a manifest declaration -- jm's own
    # `out=` guard, which a fragment rendered before gh-581's contiguity
    # half simply lacks. The consequence is silent and worth naming: the
    # marshal fills a temporary copy and the caller's buffer is untouched.
    "out-contiguity": _Feature(
        (_OUT_CONTIG_RE,),
        "jm's out= guard tests C-contiguity and this fragment does not, "
        "so a strided out= is filled through a copy and silently ignored",
        safety=True,
        form="PyArray_IS_C_CONTIGUOUS((PyArrayObject *)out_obj) in "
        "the out= test",
    ),
    # gh-1710: NOT a manifest declaration either -- jm's own guard, which a
    # fragment rendered before it lacks. Named for its consequence.
    "output-size": _Feature(
        (_OUT_SIZE_GUARD_RE,),
        "jm's output-size guard refuses a size past NPY_MAX_INTP and this "
        "fragment does not, so an oversized result wraps to a negative "
        "dimension",
        safety=True,
        form="if (<x>_need > (size_t)NPY_MAX_INTP) {...}",
    ),
    # gh-1734: gh-1700's converter, jm's own like the two guards above --
    # a fragment rendered before it converts its array arguments with a
    # bare PyArray_FROM_OTF. Named for its consequence, which since gh-1824
    # exists only for a one-byte element type.
    "array-arg": _Feature(
        (_ARRAY_ARG_RE,),
        "jm converts a uint8_t[] / int8_t[] argument through jm_array_arg "
        "and this fragment does not, so a bytes, bytearray or memoryview "
        "is parsed as text rather than read as its bytes",
        safety=True,
        form='jm_array_arg(<p>_obj, NPY_UINT8, <flags>, "<p>")',
    ),
    # gh-2144: jm's own guard as well -- a fragment rendered before it casts
    # an integer argument to its C type with no range test. Named for its
    # consequence.
    "int-range": _Feature(
        (INT_RANGE_GUARD_RE,),
        "jm refuses an integer argument outside its C type's range and "
        "this fragment does not, so an out-of-range value wraps silently "
        "(an int8_t given 300 arrives as 44)",
        safety=True,
        form="if (<p>_raw > (<type>)<T>_MAX ...) {...}",
    ),
    # gh-1716: jm's own guard, the read-side twin of the output-size one
    # -- a fragment rendered before it trusts the count its kernel returns.
    # Named for its consequence.
    "returned-count": _Feature(
        (_coerce.RETURNED_COUNT_GUARD_RE,),
        "jm refuses a count the kernel returns past the buffer it was "
        "given and this fragment does not, so an overrunning kernel's "
        "result is shaped past its allocation",
        safety=True,
        form="if ((size_t)(n_out) > (size_t)(_cap)) {...}",
    ),
    # gh-1756: a manifest declaration this time -- a param's `str_hint`,
    # which a fragment rendered before it never passes. gh-1761: an array
    # state field's `set_<name>` is a PyMethodDef row too, so its hint is
    # read here with no second marker. Since gh-1824 the hint is also what
    # refuses a str at all, so the consequence is the conversion.
    "str-hint": _Feature(
        (_ARRAY_ARG_HINT_RE,),
        "the manifest declares a str_hint on an array param or state "
        "field and this fragment does not pass it to jm_array_arg, so a "
        "str is converted by numpy rather than refused with the hint",
        safety=True,
        form='jm_array_arg_hint(<p>_obj, ..., "<p>", "<hint>")',
    ),
    # gh-2012: a manifest declaration -- `error_negative` over a signed
    # `count_type`, or `error_sentinel` -- added to a variable_output method
    # after its sacred fragment was rendered. Named for its consequence.
    # Read per VALUE by `_refusal_values` (labels ``refusal-value:<v>``),
    # never by spelling, so it has none here: only this sentence.
    "refusal-value": _Feature(
        (),
        "the manifest declares a refusal value for the count "
        "(error_negative over a signed count_type, error_sentinel, or "
        "short_count) and "
        "this fragment does not test it, so a refusal is not the declared "
        "error: a variable_output count reaches the overflow guard as "
        "RuntimeError, and an out= method's count returns as an int",
        safety=True,
        form="if (n_out == <sentinel>) {...}, if (_rc < 0) {...} or "
        "if (y < <input>_len) {...}",
    ),
    # gh-3208: two manifest declarations, each added after the fragment was
    # rendered. Named for what the caller is left without.
    "errno": _Feature(
        ("jm_oserror",),
        "the manifest declares error_errno and this fragment does not save "
        "the call's errno, so its OSError has no number and is never a "
        "FileNotFoundError or the like",
        safety=True,
        form="errno = 0; <call>; _jm_errno = errno; and jm_oserror(...) in "
        "the failure branch",
    ),
    "why-fn": _Feature(
        (_WHY_FN_RE,),
        "the manifest declares why_fn and this fragment does not ask it, so "
        "the error does not say what the C library knows",
        safety=True,
        form="const char *_why = <why_fn>(self->handle); in the failure "
        "branch",
    ),
    # gh-2184: not a manifest key -- the AUTHOR's `<c>_<m>_max_out`, declared
    # in the sacred header after the fragment was rendered. Named for its
    # consequence, which is silent: the records past the fixed buffer.
    "records-capacity": _Feature(
        (_RECORDS_CAPACITY_RE, _RECORDS_CAPACITY_LEGACY_RE),
        "the header declares this method's capacity function and this "
        "fragment does not ask it, so a call returns at most the "
        "fixed max_results records and drops the rest",
        safety=True,
        form="size_t _cap_need = (size_t)(<capacity fn>(...)) sizing the "
        "PyList_New",
    ),
    # gh-3171: a manifest declaration -- `max_out_args`, added after the
    # fragment was rendered. Read per PARAM by `_bound_args` (labels
    # ``bound-arg:<p>``), so it has no spelling here. Against the header the
    # key asks for, the old call does not compile; this says why first.
    "bound-arg": _Feature(
        (),
        "the manifest declares max_out_args and this fragment does not pass "
        "them to the capacity function, whose declaration takes them, so it "
        "does not compile; delete the fragment and re-run apply",
        safety=True,
        form="size_t _cap = <capacity fn>(self->handle, <count>, <param>)",
    ),
    # gh-2204: a manifest declaration -- `consumed_fn`, added to a
    # list-of-records method after its sacred fragment was rendered. Named
    # for its consequence, which is the silent loss the key exists to end.
    "records-consumed": _Feature(
        (_coerce.CONSUMED_GUARD_RE,),
        "the manifest declares consumed_fn and this fragment calls the "
        "kernel once, so the input it leaves when its result buffer fills "
        "is never offered and those records are lost",
        safety=True,
        form="if (_consumed > ...) {...} re-offering the input",
    ),
    # gh-3175: the same key on a `variable_output` method, which refuses.
    "input-left": _Feature(
        (_coerce.INPUT_LEFT_RE,),
        "the manifest declares consumed_fn and this fragment does not ask "
        "it, so input the kernel leaves when its output is full is lost "
        "in silence",
        safety=True,
        form="if (_took < ...) {...} raising RuntimeError",
    ),
    # gh-3194: jm's own, for both shapes above when they release the GIL. A
    # fragment rendered before it asks about a handle destroy() may have
    # NULLed.
    "consumed-saved": _Feature(
        (_coerce.CONSUMED_SAVED_RE,),
        "this fragment asks consumed_fn about self->handle after a released "
        "call, so a destroy() on another thread during the call crashes it "
        "(gh-3194); delete the fragment and re-run apply",
        safety=True,
        form="<consumed_fn>(_jm_h) straight after the call, with "
        "void *_jm_h = self->handle; before it",
    ),
    # gh-2327: a manifest declaration -- `retain` on a capsule param, added
    # after its sacred fragment was rendered. Named for its consequence,
    # which is silent until the freed owner's pointer is used.
    "retain": _Feature(
        (_retain.FIELD_PREFIX,),
        "the manifest declares retain on a capsule param and this fragment "
        "does not keep its owner, so the object passed can be freed while "
        "the kernel still holds its pointer (gh-2327); delete the fragment "
        "and re-run apply",
        safety=True,
        form="a _jm_retain_<p> owner field, swapped in after the call",
    ),
    # gh-2360: a manifest declaration -- `required = true` on a capsule
    # param, added after its sacred fragment was rendered. Named for its
    # consequence: None still reaches the kernel as NULL.
    "capsule-required": _Feature(
        (REQUIRED_CAPSULE_RE,),
        "the manifest declares required on a capsule param and "
        "this fragment passes None to the kernel as NULL, so the call "
        "fails in C instead of raising TypeError at the binding; delete "
        "the fragment and re-run apply",
        safety=True,
        form="if (<p>_obj == Py_None || <p>_obj == NULL) {...}",
    ),
    # gh-2187: jm's own teardown for an object that lends views, which parks
    # the state for tp_dealloc. A teardown jm wrote before the object lent is
    # re-rendered (`_object.jm_owned_functions`). One the author edited is
    # kept, as is one `apply` finds beside a struct with no park field to
    # name, and this names both. Named for its consequence.
    "deferred-free": _Feature(
        (PARK_FIELD,),
        "this object lends views and this teardown frees the state at "
        "once, so a view read after destroy() reads freed memory "
        "(gh-2187)",
        safety=True,
        form="park the state in self->_jm_parked for tp_dealloc",
    ),
    # gh-1432: a `status_errors` row, read per ROW by `_CASE_LABEL_RE`
    # (labels ``case:<IDENT>``), so it has no spelling here. The sentence
    # names the rows at the report site; this row is its severity. Safety
    # (gh-2581): a status the table lacks is not raised as the exception the
    # manifest declares for it.
    "case": _Feature(
        (),
        "the manifest declares {cases}, absent here, so a status_errors "
        "row's status is not raised as declared",
        safety=True,
        form="case <STATUS>: in the status switch",
    ),
}

#: Every per-member marker `signature_drift_details` can name, shape axis and
#: feature axis, in the one table both `apply`'s warning and `status`'s
#: ``GUARD`` read their severity from (gh-2581). A ``case:<IDENT>`` or
#: ``refusal-value:<v>`` label is its prefix's row.
MARKERS = {**_RETURN_SHAPE_MARKERS, **_FEATURE_MARKERS}


def marker(label: str) -> _Feature:
    """The `MARKERS` row for *label*, a ``prefix:value`` label by its prefix.

    >>> marker("output-size").safety
    True
    >>> marker("refusal-value:SIZE_MAX").safety
    True
    >>> marker("nogil").safety
    False
    """
    return MARKERS[label.partition(":")[0]]


#: A `case <IDENT>:` label. The rows of a `status_errors` table ARE its
#: labels, so comparing the set catches a row added, removed or renamed --
#: and they are identifiers in code, not text in a string, so the mask
#: below does not erase them and an author's wording never enters it.
_CASE_LABEL_RE = re.compile(r"\bcase\s+([A-Za-z_]\w*)\s*:")


#: The call a variable-output wrapper sizes its buffer by.
_BOUND_CALL_RE = re.compile(
    r"\bsize_t\s+_(?:cap|omax)\s*=\s*\w+\s*\(\s*self\b([^;]*)\)\s*;"
)


def _bound_args(code: str) -> "set[str]":
    """The params a wrapper's capacity call passes besides its count.

    gh-3171. A bare name; jm's own counts are a cast or end in ``_len``.

    >>> _bound_args("size_t _cap = f_max_out(self->handle, x_len, ctrl);")
    {'ctrl'}
    >>> _bound_args("size_t _cap = f_max_out(self->handle, (size_t)n);")
    set()
    """
    return {
        a
        for call in _BOUND_CALL_RE.findall(code)
        for a in (s.strip() for s in call.split(",")[1:])
        if a.isidentifier() and not a.endswith("_len")
    }


def _method_feature_symbols(text: str) -> dict:
    """Map each ``PyMethodDef`` name to the declared-feature markers it has.

    The fourth axis, and the reason it exists is the three above: a
    `status_errors` row, a `strict` flag or a `releases` list changes the
    generated body while leaving the calling convention, the PyArg format
    and the return shape untouched. So a manifest edit after first render
    was silently absent from a sacred fragment -- `apply` said the project
    already matched, and `status --check` agreed (gh-1432).

    Strings and comments are masked, deliberately: a message edited in the
    manifest is not reported here. That is a real limit and a stated one --
    an author may legitimately word a hand-written raise differently, and
    the false positive would be on correct code. Adding or removing a
    message SLOT does move the raise axis, since it swaps
    ``PyErr_SetString`` for ``PyErr_Format``.
    """
    out: dict = {}
    for name, (body, _span) in _row_bodies(text).items():
        code = _code_mask(body) if body else ""
        # The `out=` guard's own contiguity test is removed BEFORE the
        # table is consulted, so a contiguity test that survives is one
        # applied to something other than `out=` -- which is the strict
        # input refusal and nothing else. Both guards spell the same
        # macro; only the operand tells them apart (gh-1432).
        rest = _OUT_CONTIG_RE.sub("", code)
        found = {
            label
            for label, feat in _FEATURE_MARKERS.items()
            if any(
                sp.search(code) if hasattr(sp, "search") else sp in rest
                for sp in feat.spellings
            )
        }
        found |= {f"case:{m}" for m in _CASE_LABEL_RE.findall(code)}
        found |= {f"refusal-value:{v}" for v in _refusal_values(code)}
        found |= {f"bound-arg:{a}" for a in _bound_args(code)}
        # gh-2184: a capacity-sized records buffer is bounded by jm's
        # output-size guard, which comes WITH the capacity and has no
        # existence without it. Read as its own marker, every fragment
        # predating a declared capacity was also told about "a negative
        # dimension" -- an ndarray's failure, on a method returning a list.
        if "records-capacity" in found:
            found.discard("output-size")
        out[name] = frozenset(found)
    return out


def _method_return_shapes(text: str) -> dict:
    """Map each ``PyMethodDef`` name to the return-shape markers it exhibits.

    Presence of a construct, not its surrounding code — so a hand-written
    wrapper that genuinely implements the shape carries the same marker as the
    generated one and never reads as drift. Comment and string contents are
    masked out, so a marker named in a docstring does not count.
    """
    out: dict = {}
    for name, (body, _span) in _row_bodies(text).items():
        code = _code_mask(body) if body else ""
        found = {
            label
            for label, feat in _RETURN_SHAPE_MARKERS.items()
            if any(s in code for s in feat.spellings)
        }
        # gh-1710 / gh-1716 / gh-2144: jm's output-size, returned-count and
        # range guards are reported on the feature axis, so none is also
        # read here as a raise the manifest declared.
        jm_guards = _coerce.RETURNED_COUNT_BLOCK_RE.sub("", code)
        # gh-2204: so is the guard on a re-offered input's progress.
        jm_guards = _coerce.CONSUMED_BLOCK_RE.sub("", jm_guards)
        # gh-2273: and the recheck before the kernel call, which a fragment
        # rendered before it lacks.
        jm_guards = _inflight.strip_rechecks(jm_guards)
        # gh-3073: and an exclusive object's busy refusal, on the feature
        # axis as `nogil-exclusive`.
        jm_guards = _inflight.strip_busy(jm_guards)
        if _raises(_OUT_SIZE_RE.sub("", jm_guards)):
            found.add(_RAISE_MARKER)
        out[name] = frozenset(found)
    return out


def signature_drift_details(existing: str, reference: str) -> "dict[str, str]":
    """``{member: why it differs}`` for members the reference has moved past.

    Extracted from `warn_signature_drift` so `jm status` can ask the same
    question without emitting a warning (gh-848). One comparison with two
    consumers rather than a second copy of the rules — the peer-implementation
    trap this repo keeps paying for.

    **The direction is the classification.** A member the reference declares
    and the fragment lacks is a codegen or manifest change the fragment has not
    received. A member the fragment has and the reference does not is the
    author's body doing more than jm would, which is the entire point of a
    sacred fragment. Only the first is returned, and that asymmetry is what
    lets `status` split "a fix you are not receiving" from "you wrote it that
    way" — the two things gh-848 could not tell apart in a bare path list.

    Returns
    -------
    dict of str to str
        Member name to a one-line explanation. Empty when the fragment is
        merely the author's, which is the overwhelmingly common case.
    """
    ex = _method_signatures(existing)
    ref = _method_signatures(reference)

    def _show(sig):
        return (sig[0] or "METH_?") + (f' "{sig[1]}"' if sig[1] else "")

    details: dict = {}
    for n, sig in ref.items():
        if n in ex and ex[n] != sig:
            details[n] = (
                f"{n}: binding {_show(ex[n])} vs manifest {_show(sig)}"
            )

    for n, labels in sorted(_missing_markers(existing, reference).items()):
        note = f"{n}: {'; '.join(_marker_whys(labels))}"
        details[n] = f"{details[n]}; {note}" if n in details else note
    return details


def _missing_markers(existing: str, reference: str) -> "dict[str, set]":
    """``{member: labels}`` the reference's body has and *existing*'s lacks.

    The marker half of `signature_drift_details`, on both of its axes, read
    once for the two readers that classify it -- that function and
    `missing_guards` (gh-2581) -- so the GUARD a status reports and the
    warning an apply prints cannot disagree about what is missing.

    gh-815: the calling convention is only one of the ways a member can stop
    matching the manifest. `status_return`, `error_negative`, `single` and
    `record_dtype` leave METH flags and the PyArg format *identical* and
    change what comes back, so they sail past the signature comparison --
    while the .pyi, regenerated from the same manifest, moves.

    gh-1432: the feature axis. `status_errors`, `strict` and `releases`
    change the body and NOTHING above -- same METH flags, same PyArg format,
    same return shape -- so a manifest edit after first render was silently
    absent from the fragment while `apply` reported the project already
    matched and `status --check` exited 0.

    Same direction on both, for the reason `signature_drift_details` gives:
    what the reference declares and the fragment lacks is a change not
    received; the converse is the author's body doing more, which is the
    point of a sacred fragment.
    """
    ex_shape = _method_return_shapes(existing)
    ex_feat = _method_feature_symbols(existing)
    ref_feat = _method_feature_symbols(reference)
    out: dict = {}
    for n, markers in _method_return_shapes(reference).items():
        missing = set(markers - ex_shape.get(n, frozenset()))
        if missing:
            out[n] = missing
    # gh-2581 review: a teardown has nothing to wait for unless some member
    # of THIS fragment releases the GIL. The wait sits on `destroy` and
    # `__exit__`, not on the member that releases, so the per-member rule
    # below cannot see it: a fragment rendered before gh-2259, holding the
    # GIL everywhere, was told twice that "this object releases the GIL".
    releases = any("nogil" in m for m in ex_feat.values())
    for n, markers in ref_feat.items():
        missing = set(markers - ex_feat.get(n, frozenset()))
        # gh-2272: a body that holds the GIL has nothing to count; saying
        # so as well as "holding the GIL" names one fix twice.
        if "nogil" in missing:
            missing.discard("nogil-counted")
            # gh-3073: nor anything to refuse -- the GIL it holds already
            # keeps a second call out.
            missing.discard("nogil-exclusive")
            missing.discard("nogil-error")
            missing.discard("consumed-saved")
        # gh-3194: a fragment that never asks is named for that alone.
        if missing & {"records-consumed", "input-left"}:
            missing.discard("consumed-saved")
        if not releases:
            missing.discard("teardown-waits")
        if missing:
            out.setdefault(n, set()).update(missing)
    return out


def _marker_whys(labels) -> list:
    """The sentences for *labels*, each marker in its own words, in order.

    Composing one sentence for every marker made each finding read "the
    manifest declares <label>", which is false of a jm-owned guard -- and
    sent doppler looking for a `strict` key that no manifest in the report
    had. A shape is named by what the manifest's result needs; a
    ``case:<IDENT>`` row by the rows, together.
    """
    shapes = sorted(m for m in labels if m in _RETURN_SHAPE_MARKERS)
    cases = sorted(m[5:] for m in labels if m.startswith("case:"))
    whys = []
    if shapes:
        whys.append(
            f"the manifest's result shape needs {', '.join(shapes)}, "
            "absent here"
        )
    whys += dict.fromkeys(
        marker(m).why
        for m in sorted(labels)
        if m not in _RETURN_SHAPE_MARKERS and not m.startswith("case:")
    )
    if cases:
        whys.append(marker("case").why.format(cases=", ".join(cases)))
    return whys


def missing_guards(existing: str, reference: str) -> "dict[str, dict]":
    """``{member: {label: why}}`` for each SAFETY marker *existing* lacks.

    gh-2581. A sacred fragment rendered by an older jm keeps its body, so a
    guard jm now emits -- the output-size check, a declared refusal, the
    inflight count a released call needs -- can be missing indefinitely.
    `signature_drift_details` names it beside every advisory difference;
    this is the subset whose `MARKERS` row says ``safety``, which `status`
    reports as ``GUARD`` and `--check` fails on, and which `apply`'s
    warning says gates.

    Only a member BOTH sides define: a member the fragment lacks entirely
    is `apply`'s to add (`transplant_missing_bindings`), with its guards,
    and `status` already counts that as STALE.

    Parameters
    ----------
    existing : str
        The fragment as it is on disk.
    reference : str
        jm's current render of it.

    Returns
    -------
    dict
        Member name to ``{label: sentence}``, labels as `MARKERS` keys them
        (``refusal-value:SIZE_MAX``, ``case:EIO``). Empty when no guard is
        missing.
    """
    present = set(_row_bodies(existing))
    out: dict = {}
    for n, labels in _missing_markers(existing, reference).items():
        if n not in present:
            continue
        guards = sorted(m for m in labels if marker(m).safety)
        if guards:
            out[n] = {m: _marker_whys([m])[0] for m in guards}
    return out


def warn_fragment_drift(rel, on_disk: str, reference: str) -> None:
    """Report what a fragment still lacks, once a command is done with it.

    gh-3011. `reconcile_fragment` rewrites some bindings outright (a
    teardown jm wrote before the object lent its state, a record's
    descriptor and wrapper), and used to ask both drift questions before
    doing so. `jm property` then warned that `status --check` fails on a
    missing guard it had itself just written. Asked of the text the tree
    ends up holding, the warning and `status` read the same file through
    the same predicates (`missing_guards`, `record_drift`).

    A command that regenerates a module and then applies the manifest
    (`_regenerate.run`, so `jm add --state`) asks it only from the apply:
    the regenerate's `report=False` (`_object._regenerate_module`) keeps it
    from saying the same thing twice.

    Parameters
    ----------
    rel : Path or str
        The fragment as the messages name it.
    on_disk : str
        The fragment as the command leaves it: the reconciled text, or the
        author's where jm may not write the file
        (`_config.may_write_module_file`).
    reference : str
        jm's current render of the fragment.

    Examples
    --------
    >>> warn_fragment_drift("m_ext_o.c", "", "")
    """
    # gh-622: a member whose *signature* changed keeps its old binding
    # while the .pyi takes the new one. Nothing can re-render it (the body
    # is the user's), so it is reported.
    warn_signature_drift(rel, on_disk, reference)
    # gh-1290: and a record whose `result_fields` changed. Invisible to a
    # member-level audit -- no member is lost, the shape of one changed --
    # and doubly so since gh-1267 refreshes the descriptor's DOC, so a
    # stale record announces itself as "DevRec(a, b)" while its arity
    # still says 1.
    warn_record_drift(rel, on_disk, reference)


def warn_signature_drift(rel, existing: str, reference: str) -> list:
    """Warn when a fragment's binding no longer matches the manifest (gh-622).

    A sacred ``_ext_<obj>.c`` fragment only ever *gains* members on apply — an
    existing member's binding is never revised. So when a manifest edit or a
    jm upgrade changes a method's generated signature, the ``.pyi`` moves and
    the binding does not, and nothing reports it: ``jm status --check``
    compares manifest-owned files, and both artifacts legitimately match what
    jm would write. The reporter found 26 such methods across 10 doppler
    modules only by building them and calling each one.

    Re-rendering is not available here — the bodies are the user's — so this
    says exactly what diverged and what to do about it, the same trade gh-609
    made for a hand-edited ``impl`` body. Returns the drifted names (for
    tests); emits nothing when they agree, which is the overwhelmingly common
    case.

    gh-2581: when what diverged includes a SAFETY marker (`missing_guards`),
    the warning gates and says so -- `status --check` fails on it as
    ``GUARD``. Otherwise it stays advisory.
    """
    details = signature_drift_details(existing, reference)

    if not details:
        return []
    drifted = sorted(details)
    guards = missing_guards(existing, reference)
    gate = (
        f" Missing safety guard(s) in {', '.join(sorted(guards))}: this"
        " fails `jm status --check` (GUARD, gh-2581) and cannot be allowed;"
        " re-render the fragment as above, or write the guard in jm's own"
        " form, which `jm status` shows."
        if guards
        else ""
    )
    _report.warn(
        f"{rel}: binding no longer matches the manifest"
        f" [{'; '.join(details[n] for n in drifted)}]. A sacred fragment only"
        " gains missing members on apply, so a changed member stays as"
        " written while the .pyi moves — the stub now documents behaviour the"
        f" extension does not have. Delete {rel} and re-run"
        " `just-makeit apply` to regenerate it (any hand-written body in it is"
        f" lost), or edit the binding to match.{gate}",
        # Advisory unless a guard is missing: `jm status` reports these
        # fragments as unreconciled and does not count them, because no jm
        # command clears them -- the difference is one only the author can
        # settle. A missing guard is one the author cannot mean (gh-2581),
        # so it reaches `drift_count` as GUARD, and the mark says so.
        gates=bool(guards) and _report.gates_on("GUARD"),
    )
    return drifted


_MAX_OUT_SUFFIX = "_max_out"


def refresh_glue_bindings(existing: str, reference: str) -> tuple[str, list]:
    """Re-render the ``*_max_out`` bindings whose signature drifted (gh-767).

    :func:`warn_signature_drift` reports every member whose binding no longer
    matches what jm would emit, and reporting is the right answer for almost
    all of them: the wrapper body is the user's, so re-rendering it is a
    clobber. ``*_max_out`` is the exception, on the same licence
    :func:`_is_reclaimable_glue` takes for the glue docstrings — **there is no
    authoring path**. The bound C function lives in the sacred ``_core.c``;
    the wrapper is pure marshalling jm writes and nobody edits, because there
    is nothing in it to edit.

    That exception is exactly the population gh-761 stranded. Deriving the
    arity from the C prototype fixed what jm *emits*, but a project's existing
    fragments are frozen at whatever jm emitted when they were created, so a
    state-only ``x_max_out(state)`` kept a ``METH_NOARGS`` row while the stub
    moved to ``max_out(n)``. The stub then documents a call the extension
    rejects, which is a runtime ``TypeError`` per surface.

    Both halves move together or neither does: the ``METH_*`` flags on the row
    and the wrapper body that parses (or does not parse) the argument. Returns
    the updated text and the member names repaired.
    """
    from ._object import _extract_c_function_bodies

    ex_sig = _method_signatures(existing)
    ref_sig = _method_signatures(reference)
    names = [
        n
        for n, sig in ref_sig.items()
        if n.endswith(_MAX_OUT_SUFFIX) and n in ex_sig and ex_sig[n] != sig
    ]
    if not names:
        return existing, []

    out = existing
    ref_funcs = _extract_c_function_bodies(reference)
    repaired: list[str] = []
    for name in names:
        out_mask = _code_mask(out)
        ref_mask = _code_mask(reference)
        ex_rows = _array_names(out, out_mask, _METHODS_RE)
        ref_rows = _array_names(reference, ref_mask, _METHODS_RE)
        if name not in ex_rows or name not in ref_rows:
            continue
        # The wrapper is replaced whole — signature included — by a direct
        # substring swap rather than through _restore_c_function_bodies.
        # That function bails when the two signatures differ (gh-267), and
        # here they differ *by design*: going from METH_NOARGS to
        # METH_VARARGS is exactly a change from
        # `(self, PyObject *Py_UNUSED(ignored))` to `(self, PyObject *args)`.
        # Moving the row's flags without the body is the one outcome worse
        # than leaving both alone — the call stops raising TypeError and
        # starts silently ignoring the argument, returning the state-only
        # answer for a length-bearing query.
        ex_funcs = _extract_c_function_bodies(out)
        swapped = True
        for f in _row_fn_names(reference, ref_mask, ref_rows[name]):
            if f in ref_funcs and f in ex_funcs:
                out = out.replace(ex_funcs[f], ref_funcs[f], 1)
            elif f in ref_funcs:
                swapped = False
        if not swapped:
            continue
        out_mask = _code_mask(out)
        ex_rows = _array_names(out, out_mask, _METHODS_RE)
        if name not in ex_rows:
            continue
        s, e = ex_rows[name]
        rs, re_ = ref_rows[name]
        # The whole row, not just the flags field. The doc slot has to move
        # with them or the runtime ends up self-contradictory: the binding
        # accepts `ptr_max_out(4)` while `help()` still shows the old
        # `ptr_max_out()` synopsis. transplant_docs cannot fix that on its
        # own — it reads a changed synopsis as "somebody hand-wrote this" and
        # preserves it. For a `*_max_out` there is nobody to have written it;
        # the text comes from _gluedoc, not from the header's Doxygen.
        out = out[:s] + reference[rs : re_ + 1] + out[e + 1 :]
        repaired.append(name)
    return out, repaired


#: A C string literal's contents, escapes kept whole.
_C_STR_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')

#: The enum tables `_enumc.render_tables` emits, and only those: no other
#: name it derives starts so (gh-2948).
_ENUM_TABLE_PREFIX = "_enum_"


def _table_values(decl: str) -> list:
    """The choices in one ``static const char *const …[] = {…};``.

    Read as *values*, never as text. These fragments are reformatted after
    every apply on a `c_style` project, so a GNU-indented table and jm's own
    render declare the same choices and never match as substrings — the same
    trap `_referenced_file_scope_decls` documents for whole declarations. A
    text comparison here would report drift on every formatted project and
    then rewrite the formatting to "fix" it.
    """
    return _C_STR_RE.findall(decl)


def _array_items(decl: str) -> list:
    """The entries of one ``static const int …[] = {…};``, as names."""
    mask = _code_mask(decl)
    body = decl[mask.index("{") + 1 : mask.rindex("}")]
    return [x.strip() for x in body.split(",") if x.strip()]


@functools.cache
def _enum_blocks() -> "dict[str, tuple[str, ...]]":
    """jm's blocks that hold a count of choices, as token shapes.

    gh-2948. Read off the emitters (`_enumc.decode_c`, `validate_c`,
    `render_tables`), so what is rewritten is only what jm writes. A token
    beginning ``?`` stands for any one token, which the match records.

    - ``read``: a getter's range check, message and indexed return;
    - ``refuse``: a lookup and the refusal naming the choices;
    - ``reverse``: the loop of a reverse lookup, braces left out, since a
      formatter may add them;
    - ``name``: a getter's call of a reverse lookup and the check after it.

    >>> " ".join(_enum_blocks()["read"][:8])
    'if ( _v < 0 | | _v'
    """
    from . import _config as C

    plain = {"E": ["a"]}
    bound = {"E": C.EnumChoices(["a"], ["K"])}

    def shape(code: str, first: str, subs: "dict[str, str]") -> tuple:
        toks = _c_tokens(code)
        return tuple(
            subs.get(t, "?MSG" if t[0] == '"' else t)
            for t in toks[toks.index(first) :]
        )

    find, table = _enumc.symbols("", "E")
    read = shape(
        _enumc.decode_c("P", "E", "A", plain),
        "if",
        {table: "?T", "1": "?N"},
    )
    refuse = _c_tokens(_enumc.validate_c("P", "E", plain))
    # From the lookup's own assignment to the message; what follows it is
    # each face's.
    at = refuse.index(find) - 2
    end = next(i for i, t in enumerate(refuse) if t[0] == '"')
    subs = {find: "?F", table: "?T", "P": "?A", "_arg_P": "?X"}
    refuse_shape = tuple(
        "?MSG" if i == end - at else subs.get(t, t)
        for i, t in enumerate(refuse[at : end + 1])
    )
    tables = _enumc.render_tables(["E"], bound)
    toks = [t for t in _c_tokens(tables) if t not in ("{", "}")]
    # The reverse lookup's loop, not the lookup's above it.
    start = toks.index("for", toks.index(_enumc.reverse_name("", "E")))
    stop = toks.index(";", toks.index("return", start))
    reverse = tuple(
        {table: "?T", _enumc.family(table)[0]: "?V", "1": "?N"}.get(t, t)
        for t in toks[start : stop + 1]
    )
    decoded = shape(
        _enumc.decode_c("P", "E", "A", bound),
        "const",
        {_enumc.reverse_name("", "E"): "?R"},
    )
    name = decoded[: decoded.index("{")]
    return {
        "read": read,
        "refuse": refuse_shape,
        "reverse": reverse,
        "name": name,
    }


def _find_block(
    spans: "list[tuple[str, int, int]]", name: str
) -> "list[dict]":
    """Every occurrence of the :func:`_enum_blocks` shape *name* in
    *spans*: each ``?`` token's ``(token, start, end)``, and ``"at"``, the
    block's own extent."""
    shape = _enum_blocks()[name]
    out: "list[dict]" = []
    for i in range(len(spans) - len(shape) + 1):
        got: dict = {}
        for want, (tok, start, end) in zip(shape, spans[i:]):
            if want.startswith("?"):
                if got.setdefault(want[1:], (tok, start, end))[0] != tok:
                    break
            elif want != tok:
                break
        else:
            got["at"] = (spans[i][1], spans[i + len(shape) - 1][2])
            out.append(got)
    return out


_RANGE_MESSAGE_RE = re.compile(
    r'"[^"]* holds out-of-range \w+ value %ld \(valid: 0\.\.(-?\d+)\)"'
)


def _read_blocks(body: str, table: str) -> "list[dict]":
    """jm's range-checked reads of *table* in *body*: the whole block, its
    bound and its stated range agreeing as jm writes them."""
    out = []
    for hit in _find_block(_c_spans(body), "read"):
        stated = _RANGE_MESSAGE_RE.fullmatch(hit["MSG"][0])
        if (
            hit["T"][0] == table
            and hit["N"][0].isdigit()
            and stated
            and int(stated.group(1)) == int(hit["N"][0]) - 1
        ):
            out.append(hit)
    return out


def _reverse_loops(body: str, table: str) -> "list[dict]":
    """jm's loop over *table*'s choices in its reverse lookup."""
    spans = [s for s in _c_spans(body) if s[0] not in ("{", "}")]
    values = _enumc.family(table)[0]
    return [
        hit
        for hit in _find_block(spans, "reverse")
        if hit["T"][0] == table
        and hit["V"][0] == values
        and hit["N"][0].isdigit()
    ]


def _replace_spans(text: str, edits: "list[tuple[int, int, str]]") -> str:
    """*text* with each ``(start, end, new)`` applied."""
    for start, end, new in sorted(edits, reverse=True):
        text = text[:start] + new + text[end:]
    return text


def _in_message(
    body: str, token: "tuple[str, int, int]", pattern: str, new: str
) -> "tuple[int, int, str]":
    """The edit putting *new* for group 1 of *pattern* in the literal
    *token* of *body*: in place, or, where a formatter split the literal
    through the match, with the literal written whole."""
    text, start, end = token
    m = re.search(pattern, body[start:end])
    if m:
        return (start + m.start(1), start + m.end(1), new)
    m = re.search(pattern, text)
    assert m, (text, pattern)
    return (start, end, text[: m.start(1)] + new + text[m.end(1) :])


def _settle_count(body: str, table: str, reverse: bool, n: int) -> str:
    """*body* with jm's one block over *table* counting *n* choices.

    Nothing changes unless the body holds exactly one: a bound the author
    wrote, or a block that is no longer jm's, is the author's."""
    hits = (_reverse_loops if reverse else _read_blocks)(body, table)
    if len(hits) != 1 or int(hits[0]["N"][0]) == n:
        return body
    hit = hits[0]
    edits = [(hit["N"][1], hit["N"][2], str(n))]
    if not reverse:
        edits.append(
            _in_message(
                body, hit["MSG"], r"\(valid: 0\.\.(-?\d+)\)", str(n - 1)
            )
        )
    return _replace_spans(body, edits)


def _settle_choices(body: str, table: str, choices: str) -> "tuple[str, list]":
    """*body* with every one of jm's refusals after a lookup in *table*
    naming *choices*; the names whose message changed."""
    edits, names = [], []
    for hit in _find_block(_c_spans(body), "refuse"):
        if hit["T"][0] != table or not hit["F"][0].startswith("_enumfind"):
            continue
        m = re.fullmatch(
            r'"invalid (\w+) \'%s\' \(choices: ([^)"]*)\)"', hit["MSG"][0]
        )
        if m and m.group(2) != choices:
            edits.append(
                _in_message(body, hit["MSG"], r"\(choices: ([^)]*)\)", choices)
            )
            names.append(m.group(1))
    return _replace_spans(body, edits), names


def refresh_enum_tables(existing: str, reference: str) -> tuple:
    """Bring each enum's family in a kept fragment to the manifest, whole.

    gh-1273. A sacred fragment's wrapper bodies are the author's and jm never
    re-renders them (gh-767). **A string-enum table is not a wrapper body**:
    it is a verbatim projection of the manifest, jm owns every byte of it, and
    there is nothing in it to author. Leaving it frozen is what made adding a
    third value to an existing ``[[enum]]`` a NULL dereference --
    ``jm apply`` moved the ``.pyi`` to ``Literal["none", "timecode",
    "sigmf"]`` while the table kept two entries.

    gh-2948: and the table is one of several things that say how many choices
    there are, which must move together or a read goes past one of them:

    - the choice strings;
    - the C constants of an ``enumerators`` enum, which stayed short when a
      choice was added (``_c[2]`` read past the array) and stale when one
      was reordered or renamed (C was handed the old constant);
    - the reverse lookup's loop bound;
    - a getter's range check and the range its message states, which kept
      admitting the index of a choice that had been removed -- the table's
      ``NULL`` -- and refusing one that had been added;
    - the choices a refusal names.

    The two arrays are jm's declarations and are replaced by name. The rest
    stands inside function bodies, where only the whole block jm emits for
    that table is touched (:func:`_enum_blocks`), however a formatter has
    laid it out: the author's own bounds and messages are left as written,
    and each table's block takes its own table's count. A count is written
    only into a body holding exactly one such block for the table;
    :func:`enum_blockers` refuses where leaving it would read past the table.

    The standalone face was never affected: ``native/src/<comp>/<comp>_ext.c``
    is re-rendered whole.

    Parameters
    ----------
    existing : str
        The on-disk fragment.
    reference : str
        The fragment jm would render now, from the manifest.

    Returns
    -------
    tuple
        ``(text, changed, rewritten)``. *changed* is one
        ``(table, old_values, new_values)`` per family brought up to date;
        *rewritten* names the enums whose refusal message was rewritten.

    Examples
    --------
    >>> one = 'static const char *const _enum_1_A_k[] = {"x", NULL,};'
    >>> two = one.replace('"x",', '"x", "y",')
    >>> text, changed, _ = refresh_enum_tables(one, two)
    >>> changed
    [('_enum_1_A_k', ['x'], ['x', 'y'])]
    >>> text == two
    True
    """
    ref = _file_scope_decls(reference)
    ex = _file_scope_decls(existing)
    out = existing
    changed: list = []
    rewritten: list = []
    for name, decl in ref.items():
        if not name.startswith(_ENUM_TABLE_PREFIX):
            continue
        cur = ex.get(name)
        if cur is None:
            continue
        old, new = _table_values(cur), _table_values(decl)
        before = out
        if old != new:
            out = out.replace(cur, decl, 1)
        values, reverse = _enumc.family(name)
        if values in ex and values in ref:
            if _array_items(ex[values]) != _array_items(ref[values]):
                out = out.replace(ex[values], ref[values], 1)
        for fn, body in _static_functions(out).items():
            settled = _settle_count(body, name, fn == reverse, len(new))
            if old != new:
                settled, names = _settle_choices(settled, name, ", ".join(new))
                rewritten += names
            if settled != body:
                out = out.replace(body, settled, 1)
        if out != before:
            changed.append((name, old, new))
    return out, changed, rewritten


def _indexes_by_hand(body: str, table: str, reverse: bool) -> bool:
    """Whether *body* subscripts *table*'s family some way jm does not.

    jm's own are the one range-checked read (:func:`_read_blocks`), the one
    loop of its reverse lookup (*reverse*), and the constant at an index its
    lookup answered."""
    code = _code_mask(body)
    values = _enumc.family(table)[0]
    hits = (_reverse_loops if reverse else _read_blocks)(body, table)
    if reverse:
        return len(hits) != 1
    inside = hits[0]["at"] if len(hits) == 1 else (0, 0)
    for m in re.finditer(rf"\b{table}\s*\[", code):
        if not inside[0] <= m.start() < inside[1]:
            return True
    for m in re.finditer(rf"\b{values}\s*\[\s*([^\]]*?)\s*\]", code):
        looked_up = rf"\b{re.escape(m.group(1))}\s*=\s*_enumfind\w*\s*\("
        if not re.search(looked_up, code):
            return True
    return False


def enum_unfollowed(existing: str, reference: str) -> "list[tuple[str, str]]":
    """``(function, table)`` for each read of a table that grew which jm
    could not bring along: not holding its one range check as written.

    gh-2948. Nothing is read past a longer table, so the body is left as it
    is; it may still refuse the choices just added, which `apply` says.

    >>> had = ('static const char *const _enum_k[] = {"x", NULL};\\n'
    ...        'static int\\nf(int i)\\n{\\n    return _enum_k[i][0];\\n}\\n')
    >>> enum_unfollowed(had, had.replace('"x",', '"x", "y",'))
    [('f', '_enum_k')]
    >>> enum_unfollowed(had, had)
    []
    """
    ref = _file_scope_decls(reference)
    ex = _file_scope_decls(existing)
    grown = [
        name
        for name, decl in ref.items()
        if name.startswith(_ENUM_TABLE_PREFIX)
        and name in ex
        and len(_table_values(decl)) > len(_table_values(ex[name]))
    ]
    out = [
        (f"line {line}", name)
        for name in grown
        for line in _outside_functions(existing, name)
    ]
    for fn, body in _static_functions(existing).items():
        code = _code_mask(body)
        for name in grown:
            reverse = fn == _enumc.family(name)[1]
            hits = (_reverse_loops if reverse else _read_blocks)(body, name)
            if len(hits) != 1 and re.search(rf"\b{name}\s*\[", code):
                out.append((fn, name))
    return out


#: How to have jm render a member of a kept fragment again.
ENUM_KEPT_FIX = (
    "jm never rewrites a body in a kept fragment. Delete each function named"
    " above together with its table row (or the whole file, if nothing in it"
    " is yours), then run `jm apply`, which renders them again, until"
    " `jm status --check` passes (a published enum attribute can take a"
    " second `apply`). A body that is right as it is: name the fragment in"
    " `[project] status_allow`, and jm leaves the whole file alone."
)


def _lookups(body: str) -> "dict[str, set]":
    """``{value: tables}`` for each of jm's choice lookups in *body*.

    >>> from just_makeit import _enumc
    >>> _lookups(_enumc.validate_c("kind", "e", {"e": ["a"]}))
    {'kind': {'_enum_e'}}
    """
    out: "dict[str, set]" = {}
    for hit in _find_block(_c_spans(body), "refuse"):
        if hit["F"][0].startswith("_enumfind"):
            out.setdefault(hit["A"][0], set()).add(hit["T"][0])
    return out


def _decoded(body: str, tables: "set[str]") -> "set[str]":
    """The *tables* jm's own block in *body* turns an int back into a name
    through: a range-checked read, or a reverse lookup's call."""
    out = {t for t in tables if _read_blocks(body, t)}
    reverses = {_enumc.family(t)[1]: t for t in tables}
    for hit in _find_block(_c_spans(body), "name"):
        if hit["R"][0] in reverses:
            out.add(reverses[hit["R"][0]])
    return out


def _moved(body: str, rendered: str, tables: "set[str]") -> "tuple":
    """``(table, instead)`` where jm's blocks in *body* use a *table* the
    same function's *rendered* form does not, *instead* naming jm's one or
    ``None`` when it has none there; ``(None, None)`` when they agree.

    Only jm's own blocks are compared (gh-2948): a table the author reads
    or checks by hand beside them is theirs, and a body holding no block is
    one written before the member had an enum.
    """
    had, now = _decoded(body, tables), _decoded(rendered, tables)
    if had and now - had:
        return min(had - now or had), min(now - had)
    if had and not now:
        return min(had), None
    asked, given = _lookups(body), _lookups(rendered)
    code = _code_mask(rendered)
    for value, used in sorted(asked.items()):
        want = given.get(value, set())
        if want - used:
            return min(used - want or used), min(want - used)
        # jm looks nothing up here any more, or not this parameter of its.
        if not want and (
            not given or re.search(rf"\b{re.escape(value)}\b", code)
        ):
            return min(used), None
    return None, None


def enum_blockers(existing: str, reference: str) -> "list[str]":
    """Why a kept fragment's enum bodies cannot follow the manifest.

    gh-2948. :func:`refresh_enum_tables` updates what is jm's. Three edits
    change what a *body* has to say, which jm does not rewrite, and updating
    the declarations alone would compile and mean something else:

    - jm's own block in a function jm renders by that name uses a table
      the render no longer gives it, or looks a value up in another one: its
      member was given another enum or none (a renamed enum included),
      whether or not the file already holds the new one's table. A body with
      no such block, one kept from before the member had an enum (gh-2344),
      is left as it is, and so is what the author reads beside jm's blocks;
    - the enum gained or lost ``enumerators``: the body converts a choice to
      its position where it must give C the constant, or the reverse;
    - the enum lost choices and its table is subscripted some way jm cannot
      bound: by hand in a body, or outside any function jm reads.

    Parameters
    ----------
    existing : str
        The on-disk fragment, its names already current (`_enumc.migrate`).
    reference : str
        The fragment jm would render now.

    Returns
    -------
    list of str
        One sentence per function, or line.

    Examples
    --------
    >>> had = ('static const char *const _enum_k[] = {"x", NULL};\\n'
    ...        'static int\\nf(int i)\\n{\\n    return _enum_k[i][0];\\n}\\n')
    >>> want = had.replace('"x", NULL', 'NULL')
    >>> enum_blockers(had, want)[0].split(" -- ")[0]
    '`f` subscripts `_enum_k`'
    >>> enum_blockers(had, had)
    []
    """
    ref = _file_scope_decls(reference)
    ex = _file_scope_decls(existing)
    ref_fns = _static_functions(reference)
    declared = _enumc.jm_tables(ex, ref)
    shrunk = {
        name
        for name, decl in ref.items()
        if name.startswith(_ENUM_TABLE_PREFIX)
        and name in ex
        and len(_table_values(decl)) < len(_table_values(ex[name]))
    }
    out: "list[str]" = [
        f"line {line} subscripts `{table}` outside any function jm reads --"
        " the [[enum]] lost choices"
        for table in sorted(shrunk)
        for line in _outside_functions(existing, table)
    ]
    for fn, body in _static_functions(existing).items():
        code = _code_mask(body)
        used = _enumc.tables_used(code, declared)
        if fn.startswith("_enum"):
            # jm's own helpers: only a reverse lookup an author has edited
            # can be left reading past a shorter table.
            for table in sorted(used & shrunk):
                if fn == _enumc.family(table)[1] and _indexes_by_hand(
                    body, table, True
                ):
                    out.append(
                        f"`{fn}` subscripts `{table}` -- the [[enum]] lost"
                        " choices, and jm's loop is not in it as written"
                    )
            continue
        converted: "set[str]" = set()
        if fn in ref_fns:
            gone, instead = _moved(body, ref_fns[fn], declared)
            if gone:
                said = (
                    f"the manifest now gives it `{instead}`"
                    if instead
                    else "the manifest no longer gives it that enum"
                )
                out.append(f"`{fn}` reads `{gone}` -- {said}")
                continue
            converted = _decoded(body, declared).union(
                *_lookups(body).values()
            )
        for table in sorted(used):
            if table not in ref or table not in ex:
                continue
            values = _enumc.family(table)[0]
            if table in converted and (values in ex) != (values in ref):
                how = "gained" if values in ref else "lost"
                out.append(
                    f"`{fn}` converts `{table}` -- its [[enum]] {how}"
                    " `enumerators`, which changes what C is handed"
                )
            elif table in shrunk and _indexes_by_hand(body, table, False):
                out.append(
                    f"`{fn}` subscripts `{table}` -- the [[enum]] lost"
                    " choices, and jm's range check is not its only read"
                )
    return out


_KWLIST_RE = re.compile(
    r"static\s+char\s*\*\s*kwlist\s*\[\s*\]\s*=\s*\{([^}]*)\}"
)


def _init_body(text: str) -> str | None:
    """The constructor wrapper's body, or ``None``.

    The wrapper prefix is read off the file rather than rebuilt from the
    manifest: it is ``<Component>Obj`` for some objects and ``<Component>``
    for others, and a fragment naming its type something else entirely (a
    view, a hand-written shape) still has exactly one ``_init``.
    """
    from ._object import _extract_c_function_bodies

    bodies = _extract_c_function_bodies(text)
    return next((b for n, b in bodies.items() if n.endswith("_init")), None)


# In a PyArg format a character is not one-to-one with a parameter: jm emits
# `O&` for a path (the converter form) and `y#` for bytes — two characters,
# one parameter each. `|` and `$` are partition markers, not parameters.
# Counting characters would put the `|` boundary in the wrong place for any
# constructor taking a path or a bytes param, and where the `|` falls is the
# entire question here.
_FMT_NON_PARAM = "&#|$"


def _fmt_param_count(fmt: str) -> int:
    """How many parameters a PyArg format segment describes."""
    return sum(1 for ch in fmt if ch not in _FMT_NON_PARAM)


def _init_kwarg_optionality(text: str) -> tuple | None:
    """``(required names, optional names)`` split at the constructor's ``|``.

    ``None`` when the fragment has no constructor, no kwlist or no format
    string to read — the same "nothing to compare" answer `_init_kwargs`
    gives, so a caller can treat both the same way.

    This is the axis `_init_kwargs` cannot see. It returns names in order and
    nothing else, so a parameter that *gains a default* without moving
    produces identical names in identical order and a moved ``|`` — no drift
    by that comparison, while the stub gains a ``= …`` the binding does not
    honour (gh-823).
    """
    names = _init_kwargs(text)
    body = _init_body(text)
    if not names or body is None:
        return None
    m = _PYARG_FMT_RE.search(_code_mask(body))
    if not m:
        return None
    fmt = body[m.start(1) : m.end(1)]
    if "|" not in fmt:
        return (names, ())
    head, _, _tail = fmt.partition("|")
    k = _fmt_param_count(head)
    return (names[:k], names[k:])


def _init_kwarg_defaults(text: str) -> "dict[str, str] | None":
    """``{name: C default-literal}`` for the constructor's OPTIONAL kwargs.

    ``None`` when there is nothing to compare — the same cases
    :func:`_init_kwarg_optionality` bails out on, since this reuses it to
    know which names are optional.

    gh-1256. `_init_kwarg_optionality` sees WHICH names are optional and in
    what order; it does not see the *value* a retuned default seeds the
    local with. A manifest default changed without moving a name or the
    ``|`` boundary reads as "no drift" on every existing axis, while
    ``double cn0 = 50.0;`` stays whatever the original scaffold (or an
    earlier apply) wrote — so the `.pyi` advertised the new default and the
    binding kept honouring the old one, silently.
    """
    opt = _init_kwarg_optionality(text)
    if opt is None:
        return None
    _, optional_names = opt
    body = _init_body(text)
    if body is None:  # pragma: no cover - _init_kwarg_optionality already
        return None  # called _init_body(text) and only returns non-None
        # when THAT call found one; same deterministic function, same text.
    mask = _code_mask(body)
    out: dict[str, str] = {}
    for name in optional_names:
        m = re.search(
            r"^[ \t]*[A-Za-z_][\w \t\*]*\b"
            + re.escape(name)
            + r"\s*=\s*([^;]+);",
            mask,
            re.MULTILINE,
        )
        if m is None:
            continue
        out[name] = body[m.start(1) : m.end(1)].strip()
    return out


def _init_kwargs(text: str) -> tuple[str, ...]:
    """The constructor's keyword names, in ``PyArg_ParseTupleAndKeywords``
    order. Empty when the fragment has no ``*_init`` or no kwlist.
    """
    body = _init_body(text)
    if not body:
        return ()
    m = _KWLIST_RE.search(_code_mask(body))
    if not m:
        return ()
    lit = body[m.start(1) : m.end(1)]
    return tuple(n for n in re.findall(r'"([^"]*)"', lit))


def _record_shapes(text: str) -> "dict[str, tuple]":
    """``{sid: (field_names, n_in_sequence)}`` for each record in *text*.

    Both halves, because they are separately wrong in the same fragment:
    gh-1267's doc transplant already refreshes the descriptor's ``doc``
    field, so a stale record announces itself as ``"DevRec(a, b)"`` while
    ``n_in_sequence`` still says ``1``. Reading only the arity would miss a
    field RENAMED without a count change; reading only the names would miss
    an arity jm never rewrote.

    Field names come off the first string literal of each row, so the
    ``{NULL, NULL}`` terminator drops out by having none rather than by being
    filtered on its spelling.
    """
    mask = _code_mask(text)
    out: dict[str, tuple] = {}
    names: dict[str, list] = {}
    for m in _SS_FIELDS_RE.finditer(mask):
        open_at = mask.index("{", m.end() - 1)
        end = _match_brace(mask, open_at)
        if end < 0:
            continue
        rows = []
        for s, e in _entry_spans(mask, open_at + 1, end):
            lit = _C_STR_RE.search(text[s : e + 1])
            if lit:
                rows.append(lit.group(1))
        names[m.group(1)] = rows
    for m in _SS_DESC_RE.finditer(mask):
        sid = m.group(1)
        open_at = mask.index("{", m.end() - 1)
        end = _match_brace(mask, open_at)
        if end < 0:
            continue
        # `_field_spans` takes the entry's `{` and `}` indices, not the
        # text between them -- passing `open_at + 1` shifted every field by
        # one and left the closing brace inside the last, so the arity read
        # back as "1\n}".
        parts = [
            text[s:e].strip() for s, e in _field_spans(mask, open_at, end)
        ]
        arity = parts[-1] if parts else ""
        out[sid] = (names.get(sid, []), arity)
    return out


def record_drift(existing: str, reference: str) -> str:
    """``""`` when every record's shape matches, else why not.

    gh-1290. A ``single`` method returns a named ``PyStructSequence``, and
    three things move together when its ``result_fields`` change: the
    ``PyStructSequence_Field`` row, the descriptor's ``n_in_sequence``, and
    the ``PyStructSequence_SET_ITEM`` calls that fill the sequence.

    Split from :func:`warn_record_drift` for the reason
    :func:`init_kwargs_drift` is split from its own warner: one comparison,
    two presentations — stderr during a refresh, and a `jm status` report
    section. Two copies would drift in the usual way.

    *detail* is ``""`` exactly when the shapes agree, so it doubles as the
    "is there drift" predicate.
    """
    ex, ref = _record_shapes(existing), _record_shapes(reference)
    bits = []
    for sid, (ref_names, ref_arity) in sorted(ref.items()):
        cur = ex.get(sid)
        if cur is None:
            continue
        cur_names, cur_arity = cur
        if cur_names == ref_names and cur_arity == ref_arity:
            continue
        bit = (
            f"{sid} builds {len(cur_names)} field(s) "
            f"[{', '.join(cur_names) or '-'}], manifest declares "
            f"{len(ref_names)} [{', '.join(ref_names) or '-'}]"
        )
        if cur_arity != ref_arity:
            bit += f", n_in_sequence {cur_arity} should be {ref_arity}"
        bits.append(bit)
    return "; ".join(bits)


#: Why a record's shape is reported and never repaired. Named once, because
#: both presentations say it and a second wording would be a second opinion.
_RECORD_REMEDY = (
    "The field table, the descriptor arity and the "
    "`PyStructSequence_SET_ITEM` calls are regenerated with the wrapper "
    "body, so jm will not move them on their own -- a table grown without "
    "the body leaves a slot nothing sets, which reads back as NULL. Delete "
    "the record's wrapper and its row and re-run `just-makeit apply` to "
    "regenerate that member alone, or keep the binding in an _extra.c."
)


def warn_record_drift(rel, existing: str, reference: str) -> str:
    """Warn when a record's field table no longer matches the manifest.

    Reported rather than repaired, and the asymmetry with gh-1273's enum
    table is the point: jm owns every byte of an enum table and nothing else
    has to move with it, so that one is rewritten. A record's third moving
    part is in the wrapper body, which is the author's under gh-767 — and
    writing the table without the body would be strictly worse than leaving
    both, since the sequence would grow a slot nothing ever sets and an unset
    ``PyStructSequence`` slot is a NULL the caller reads as a tuple item.
    Today's failure is an ``AttributeError`` on a field the stub promises:
    wrong, but honest.

    Gating on gh-823's test — the ``.pyi`` documents a field the extension
    does not have — and `jm status` asks the same question itself, from
    :func:`record_drift`, so the mark is a statement about the gate rather
    than a decoration on it.
    """
    detail = record_drift(existing, reference)
    if detail:
        _report.warn(
            f"{rel}: record {detail}. {_RECORD_REMEDY}",
            gates=_report.gates_on("RECORDS"),
        )
    return detail


def warn_init_kwargs_drift(rel, existing: str, reference: str):
    """Warn when a refresh would change the constructor's keyword arguments.

    doppler#616 named this class, and it is invisible to every member-level
    audit: regeneration can rewrite ``kwlist[]`` while losing no member at
    all, so ``Obj(bank=…)`` becomes a ``TypeError`` and ``Obj(a, b)`` binds
    its positionals to different parameters — silently, since both spellings
    still compile.

    Reported rather than repaired, and the asymmetry with
    :func:`refresh_glue_bindings` is deliberate. ``<Obj>_init`` is in
    ``_restore_c_function_bodies``'s always-regenerate set so that a newly
    declared state field or output buffer is never silently dropped from the
    constructor. Preserving the old ``kwlist`` under a freshly rendered body
    would leave the name array and the ``&var`` argument list out of step —
    ``PyArg_ParseTupleAndKeywords`` would then bind each keyword to the
    *neighbouring* variable. That is worse than either honest outcome: it
    compiles, it runs, and it puts the caller's values in the wrong fields.

    So jm says exactly what changed and leaves the decision with the author.
    Returns ``(added, removed, reordered)`` for tests; emits nothing when the
    two agree.
    """
    added, removed, reordered, detail = init_kwargs_drift(existing, reference)
    if not detail:
        return ((), (), False)
    _report.warn(
        f"{rel}: refreshing this fragment would change the"
        f" constructor's keyword arguments [{detail}]."
        " The kwlist is regenerated with the body it belongs to, so jm will"
        " not preserve it on its own — a kwlist kept under a fresh body binds"
        " each keyword to the wrong variable. Reconcile the manifest with the"
        " binding, or keep the hand-written constructor in an _extra.c.",
        # Gating: gh-823 made this condition reach `drift_count`, so
        # `jm status --check` fails on it. This is the warning that printed
        # correctly for months inside a block of advisory ones.
        gates=_report.gates_on("KWARGS"),
    )
    return (added, removed, reordered)


def init_kwargs_drift(existing: str, reference: str):
    """``(added, removed, reordered, detail)`` for the constructor's keyword
    arguments, comparing a fragment on disk against a fresh render.

    Split out of :func:`warn_init_kwargs_drift` so the comparison has one
    implementation and two presentations: that function prints to stderr
    during a refresh, and ``jm status`` renders it into a report section
    (gh-612). Two copies of this would drift in the usual way — one taught
    about a new kwlist spelling, the other quietly still wrong.

    *detail* is the human-readable summary and is ``""`` exactly when the two
    agree, so it doubles as the "is there drift" predicate.
    """
    # Only a side with no constructor has nothing to compare. One that
    # takes no keywords is the empty list, and losing the last one is drift
    # too (gh-2918: `jm remove state` of an object's last field).
    if not _init_body(existing) or not _init_body(reference):
        return ((), (), False, "")
    ex = _init_kwargs(existing)
    ref = _init_kwargs(reference)

    added = tuple(n for n in ref if n not in ex)
    removed = tuple(n for n in ex if n not in ref)
    reordered = ex != ref and not added and not removed
    detail = []
    if removed:
        detail.append("no longer accepted: " + ", ".join(removed))
    if added:
        detail.append("newly accepted: " + ", ".join(added))
    if reordered:
        detail.append(
            "same names, new positional order: "
            f"{'/'.join(ex)} -> {'/'.join(ref)}"
        )

    # gh-823: the third axis, and the one that is silent on its own. The
    # names above answer "which keywords" and "in what order"; neither sees
    # the PyArg `|`. A parameter that gains a default in the manifest without
    # moving produces identical names in identical order and a moved `|` — so
    # the comparison returned "no drift" while the regenerated .pyi grew a
    # `= …` the fragment's binding does not honour, and the published
    # constructor raised when called as documented.
    #
    # Compared by NAME rather than by position: on this class the reordering
    # IS the drift, so a positional comparison names the wrong parameter —
    # doppler's reported the one that still worked and stayed silent about
    # the one that did not.
    ex_opt, ref_opt = (
        _init_kwarg_optionality(existing),
        _init_kwarg_optionality(reference),
    )
    if ex_opt is not None and ref_opt is not None:
        became_optional = tuple(
            n for n in ref_opt[1] if n in ex_opt[0] and n in ref
        )
        became_required = tuple(
            n for n in ref_opt[0] if n in ex_opt[1] and n in ref
        )
        if became_optional:
            detail.append(
                "now omittable, still required here: "
                + ", ".join(became_optional)
            )
        if became_required:
            detail.append(
                "now required, still omittable here: "
                + ", ".join(became_required)
            )

    # gh-1256: a name that stays optional in both, at the same position, can
    # still have had its DEFAULT retuned in the manifest — invisible to
    # `ex_opt`/`ref_opt` above, which only ever compare name sets and the
    # `|` boundary. Scoped to names present (and still optional) on both
    # sides: `added`/`removed` above already cover a name entering or
    # leaving, and comparing a name this axis cannot read on one side would
    # be a false positive, not a missed one.
    ex_dflt, ref_dflt = (
        _init_kwarg_defaults(existing),
        _init_kwarg_defaults(reference),
    )
    if ex_dflt is not None and ref_dflt is not None:
        changed_defaults = []
        for n in ref:
            if n not in ex_dflt or n not in ref_dflt:
                continue
            ev, rv = ex_dflt[n], ref_dflt[n]
            if ev == rv:
                continue
            try:
                if float(ev) == float(rv):
                    continue
            except ValueError:
                pass  # not both numeric literals -- fall through and report
            changed_defaults.append(f"{n} ({ev} -> {rv})")
        if changed_defaults:
            detail.append(
                "default value changed: " + ", ".join(changed_defaults)
            )
    return (added, removed, reordered, "; ".join(detail))


# ── the constructor's diagnostics (gh-2555) ─────────────────────────────────

#: One C token, a string literal WHOLE. `_C_TOKEN_RE` reads a masked text,
#: where every literal is two quotes; here the literals are the point -- a
#: diagnostic's message, and outside one the kwlist's names, which must not
#: compare equal when they differ. Comments match so they can be dropped.
_C_TOKEN_STR_RE = re.compile(
    r"/\*.*?\*/|//[^\n]*"
    r'|"(?:\\.|[^"\\\n])*"'
    r"|'(?:\\.|[^'\\\n])*'"
    r"|[A-Za-z_]\w*|\d[\w.]*|\S",
    re.S,
)


def _c_tokens(text: str) -> "list[str]":
    """*text* as C tokens: comments dropped, adjacent literals joined.

    A formatter may re-wrap a long literal into two, and `_c_string_literal`
    wraps jm's own, so the same message is one literal on one side and two
    on the other; C concatenates them, and so does this.

    >>> _c_tokens('f( "a" /* x */ "b" , 1);')
    ['f', '(', '"ab"', ',', '1', ')', ';']
    """
    return [tok for tok, _, _ in _c_spans(text)]


def _c_spans(text: str) -> "list[tuple[str, int, int]]":
    """:func:`_c_tokens` with where each token stands in *text*; a joined
    literal runs from its first part's start to its last part's end.

    >>> _c_spans('"a" "b";')
    [('"ab"', 0, 7), (';', 7, 8)]
    """
    out: "list[tuple[str, int, int]]" = []
    for m in _C_TOKEN_STR_RE.finditer(text):
        tok = m.group(0)
        if tok.startswith(("/*", "//")):
            continue
        if tok[0] == '"' and out and out[-1][0][0] == '"':
            had, start, _ = out[-1]
            out[-1] = (had[:-1] + tok[1:], start, m.end())
            continue
        out.append((tok, m.start(), m.end()))
    return out


def _closing(toks: "list[str]", at: int) -> int:
    """Index of the token closing the ``(`` or ``{`` at *at*, or -1."""
    open_, close = toks[at], {"(": ")", "{": "}"}[toks[at]]
    depth = 0
    for i in range(at, len(toks)):
        if toks[i] == open_:
            depth += 1
        elif toks[i] == close:
            depth -= 1
            if depth == 0:
                return i
    return -1


def _diagnostic_shapes() -> "tuple[list[str], list[str]]":
    """The token heads of jm's two constructor diagnostics.

    Read off the emitters themselves (`make_errors_ctx`,
    `make_warnings_ctx`), so the shape this module recognises is the shape
    jm renders: ``if (!self->handle) {`` opens the create-failure block,
    and ``{ if (PyErr_WarnEx`` follows each warning's condition.
    """
    from ._context._diagnostics import make_errors_ctx, make_warnings_ctx

    fail = _c_tokens(make_errors_ctx("x", csym="x")["create_fail_block"])
    warn = _c_tokens(
        make_warnings_ctx(
            "x", "X", [{"condition": "c", "category": "W", "message": "m"}]
        )["init_warn_block"]
    )
    return (
        fail[: fail.index("{") + 1],
        warn[warn.index("{") : warn.index("PyErr_WarnEx") + 1],
    )


class _InitParts(NamedTuple):
    """A constructor split into jm's diagnostics and everything else."""

    #: Every other token, in order.
    rest: tuple
    #: The create-failure statement(s), each a token tuple.
    fail: tuple
    #: The post-construction warning statements, in order.
    warns: tuple
    #: Whether the ``_why`` local is declared and passed (gh-2552).
    why: tuple
    #: Whether a create() call runs with the GIL released, in jm's own
    #: spelling (``"jm"``), another (``"own"``), or not (``""``) (gh-3204).
    nogil: str
    #: What of ``create_errno`` and the kept path is here (gh-3208).
    errno: tuple


def _without_errno(toks: "list[str]") -> "tuple[list[str], tuple]":
    """*toks* without what `_methods.errno_create_ctx` adds (gh-3208).

    Asked before `_unreleased`, since a released call saves ``errno`` inside
    its block. The statements are taken for jm's only beside jm's own local.

    Returns the tokens and what was found: ``"errno"``, and the path param
    the object keeps.

    Examples
    --------
    >>> from just_makeit._context._methods import errno_create_ctx
    >>> ctx = dict.fromkeys(("init_parse_block", "array_args_parse_block",
    ...     "capsule_owner_fields", "capsule_owner_free"), "")
    >>> ctx["create_line"] = "    self->handle = w_create(p);\\n"
    >>> plain = _c_tokens(ctx["create_line"])
    >>> out = errno_create_ctx(
    ...     ctx, {"error_errno": True, "error_filename": "path"}, {}, [])
    >>> toks = _c_tokens(out["init_parse_block"] + out["create_line"])
    >>> _without_errno(toks) == (plain, ("filename path", "errno"))
    True
    >>> _without_errno(_c_tokens("errno = 0;"))
    (['errno', '=', '0', ';'], ())
    """
    from ._context._diagnostics import ERRNO_LOCAL, FILENAME_FIELD

    found: "list[str]" = []
    keep = _c_tokens(f"Py_XSETREF(self->{FILENAME_FIELD},")
    clear = _c_tokens(f"if (!self->{FILENAME_FIELD}) PyErr_Clear();")
    for i in range(len(toks)):
        if toks[i : i + len(keep)] != keep:
            continue
        end = _closing(toks, i + 1) + 2  # past the `;`
        if end > 1 and toks[end : end + len(clear)] == clear:
            at = toks.index("PyBytes_AS_STRING", i)
            found.append(f"filename {toks[at + 2]}")
            toks = toks[:i] + toks[end + len(clear) :]
        break
    decl = _c_tokens(f"int {ERRNO_LOCAL} = 0;")
    if not any(toks[i : i + len(decl)] == decl for i in range(len(toks))):
        return toks, tuple(found)
    found.append("errno")
    for stmt in (
        decl,
        _c_tokens("errno = 0;"),
        _c_tokens(f"{ERRNO_LOCAL} = errno;"),
    ):
        out: "list[str]" = []
        i = 0
        while i < len(toks):
            if toks[i : i + len(stmt)] == stmt:
                i += len(stmt)
                continue
            out.append(toks[i])
            i += 1
        toks = out
    return toks, tuple(found)


def _unreleased(toks: "list[str]") -> "tuple[list[str], bool]":
    """*toks* with each of jm's released create() calls spelled unreleased.

    gh-3204. The inverse of `_methods.release_create_ctx`, so a constructor
    with and without ``create_nogil`` compare equal in everything else. A
    block holding any other statement is the author's and is left alone.

    Returns the tokens and whether a block was found.

    Examples
    --------
    >>> from just_makeit._context._methods import release_create_ctx
    >>> plain = "    self->handle = a_create((const int *)PyArray_DATA(x), 1);"
    >>> ctx = release_create_ctx({"csym": "a", "create_fail_block": "",
    ...     "array_args_parse_block": "", "create_line": plain}, True)
    >>> toks = _c_tokens(ctx["create_line"] + ctx["create_fail_block"])
    >>> _unreleased(toks) == (_c_tokens(plain), True)
    True
    >>> mine = _c_tokens(ctx["create_line"].replace("{", "{ log();", 1))
    >>> _unreleased(mine) == (mine, False)
    True
    """
    from ._context._methods import CREATE_ERROR_C, NEW_STATE

    begin = ["Py_BEGIN_ALLOW_THREADS", NEW_STATE, "="]
    store = _c_tokens(f"self->handle = {NEW_STATE};") + ["}"]
    target = _c_tokens("self->handle =")
    found = False
    at = 0
    while at < len(toks):
        if toks[at : at + 3] != begin:
            at += 1
            continue
        here, at = at, at + 1
        head = here - 1
        while head >= 0 and toks[head] not in ("{", "}"):
            head -= 1
        try:
            end = toks.index("Py_END_ALLOW_THREADS", here)
        except ValueError:
            continue
        tail = end + 1 + len(store)
        if head < 0 or toks[head] != "{" or toks[end + 1 : tail] != store:
            continue
        lifted: "dict[str, list[str]]" = {}
        decl: "list[str]" = []
        ours = True
        for t in toks[head + 1 : here]:
            if t != ";":
                decl.append(t)
                continue
            if "=" in decl:
                eq = decl.index("=")
                name = decl[eq - 1]
                ours = ours and name.startswith("_ng")
                lifted[name] = decl[eq + 1 :]
            else:
                ours = ours and decl[-1:] == [NEW_STATE]
            decl = []
        if not ours or decl:
            continue
        call = [u for t in toks[here + 3 : end] for u in lifted.get(t, [t])]
        toks = toks[:head] + target + call + toks[tail:]
        at = head
        found = True
    if found:
        check = _c_tokens(CREATE_ERROR_C)
        k = len(check)
        for i in range(len(toks) - k, -1, -1):
            if toks[i : i + k] == check:
                toks = toks[:i] + toks[i + k :]
                break
    return toks, found


def _init_parts(body: str) -> _InitParts:
    """*body*, a ``tp_init``, with its manifest diagnostics taken out.

    A create() call jm released the GIL around (``create_nogil``, gh-3204) is
    read as the plain call (`_unreleased`), and *nogil* says it was released.
    What ``create_errno`` and a kept path add is taken out too, and *errno*
    says what there was (`_without_errno`, gh-3208).
    Three things in a constructor are rendered from the diagnostic keys
    alone: the create-failure block (``create_error``,
    ``create_error_message``, gh-482), the post-construction warnings
    (``[[<obj>.warnings]]``, gh-481), and the ``_why`` local a
    ``create_why`` constructor fills (gh-2552) -- its declaration and the
    argument passing its address. Each is recognised by the shape its
    emitter gives it, in tokens, so a formatter's layout does not hide it.

    Examples
    --------
    >>> p = _init_parts(
    ...     "static int\\nA_init(AObject *self)\\n{\\n"
    ...     "    const char *_why = NULL;\\n"
    ...     "    self->handle = a_create(1, &_why);\\n"
    ...     "    if (!self->handle) {\\n"
    ...     '        PyErr_SetString(PyExc_ValueError, "no");\\n'
    ...     "        return -1;\\n    }\\n"
    ...     "    if (self->handle->hot) {\\n"
    ...     "        if (PyErr_WarnEx(PyExc_UserWarning, \\"hot\\", 1) < 0)\\n"
    ...     "            return -1;\\n    }\\n"
    ...     "    return 0;\\n}\\n"
    ... )
    >>> " ".join(p.rest[-15:])
    '{ self - > handle = a_create ( 1 ) ; return 0 ; }'
    >>> len(p.fail), len(p.warns), p.why
    (1, 1, ('decl', 'arg'))
    """
    from ._context._diagnostics import WHY_C_ARG, WHY_DECL

    fail_head, warn_head = _diagnostic_shapes()
    why_decl, why_arg = _c_tokens(WHY_DECL), _c_tokens(WHY_C_ARG)
    toks, errno = _without_errno(_c_tokens(body))
    toks, released = _unreleased(toks)
    nogil = (
        "jm"
        if released
        else "own"
        if {"Py_BEGIN_ALLOW_THREADS", "PyEval_SaveThread"} & set(toks)
        else ""
    )
    rest: list[str] = []
    fail: list[tuple] = []
    warns: list[tuple] = []
    why: list[str] = []
    i = 0
    while i < len(toks):
        if toks[i : i + len(fail_head)] == fail_head:
            end = _closing(toks, i + len(fail_head) - 1)
            if end > 0:
                fail.append(tuple(toks[i : end + 1]))
                i = end + 1
                continue
        if toks[i] == "if" and toks[i + 1 : i + 2] == ["("]:
            cond = _closing(toks, i + 1)
            if (
                cond > 0
                and toks[cond + 1 : cond + 1 + len(warn_head)] == warn_head
            ):
                end = _closing(toks, cond + 1)
                if end > 0:
                    warns.append(tuple(toks[i : end + 1]))
                    i = end + 1
                    continue
        if toks[i : i + len(why_decl)] == why_decl:
            why.append("decl")
            i += len(why_decl)
            continue
        if toks[i : i + len(why_arg)] == why_arg:
            # The argument is appended LAST (`WHY_C_PARAM`), so the comma
            # before it is its own: `f(a, &_why)` is `f(a)` without it.
            if rest and rest[-1] == ",":
                rest.pop()
            why.append("arg")
            i += len(why_arg)
            continue
        rest.append(toks[i])
        i += 1
    return _InitParts(
        tuple(rest), tuple(fail), tuple(warns), tuple(why), nogil, errno
    )


def _raised(stmts: tuple) -> str:
    """What *stmts* raise or warn: each exception class and its literal.

    Only the literal passed beside a ``PyExc_*`` is the message; any other
    string in the block -- an author's own call -- is not what it raises.

    >>> _raised(((
    ...     "if", "(", "!", "self", "->", "handle", ")", "{",
    ...     "log", "(", '"mine"', ")", ";",
    ...     "PyErr_SetString", "(", "PyExc_ValueError", ",", '"no"', ")",
    ...     ";", "return", "-", "1", ";", "}"),))
    'ValueError "no"'
    >>> _raised(())
    'nothing'
    """
    seen: list[str] = []
    for s in stmts:
        for i, t in enumerate(s):
            if not t.startswith("PyExc_"):
                continue
            seen.append(t[len("PyExc_") :])
            lit = s[i + 2] if i + 2 < len(s) else ""
            if s[i + 1 : i + 2] == (",",) and lit[:1] == '"':
                seen.append(lit)
    return " ".join(dict.fromkeys(seen)) or "nothing"


def _c_join(toks: "tuple[str, ...]") -> str:
    """C tokens spelled back as source: a space only between two words.

    Examples
    --------
    >>> _c_join(("self", "-", ">", "handle", "-", ">", "hot"))
    'self->handle->hot'
    >>> _c_join(("a", "&", "&", "!", "b"))
    'a&&!b'
    >>> _c_join(("unsigned", "x", ">", "1"))
    'unsigned x>1'
    """
    out = ""
    for t in toks:
        if (
            out
            and (out[-1].isalnum() or out[-1] == "_")
            and (t[0].isalnum() or t[0] == "_")
        ):
            out += " "
        out += t
    return out


def _warned(stmts: tuple) -> str:
    """What warning statements *stmts* raise, and under which condition.

    `_raised` plus the ``if`` head each statement sits under (gh-2848): a
    condition is the one thing a manifest change to a warning can alter
    while the class and message read the same on both sides of a report.

    Examples
    --------
    >>> from just_makeit._context._diagnostics import make_warnings_ctx
    >>> blk = make_warnings_ctx("a", "A", [{
    ...     "condition": "hot", "category": "UserWarning",
    ...     "message": "hot", "stacklevel": 2}])["init_warn_block"]
    >>> _warned((tuple(_c_tokens(blk)),))
    'UserWarning "hot" under self->handle->hot'
    >>> _warned(())
    'nothing'
    """
    seen = []
    for s in stmts:
        cond = _closing(list(s), 1)
        under = _c_join(s[2:cond]) if cond > 0 else "?"
        seen.append(f"{_raised((s,))} under {under}")
    return "; ".join(dict.fromkeys(seen)) or "nothing"


def _with_literal(toks: "list[str]", lit: str) -> tuple:
    """*toks* with the placeholder literal ``"m"`` replaced by *lit*."""
    return tuple(lit if t == '"m"' else t for t in toks)


def _without_pending_check(fails: tuple) -> tuple:
    """Create-failure blocks *fails* without `pending_error_c`'s check.

    Examples
    --------
    >>> from just_makeit._context._diagnostics import (
    ...     make_errors_ctx, pending_error_c)
    >>> new = make_errors_ctx("a", csym="a")["create_fail_block"]
    >>> old = new.replace(pending_error_c("return -1;"), "")
    >>> new, old = tuple(_c_tokens(new)), tuple(_c_tokens(old))
    >>> new != old, _without_pending_check((new, old)) == (old, old)
    (True, True)
    """
    from ._context._diagnostics import pending_error_c

    check = tuple(_c_tokens(pending_error_c("return -1;")))
    k = len(check)
    out = []
    for stmt in fails:
        at = next(
            (i for i in range(len(stmt)) if stmt[i : i + k] == check), None
        )
        out.append(stmt if at is None else stmt[:at] + stmt[at + k :])
    return tuple(out)


def _is_rendered_fail(stmt: tuple) -> bool:
    """Whether create-failure block *stmt* is one jm renders (gh-2555).

    The declaration is read back off the block -- its exception class, its
    message literal, whether it reads ``_why`` -- and `make_errors_ctx`
    renders that declaration; the block is jm's only when the two agree
    token for token. So a block jm wrote for the manifest it came from,
    old or current, passes, and one holding anything of the author's --
    a call, a second raise -- does not. A block from a jm that did not yet
    ask for a pending Ctrl-C (`pending_error_c`) is jm's too.

    Examples
    --------
    >>> from just_makeit._context._diagnostics import (
    ...     make_errors_ctx, pending_error_c)
    >>> jm = make_errors_ctx("a", "ValueError", "no", csym="a")
    >>> _is_rendered_fail(tuple(_c_tokens(jm["create_fail_block"])))
    True
    >>> old = jm["create_fail_block"].replace(pending_error_c("return -1;"), "")
    >>> _is_rendered_fail(tuple(_c_tokens(old)))
    True
    >>> mine = jm["create_fail_block"].replace(
    ...     "PyErr_SetString", 'log("x");\\n PyErr_SetString', 1)
    >>> _is_rendered_fail(tuple(_c_tokens(mine)))
    False
    """
    from ._context._diagnostics import (
        FILENAME_FIELD,
        WHY_LOCAL,
        make_errors_ctx,
        pending_error_c,
    )

    cats = {t for t in stmt if t.startswith("PyExc_")}
    errno = {}
    if "jm_oserror" in stmt:  # gh-3208
        errno = {"error_errno": True, "error_filename": FILENAME_FIELD in stmt}
    lits = [t for t in stmt if t[:1] == '"' and not (errno and t == '"%s"')]
    if len(cats) != 1 or len(set(lits)) != 1:
        return False
    (cat,) = cats
    ref = make_errors_ctx(
        "x",
        cat[len("PyExc_") :],
        "m",
        csym="x",
        why=WHY_LOCAL in stmt,
        errno=errno,
    )["create_fail_block"]
    return any(
        _with_literal(_c_tokens(r), lits[0]) == stmt
        for r in (ref, ref.replace(pending_error_c("return -1;"), ""))
    )


def _warn_condition(stmt: tuple) -> tuple:
    """The ``if (...)`` head of warning statement *stmt*, as tokens."""
    cond = _closing(list(stmt), 1)
    return tuple(stmt[: cond + 1]) if cond > 0 else ()


def _condition_heads(conditions: "frozenset[str]") -> "frozenset[tuple]":
    """The ``if (...)`` head jm renders for each manifest condition.

    Examples
    --------
    >>> sorted(" ".join(h) for h in _condition_heads(frozenset({"hot"})))
    ['if ( self - > handle - > hot )']
    >>> _condition_heads(frozenset())
    frozenset()
    """
    from ._context._diagnostics import make_warnings_ctx

    return frozenset(
        _warn_condition(
            tuple(
                _c_tokens(
                    make_warnings_ctx(
                        "x",
                        "X",
                        [{"condition": c, "category": "W", "message": "m"}],
                    )["init_warn_block"]
                )
            )
        )
        for c in conditions
    )


def _is_rendered_warn(stmt: tuple, conditions: "frozenset[tuple]") -> bool:
    """Whether warning statement *stmt* is one jm renders (gh-2555).

    `_is_rendered_fail`'s test for a ``[[<obj>.warnings]]`` entry: the
    class, message and stacklevel are read off the statement,
    `make_warnings_ctx` renders them, and the two must agree token for
    token. The condition is NOT read back: it must be one of *conditions*,
    the ``if`` heads jm renders for the CURRENT manifest's warnings
    (`_warn_condition` of the reference's statements). A condition is the
    author's C as often as a field (gh-601), so one jm does not render now
    -- an edit inside it, or an older manifest's -- is the author's.

    Examples
    --------
    >>> from just_makeit._context._diagnostics import make_warnings_ctx
    >>> jm = tuple(_c_tokens(make_warnings_ctx("a", "A", [{
    ...     "condition": "hot", "category": "UserWarning",
    ...     "message": "hot", "stacklevel": 2}])["init_warn_block"]))
    >>> now = frozenset({_warn_condition(jm)})
    >>> _is_rendered_warn(jm, now)
    True
    >>> _is_rendered_warn(jm, frozenset())
    False
    >>> _is_rendered_warn(jm[:4] + ("&&", "gate", "(", ")") + jm[4:], now)
    False
    """
    from ._context._diagnostics import make_warnings_ctx

    toks = list(stmt)
    cond = _closing(toks, 1)
    cats = [t for t in toks if t.startswith("PyExc_")]
    lits = [t for t in toks if t[:1] == '"']
    if cond < 0 or len(cats) != 1 or len(lits) != 1:
        return False
    if _warn_condition(stmt) not in conditions:
        return False
    at = toks.index(lits[0])
    level = toks[at + 2] if at + 2 < len(toks) else ""
    if not level.isdigit():
        return False
    entry = {
        "condition": "c",
        "category": cats[0][len("PyExc_") :],
        "message": "m",
        "stacklevel": level,
    }
    ref = _c_tokens(make_warnings_ctx("x", "X", [entry])["init_warn_block"])
    # The condition was judged above, against the current render; what is
    # compared here is everything around it.
    ref = toks[: cond + 1] + ref[_closing(ref, 1) + 1 :]
    return _with_literal(ref, lits[0]) == stmt


def init_diagnostics_drift(
    existing: str,
    reference: str,
    *,
    released_conditions: "frozenset[str]" = frozenset(),
) -> "tuple[str, bool]":
    """``(detail, jm_owned)`` for the constructor's diagnostics (gh-2555).

    A module fragment is sacred, and `jm apply` keeps its ``tp_init`` as
    the author's. But the parts `_init_parts` takes out are the manifest's
    and nothing else: a ``create_error`` edited in the manifest reached the
    ``.pyi`` while the binding went on raising the old exception, and
    nothing reported it. The verb path never had this -- it always
    re-renders ``_init`` (`_restore_c_function_bodies`) -- so this is the
    `apply` half of one rule.

    *detail* names what differs and is ``""`` exactly when the fragment's
    diagnostics are the render's. *jm_owned* is whether the whole
    constructor is jm's render for some declaration: the REST is the
    current render's, token for token with its literals, and every
    diagnostic block in it is one jm renders (`_is_rendered_fail`,
    `_is_rendered_warn`): a failure block for whichever manifest wrote
    it, a warning under a condition the current manifest renders. Then
    `apply` re-renders it (`reconcile_init_diagnostics`).
    *released_conditions* are the manifest conditions a `jm remove warning`
    has just dropped: a jm-shaped warning block under one of them is jm's
    to drop, which `apply` alone cannot know (gh-2848).
    Otherwise something in it -- a statement the author added inside a
    failure block, a kwlist `init_kwargs_drift` reports -- is not jm's to
    overwrite, and the drift is reported instead.

    Examples
    --------
    >>> def init(raise_):
    ...     return ("static int\\nA_init(AObject *self)\\n{\\n"
    ...             "    self->handle = a_create();\\n"
    ...             "    if (!self->handle) {\\n"
    ...             f"        PyErr_SetString({raise_});\\n"
    ...             "        return -1;\\n    }\\n    return 0;\\n}\\n")
    >>> detail, jm_owned = init_diagnostics_drift(
    ...     init('PyExc_ValueError, "old"'), init('PyExc_ValueError, "new"')
    ... )
    >>> print(detail, jm_owned)
    create() failure raises ValueError "old", the manifest ValueError "new" True
    >>> init_diagnostics_drift(init("x"), init("x"))
    ('', False)
    """
    ex, ref = _init_body(existing), _init_body(reference)
    if not ex or not ref:
        return "", False
    e, r = _init_parts(ex), _init_parts(ref)
    detail = []
    if e.fail != r.fail:
        had, want = _raised(e.fail), _raised(r.fail)
        detail.append(
            f"create() failure raises {had}, the manifest {want}"
            if had != want
            else f"create() failure handling differs, both raise {had}; "
            "jm's keeps a pending Ctrl-C"
        )
    if e.warns != r.warns:
        detail.append(
            f"construction warns {_warned(e.warns)}, the manifest "
            f"{_warned(r.warns)}"
        )
    if e.why != r.why:
        detail.append(
            "create_why is "
            + ("on" if r.why else "off")
            + " in the manifest, "
            + ("on" if e.why else "off")
            + " here"
        )
    if e.errno != r.errno:
        detail.append(
            f"the constructor keeps {', '.join(e.errno) or 'no errno'}, the "
            f"manifest says {', '.join(r.errno) or 'no errno'}"
        )
    # An author's own release is theirs, whatever the manifest says.
    if e.nogil != r.nogil and e.nogil != "own":
        detail.append(
            "create_nogil is "
            + ("on" if r.nogil else "off")
            + " in the manifest, "
            + ("on" if e.nogil else "off")
            + " here"
        )
    if not detail:
        return "", False
    # gh-3185: a block that only lacks the pending-error check still raises
    # what the manifest declares.
    only_check = (
        len(detail) == 1
        and e.fail != r.fail
        and _without_pending_check(e.fail) == _without_pending_check(r.fail)
    )
    jm_owned = (
        e.rest == r.rest
        and all(map(_is_rendered_fail, e.fail))
        and all(
            _is_rendered_warn(
                w,
                frozenset(map(_warn_condition, r.warns))
                | _condition_heads(released_conditions),
            )
            for w in e.warns
        )
    )
    if only_check and not jm_owned:
        # An author's constructor: `reconcile_constructor` names it, and it
        # is no drift from the manifest.
        return "", False
    if (
        not jm_owned
        and e.rest == r.rest
        and all(map(_is_rendered_fail, e.fail))
        and all(
            _is_rendered_warn(w, frozenset({_warn_condition(w)}))
            for w in e.warns
        )
        and any(
            _warn_condition(w) not in frozenset(map(_warn_condition, r.warns))
            for w in e.warns
        )
    ):
        # gh-2848: nothing differs but a warning's condition. jm cannot
        # tell the manifest's change from an author's edit of the C
        # (gh-601), so it reports; the reason says which it is.
        detail.append(
            "a kept warning's condition is not one the manifest renders"
        )
    return "; ".join(detail), jm_owned


#: What to do about a constructor `reconcile_init_diagnostics` will not
#: re-render: `apply`'s warning and `status`'s section both say it.
INIT_DIAGNOSTICS_FIX = (
    "Make its raise and warnings match the manifest by hand, or re-run "
    "`jm error` / `jm warning` for the object: a verb re-renders the "
    "constructor whole, edits included."
)


def reconcile_init_diagnostics(
    existing: str,
    reference: str,
    *,
    released_conditions: "frozenset[str]" = frozenset(),
) -> "tuple[str, str, bool]":
    """*existing* with a stale constructor re-rendered (gh-2555).

    Returns ``(text, detail, repaired)``. *detail* is
    `init_diagnostics_drift`'s; when the constructor is jm's but for its
    diagnostics, *text* carries the render's ``tp_init`` and *repaired* is
    True. Otherwise *text* is *existing* unchanged and a non-empty *detail*
    is drift the caller reports.
    """
    detail, jm_owned = init_diagnostics_drift(
        existing, reference, released_conditions=released_conditions
    )
    if not jm_owned:
        return existing, detail, False
    ex, ref = _init_body(existing), _init_body(reference)
    return existing.replace(ex, ref, 1), detail, True


def reconcile_constructor(
    rel,
    existing: str,
    reference: str,
    *,
    released_conditions: "frozenset[str]" = frozenset(),
) -> str:
    """*existing* with its kept constructor reconciled to *reference*.

    The ONE rule for a constructor jm keeps (gh-2555, gh-2827), run by
    `apply` (`refresh_module_fragment_docs`) and by every member verb
    (`_object._regenerate_module_now`): a verb does to a fragment's
    constructor what `apply` does.

    1. A keyword-argument drift (`init_kwargs_drift`) is reported, gating
       (`warn_init_kwargs_drift`), and the constructor kept. (A verb that
       finds one has changed the manifest that wrote the kwlist, and
       re-renders the constructor before calling this.)
    2. Then the diagnostics (`reconcile_init_diagnostics`): re-rendered when
       the constructor is jm's but for them; otherwise kept, reported,
       gating.

    A constructor already equal to the render is returned untouched and
    nothing is printed.
    """
    detail = init_kwargs_drift(existing, reference)[3]
    if detail:
        warn_init_kwargs_drift(rel, existing, reference)
    updated, diag, rerendered = reconcile_init_diagnostics(
        existing, reference, released_conditions=released_conditions
    )
    if rerendered:
        print(f"  update  {rel}: constructor ({diag})")
    elif diag:
        _report.warn(
            f"{rel}: the constructor's diagnostics disagree with "
            f"the manifest [{diag}]. jm re-renders them only in a "
            "constructor it can show is its own render: the rest "
            "the current render's, each raise and warning a block "
            "jm renders, each warning under a condition the "
            "manifest renders. This one is not. "
            f"{INIT_DIAGNOSTICS_FIX}",
            gates=_report.gates_on("DIAGNOSTICS"),
        )
    elif lacks_pending_check(existing, reference):
        _report.warn(
            f"{rel}: this constructor is not jm's own render, so it is "
            "kept, and it does not look for a pending Ctrl-C when create() "
            "returns NULL: one that ends a waiting create() is raised as "
            "the constructor's own error (gh-3185). To add it, first in "
            "that block: "
            "if (PyErr_Occurred() || PyErr_CheckSignals()) return -1;",
            gates=False,
        )
    return updated


def lacks_pending_check(existing: str, reference: str) -> bool:
    """Whether *existing*'s constructor lacks only `pending_error_c`'s check.

    gh-3185. Advisory, unlike `init_diagnostics_drift`: it matters only to a
    ``create()`` that waits, so a hand-edited constructor without it does not
    fail ``jm status --check``.
    """
    ex, ref = _init_body(existing), _init_body(reference)
    if not ex or not ref:
        return False
    e, r = _init_parts(ex).fail, _init_parts(ref).fail
    return e != r and _without_pending_check(e) == _without_pending_check(r)


def _splice_first_array(
    existing: str,
    reference: str,
    ref_mask: str,
    ref_decl_start: int,
    ref_close: int,
    fn_names: list[str],
    ref_funcs: dict,
) -> str:
    """Splice a whole binding array *existing* does not have yet (gh-627).

    The zero-to-one case. :func:`transplant_missing_bindings` adds rows to an
    array that is already there; when the object had no property at all its
    fragment has no ``PyGetSetDef`` to add a row to, so the declaration was
    skipped entirely — silently, which is the damage: the `.pyi` still gained
    the property, so the stub advertised a member the extension did not define
    and ``jm status --check`` stayed green (see gh-622).

    Three pieces have to land together, or the result is worse than doing
    nothing: the wrapper function(s), the array itself, and the
    ``.tp_getset``/``.tp_methods`` slot pointing the type at it — an array no
    type references is dead code that compiles and changes nothing.

    Returns *existing* unchanged when the fragment has no ``PyTypeObject`` to
    wire into (a hand-written shape jm does not recognise), leaving such a
    fragment to the delete-and-regenerate path rather than half-editing it.
    """
    end = ref_close + 1
    if end < len(reference) and reference[end] == ";":
        end += 1
    array_text = reference[ref_decl_start:end] + "\n\n"
    decl = reference[ref_decl_start : ref_decl_start + 80]
    kind = "PyGetSetDef" if "PyGetSetDef" in decl else "PyMethodDef"
    slot = _ARRAY_SLOT[kind]
    name_m = re.search(r"static\s+\w+\s+(\w+)\s*\[", array_text)
    if name_m is None:
        return existing
    array_name = name_m.group(1)

    ex_mask = _code_mask(existing)
    type_m = _TYPE_RE.search(ex_mask)
    if type_m is None:
        return existing
    type_open = type_m.end() - 1
    type_close = _match_brace(ex_mask, type_open)
    if type_close == -1:
        return existing

    from ._object import _extract_c_function_bodies

    have = _extract_c_function_bodies(existing)
    _new = [n for n in fn_names if n in ref_funcs and n not in have]
    # gh-779: the same file-scope carry the row-splicing path does. There are
    # two splice paths, and fixing only the one the reporter's tree happened
    # to take is how this class of bug keeps returning — doppler's fragment
    # already had a `PyGetSetDef` so it went through the other branch, while
    # an object gaining its *first* property comes through here. The
    # declaration a wrapper references has to travel on both, or "it compiles
    # for me" is a fact about which branch ran.
    # By name, not by text — see the matching note in
    # `transplant_missing_bindings`. The declaration already in *existing* has
    # been through the project's formatter; the one in *reference* has not.
    # Seed with the wrappers about to be appended: now that `_file_scope_decls`
    # sees functions, one new wrapper naming another would otherwise carry it
    # as a dependency AND append it, i.e. define it twice.
    _have = set(_file_scope_decls(existing)) | set(_new)
    _deps = _carried(reference, _new, _have)

    out = existing
    if f".{slot}" not in ex_mask[type_open:type_close]:
        out = _splice_type_slot(out, reference, slot, array_name)
    # gh-2918: the wrappers and the array where the render puts them, like
    # every unit `transplant_missing_bindings` adds (`_splice_units`).
    return _splice_units(out, reference, [*_deps, *_new, array_name])


def _splice_type_slot(
    text: str, reference: str, slot: str, array_name: str
) -> str:
    """*text*'s type object with ``.<slot> = <array_name>,`` added where
    *reference*'s has it: after the line that precedes it there, when
    *text*'s type holds that line once, else last (gh-627, gh-2918)."""
    mask = _code_mask(text)
    type_m = _TYPE_RE.search(mask)
    assert type_m is not None
    type_close = _match_brace(mask, type_m.end() - 1)
    line = f"    .{slot} = {array_name},\n"
    ref_mask = _code_mask(reference)
    ref_m = _TYPE_RE.search(ref_mask)
    if ref_m is not None:
        body = reference[ref_m.end() : _match_brace(ref_mask, ref_m.end() - 1)]
        lines = body.splitlines(True)
        at = next(
            (
                i
                for i, ln in enumerate(lines)
                if ln.strip().startswith(f".{slot}")
            ),
            None,
        )
        if at:
            prev = lines[at - 1]
            here = text[type_m.end() : type_close]
            if prev.strip() and here.count(prev) == 1:
                cut = type_m.end() + here.index(prev) + len(prev)
                return text[:cut] + lines[at] + text[cut:]
    return text[:type_close] + line + text[type_close:]


_IDENT_RE = re.compile(r"\b[A-Za-z_]\w*\b")
# A file-scope initialised static: `static const char *const NAME[] = {…};`,
# `static PyTypeObject *NAME = NULL;`. Anchored at column 0 so a static local
# inside a function body (always indented in generated C) is not claimed.
_FILE_SCOPE_RE = re.compile(
    r"^static\s+[^\n;=]*?\b(\w+)\s*(?:\[[^\]]*\])?\s*=", re.M
)
# gh-1021 review: a file-scope static FUNCTION, e.g. the enum lookup helper
#
#     static int
#     _enum_index_Frame(const char *const *tab, const char *s)
#     {
#
# `_FILE_SCOPE_RE` matches only `=`-initialised statics — variables — so a
# wrapper's dependency on a static *function* was never carried. gh-519's enum
# support declared both a table (a variable, carried) and this helper (not),
# and gh-1021 gave the pair a second, far more common trigger: adding an enum
# method to an existing module object and re-applying spliced in a wrapper
# calling `_enum_index_<Component>` with nothing defining it. Reproduced end
# to end — the fragment does not compile.
#
# Anchored at column 0 (a static local inside a body is always indented) and
# requiring `{` so a prototype is not claimed as a definition. `[^;={]`
# excludes the initialised-variable form the regex above owns, so the two
# cannot both claim one declaration.
_FILE_SCOPE_FN_RE = re.compile(
    r"^static\b[^;={]*?\b(\w+)\s*\([^;{]*\)\s*\{", re.M
)


def _file_scope_decls(text: str) -> "dict[str, str]":
    """``{name: full declaration text}`` for each file-scope static in *text*.

    The declaration runs to its terminating ``;``, counting braces so an
    initialiser list is captured whole. Comment- and string-masked first, so a
    ``static`` inside a doc literal is not mistaken for a declaration.
    """
    mask = _code_mask(text)
    out: dict[str, str] = {}
    for m in _FILE_SCOPE_RE.finditer(mask):
        i, depth = m.end(), 0
        while i < len(mask):
            c = mask[i]
            if c in "{[(":
                depth += 1
            elif c in "}])":
                depth -= 1
            elif c == ";" and depth == 0:
                break
            i += 1
        if i < len(mask):
            out.setdefault(m.group(1), text[m.start() : i + 1])
    # A static function's declaration ends at the `}` closing its body, not at
    # a `;`, so it needs its own brace walk rather than the loop above.
    for m in _FILE_SCOPE_FN_RE.finditer(mask):
        end = _match_brace(mask, m.end() - 1)
        if end != -1:
            out.setdefault(m.group(1), text[m.start() : end + 1])
    return out


def _static_functions(text: str) -> "dict[str, str]":
    """``{name: definition}`` for each ``static`` function of *text* at the
    left margin, however its signature is laid out.

    gh-2948. `_object._extract_c_function_bodies` wants the return type on a
    line of its own, as jm writes it. A body it does not see is one whose
    reads of an enum table nothing settles or refuses, so the enum paths
    find functions here instead.

    >>> list(_static_functions("static int f(void)\\n{\\n  return 0;\\n}\\n"
    ...                        "static int\\ng (int x) { return x; }\\n"))
    ['f', 'g']
    """
    mask = _code_mask(text)
    out: "dict[str, str]" = {}
    for m in _FILE_SCOPE_FN_RE.finditer(mask):
        end = _match_brace(mask, m.end() - 1)
        if end != -1:
            out.setdefault(m.group(1), text[m.start() : end + 1])
    return out


def _outside_functions(text: str, table: str) -> "list[int]":
    """The lines of *text* whose code subscripts *table*'s family and which
    :func:`_static_functions` does not read: a macro, a function that is not
    ``static`` or not at the margin. The arrays' own declarations apart.

    >>> had = ('static const char *const _enum_k[] = {"x", NULL};\\n'
    ...        '#define FIRST _enum_k[0]\\n')
    >>> _outside_functions(had, "_enum_k")
    [2]
    """
    mask = _code_mask(text)
    names = (table, _enumc.family(table)[0])
    seen = [
        (m.start(), m.end())
        for m in _FILE_SCOPE_RE.finditer(mask)
        if m.group(1) in names
    ]
    for body in _static_functions(text).values():
        at = text.find(body)
        seen.append((at, at + len(body)))
    return [
        text.count("\n", 0, m.start()) + 1
        for m in re.finditer(rf"\b(?:{'|'.join(names)})\s*\[", mask)
        if not any(a <= m.start() < b for a, b in seen)
    ]


def _referenced_file_scope_decls(
    reference: str, body: str
) -> "list[tuple[str, str]]":
    """``(name, declaration)`` for each file-scope static *body* references.

    The registration-free half of the gh-779 fix: rather than asking "is this
    one of the referent types jm knows about?", ask which identifiers the
    wrapper actually names and whether the reference render declares any of
    them. A new kind of file-scope dependency is then carried the first time
    it exists, instead of the first time somebody notices it does not compile.

    Returns the **name** alongside the text because that is what callers must
    dedupe on. Asking whether the declaration's text is already in the target
    is a formatting-sensitive test, and these fragments are routinely
    reformatted after every apply: a GNU-indented initialiser and a K&R one
    declare the same symbol and never match as substrings, so the guard fails
    open and the carry emits a redefinition. Same class as gh-770 — a text
    comparison standing in for an identity comparison.
    """
    decls = _file_scope_decls(reference)
    if not decls:
        return []
    names = set(_IDENT_RE.findall(_code_mask(body)))
    return [(n, d) for n, d in decls.items() if n in names]


def replace_method_rows(
    existing: str, reference: str, names: "list[str]"
) -> str:
    """*existing*'s ``PyMethodDef`` row for each of *names* as *reference*
    writes it: its flags, function and docstring (gh-1951).

    A name either table lacks is left alone.

    Examples
    --------
    >>> have = ('static PyMethodDef T[] = {\\n    {"reset", (PyCFunction)F,'
    ...         ' METH_NOARGS, "a"},\\n    {NULL}\\n};\\n')
    >>> want = have.replace("METH_NOARGS", "METH_VARARGS")
    >>> replace_method_rows(have, want, ["reset"]) == want
    True
    >>> replace_method_rows(have, want, ["absent"]) == have
    True
    """
    for name in names:
        cur = _array_names(existing, _code_mask(existing), _METHODS_RE)
        new = _array_names(reference, _code_mask(reference), _METHODS_RE)
        if name in cur and name in new:
            (s, e), (rs, re_) = cur[name], new[name]
            existing = existing[:s] + reference[rs:re_] + existing[e:]
    return existing


def transplant_missing_bindings(existing: str, reference: str) -> str:
    """Additively splice manifest-derived methods/properties missing from
    *existing* in from *reference* (gh-440).

    For each of ``PyMethodDef``/``PyGetSetDef``, an entry present in
    *reference* but absent (by name) from *existing* is a genuinely new
    binding — its wrapper function(s) (extracted from *reference* by name,
    brace-matched) are inserted before the ``static`` array declaration, and
    its row where *reference* puts it: before the row that follows it there,
    at the table's indent (:func:`_splice_rows`, gh-2006). An entry already
    present in *existing* (hand-patched or not) is never touched, matching
    :func:`transplant_state_triplet`'s own idempotence.

    When *existing* has no array of a given kind at all (an object's very
    first property), there is no sentinel to splice a row against, so
    :func:`_splice_first_array` inserts the whole array plus the type-object
    slot instead (gh-627). v1 skipped that case, which was silent rather than
    inert: the `.pyi` gained the property while the binding did not, so the
    stub advertised a member the extension never defined.
    """
    from ._object import _extract_c_function_bodies

    ref_funcs = _extract_c_function_bodies(reference)
    ref_mask = _code_mask(reference)
    out = existing
    for array_re in (_METHODS_RE, _GETSET_RE):
        ex_mask = _code_mask(out)
        ex_names = _array_names(out, ex_mask, array_re)
        ref_m = array_re.search(ref_mask)
        if ref_m is None:
            continue
        ref_open = ref_m.end() - 1
        ref_close = _match_brace(ref_mask, ref_open)
        if ref_close == -1:
            continue
        missing_rows: dict[str, str] = {}
        missing_fn_names: list[str] = []
        # gh-2006: the reference's row order says where each missing row
        # goes (`_splice_rows`), so it is kept whole, sentinel included.
        ref_order: "list[str | None]" = []
        for s, e in _entry_spans(ref_mask, ref_open + 1, ref_close):
            name = _entry_name(reference, ref_mask, s, e)
            ref_order.append(name)
            if name is None or name in ex_names:
                continue
            missing_rows[name] = reference[s : e + 1]
            for fn in _row_fn_names(reference, ref_mask, (s, e)):
                if fn not in missing_fn_names:
                    missing_fn_names.append(fn)
        if not missing_rows:
            continue
        decl_m = array_re.search(ex_mask)
        if decl_m is None:
            # gh-627: *existing* has no array of this kind — the object's very
            # first property. Splice the whole array (v1 skipped this, and the
            # binding silently never gained the member while the .pyi did).
            out = _splice_first_array(
                out,
                reference,
                ref_mask,
                ref_m.start(),
                ref_close,
                missing_fn_names,
                ref_funcs,
            )
            continue
        open_idx = decl_m.end() - 1
        close_idx = _match_brace(ex_mask, open_idx)
        if close_idx == -1:
            continue
        # gh-544: a row may bind a name to a wrapper the fragment ALREADY
        # defines — that is exactly what a destructor alias is
        # (``{"close", ...}`` and ``{"destroy", ...}`` both point at
        # ``<Obj>_destroy``). Splicing the function in again is a C
        # redefinition error, so only genuinely new wrappers are inserted;
        # the row itself is still added.
        _existing_funcs = _extract_c_function_bodies(out)
        _new_fns = [
            n
            for n in missing_fn_names
            if n in ref_funcs and n not in _existing_funcs
        ]
        # gh-729/gh-779: a wrapper can depend on file-scope statics, which are
        # not functions and so are invisible to the name-based extraction
        # above. A full render prepends them to the function; this path
        # dropped them, and the fragment gained a body referencing symbols
        # nothing declared — it does not compile.
        #
        # gh-729 fixed the one referent type it had (a record's
        # `<fn>_type`/`<fn>_desc`) with a finder that knows that shape by
        # name. gh-779 is the second type — an `enum =` property's
        # `_enum_<Class>_<prop>[]` table — arriving by the identical route,
        # and the reporter's read is the right one: *the per-type split is
        # the bug*, not either instance of it. A third referent would fail
        # the same way and nobody would know until it did not compile.
        #
        # So ask what the body actually references and carry whatever
        # `reference` declares at file scope for it. The record finder stays
        # because its three declarations must travel as one block, but it is
        # no longer the only thing standing between a spliced wrapper and a
        # missing symbol.
        # Deduped by declared NAME, never by declaration text. `out` has been
        # through the project's formatter and `reference` has not, so the two
        # spellings of one declaration never match as substrings and a text
        # guard fails open — emitting a second copy and a redefinition error.
        # gh-770 in a new costume, and reachable through the workflow gh-777
        # now prescribes: the gate says "run apply", and apply is what breaks
        # the build.
        # Seeded with the wrappers about to be appended, for the reason given
        # at the peer carry in `_splice_first_array`: `_file_scope_decls` now
        # sees static FUNCTIONS, and a wrapper's own name occurs inside its own
        # body — so without this it is carried as its own dependency and then
        # appended, defining it twice. Both splice paths need it, which is the
        # gh-779 lesson restated: fixing only the branch the reporter's tree
        # took is how this class keeps coming back.
        _have = set(_file_scope_decls(out)) | set(_new_fns)
        _units: list[str] = []
        for _n in _new_fns:
            _desc = _record.find_descriptor(reference, _n)
            # The structseq triple travels as one block, so one of its names
            # standing for all three is enough to know it is already there.
            if _desc and f"{_n}_type" not in _have:
                _units += [
                    u for u in _file_scope_decls(_desc) if u not in _have
                ]
                _have.update(_file_scope_decls(_desc))
            # gh-788: the structured-dtype cache and its builder are the same
            # kind of coupled block, and invisible to the generic
            # reference-following below for the reason `find_dtype` records.
            _dt = _record.find_dtype(reference, _n)
            if _dt and f"{_n}_dtype" not in _have:
                _units += [u for u in _file_scope_decls(_dt) if u not in _have]
                _have.update(_file_scope_decls(_dt))
        # Everything the new units reach at file scope, transitively: a
        # wrapper calls a dtype builder that reads its cache (gh-2918).
        _units += _carried(reference, [*_units, *_new_fns], _have)
        # A row whose function jm only declares here -- a varargs method's
        # body is the author's, in the core -- brings its prototype.
        _protos = _extern_decls(reference)
        _units += [
            n
            for n in missing_fn_names
            if n in _protos and n not in _extern_decls(out) and n not in _have
        ]
        # Rows first: they all land inside the table, so the units spliced
        # next are placed against the file as the rows left it.
        out = _splice_rows(out, array_re, ref_order, missing_rows, after=True)
        # gh-2918: each unit where the render puts it -- after the nearest
        # unit before it that the file already has -- so a fragment that
        # gains a member reads as the render does, around the author's text.
        out = _splice_units(out, reference, [*_units, *_new_fns])
    return out


def _cut(text: str, start: int, end: int) -> str:
    """*text* without ``[start, end)``, taken as whole lines.

    The span widens to the start of its first line and through the newline
    ending its last (and a trailing ``,`` of a table row), and one blank
    line is dropped where two would meet, so what is left reads as though
    the span had never been rendered.
    """
    if text[end : end + 1] == ",":
        end += 1
    ls = text.rfind("\n", 0, start) + 1
    if text[ls:start].strip():
        ls = start
    le = text.find("\n", end)
    le = len(text) if le == -1 else le + 1
    if text[end:le].strip():
        le = end
    out = text[:ls] + text[le:]
    if out[max(0, ls - 2) : ls] == "\n\n" and out[ls : ls + 1] == "\n":
        out = out[:ls] + out[ls + 1 :]
    return out


def _drop_empty_array(text: str, array_re: re.Pattern) -> str:
    """*text* without its *array_re* table when no named row is left in
    it, nor the type object's slot naming it."""
    mask = _code_mask(text)
    m = array_re.search(mask)
    if m is None or _array_names(text, mask, array_re):
        return text
    close = _match_brace(mask, m.end() - 1)
    end = close + 1 + (text[close + 1 : close + 2] == ";")
    name = re.search(r"(\w+)\s*\[", text[m.start() : m.end()]).group(1)
    text = _cut(text, m.start(), end)
    slot = re.search(rf"^[ \t]*\.tp_\w+\s*=\s*{name}\s*,[ \t]*\n", text, re.M)
    if slot is not None:
        text = text[: slot.start()] + text[slot.end() :]
    return text


def drop_bindings(
    existing: str, reference: str, drop_members: "frozenset[str]"
) -> str:
    """*existing* without the bindings of the members a command removed.

    In place (gh-2918): each ``PyMethodDef`` / ``PyGetSetDef`` row whose
    name is in *drop_members* -- the exact names the command's edit stopped
    binding, satellites included (`_object.dropped_members`, gh-2922), never
    a name merely sharing a member's prefix -- that *reference* no longer
    binds is cut, then every file-scope static -- the
    wrapper, a record's descriptor, an enum table -- that only those rows
    reached, and so on until nothing more is orphaned. A name *reference*
    still declares, or that something left in the file still uses, stays;
    so does everything not reached from a dropped row, which is the
    author's.
    """
    if not drop_members:
        return existing
    out = existing
    pending: "set[str]" = set()
    ref_mask = _code_mask(reference)
    for array_re in (_METHODS_RE, _GETSET_RE):
        mask = _code_mask(out)
        keep = _array_names(reference, ref_mask, array_re)
        gone = [
            (name, span)
            for name, span in _array_names(out, mask, array_re).items()
            if name not in keep and name in drop_members
        ]
        for _name, span in gone:
            pending.update(_row_fn_names(out, mask, span))
        for _name, (s, e) in sorted(gone, key=lambda g: -g[1][0]):
            out = _cut(out, s, e + 1)
        # The last row gone from a table the render no longer has: the
        # table goes too, with the type slot pointing at it (the reverse
        # of `_splice_first_array`).
        if gone and array_re.search(ref_mask) is None:
            out = _drop_empty_array(out, array_re)
    ref_decls = set(_file_scope_decls(reference))
    while pending:
        decls = _file_scope_decls(out)
        name = pending.pop()
        decl = decls.get(name)
        if decl is None or name in ref_decls or out.count(decl) != 1:
            continue
        at = out.index(decl)
        rest = out[:at] + out[at + len(decl) :]
        if name in _IDENT_RE.findall(_code_mask(rest)):
            continue
        start = _leading_comment_start(out, at)
        out = _respace(_cut(out, start, at + len(decl)), reference, start)
        pending.update(
            n
            for n in set(_IDENT_RE.findall(_code_mask(decl))) - {name}
            if n in decls
        )
    return out


def _carried(
    reference: str, names: "list[str]", have: "set[str]"
) -> "list[str]":
    """The file-scope units *names* reach in *reference*, transitively,
    that *have* does not hold yet; *have* gains each.

    gh-779 carried what a new wrapper names. One level was not enough once
    a verb splices into the author's file (gh-2918): the wrapper names a
    record's dtype builder, which reads a cache the wrapper does not, and
    the fragment gained a builder reading a symbol nothing declared.
    """
    decls = _file_scope_decls(reference)
    out: "list[str]" = []
    work = [n for n in names if n in decls]
    while work:
        for name, _decl in _referenced_file_scope_decls(
            reference, decls[work.pop(0)]
        ):
            if name not in have:
                have.add(name)
                out.append(name)
                work.append(name)
    return out


#: A file-scope ``extern`` prototype: `extern <type>\n<name>(...);`.
_EXTERN_RE = re.compile(r"^extern\b[^;={]*?\b(\w+)\s*\([^;{]*\)\s*;", re.M)


def _extern_decls(text: str) -> "dict[str, str]":
    """``{name: prototype}`` for each file-scope ``extern`` function
    prototype in *text* -- what a varargs row binds, whose body is the
    author's in the core (gh-2918).

    >>> _extern_decls("extern PyObject *\\np_f(PyObject *);\\n")
    {'p_f': 'extern PyObject *\\np_f(PyObject *);'}
    """
    mask = _code_mask(text)
    return {
        m.group(1): text[m.start() : m.end()]
        for m in _EXTERN_RE.finditer(mask)
    }


def _units_of(text: str) -> "dict[str, str]":
    """Every file-scope unit of *text* a splice anchors on, by name: the
    statics (`_file_scope_decls`) and the ``extern`` prototypes."""
    return {**_extern_decls(text), **_file_scope_decls(text)}


def _respace(text: str, reference: str, at: int) -> str:
    """*text* with the whitespace run at *at* spaced as *reference* spaces
    it, when it separates two units that are neighbours there (gh-2918).

    A splice or a cut leaves the spacing the file had: an empty template
    slot renders as a blank line a filled one does not, so a unit spliced
    into it, or the last one cut from it, leaves a blank line too many or
    too few. Only a run of whitespace is touched, and only between two of
    jm's units whose order *reference* fixes, so the author's text and its
    spacing are never moved.
    """
    lo = len(text[:at].rstrip())
    hi = at + len(text[at:]) - len(text[at:].lstrip())
    units = _units_of(text)
    left = next((n for n, u in units.items() if text[:lo].endswith(u)), None)
    right = next((n for n, u in units.items() if text.startswith(u, hi)), None)
    ref = _units_of(reference)
    if left not in ref or right not in ref:
        return text
    l_end = reference.index(ref[left]) + len(ref[left])
    r_at = reference.index(ref[right])
    between = reference[l_end:r_at]
    if between.strip():
        # A comment above the right unit, or a unit between them: not
        # neighbours as bare units, so the gap is not jm's alone.
        return text
    return text[:lo] + between + text[hi:]


def _splice_units(text: str, reference: str, names: "list[str]") -> str:
    """*text* with each file-scope unit in *names* spliced in from
    *reference*, where *reference* puts it (gh-2918).

    A unit is a file-scope static (`_file_scope_decls`): a wrapper, a table,
    a record's descriptor. Each lands right after the nearest unit before it
    in *reference* that *text* already defines, carrying the gap that
    precedes it there -- its blank lines and the comment above it -- so a
    fragment gaining a member reads as a fresh render does, and anything
    the author wrote after that unit stays after the new one. With no such
    unit before it, it goes ahead of the first one after it; with neither,
    at the end. Every anchor is a unit found exactly once, by name.
    """
    ref = _units_of(reference)
    pos = {n: reference.index(t) for n, t in ref.items()}
    order = sorted(pos, key=pos.__getitem__)
    for name in sorted({n for n in names if n in pos}, key=pos.__getitem__):
        have = _units_of(text)
        if name in have:
            continue
        i = order.index(name)
        start, end = pos[name], pos[name] + len(ref[name])
        gap = pos[order[i - 1]] + len(ref[order[i - 1]]) if i else start
        before = [
            u for u in order[:i] if u in have and text.count(have[u]) == 1
        ]
        after = [
            u for u in order[i + 1 :] if u in have and text.count(have[u]) == 1
        ]
        if before:
            at = text.index(have[before[-1]]) + len(have[before[-1]])
            text = text[:at] + reference[gap:end] + text[at:]
            text = _respace(text, reference, at + len(reference[gap:end]))
        elif after:
            nxt = order[i + 1]
            tail = reference[end : pos[nxt]] if nxt == after[0] else "\n\n"
            at = _leading_comment_start(text, text.index(have[after[0]]))
            text = text[:at] + reference[start:end] + tail + text[at:]
        else:
            text = text + reference[gap:end]
    return text


def _leading_comment_start(text: str, start: int) -> int:
    """Offset of the block comment immediately above *start*, or *start*.

    A hand-written binding's comment is the part that says *why* it is
    hand-written; carrying the function without it strands the explanation.
    Only a ``/* … */`` block that ends on the line directly above (no blank
    line between) is claimed — a comment separated by a blank line belongs to
    the file, not to this function.
    """
    head = text[:start]
    stripped = head.rstrip(" \t\n")
    if not stripped.endswith("*/"):
        return start
    # Exactly one newline may separate the comment's end from the function.
    if head[len(stripped) :].count("\n") != 1:
        return start
    open_at = stripped.rfind("/*")
    if open_at == -1 or "*/" in stripped[open_at + 2 : len(stripped) - 2]:
        return start
    line_start = text.rfind("\n", 0, open_at) + 1
    return line_start if not text[line_start:open_at].strip() else open_at


def absent_members(existing: str, reference: str) -> "list[str]":
    """Members *reference* binds that *existing* does not (gh-777).

    The reconcilable half of a fragment difference, and the half the
    ``unreconciled`` bucket should never have swallowed. That bucket exists
    for a wrapper **body** that differs — reformatted, or hand-tuned — which
    is the author's and which no jm command clears, so tolerating it is
    right. A missing ``PyMethodDef``/``PyGetSetDef`` row is categorically
    different: it is generated wiring that has gone, and
    :func:`transplant_missing_bindings` already knows how to put it back.

    Tolerating it meant a project could carry a member its ``.pyi``
    advertises and its extension does not define, indefinitely, with CI
    green — which is the exact shape gh-622 and gh-767 were filed to end, and
    how doppler accumulated 58 arity mismatches without a red build.

    Row *names* only, deliberately. Comparing anything about the bodies would
    drag the tolerated case back in, and the question here is solely "is
    something jm generates simply not there?".
    """
    ex_mask, ref_mask = _code_mask(existing), _code_mask(reference)
    out: list[str] = []
    for array_re in (_METHODS_RE, _GETSET_RE):
        have = set(_array_names(existing, ex_mask, array_re))
        for name in _array_names(reference, ref_mask, array_re):
            if name not in have:
                out.append(name)
    return out


def binds_functions(text: str) -> bool:
    """True when *text* clearly defines functions, judged without the parser.

    The independent second opinion for :func:`extraction_failed`. Derived from
    the binding arrays — brace-matching over a comment/string-masked copy —
    which shares no code with `_extract_c_function_bodies`'s
    ``<type>\\n<name>(`` header regex. A style change that defeats one is
    unlikely to defeat the other in the same way, which is the entire point of
    asking twice.

    A row in ``PyMethodDef``/``PyGetSetDef`` names a function pointer, so a
    file with rows has functions by construction.
    """
    mask = _code_mask(text)
    for array_re in (_METHODS_RE, _GETSET_RE):
        for span in _array_names(text, mask, array_re).values():
            if _row_fn_names(text, mask, span):
                return True
    return False


def extraction_failed(text: str) -> bool:
    """True when the body parser found nothing in a fragment that plainly has
    functions — i.e. the parse failed rather than the file being empty.

    doppler raised this on gh-770's PR, and it is the difference between
    closing an instance and closing the class. `_extract_c_function_bodies`
    returns ``{}`` both for "there is nothing here" and for "I could not read
    this", and every caller reads the second as the first — which is the whole
    mechanism of gh-770: GNU style writes ``name (``, extraction returned
    ``{}``, and the caller took that as licence to overwrite the file.

    Tolerating one more spelling does not fix that. The gap between the
    styles jm anticipates and the styles a formatter will produce is open by
    construction: a downstream tracking ``pre-commit autoupdate`` has no fixed
    input style at all, so a future release that wraps a long signature across
    the ``(`` puts extraction back to ``{}`` and the same silent overwrite
    returns.

    "I found no functions in a file that obviously contains functions" is
    information, and it is the one signal that survives a style nobody has
    thought of yet — including the ones nobody can enumerate now.
    """
    return bool(text.strip()) and binds_functions(text)


def transplant_hand_written(
    existing: str, reference: str, drop_members: "frozenset[str]" = frozenset()
) -> str:
    """Carry *existing*'s hand-written bindings into the fresh *reference*.

    The C counterpart of the ``.pyi``'s ``# jm:hand`` append path (gh-538),
    and the missing half of :func:`~._object._restore_c_function_bodies`.
    That function replaces a rendered body with the hand-edited one **when
    both sides have the name** — so a hand *edit* to a generated wrapper
    survives, while a hand *addition* jm never generates has nothing to match
    against and is dropped on the floor. Both are hand-written C in a file
    whose own header promises "Hand-patches to this file are preserved across
    jm commands"; only one of them was.

    Two things travel, and they have to travel together or the result does not
    compile: the function definition itself (plus the block comment directly
    above it) and the ``PyMethodDef``/``PyGetSetDef`` row that binds it to a
    Python name. A carried function with no row is dead code that warns as
    unused; a carried row with no function is a link error.

    A row is carried when its *name* is absent from the reference array, which
    also covers the case where a hand-written alias points at a wrapper jm
    does generate. Definitions go in ahead of the first binding array, rows
    where they stood on disk -- before the row that followed them there
    (:func:`_splice_rows`, gh-2006) -- so both land in the file's normal
    order.

    Deliberately not covered: a hand-written *file-scope* declaration that is
    not a function — a static lookup table, a typedef, a helper macro. Those
    are invisible to the name-based extraction this is built on, so a fragment
    whose hand-written binding depends on one still needs the ``_extra.c``
    escape hatch. Named in gh-770 rather than left in this docstring.
    """
    from ._object import _extract_c_function_bodies

    ex_funcs = _extract_c_function_bodies(existing)
    if not ex_funcs:
        return reference
    ref_funcs = _extract_c_function_bodies(reference)
    orphans = [n for n in ex_funcs if n not in ref_funcs]

    def _dropped(member: str) -> bool:
        # Without this, `jm remove --method` would delete the method from
        # the manifest and the `.pyi` while the binding it carried lived
        # on forever: the mirror image of the bug this function fixes.
        # Exact names (gh-2922): `tune_report` beside a removed `tune` is
        # the author's.
        return member in drop_members

    out = reference
    ex_mask = _code_mask(existing)
    # Wrappers reachable only from a row this command removed. They are
    # orphans by the same test as a hand-written function — absent from the
    # fresh render — so without collecting them they would be carried back in
    # and left as unreferenced dead code.
    dropped_fns: set[str] = set()
    for array_re in (_METHODS_RE, _GETSET_RE):
        out_mask = _code_mask(out)
        ref_names = _array_names(out, out_mask, array_re)
        rows: dict[str, str] = {}
        ex_rows = _array_names(existing, ex_mask, array_re)
        for name, (s, e) in ex_rows.items():
            if name in ref_names:
                continue
            if _dropped(name):
                dropped_fns.update(_row_fn_names(existing, ex_mask, (s, e)))
                continue
            rows[name] = existing[s : e + 1]
        if not rows:
            continue
        if array_re.search(out_mask) is None:
            # The reference has no array of this kind to hang the row on.
            # Splicing one in would also need the PyTypeObject slot wired up;
            # leave it to _splice_first_array's path rather than half-doing it.
            continue
        # gh-2006: a hand row keeps its place -- before the row that followed
        # it on disk, at the table's indent -- rather than moving behind jm's
        # trailing built-ins. The sentinel (`None`) closes the order.
        out = _splice_rows(out, array_re, [*ex_rows, None], rows)

    # gh-2055: a record dtype builder is never hand-written -- it is the
    # declared columns -- and its cache is a file-scope static this does not
    # carry, so a carried builder cannot even compile. One the reference
    # lacks belongs to a member that is gone or no longer reads a record.
    jm_builders = set(_record.dtype_builders(existing))
    orphans = [
        n for n in orphans if n not in dropped_fns and n not in jm_builders
    ]
    if orphans:
        anchor = min(
            (
                m.start()
                for m in (
                    pat.search(_code_mask(out))
                    for pat in (_METHODS_RE, _GETSET_RE, _TYPE_RE)
                )
                if m is not None
            ),
            default=-1,
        )
        blocks = []
        for name in orphans:
            body = ex_funcs[name]
            at = existing.index(body)
            blocks.append(
                existing[_leading_comment_start(existing, at) : at + len(body)]
            )
        text = "\n\n".join(blocks) + "\n\n"
        out = (
            out + "\n\n" + text
            if anchor == -1
            else out[:anchor] + text + out[anchor:]
        )
    return out


def manifest_documented(cfg: dict, obj: str, frag_id: str) -> "frozenset[str]":
    """Which of *frag_id*'s member doc slots the manifest declares text for.

    gh-1191. The member names :func:`transplant_docs` needs to tell a stale
    slot from a hand-written one. The class docstring's answer is not here:
    it is the render's own predicate (`_stubs.class_doc_authored`) asked
    of the manifest's prose, carried on the fragment's context as
    ``tp_doc_declared`` (gh-2401), rather than a second reading of the
    manifest beside it.

    A view's fragment takes the **union** of its own members and its parent's,
    because a view inherits every member it does not exclude: a `doc` declared
    once on the parent is the text for both faces of both classes, and keying
    only on the view's own table would leave the inherited copy stale in
    exactly the fragment a reader is most likely to open.

    Keyed by the Python name, which is what a ``PyMethodDef`` /
    ``PyGetSetDef`` row carries and therefore what the transplant matches on.
    """
    names: set[str] = set()

    def _take(entries) -> None:
        for e in entries or []:
            if e.get("doc") and e.get("name"):
                names.add(e["name"])

    _take(C.methods(cfg, obj))
    _take(C.properties(cfg, obj))
    if frag_id == obj:
        return frozenset(names)
    for v in C.views(cfg, obj):
        if v.get("class_name", "").lower() != frag_id:
            continue
        _take(C.view_methods(v))
        _take(C.view_properties(v))
        return frozenset(names)
    return frozenset(names)


def refresh_module_fragment_docs(
    root: Path,
    cfg: dict,
    *,
    only_mod: str | None = None,
    dry_run: bool = False,
    property_findings: "list[tuple[str, str]] | None" = None,
) -> list[Path]:
    """Refresh runtime ``__doc__`` in every module's per-object fragments.

    For each generate-able module object, render the reference fragment in
    memory and transplant its doc slots into the on-disk
    ``<mod>_ext_<obj>.c``. Hand-written ``*_extra.c`` files are never touched
    (they are only ``#include``d). Returns the fragment paths that changed.

    *dry_run* (gh-1192) computes without writing, so the return value becomes
    "the fragments `apply` WOULD change in place". `status` needs exactly that
    question answered and had no way to ask it: it deletes these fragments
    from its scratch (gh-767) so a fresh render materializes, which makes the
    in-place path the one thing its replay never exercises. Every difference
    then landed under "these differ because you wrote them that way" —
    including the ones the next `apply` silently fixes.

    It means only "do not write". A dry run that also went quiet would be a
    second question wearing the same flag, and the caller that wants silence
    (`status`, which prints its own report) already redirects.

    *property_findings* (gh-2538), when a list, receives ``(path, detail)``
    for each property wrapper that ignores a status its manifest row
    declares (`property_status_breaks`), which `apply` refuses. `status`
    passes it on a dry run, so `--check` counts each, where the stale body
    otherwise sat in its author-owned bucket, uncounted.
    """
    from . import _object as O

    pkg = C.project_name(cfg)
    changed: list[Path] = []
    for mod in C.modules(cfg):
        if C.is_no_generate_module(cfg, mod):
            continue
        if only_mod is not None and mod != only_mod:
            continue
        # gh-2088: the directory and the file stem are the CNAME, never the
        # id. A dotted id (`dsp.filt`) names nothing on disk, so every
        # fragment was "missing" and skipped: `apply` refreshed no doc in a
        # dotted module and said nothing.
        cname = C.module_paths(mod).cname
        ext_dir = INC.src_path(root, cname, cfg)
        derived = O.build_component_ctxs(root, cfg, mod, pkg)
        unit = O.module_enum_c(derived)
        # gh-504: key by frag_id, not component — a view shares its parent's
        # `component` but owns a distinct fragment (`<mod>_ext_<frag_id>.c`), so
        # keying by component would collapse the view onto the parent and
        # transplant the view's docs into the parent's fragment.
        fallback = {
            c.get("frag_id", c["component"]): c
            for c in O.build_component_ctxs(
                root, cfg, mod, pkg, force_fallback=True
            )
        }
        for ctx in derived:
            comp = ctx.get("frag_id", ctx["component"])
            frag = ext_dir / INC.fragment_name(cname, comp)
            if not frag.exists():
                continue
            existing = frag.read_text(encoding="utf-8")
            reference = R.render_module_ext_fragment(ctx)
            fb = R.render_module_ext_fragment(fallback[comp])
            _rel = frag.relative_to(root) if frag.is_absolute() else frag
            updated = reconcile_fragment(
                cfg,
                ctx,
                _rel,
                existing,
                reference,
                fb,
                dry_run=dry_run,
                property_findings=property_findings,
                unit=unit,
                held=not C.may_write_module_file(cfg, mod, root, frag),
            )
            if updated != existing:
                if not dry_run:
                    _textio.write_text(frag, updated)
                changed.append(frag)
            # gh-3011: asked of what the tree holds when this command is
            # done, which for a `status_allow`ed fragment is what it held
            # before: `apply` puts that back (`_apply.held_writes`).
            warn_fragment_drift(
                _rel,
                updated
                if C.may_write_module_file(cfg, None, root, frag)
                else existing,
                reference,
            )
    return changed


def reconcile_fragment(
    cfg: dict,
    ctx: dict,
    rel: "Path | str",
    existing: str,
    reference: str,
    fb: str,
    *,
    dry_run: bool = False,
    property_findings: "list[tuple[str, str]] | None" = None,
    released_conditions: "frozenset[str]" = frozenset(),
    unit: str = "",
    held: bool = False,
) -> str:
    """Bring a kept fragment on disk to the manifest, in place.

    The author's file is the base, and jm's parts are reconciled into it,
    each where it stands: the doc slots, a binding the manifest has gained
    (gh-440), the bindings with no authoring path (gh-767), the enum tables
    (gh-1273), the object struct's jm fields and the dealloc lines that
    free them (gh-2227), the constructor (gh-2555), and the functions jm
    owns outright (`_object.jm_owned_functions`). Everything else in the
    file -- a static helper, a comment, a ``#define``, a hand-added binding
    -- is the author's text, and is left byte for byte where it is.

    The one reconcile of a kept fragment: `jm apply` runs it over every
    fragment (`refresh_module_fragment_docs`), and every member verb over
    the fragments it touches (`_object._regenerate_module_now`, gh-2918),
    so the two cannot diverge on what they keep.

    It does not say what is left different: each caller does, of the file
    it leaves behind (`warn_fragment_drift`, gh-3011).

    Parameters
    ----------
    cfg : dict
        The project manifest.
    ctx : dict
        The fragment's component context (`build_component_ctxs`).
    rel : Path or str
        The fragment's path as the messages name it.
    existing : str
        The fragment on disk.
    reference : str
        A fresh render of the fragment from *ctx*.
    fb : str
        The fragment rendered from the fallback context (no header docs),
        which tells jm's own generic doc text from the author's.
    dry_run : bool
        Compute without refusing (`status`), as for
        `refresh_module_fragment_docs`.
    property_findings : list, optional
        Receives each property wrapper that ignores a declared status
        (gh-2538).
    released_conditions : frozenset of str
        The warning conditions this command released (gh-2827), whose
        constructor block is jm's to drop.
    unit : str, optional
        Every fragment of the module as jm renders it
        (`_object.module_enum_c`), whose enum names this one follows
        (`_enumc.migrate`, gh-2948). *reference* alone when omitted.
    held : bool, optional
        jm may not write this file (`status_allow`), so what the text here
        would be is computed and thrown away: nothing is refused.

    Returns
    -------
    str
        The reconciled fragment text.
    """
    from . import _object as O

    from . import _config as C

    comp = ctx.get("frag_id", ctx["component"])
    _rel = rel
    # gh-2948: first, so every step below meets the names the render has.
    existing, _renamed = _enumc.migrate(existing, unit or reference)
    if _renamed:
        print(
            f"  update  {_rel}: enum names "
            + ", ".join(f"{o} -> {n}" for o, n in _renamed)
        )
    # gh-2948: asked of the file as it was, before a splice can add what a
    # body that changes shape would be read against. A `generated` fragment
    # is rendered whole, so none of it is the author's to protect.
    if ctx.get("fragment_kind") != C.FRAGMENT_GENERATED and not held:
        _blocked = enum_blockers(existing, reference)
        if _blocked and not dry_run:
            raise _report.Refusal(
                "\n".join(
                    [f"{_rel}: {_b}" for _b in _blocked] + [ENUM_KEPT_FIX]
                )
            )
    _reclaimed: list[str] = []
    # gh-1191: a manifest `doc` is the author's declaration of what
    # this text is, so a fragment slot that disagrees is stale rather
    # than hand-written. Without this an EDIT to one reached the
    # `.pyi` and stopped — jm had the corrected text and declined to
    # write it, and `apply` said nothing.
    _authored = manifest_documented(cfg, ctx["component"], comp)
    updated = transplant_docs(
        existing,
        reference,
        fb,
        _reclaimed,
        authored=_authored,
        # gh-2401: the render's own predicate, asked of the
        # manifest's prose (`_stubs.MANIFEST_CLASS_DOC_INPUTS`),
        # not a second, narrower reading of the manifest.
        authored_tp_doc=ctx["tp_doc_declared"],
    )
    # gh-440: a new method/property added to the manifest since this
    # fragment was last generated is missing entirely -- splice it in
    # additively rather than requiring delete-and-recreate.
    updated = transplant_missing_bindings(updated, reference)
    # gh-767: repair the one class of drifted binding that has no
    # authoring path (`*_max_out`) before reporting the rest, so a
    # member jm can and does fix is not also warned about.
    updated, _fixed = refresh_glue_bindings(updated, reference)
    for _name in _fixed:
        print(f"  update  {_rel}: {_name} binding arity")
    # gh-2948: asked before the refresh, while the table is the old size.
    for _fn, _tab in enum_unfollowed(updated, reference):
        _report.warn(
            f"{_rel}: `{_fn}` reads `{_tab}`, which gained choices, and jm's"
            " range check is not in it as jm wrote it -- it is left as it"
            " is, so it may refuse them",
            gates=False,
        )
    # gh-1273: the `[[enum]]` tables, on the same licence -- jm owns
    # every byte of them and there is nothing in one to author, so a
    # frozen table is stale rather than hand-written. Loud for the
    # same reason the reclaim above is: the diff is right there.
    updated, _etabs, _emsgs = refresh_enum_tables(updated, reference)
    for _tab, _old, _new in _etabs:
        # What changed, not how many: `(3 -> 3 value(s))` is what a
        # reorder prints, and it reads as a no-op on the one change
        # that is dangerous.
        _added = _new[len(_old) :] if _new[: len(_old)] == _old else []
        _what = "+" + ", ".join(_added) if _added else "now " + ", ".join(_new)
        if _old == _new:
            _what = "constants and bounds"  # gh-2948
        print(f"  update  {_rel}: enum table {_tab} ({_what})")
        # A value APPENDED keeps every existing int meaning what it
        # meant; anything else silently re-numbers data already
        # written by the C, which the `[[enum]]` contract forbids
        # (order IS the int) and jm cannot undo by rewriting a table.
        # With `enumerators` the int is the constant, not the position.
        if _new[: len(_old)] != _old and _enumc.family(_tab)[0] not in (
            _file_scope_decls(reference)
        ):
            _report.warn(
                f"{_rel}: {_tab} changed by more than an append "
                f"({_old} -> {_new}) -- every C int already stored "
                "against the old order now means something else. "
                "`jm status` does not report this once it is written",
                # gh-1922: not marked `!`. No `status` row carries it: this
                # apply rewrites the table, and `--check` then passes. A
                # detector of its own is filed as gh-2941.
                gates=False,
            )
    if _emsgs:
        print(
            f"  update  {_rel}: refreshed enum choices in the "
            f"refusal for {', '.join(sorted(set(_emsgs)))}"
        )
    # gh-871: the reclaim is unconditional now, so it is also loud.
    # This is the whole safety story for overwriting a docstring
    # somebody may have hand-edited: it is named, in the same place a
    # repaired arity is named, and the diff is right there.
    #
    # gh-1288 widened the population from glue to every slot whose
    # text jm cannot prove it wrote, so the wording dropped
    # "jm-owned" -- it was accurate while only glue could appear here
    # and would now be a claim about text that may be the author's.
    # It names the source instead, which is the actionable half: the
    # header is where the prose has to change.
    if _reclaimed:
        print(
            f"  update  {_rel}: docstring(s) rewritten from the "
            f"header for {', '.join(sorted(set(_reclaimed)))}"
        )
    # gh-3011: what is still different is reported by the caller, once the
    # file is written (`warn_fragment_drift`). Reported from here, mid-way,
    # it named a teardown and a record that the steps below then rewrite,
    # as a `--check` failure `status` did not have.
    # gh-541: the teardown wrappers are manifest-derived, not
    # hand-owned, once [<obj>.destroy] exists. transplant_missing_
    # bindings above is additive by name, so it adds the alias ROW but
    # leaves a pre-existing `<Obj>_destroy`/`<Obj>_exit` body swallowing
    # the status — the exact silent revert this feature exists to
    # prevent. Overwrite those two from the reference. Scoped to
    # declaring objects, so every other fragment is untouched.
    # gh-2055: and every record dtype builder, on the same licence
    # -- it is the declared columns and nothing else, so a kept one
    # describes the old element while the contract asserts the new.
    # The one list is `_object.jm_owned_functions`, which the
    # regenerate path reads too. gh-2187: a teardown jm wrote for
    # the other lending status is on it, where this struct carries
    # what the render's body needs -- reconciled just below.
    # gh-2227: first the struct's jm fields, so every body restored
    # below -- a parking teardown, the dealloc releasing an owner,
    # a wrapper transplanted above -- finds the fields it uses.
    updated, _added, _removed = O.reconcile_struct_fields(
        updated, reference, ctx["Component"]
    )
    if _added or _removed:
        print(
            f"  update  {_rel}: object struct fields"
            + (f" +{', +'.join(_added)}" if _added else "")
            + (f" -{', -'.join(_removed)}" if _removed else "")
        )
    # tp_dealloc releases what those fields hold, and only its
    # lines that read them are jm's: an older fragment frees its own
    # buffers there, which its kept wrappers still fill.
    updated, _freed = O.reconcile_dealloc(
        updated, reference, ctx["ComponentW"]
    )
    if _freed:
        print(f"  update  {_rel}: {ctx['ComponentW']}_dealloc")
    # gh-2555 / gh-2827: the kept constructor, through the one
    # reconcile a member verb runs too (`reconcile_constructor`).
    updated = reconcile_constructor(
        _rel, updated, reference, released_conditions=released_conditions
    )
    _was = O._extract_c_function_bodies(updated)
    _own_names = O.jm_owned_functions(
        cfg, ctx, reference, kept=_was, into=updated
    )
    if _own_names:
        _ref_funcs = O._extract_c_function_bodies(reference)
        _own = {n: _ref_funcs[n] for n in _own_names if n in _ref_funcs}
        if _own:
            # Whole, by name: these are jm's outright, and the stream glue
            # is exactly what `_restore_c_function_bodies` declines to
            # restore (gh-2918).
            updated = O.replace_functions(updated, _own)
        # gh-2918: a record wrapper jm owns (gh-2889) builds its rows into
        # the file-scope descriptor beside it, so the descriptor -- its
        # fields, its arity -- is the same declaration and moves with it;
        # kept, the new wrapper filled a table of the old columns.
        for _n in _own:
            _new_desc = _record.find_descriptor(reference, _n)
            _old_desc = _record.find_descriptor(updated, _n)
            if (
                _new_desc
                and _old_desc
                and _old_desc != _new_desc
                and updated.count(_old_desc) == 1
            ):
                updated = updated.replace(_old_desc, _new_desc, 1)
                print(f"  update  {_rel}: record descriptor {_n}")
        # Loud, as the enum tables above are: a builder that moves is
        # a binding that now accepts different rows. Compared as
        # tokens, so a formatted fragment is not "changed" by layout.
        for _n in _record.dtype_builders(reference):
            if _n in _was and _n in _own:
                if _norm_unit(_was[_n]) != _norm_unit(_own[_n]):
                    print(f"  update  {_rel}: record dtype {_n}")
    # gh-2538: a kept property wrapper is the author's, so one that
    # drops a status the manifest declares -- a getter_status read,
    # a setter's `error` -- would compile, pass, and never raise.
    # jm cannot tell its own old render from an edit by reading the
    # text, so it does not rewrite the wrapper: it refuses, naming
    # the delete-and-reapply that hands the unit back to jm.
    _breaks = property_status_breaks(updated, reference)
    if property_findings is not None:
        property_findings += [(Path(_rel).as_posix(), _b) for _b in _breaks]
    _breaks = [f"{_rel}: {_b}" for _b in _breaks]
    if _breaks and not dry_run:
        raise _report.Refusal("\n".join([*_breaks, PROPERTY_STATUS_FIX]))
    # gh-404: a serializable object whose sacred fragment predates the
    # flag (or was hand-written) lacks the state triplet — inject it.
    # (Usually already covered by the general splice above, since the
    # triplet is part of the same rendered reference; kept as a
    # redundant, idempotent safety net.)
    if C.is_serializable(cfg, comp):
        from ._context._methods import serializable_triplet_parts

        wp = (
            f"{ctx['Component']}Obj"
            if C.is_no_state(cfg, comp)
            else ctx["Component"]
        )
        c_funcs, pmd, _ = serializable_triplet_parts(
            comp,
            ctx["Component"],
            wp,
            csym=ctx["csym"],
            status_errors=C.set_state_status_errors(cfg, comp),
        )
        updated = transplant_state_triplet(updated, c_funcs, pmd)
    return updated


#: gh-2538: a property's getter or setter wrapper, by function name.
_PROP_UNIT_RE = re.compile(r"_(?:get|set)prop_\w+$")

#: The status a jm-rendered property wrapper tests: ``int _rc = <fn>(``.
_STATUS_CALL_RE = re.compile(r"\bint\s+_rc\s*=\s*(\w+)\s*\(")


def property_status_breaks(existing: str, reference: str) -> "list[str]":
    """Property wrappers on disk that ignore a status the manifest declares.

    gh-2538. In a fresh render a ``getter_status`` getter and a setter
    declaring ``error`` (gh-2182) both call their C function as
    ``int _rc = <fn>(...)`` and raise on a non-zero one. A sacred fragment
    keeps every wrapper body it finds, jm's old render or the author's
    alike -- the text cannot say which, so jm does not guess. One that
    does not use *fn*'s return as a status -- it reads a member or an
    expression, calls *fn* as a bare statement, or (a getter) calls it in
    the one-argument value shape -- would compile against an old prototype
    or fail on the new one, and in neither case raise: the conversion the
    manifest declares silently does nothing. Each such wrapper is named, and
    `apply` refuses with `PROPERTY_STATUS_FIX`.

    Read on comment- and string-masked code (`_code_mask`), so prose about
    the call is not the call. A wrapper the fragment does not have yet is
    not a finding: `transplant_missing_bindings` adds it.

    Examples
    --------
    >>> ref = ("static int\\nO_setprop_a(O *self, PyObject *v, void *c)\\n"
    ...        "{\\n    int _rc = o_set_a(self->handle, 1);\\n"
    ...        "    return _rc;\\n}\\n")
    >>> mine = ref.replace("int _rc = o_set_a(self->handle, 1);",
    ...                    "o_set_a(self->handle, 1); int _rc = 0;")
    >>> property_status_breaks(ref, ref)
    []
    >>> len(property_status_breaks(mine, ref))
    1
    >>> ok = ref.replace("int _rc = o_set_a", "int rc = 7; rc =  o_set_a")
    >>> property_status_breaks(ok, ref)
    []

    A getter must pass the out-pointer too -- the value shape is a finding:

    >>> get = ("static PyObject *\\nO_getprop_b(O *self, void *c)\\n"
    ...        "{\\n    double _got = 0.0;\\n"
    ...        "    int _rc = o_get_b(self->handle, &_got);\\n}\\n")
    >>> old = get.replace("int _rc = o_get_b(self->handle, &_got);",
    ...                   "return PyFloat_FromDouble(o_get_b(self->handle));")
    >>> len(property_status_breaks(old, get))
    1
    >>> property_status_breaks(get, get)
    []
    """
    from ._object import _extract_c_function_bodies

    ref = _extract_c_function_bodies(reference)
    have = _extract_c_function_bodies(existing)
    out = []
    for name, body in ref.items():
        if not _PROP_UNIT_RE.search(name) or name not in have:
            continue
        m = _STATUS_CALL_RE.search(_code_mask(body))
        if not m:
            continue
        fn = m.group(1)
        # Used: assigned, tested, returned or passed on -- anything but a
        # bare statement. A getter's call must also pass a second argument
        # (the out-pointer): one-argument is the value shape. Not a buffer
        # view's status function (gh-2543), which takes the state alone --
        # read off the reference call, which is the shape jm renders.
        two_args = re.search(
            rf"{re.escape(fn)}\s*\((?:[^;()]|\([^;()]*\))*,", _code_mask(body)
        )
        args = (
            r"\((?:[^;()]|\([^;()]*\))*,"
            if "_getprop_" in name and two_args
            else r"\("
        )
        used = re.search(
            rf"(?:[=(!,?:]|\breturn|&&|\|\|)\s*{re.escape(fn)}\s*{args}",
            _code_mask(have[name]),
        )
        if used:
            continue
        kind = "getter_status" if "_getprop_" in name else "error"
        out.append(
            f"{name} does not test {fn}()'s return, and the manifest"
            f" declares `{kind}` on the property, so a non-zero return would"
            f" be dropped and nothing raised (gh-2538)."
        )
    return out


#: The fix `apply` names when it refuses a `property_status_breaks` finding.
#: A module fragment is sacred, so jm never rewrites a wrapper it finds; it
#: renders one that is absent, row and wrapper together.
PROPERTY_STATUS_FIX = (
    "The fragment is yours, so jm will not rewrite them: delete each"
    " wrapper and its row in the PyGetSetDef table (a writable property's"
    " getter and setter both), then re-run `jm apply` to receive jm's"
    " render; or make the wrapper raise on a non-zero return."
)


# ── what a fragment is made of (gh-1447) ─────────────────────────────────────


class UnitDiff(NamedTuple):
    """How a fragment on disk compares to a fresh render, unit by unit.

    The four numbers `status` had no way to print, and which doppler had to
    write a script to obtain before it could triage 52 fragments. Per
    fragment: 1,193 units were identical to a fresh render and ~60 were
    hand-written -- a 4% hand-written surface freezing the other 96%.
    """

    identical: tuple
    differing: tuple
    only_here: tuple
    only_rendered: tuple

    @property
    def hand_written(self) -> tuple:
        """Units that exist only on disk -- the closest thing to evidence
        of an author, and still only evidence: a unit jm STOPPED emitting
        lands here too."""
        return self.only_here


#: One C token: an identifier/keyword, a number, or a single punctuation
#: character. Enough to compare code for sameness, and deliberately not a
#: C parser -- the question is only "are these the same tokens".
_C_TOKEN_RE = re.compile(r"[A-Za-z_]\w*|\d[\w.]*|[^\sA-Za-z_0-9]")

#: The token a content-masked string or char literal collapses to.
_STR_TOKEN = '""'


def _collapse_literals(tokens: list) -> list:
    """Replace each literal with `_STR_TOKEN`, then each RUN with one.

    C concatenates adjacent string literals, and a formatter decides where
    to break a long one -- clang-format re-wraps a docstring across lines,
    so the same text is two literals on disk and one in jm's render.

    Done on the TOKEN STREAM, where a quote's role is structural: contents
    are blanked by `_code_mask`, so a literal is exactly two consecutive
    quote tokens and parity cannot be mistaken.

    It was a regex over the masked text and that was wrong in a way a
    fixture with one or two isolated literals cannot show. `"[^"]*"` can
    begin at a CLOSING quote and pair it with the next OPENING one, so in::

        char *k[] = { "a", "b", NULL };
        if (s ("f32")) x = 5;

    the parity slipped and everything between the real literals was eaten
    as if it were one -- a whole `PyArg_ParseTupleAndKeywords` body and its
    `strcmp` chain reduced to two quotes. Two fragments that differ only in
    which `sample_type` strings they accept then compared IDENTICAL, and
    `adopt --check` said `would flip` for a fragment whose flip deletes
    five accepted values (gh-1448 review, doppler `wfm_writer`).
    """
    out: list = []
    i, n = 0, len(tokens)
    while i < n:
        tok = tokens[i]
        if tok in ('"', "'") and i + 1 < n and tokens[i + 1] == tok:
            if not out or out[-1] != _STR_TOKEN:
                out.append(_STR_TOKEN)
            i += 2
            continue
        out.append(tok)
        i += 1
    return out


def _norm_unit(text: str) -> str:
    """A unit's code as a TOKEN STREAM, with comments and strings masked.

    Comments and strings go through `_code_mask` -- the masking every other
    axis in this module already uses, so a message worded differently by
    hand does not read as a code difference.

    The rest is tokenised rather than whitespace-collapsed, and that is the
    whole of gh-1448's first review. Collapsing runs of whitespace leaves
    the whitespace that is THERE: a project with
    `c_style = "clang-format"` and a GNU `.clang-format` writes
    ``foo (a, b)`` where jm's unformatted render has ``foo(a, b)``, so
    every unit of every fragment read as differing. Zero of doppler's 87
    could flip, against 46 that `status` calls byte-identical.

    Tokenising answers the question exactly. A formatter rewrites
    whitespace and line breaks; it cannot change the tokens, and string
    CONTENT -- the one thing it may re-wrap -- is masked before we get
    here. So two units with the same token stream are the same code
    whatever either side's layout.

    The alternative considered was formatting the reference through the
    project's `c_format_command`, as `apply` does before writing. Rejected
    for a failure mode it hides: `_cfmt` returns early when that command is
    not on PATH, so on any machine without the formatter installed the
    comparison would silently revert to comparing layouts -- the same bug,
    now invisible and environment-dependent. Tokens have no such mode.

    Known limit, stated rather than discovered later: a formatter
    configured to INSERT braces (clang-format's `InsertBraces`) does change
    the token stream, and such a unit would read as differing. That is a
    review, not a wrong flip.

    Examples
    --------
    >>> _norm_unit("foo(a, b);") == _norm_unit("foo (a, b) ;")
    True
    >>> _norm_unit("int x;") == _norm_unit("intx;")
    False
    """
    toks = _C_TOKEN_RE.findall(_code_mask(text))
    return " ".join(_collapse_literals(toks))


def fragment_units(text: str) -> dict:
    """Every comparable unit of a binding fragment, keyed by name.

    A unit is one wrapper FUNCTION or one dispatch TABLE -- the granularity
    a maintainer acts at, and the granularity the question "did anyone
    write this by hand" is actually asked at. Built from the primitives
    this module and `_object` already use to walk these files, rather than
    a second parser: `_extract_c_function_bodies` for the functions, and
    the same `PyMethodDef`/`PyGetSetDef` regexes the other axes walk.
    """
    from ._object import _extract_c_function_bodies

    units = {
        f"fn:{name}": _norm_unit(body)
        for name, body in _extract_c_function_bodies(
            text, require_static=False
        ).items()
    }
    mask = _code_mask(text)
    for label, array_re in (
        ("PyMethodDef", _METHODS_RE),
        ("PyGetSetDef", _GETSET_RE),
    ):
        m = array_re.search(mask)
        if m is None:
            continue
        close = _match_brace(mask, m.end() - 1)
        if close == -1:
            continue
        units[f"table:{label}"] = _norm_unit(text[m.start() : close + 1])
    return units


def render_only_adds(existing_unit: str, reference_unit: str) -> bool:
    """True when the render holds every token of the unit on disk, in order.

    Both arguments are `fragment_units` values -- normalised token streams.
    When the one on disk is a subsequence of the render, taking the render
    deletes nothing written there: the difference is code jm has ADDED
    since -- a guard, a keyword list, parentheses, braces. gh-1448 measured
    doppler's 235 differing units: 161 are this, and every unit on the
    review's list of hand bodies a flip would lose (the ``strcmp`` sentinel,
    ``mls_poly``'s default, the interleaver's ``ValueError``) removes code,
    so none of them is.

    Structural on purpose. A table of jm's known respellings was the
    alternative; it only covers what someone remembered to write down, and
    it goes stale in the direction of reporting a unit as safe.

    It is not a claim that nobody edited the unit: an author who DELETED a
    line produces the same shape. So it sorts a review, it does not replace
    one -- `adopt` still needs ``--accept-additions`` to take these.

    >>> render_only_adds("f ( a ) ;", "f ( ( a ) ) ;")
    True
    >>> render_only_adds("f ( a ) ; g ( ) ;", "f ( a ) ;")
    False
    """
    ref = iter(reference_unit.split())
    return all(tok in ref for tok in existing_unit.split())


def fragment_unit_diff(existing: str, reference: str) -> UnitDiff:
    """Compare a fragment on disk with a fresh render of it.

    **States what it observed, not why.** Every unit lands in exactly one
    of four buckets, and none of them is named for a cause: `status` used
    to sort a whole file into "you wrote them that way" by default, which
    was false for 25 of the 43 doppler fragments it said it about
    (gh-1447).
    """
    a, b = fragment_units(existing), fragment_units(reference)
    same = sorted(k for k in a.keys() & b.keys() if a[k] == b[k])
    diff = sorted(k for k in a.keys() & b.keys() if a[k] != b[k])
    return UnitDiff(
        identical=tuple(same),
        differing=tuple(diff),
        only_here=tuple(sorted(a.keys() - b.keys())),
        only_rendered=tuple(sorted(b.keys() - a.keys())),
    )
