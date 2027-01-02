"""Generate __init__.pyi type stubs for scaffolded C-extension modules.

Each module gets a stub alongside its __init__.py that mirrors every
class, method, property, and module-level function with proper Python
annotations.  The stubs are regenerated in full every time any command
mutates the module (object, method, property, function).

C-type → Python annotation rules
---------------------------------
  float / double               -> float
  *_Complex                    -> complex
  int* / uint* / size_t        -> int
  void                         -> None
  <elem_ctype>[]  (array)      -> NDArray[<numpy_dtype>]

Docstring convention
--------------------
All class docstrings use numpy-style format with ``Parameters`` and
``Examples`` sections.  The ``Examples`` section contains runnable
doctests:  ``python -m doctest -v src/<pkg>/<module>/<module>.pyi``
"""

from __future__ import annotations

import ast
import re as _re
import sys as _sys
import textwrap
from dataclasses import replace as dc_replace
from typing import Sequence

from . import _borrow
from ._perprocess import Bounded, per_process
from . import _codec as _codec
from . import _coerce
from . import _config as C
from . import _csym as CSYM
from . import _extramethods
from . import _gluedoc
from . import _outbuf
from . import _record
from . import _context as Ctx
from . import _types as T

from . import _enumc
from ._context._methods import _mo_extra_doc, enum_publication, mo_extra_sig
from ._context._diagnostics import create_raises_doc as _create_raises_doc
from ._context._diagnostics import empty_is_none_doc as _empty_is_none_doc
from ._context._diagnostics import fixed_result_ann as _fixed_result_ann
from ._context._diagnostics import optional_ann as _optional_ann
from ._context._diagnostics import raises_doc as _raises_doc
from ._context._diagnostics import warns_doc as _warns_doc
from ._context._parse import capsule_annotation
from ._context._types import _py_default, doc_default
from ._gluedoc import glue_methods, max_out_method as _max_out_method
from ._docstring import (
    defaulted_ann,
    docstring_literal,
    EnumAnn,
    enum_param_desc,
    CLASS_INDENT,
    authored_doc_lines,
    authored_docstring,
    authored_param_docs,
    authored_tags,
    scaffold_destroy_fns,
    docstring_body,
    group_paragraphs,
    class_import_line,
    ctor_demo_lines,
    ensure_np_import,
    import_demo_lines,
    method_doc,
    name_summary,
    ctor_demo_label,
    ClassParam,
    class_docstring,
    inherit_ctor_params,
    is_scaffold_doc,
    max_out_arity_key,
    max_out_is_state_only,
)
from ._keys import truthy

# ── annotation maps ──────────────────────────────────────────────────────────

# gh-1561: derived from `_types.scalar_py_annotation`, the one answer to "what
# Python type is this scalar". A hand-kept copy of it had drifted: it lacked
# `ptrdiff_t` and `long double _Complex`, so every stub default of either
# type read `...` whatever was declared.
_CTYPE_TO_PY: dict[str, str] = {
    ct: T.scalar_py_annotation(ct) for ct in T._CTYPE_META
}

_CTYPE_TO_NP: dict[str, str] = {
    "bool": "np.bool_",
    "float": "np.float32",
    "double": "np.float64",
    "float _Complex": "np.complex64",
    "double _Complex": "np.complex128",
    "int": "np.int32",
    "int8_t": "np.int8",
    "int16_t": "np.int16",
    "int32_t": "np.int32",
    "int64_t": "np.int64",
    "uint8_t": "np.uint8",
    "uint16_t": "np.uint16",
    "uint32_t": "np.uint32",
    "uint64_t": "np.uint64",
    "size_t": "np.uintp",
}

_DTYPE_TO_CTYPE: dict[str, str] = {
    "float32": "float",
    "float64": "double",
    "complex64": "float _Complex",
    "complex128": "double _Complex",
    "int8": "int8_t",
    "int16": "int16_t",
    "int32": "int32_t",
    "int64": "int64_t",
    "uint8": "uint8_t",
    "uint16": "uint16_t",
    "uint32": "uint32_t",
    "uint64": "uint64_t",
    "uintp": "size_t",
    "intp": "ptrdiff_t",
}


def _py(ctype: str) -> str:
    """Return the Python annotation string for a C type."""
    if ctype == "void":
        return "None"
    if ctype.endswith("[]"):
        # Strip all [] suffixes to handle both 1-D (float[]) and 2-D (float[][]).
        elem = ctype
        while elem.endswith("[]"):
            elem = elem[:-2]
        npt = _CTYPE_TO_NP.get(elem, "Any")
        return f"NDArray[{npt}]"
    if ctype.startswith("string_enum:"):
        return T.enum_literal(T.string_enum_choices(ctype))
    if ctype == "path":
        # gh-623: the binding coerces with PyUnicode_FSConverter, so a Path is
        # as valid as a str and the annotation must admit both. (gh-515 spelled
        # this `str` to keep `import os` out of object stubs — but _uses_os
        # emits that import on demand, and a narrow annotation made a working
        # call a type error, which is the more expensive of the two.)
        return _coerce.PATH_PY_TYPE
    if ctype == "bytes":
        # gh-565: an opaque-bytes init-param crosses as a plain `bytes`.
        return "bytes"
    return _CTYPE_TO_PY.get(ctype, "Any")


def _np(ctype: str) -> str:
    """Return the numpy dtype string for a C type (scalar or array) for NDArray hints."""
    elem = ctype
    while elem.endswith("[]"):
        elem = elem[:-2]
    return _CTYPE_TO_NP.get(elem, "Any")


# ── per-object class stub ─────────────────────────────────────────────────────


def _title(name: str) -> str:
    """The stub's class name for *name* — the same derivation the C side uses.

    gh-628: this used ``str.title()``, which lower-cases everything after each
    word's first letter, so a manifest id that already carried capitals came
    out mangled (``HalfbandDecimator`` -> ``Halfbanddecimator``) and the stub
    named a class the extension does not define. One primitive now, in
    ``_config``, beside the ``class_name`` override it falls back from.
    """
    return C.default_class_name(name)


# ── member-level merge / manual_stub splice engine (gh-428) ─────────────────
#
# A `manual_stub = true` method's C binding is entirely hand-owned (spliced
# directly into a sacred `_ext_<obj>_extra.c` fragment jm never created), so
# jm's .pyi codegen only ever knows to emit a generic placeholder for it.
# Separately, a `# jm:hand` comment directly above any class member (method
# or property, manifest-derived or not) marks that member as hand-owned with
# zero manifest declaration required -- the field-data case that motivated
# gh-428's re-scope (doppler's `Fft.execute_ci16`, a hand-added CPython
# overload with no representable manifest entry at all).
#
# Both mechanisms funnel through the same splice: this mirrors
# `_status.py::_pyi_symbols` (gh-426) -- a .pyi is valid Python, so
# `ast.parse` gives exact member text for free -- but extracts source text
# instead of just names, then transplants the old hand-written text back
# over (or, for a `# jm:hand` member with no manifest counterpart, appends
# it after) the freshly rendered class body, the same way `_object.py`'s
# `_extract_c_function_bodies`/`_restore_c_function_bodies` preserve `_ext.c`
# function bodies by name across regen. A property's getter/setter share a
# Python name (`@property def x` / `@x.setter def x`) and are always treated
# as one unit -- splicing only the getter and leaving a stale setter behind
# would be worse than not splicing at all.

_HAND_MARKER = "# jm:hand"
_MANUAL_STUB_PLACEHOLDER = "<<MANUAL_STUB>>"

#: The docstring of a `manual_stub` member's placeholder, which both stub
#: generators write (the object template's and the module stub's).
MANUAL_STUB_DOC = (
    f"{_MANUAL_STUB_PLACEHOLDER} hand-write this signature/docstring in the"
    " .pyi — jm preserves it verbatim on future regens."
)


#: `_line_starts`'s answers, keyed by the text itself (gh-2949). For one
#: command: `run_cli` empties it between commands. Bounded at 16 for a
#: process that is not (a pytest worker calling this directly): its callers
#: ask about one stub at a time, member after member, so the one in hand is
#: the newest entry and never the one evicted.
_LINE_STARTS: "dict[str, tuple[list[str], list[int]]]" = per_process(
    Bounded(16)
)


def _line_starts(text: str) -> "tuple[list[str], list[int]]":
    """*text*'s lines and the offset each starts at, computed once per text
    (gh-2949): `_node_span` is asked for every member of one stub, and
    splitting the whole stub for each made a regen quadratic in its size.
    Read-only to every caller."""
    if text not in _LINE_STARTS:
        lines = text.splitlines(keepends=True)
        starts = [0]
        for line in lines:
            starts.append(starts[-1] + len(line))
        _LINE_STARTS[text] = (lines, starts)
    return _LINE_STARTS[text]


def _node_span(text: str, node: ast.AST) -> tuple[int, int]:
    """Absolute (start, end) character offsets for *node* within *text*.

    ``ast``'s ``col_offset``/``end_col_offset`` are UTF-8 *byte* offsets
    within their line, not character offsets -- a non-ASCII character
    earlier on the line (e.g. an em dash in a docstring) throws off a naive
    character-index computation, silently swallowing or duplicating text
    after it. Each line's byte column is re-decoded back to a character
    column before combining with the (character-based) line start offset.
    """
    lines, starts = _line_starts(text)

    def _char_offset(lineno: int, byte_col: int) -> int:
        line = lines[lineno - 1]
        char_col = len(line.encode("utf-8")[:byte_col].decode("utf-8"))
        return starts[lineno - 1] + char_col

    return (
        _char_offset(node.lineno, node.col_offset),
        _char_offset(node.end_lineno, node.end_col_offset),
    )


def _member_start_node(node: ast.AST) -> ast.AST:
    """*node* itself, or its first decorator when it has any -- a
    decorator's own ``lineno``/``col_offset`` sit before the ``def`` line's,
    so a property's ``@property``/``@x.setter`` line is only captured by
    starting the span there instead of at the ``def`` keyword."""
    decorators = getattr(node, "decorator_list", None)
    return decorators[0] if decorators else node


def _member_groups(text: str) -> dict[tuple[str, str], list[ast.AST]]:
    """Map ``(ClassName, member_name) -> [FunctionDef, ...]`` for every
    class-body method/property in a `.pyi` source. A property's getter and
    setter share ``member_name`` and land in the same list -- callers must
    treat the group as one atomic unit. Best-effort: unparsable text yields
    an empty map rather than raising."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}
    groups: dict[tuple[str, str], list[ast.AST]] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                groups.setdefault((node.name, item.name), []).append(item)
    return groups


def noncontiguous_groups(text: str) -> "dict[tuple[str, str], list[str]]":
    """Same-named members of one class that are NOT written consecutively.

    gh-1092. Empty is the invariant, and every consumer of
    :func:`_member_groups` depends on it without saying so.

    A group exists because one member name can legitimately carry several
    definitions — a property's getter and setter, an ``@overload`` run — and
    those are always written **consecutively**. :func:`_group_span` bakes that
    in: it returns ``min(starts), max(ends)``, one interval covering the whole
    group. When the definitions are consecutive that interval is exactly them.
    When they are not, it also covers whatever sits between, and
    :func:`_splice_hand_owned` replaces that whole interval — deleting an
    unrelated member that merely had the bad luck to be written in the middle.

    The only way two definitions of one name end up apart is a **collision**:
    two different things claiming one member. So this answers both questions at
    once — it is the condition that makes the span unsafe, and it is the
    condition that means the stub declares one name twice.

    Returns
    -------
    dict
        ``{(ClassName, member): [names trapped between]}``. The trapped list
        is what makes the failure legible: it names what would be deleted, not
        merely that something would be.

    Examples
    --------
    A property's getter and setter are consecutive, so not a collision:

    >>> src = '''class A:
    ...     @property
    ...     def g(self) -> int: ...
    ...     @g.setter
    ...     def g(self, v: int) -> None: ...
    ... '''
    >>> noncontiguous_groups(src)
    {}

    Two claims on one name, with a member between them:

    >>> src = '''class A:
    ...     def m(self) -> int: ...
    ...     def other(self) -> None: ...
    ...     def m(self) -> int: ...
    ... '''
    >>> noncontiguous_groups(src)
    {('A', 'm'): ['other']}

    Unparsable text yields the invariant rather than raising, matching
    :func:`_member_groups` — a stub that is not valid Python is a different
    problem, reported elsewhere.

    >>> noncontiguous_groups("class A:\\n  def (")
    {}
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}
    out: "dict[tuple[str, str], list[str]]" = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        # Index every member definition in body order, then ask whether the
        # indices for one name form an unbroken run. Positions, not offsets:
        # a decorator or a docstring between two defs changes offsets without
        # changing adjacency, and only adjacency is the question.
        seen: "dict[str, list[int]]" = {}
        at: "dict[int, str]" = {}
        for i, item in enumerate(node.body):
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                seen.setdefault(item.name, []).append(i)
                at[i] = item.name
        for name, idxs in seen.items():
            if len(idxs) < 2 or idxs[-1] - idxs[0] == len(idxs) - 1:
                continue
            between = [
                at[i]
                for i in range(idxs[0] + 1, idxs[-1])
                if i in at and at[i] != name
            ]
            out[(node.name, name)] = between
    return out


def _group_span(text: str, nodes: list[ast.AST]) -> tuple[int, int]:
    """Combined (start, end) offset spanning every node in *nodes* (a
    property's getter + setter), decorators included."""
    starts = [_node_span(text, _member_start_node(n))[0] for n in nodes]
    ends = [_node_span(text, n)[1] for n in nodes]
    return min(starts), max(ends)


def _group_start_lineno(nodes: list[ast.AST]) -> int:
    return min(_member_start_node(n).lineno for n in nodes)


def _line_start_offset(text: str, lineno: int) -> int:
    """Absolute character offset of the start of 1-indexed *lineno*."""
    lines = text.splitlines(keepends=True)
    return sum(len(line) for line in lines[: lineno - 1])


def _import_bindings(text: str) -> dict[str, ast.stmt]:
    """Map each name a top-level import binds to its import node.

    ``import numpy as np`` -> ``np``; ``import os`` -> ``os``;
    ``import a.b.c`` -> ``a`` (the bound top name); ``from m import X`` -> ``X``;
    ``from m import X as Y`` -> ``Y``. A single node may bind several names.
    Best-effort: unparsable text yields an empty map.
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}
    out: dict[str, ast.stmt] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                out[alias.asname or alias.name.split(".")[0]] = node
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                out[alias.asname or alias.name] = node
    return out


def _referenced_names(block_text: str) -> set[str]:
    """Every bare name referenced inside a transplanted member block.

    The block is class-body-indented (``    def …``), so it is dedented before
    parsing. Collecting ``ast.Name`` ids captures both a direct reference
    (``Sequence``) and the root of an attribute chain (``np`` in ``np.float64``,
    since walking the ``Attribute`` reaches its ``Name`` value). Best-effort.
    """
    try:
        tree = ast.parse(textwrap.dedent(block_text))
    except SyntaxError:
        return set()
    return {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}


def _imports_for_hand_members(
    old_text: str, new_text: str, hand_blocks: list[str]
) -> list[str]:
    """Verbatim import lines a transplant needs but the fresh render lacks.

    gh-557: ``_splice_manual_stub_bodies`` carries a ``# jm:hand`` member's text
    but not the top-of-file import it references, so a hand stub using a
    non-builtin name (e.g. ``Sequence``) lost ``from collections.abc import
    Sequence`` on the next apply and left an unresolved name. This returns the
    old import lines to reinstate, bounded on both sides: only imports a
    transplanted member actually references, and only ones the fresh render
    does not already emit (so an import jm legitimately dropped is not
    resurrected).
    """
    referenced: set[str] = set()
    for block in hand_blocks:
        referenced |= _referenced_names(block)
    if not referenced:
        return []
    old_imports = _import_bindings(old_text)
    already = set(_import_bindings(new_text))
    nodes: list[ast.stmt] = []
    seen: set[int] = set()
    for name in referenced:
        node = old_imports.get(name)
        if node is None or name in already or id(node) in seen:
            continue
        seen.add(id(node))
        nodes.append(node)
    nodes.sort(key=lambda n: n.lineno)
    return [old_text[slice(*_node_span(old_text, n))] for n in nodes]


def _inject_imports(text: str, imports: list[str]) -> str:
    """Insert *imports* after the last existing top-level import in *text*.

    Falls back to after the first line (the header comment) when the stub has
    no imports at all, which for a generated stub does not occur but keeps the
    helper total.
    """
    if not imports:
        return text
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return text
    last_end = None
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            last_end = _node_span(text, node)[1]
    block = "\n".join(imports)
    if last_end is None:
        nl = text.find("\n")
        cut = nl + 1 if nl != -1 else len(text)
        return text[:cut] + block + "\n" + text[cut:]
    return text[:last_end] + "\n" + block + text[last_end:]


def _hand_marker_start(lines: list[str], member_lineno: int) -> int | None:
    """1-indexed line number of the ``# jm:hand`` marker immediately above
    *member_lineno* (skipping at most one blank separator line), or None."""
    idx = member_lineno - 2  # 0-indexed line just above the member
    if idx < 0:
        return None
    if lines[idx].strip() == "":
        idx -= 1
        if idx < 0:
            return None
    return idx + 1 if lines[idx].strip() == _HAND_MARKER else None


#: A ``def`` opening a class member, matched on raw text rather than through
#: `ast`. Only ever used on a stub that has *already* failed to parse, where
#: there is nothing else to read — see :func:`hand_owned_at_risk`.
_DEF_LINE = _re.compile(r"^[ \t]*(?:async[ \t]+)?def[ \t]+(\w+)[ \t]*\(")


def hand_owned_at_risk(cfg: dict, text: str) -> list[str]:
    """Names of hand-owned members recoverable from an **unparseable** stub.

    gh-785. When `ast.parse` fails there is no member map, so
    :func:`_splice_hand_owned` transplants nothing and every hand-written
    member in the file is discarded by the next render. jm can still say
    *what* is being discarded, because both ownership marks survive in plain
    text: ``# jm:hand`` is a comment, and a ``manual_stub`` member's name is
    in the manifest.

    Deliberately a **text** scan. Every structural tool jm has for a ``.pyi``
    starts with `ast.parse`, and the whole point of this function is the case
    where that has already raised — a tolerant re-parse would be a second,
    weaker implementation of the member map that only ever runs on input the
    first one rejected.

    Returns bare member names, not ``Class.member`` pairs: the class a
    ``def`` belongs to is exactly the structure that was lost. A name is
    listed once however many classes declare it, which is the honest
    precision for a file jm cannot read.

    Parameters
    ----------
    cfg : dict
        The manifest, for the ``manual_stub`` declarations.
    text : str
        The old stub source, known not to parse.

    Returns
    -------
    list of str
        Sorted member names. Empty when the broken stub held nothing
        hand-owned — the case where regenerating over it costs nothing and
        should stay quiet.
    """
    lines = text.splitlines()
    manual_names = {name for _cls, name in _manual_stub_pairs(cfg)}
    # Where each member's text starts, so a manual_stub member can be asked
    # whether it still carries the placeholder (nothing to lose) or has been
    # hand-filled (everything to lose).
    starts = [
        (i, m.group(1))
        for i, line in enumerate(lines)
        if (m := _DEF_LINE.match(line))
    ]
    at_risk: set[str] = set()
    for pos, (idx, name) in enumerate(starts):
        end = starts[pos + 1][0] if pos + 1 < len(starts) else len(lines)
        if _hand_marker_start(lines, idx + 1) is not None:
            at_risk.add(name)
        elif (
            name in manual_names
            and _MANUAL_STUB_PLACEHOLDER not in "\n".join(lines[idx:end])
        ):
            at_risk.add(name)
    return sorted(at_risk)


def parse_error(text: str) -> SyntaxError | None:
    """The `SyntaxError` a ``.pyi`` source raises, or None if it parses.

    One place asks this question, so the apply-time warning and the
    ``jm status`` section cannot disagree about whether a given file is
    readable. Blank or whitespace-only text is *not* a failure: a stub that
    has not been written yet is the first-render case, not a broken one.
    """
    if not text.strip():
        return None
    try:
        ast.parse(text)
    except SyntaxError as exc:
        return exc
    return None


def describe_unparseable(
    cfg: dict, text: str, where: str = "the stub"
) -> str | None:
    """The gh-785 report for *text*, or None when there is nothing to say.

    Returns None both when the stub parses and when it does not parse but
    holds nothing hand-owned — in the second case the fresh render is a
    clean repair and announcing it would train the reader to skip the
    message that matters.
    """
    exc = parse_error(text)
    if exc is None:
        return None
    lost = hand_owned_at_risk(cfg, text)
    if not lost:
        return None
    lines = text.splitlines()
    offending = (
        lines[exc.lineno - 1].strip()
        if exc.lineno and exc.lineno <= len(lines)
        else ""
    )
    return (
        f"{len(lost)} hand-written .pyi member(s) will not survive this "
        "render.\n"
        f"  {where}:{exc.lineno}: {exc.msg}\n"
        + (f"    {offending}\n" if offending else "")
        + "  jm finds a stub's members with `ast`, so a stub it cannot parse "
        "has none to\n  find and the fresh render replaces them:\n"
        + "".join(f"    - {name}\n" for name in lost)
        + "  Fix the syntax error first and every one of them is preserved. "
        "Recover them\n  from version control, or paste them back once the "
        "stub parses again."
    )


def _manual_stub_pairs(cfg: dict) -> set[tuple[str, str]]:
    """``{(ClassName, method_name)}`` for every hand-owned stub member.

    Every ``manual_stub = true`` entry in the manifest, **and the classes that
    inherit it** — which is the half gh-1185 was missing.

    A view is a second class over the same core, so the renderer emits the
    member for it too, placeholder and all. This set is what the splice reads
    to decide which members to carry across from the old stub, and it named
    the declaring object only. The two therefore disagreed by construction:
    `<<MANUAL_STUB>>` was written for ``Peek.gain2`` and nothing recognised
    ``Peek.gain2`` as hand-owned, so the old text was not carried, the
    placeholder stood, and the gh-765 guard refused the write — correctly,
    about a loss the caller had just caused.

    Measured on the repro: the fresh render placed a placeholder at
    ``[('O', 'gain2'), ('Peek', 'gain2')]`` while this returned
    ``{('O', 'gain2')}``. The guard was right; the disagreement was the bug.

    A view's own ``methods`` entry wins over the inherited one (gh-1011's
    override), and an excluded member is not the view's at all.
    """
    pairs: set[tuple[str, str]] = set()
    for comp in C.components(cfg):
        Component = C.resolved_class_name(cfg, comp)
        declared = {
            m["name"]
            for m in C.methods(cfg, comp)
            if truthy(m.get("manual_stub"))
        }
        pairs |= {(Component, name) for name in declared}
        for v in C.views(cfg, comp):
            cls = v.get("class_name")
            if not cls:
                continue
            excluded = set(v.get("exclude_methods") or [])
            own = {m["name"]: m for m in C.view_methods(v)}
            for name in declared | set(own):
                if name in excluded:
                    continue
                entry = own.get(name)
                if entry is not None:
                    if truthy(entry.get("manual_stub")):
                        pairs.add((cls, name))
                elif name in declared:
                    pairs.add((cls, name))
    return pairs


def _placeholder_members(text: str) -> set[tuple[str, str]]:
    """``(ClassName, member_name)`` for every member still carrying the
    unfilled ``<<MANUAL_STUB>>`` placeholder as its body.

    Keyed on the pair, never on the bare name: two classes in one stub can
    both declare ``execute``, and a name-level comparison would let a
    legitimately-still-placeholder member on one class vouch for a member on
    the other that just lost its content. That is the failure-open shape this
    whole check exists to close.
    """
    out: set[tuple[str, str]] = set()
    for key, nodes in _member_groups(text).items():
        start, end = _group_span(text, nodes)
        if _MANUAL_STUB_PLACEHOLDER in text[start:end]:
            out.add(key)
    return out


def placeholder_regressions(old_text: str, new_text: str) -> list[str]:
    """``Class.member`` for each member that carried hand-written content in
    *old_text* and comes back as the bare placeholder in *new_text*.

    gh-765: content loss of exactly this shape was observed once in ~14
    identical runs of `jm apply` on doppler — `execute_ctrl_max_out` and
    `delay_max_out` in `resample.pyi` both replaced by the placeholder, with
    the same code and the same input that produced a clean tree the other
    thirteen times. Six fixed `PYTHONHASHSEED` values did not reproduce it,
    so the trigger is order- or environment-dependent and may never be found.

    This is the durable answer to that, and it is deliberately a *check* on
    the outcome rather than a fix for any particular cause: whatever makes
    the transplant miss — an unsorted traversal, a scratch/real race, a `cfg`
    read while a manifest fragment was mid-write and so missing the
    `manual_stub` entry that marks the member hand-owned — the loss has the
    same signature at the end, and jm can refuse to write it.

    A stub the transplant simply does not reach is exactly the dangerous
    case, since :func:`_splice_manual_stub_bodies` returns the fresh render
    untouched whenever it recognises nothing. So this compares the *final*
    text against the old file rather than instrumenting the splice, and it is
    called on every path out.

    Silent on a first render (no *old_text*) and on a newly declared
    ``manual_stub`` method, both of which introduce a placeholder correctly:
    only a member that demonstrably *had* content is reported.
    """
    if not old_text.strip() or _MANUAL_STUB_PLACEHOLDER not in new_text:
        return []
    old_placeholders = _placeholder_members(old_text)
    old_members = set(_member_groups(old_text))
    lost = [
        f"{cls}.{name}"
        for cls, name in _placeholder_members(new_text)
        if (cls, name) in old_members and (cls, name) not in old_placeholders
    ]
    return sorted(lost)


def _splice_manual_stub_bodies(
    cfg: dict, old_text: str, new_text: str, *, path=None
) -> str:
    """Preserve every hand-owned member of *old_text*, refusing to lose one.

    The transplant itself is :func:`_splice_hand_owned`; this wraps it in the
    gh-765 check. The wrapper exists because the splice has four exits — two
    of them the "I recognised nothing, keep the fresh render" early returns
    that are precisely how content goes missing — and a guard that has to be
    repeated at each one is a guard that will eventually be forgotten at a
    fifth. Checking the outcome once, here, also means all seven callers
    (`_apply`, `_glue`, `_object`, `_method`, `_bind`, `_remove`, and this
    module) are covered by construction rather than by each remembering.

    Raises ``ValueError`` rather than warning: the stub is jm-owned and
    drift-gated, so a caller who restores the lost text by hand has `jm
    status` call it drift and the next `apply` strip it again. There is no
    downstream recovery, which is the same reason gh-426's dropped-symbol
    check is non-suppressible.

    gh-1185: the message this raises used to assert the failure was gh-765's
    *intermittent* one and tell the reader to re-run. That is advice no re-run
    can act on when the cause is deterministic — a member the renderer marks
    as a placeholder while :func:`_manual_stub_pairs` does not count it
    hand-owned — and "expected, just re-run" on a failure is how a papercut
    survives releases. It now names both causes and says how to tell them
    apart: the deterministic one repeats.

    gh-785 is the sibling case and gets the **opposite** handling. When the
    old stub does not parse there is no member map, so the check above has
    nothing to compare and passes: `_placeholder_members(old_text)` and
    `_member_groups(old_text)` are both empty, and every `lost` candidate is
    filtered out by `(cls, name) in old_members`. Refusing there would be
    wrong anyway — a stub that is not valid Python is itself broken, and
    regenerating it is the repair — so this says what the repair costs and
    proceeds. `path` only names the file in that message; the splice does not
    read it.
    """
    collided = noncontiguous_groups(new_text)
    if collided:
        raise ValueError(
            "refusing to write a stub that declares one member twice:\n"
            + "".join(
                f"  {cls}.{name} is declared twice"
                + (
                    f", with {', '.join(between)} written between them\n"
                    if between
                    else "\n"
                )
                for (cls, name), between in collided.items()
            )
            + "This is gh-1092. Two different sources claim one member name —\n"
            "typically a [[<obj>.methods]] entry named after something jm now\n"
            "generates itself, such as the `<m>_max_out` bound that comes with\n"
            "a variable_output method's out= buffer (gh-1079). Drop the entry:\n"
            "jm declares that member, so the manual_stub is describing a\n"
            "binding it no longer owns.\n"
            "\n"
            "Nothing has been written. Left alone this is not cosmetic — the\n"
            "members listed above as written between are deleted from the\n"
            "stub while staying in the binding, so a type checker rejects a\n"
            "call that works.\n"
        )
    report = describe_unparseable(
        cfg, old_text, where=str(path) if path else "the previous stub"
    )
    if (
        report
    ):  # Its own block rather than a `_report.warn` mark. The two weights
        # answer "will `jm status --check` fail on this?", and after this
        # write the answer is no: the stub jm is about to lay down parses, so
        # the condition is gone and a `!` would be a claim the next status run
        # contradicts. `jm status` carries the gate, where the finding is
        # still live and still recoverable.
        print(f"\nWARNING: {report}", file=_sys.stderr)
    out = _splice_hand_owned(cfg, old_text, new_text)
    lost = placeholder_regressions(old_text, out)
    if lost:
        raise ValueError(
            "refusing to write a stub that would replace hand-written "
            "content with the <<MANUAL_STUB>> placeholder:\n"
            + "".join(f"  {name}\n" for name in lost)
            + "Nothing has been written, and the .pyi on disk is intact.\n"
            "\n"
            "The splice could not find those members in the existing stub, so\n"
            "the fresh render's placeholder would have replaced real text.\n"
            "Two causes, and they want opposite things:\n"
            "  * a member jm renders a placeholder for but does not count as\n"
            "    hand-owned — a manifest question, and one to report. gh-1185\n"
            "    was this: a view inheriting a `manual_stub` method.\n"
            "  * gh-765, a genuinely intermittent transplant failure, which a\n"
            "    re-run clears.\n"
            "\n"
            "Try the command once more. If it reports the same members again\n"
            "it is the first kind, and the .pyi is worth attaching to a new\n"
            "issue rather than to gh-765."
        )
    return out


def _splice_hand_owned(cfg: dict, old_text: str, new_text: str) -> str:
    """Preserve every hand-owned member of *old_text* across *new_text*'s
    fresh render.

    A ``(ClassName, member_name)`` group is hand-owned when it is EITHER
    flagged ``manual_stub`` in the manifest OR marked with a ``# jm:hand``
    comment directly above it in *old_text* -- the latter needs no manifest
    entry at all (gh-428's re-scope: a hand-added CPython overload with
    nothing to declare it against).

    A hand-owned group whose name also exists in the freshly rendered
    *new_text* (a manifest-derived member the user then hand-edited in
    place) has its rendered span replaced -- verbatim old text, marker
    comment included so the next regen still recognizes it. A hand-owned
    group with **no** counterpart in *new_text* (no manifest entry
    generates it at all) is instead appended after the last member of its
    class, so a purely hand-written addition survives even though jm never
    emits a placeholder for it to land on. Either way, a first apply (no
    prior text) or a renamed member (no matching old group) leaves the
    fresh render as-is, same limitation the `_ext.c` splicer already
    accepts for renames.
    """
    old_groups = _member_groups(old_text)
    if not old_groups:
        return new_text
    manifest_pairs = _manual_stub_pairs(cfg)
    old_lines = old_text.splitlines()

    def _block(key: tuple[str, str], nodes: list[ast.AST]) -> str:
        """Old-text span to transplant for *key*, marker line included
        when it was `# jm:hand`-marked (so the marker survives the
        transplant and next apply still recognizes it).

        Always anchored at the full start of its first line (never a
        node's mid-line column offset) -- the target replacement below
        anchors the same way, so the block supplies its own indentation
        wholesale instead of stacking on top of what's already there.
        """
        _, end = _group_span(old_text, nodes)
        member_lineno = _group_start_lineno(nodes)
        marker_lineno = _hand_marker_start(old_lines, member_lineno)
        start_lineno = (
            member_lineno if marker_lineno is None else marker_lineno
        )
        start = _line_start_offset(old_text, start_lineno)
        return old_text[start:end]

    new_groups = _member_groups(new_text)
    # gh-1997: members the fresh render types for real. A `manual_stub`
    # whose old text is still jm's own `<<MANUAL_STUB>>` placeholder has
    # nothing of the author's to keep, so when an `extra_methods` row of the
    # same name now renders the member, the row's stub stands.
    rendered_for_real = set(new_groups) - _placeholder_members(new_text)
    hand_owned: dict[tuple[str, str], str] = {}
    for key, nodes in old_groups.items():
        marked = (
            _hand_marker_start(old_lines, _group_start_lineno(nodes))
            is not None
        )
        if key in manifest_pairs or marked:
            block = _block(key, nodes)
            if (
                not marked
                and key in rendered_for_real
                and _MANUAL_STUB_PLACEHOLDER in block
            ):
                continue
            hand_owned[key] = block
    if not hand_owned:
        return new_text

    replacements: list[tuple[int, int, str]] = []
    append_by_class: dict[str, list[str]] = {}
    for key, block in hand_owned.items():
        cls, _name = key
        if key in new_groups:
            new_nodes = new_groups[key]
            _, end = _group_span(new_text, new_nodes)
            start = _line_start_offset(
                new_text, _group_start_lineno(new_nodes)
            )
            replacements.append((start, end, block))
        else:
            append_by_class.setdefault(cls, []).append(block)

    out = new_text
    if replacements:
        # Back-to-front so earlier offsets stay valid across replacements.
        replacements.sort(key=lambda r: r[0], reverse=True)
        for start, end, block in replacements:
            out = out[:start] + block + out[end:]

    if append_by_class:
        try:
            tree = ast.parse(out)
        except SyntaxError:
            return out
        insertions: list[tuple[int, str]] = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name in append_by_class:
                _, end = _node_span(out, node)
                combined = "".join(
                    f"\n\n{block}" for block in append_by_class[node.name]
                )
                insertions.append((end, combined))
        insertions.sort(key=lambda r: r[0], reverse=True)
        for offset, block in insertions:
            out = out[:offset] + block + out[offset:]

    # gh-557: reinstate any top-of-file import a transplanted hand member
    # references but the fresh render dropped (it was hand-added for that
    # member, so jm never emits it).
    out = _inject_imports(
        out,
        _imports_for_hand_members(old_text, out, list(hand_owned.values())),
    )
    return out


_ARRAY_RE = _re.compile(r"^([\w\s_]+)\[(\d+)\]$")


def _py_default_stub(ctype: str, default: str) -> str:
    """Convert a C default literal to a Python literal (stub helper).

    An absent default renders as the ``...`` sentinel rather than as the empty
    string (gh-515). Every consumer already understands ``...`` to mean "no
    literal jm can seed": the construction example is suppressed by the
    ``"..." in py_create_args`` guard, and the emitted signature stays valid
    Python. Returning the raw empty default instead produced ``x: int = `` —
    a SyntaxError that broke the whole stub for any downstream ``mypy`` run or
    ``pytest --doctest-glob='*.pyi'`` sweep.

    gh-1946: every present default is
    :func:`~just_makeit._context._types._py_default`'s answer. This was its
    branch-for-branch peer, and each fix had to land twice -- `bool`
    (gh-610), header constants (gh-1488), `str` (gh-1271), the integer
    suffixes (gh-1043), the complex parser (gh-1561) -- until the float
    branch's suffix rule was the copy neither fix reached, and ``0.1L``
    reached both stubs verbatim. What stays here is the one real
    difference: an absent default, or a type jm has no Python for, is
    ``...`` on this face.
    """
    if ctype not in _CTYPE_TO_PY or not default.strip():
        return "..."
    return _py_default(ctype, default)


def _doctest_out(ctype: str, default: str) -> str | None:
    """Expected repr from a getter call, or None if not safe for doctests.

    gh-1947: the value the getter RETURNS, which is
    :func:`~just_makeit._types.held_default_py`'s answer -- not the declared
    literal. A ``float _Complex`` given ``0.1`` prints
    ``(0.10000000149011612+0j)``, and this printed ``(0.1+0j)``, so a fresh
    scaffold's ``pytest --doctest-glob='*.pyi'`` failed.

    A float field is demonstrated only when that value is integral, the
    policy since the first stubs; every value shown is the exact one.
    """
    if _ARRAY_RE.match(ctype.strip()) or ctype not in _CTYPE_TO_PY:
        return None  # array fields: no scalar getter
    held = T.held_default_py(ctype, default)
    if held is None:
        return None
    if (
        T._CTYPE_META[ctype]["kind"] == "float"
        and not float(held).is_integer()
    ):
        return None
    return held


def _build_class_docstring(
    Component: str,
    state_vars: list,
    no_state: bool,
    init_params: list,
    import_line: str,
    py_create_args: str,
    state_docs: "dict[str, str] | None" = None,
    brief: str = "",
    authored: "list[str] | None" = None,
    custom_reset: bool = False,
    create_blk=None,
    raises: "Sequence[tuple[str, str]]" = (),
    warns: "Sequence[tuple[str, str]]" = (),
    enum_choices: "dict[str, list[tuple[str, str]]] | None" = None,
    *,
    readback_vars: list,
    ctor_names: list,
    array_args: "Sequence[tuple[str, str]]" = (),
) -> list[str]:
    """Return lines for a numpy-style class docstring (indented 4 spaces).

    *ctor_names* is the constructor's keyword list in order -- the
    ``ctor_names`` slot of `make_state_ctx`, which the binding's kwlist is
    built from -- and the ``Parameters`` section has exactly those entries
    (gh-2992). *array_args*, *init_params* and *state_vars* say what each
    one is; a name declared in none of them is an error, and a declaration
    not in *ctor_names* is not documented.

    *readback_vars* are the fields the Examples may read back at their
    declared defaults, from `class_state_vars`: not the same list, because a
    view takes its parent's arguments and hands them to a constructor jm
    never writes (gh-2959).

    *brief* — when supplied (from the create()'s ``@brief`` in the sacred
    header) — becomes the summary line in place of the generic
    ``"<Component> component."``.

    *create_blk* — the parsed create() ``DocBlock``; its ``@param`` descriptions
    document each init-param.  Per-param precedence is the manifest ``doc=``
    override, then the create ``@param``, then a generic stub. Its body
    paragraphs and block tags are the class's extended description and its
    ``Notes`` / ``Warnings`` / ``See Also`` (gh-3080), as a method's are;
    the caller has already dropped jm's own constructor note from its tags.
    Its ``@return`` is not rendered: a class has no ``Returns``.
    """
    summary = brief or f"{Component} component."
    # gh-744: this renderer is not `_docstring._numpy_sections` -- it is the
    # class docstring's own builder, and it wrapped nothing at all, which is
    # where the longest measured overflow came from (a 1222-column `@param`
    # description). gh-747: the wrapping and layout now live once, in
    # `_docstring.class_docstring`, which `_composer` and `_handle` share --
    # what stays here is deriving each parameter's type line and notes, plus
    # the Examples section, which is this producer's alone.
    # `class_runtime_doc` is derived from this function's output rather than
    # rebuilt beside it, so both faces wrap once.

    enum_choices = enum_choices or {}

    def _pdesc(
        name: str,
        manifest_doc: str,
        required: bool,
        ctype: str = "",
        rank_note: str = "",
    ) -> str:
        stub = (
            f"{name} constructor parameter (required)."
            if required
            else f"{name} constructor parameter."
        )
        is_enum = ctype.startswith("string_enum:")
        hdr = create_blk.param_desc(name) if create_blk else None
        # gh-1493: an init param's manifest `doc` through the one rule,
        # `inspect.cleandoc` -- it was passed raw, so an indented TOML
        # table's continuation lines kept their indent.
        authored = "\n".join(authored_doc_lines(manifest_doc))
        names = T.string_enum_choices(ctype) if is_enum else []
        if names:
            # gh-2379: a string-enum's header `@param` describes the C int,
            # so the choices replace it; the author's own `doc` stands, and
            # the runtime peer (`_state`) says the same sentence.
            desc = "\n".join(filter(None, [authored, enum_param_desc(names)]))
        else:
            desc = authored or hdr or stub
        # gh-2537: what a `rank = [1, 2]` array does with a 1-D input, after
        # whichever text described it -- the annotation cannot say it.
        desc = "\n".join(filter(None, [desc, rank_note]))
        # gh-901: an enum's per-choice `///<` docs, as a definition list under
        # the parameter they belong to. numpydoc has no `Choices` section, and
        # a parameter's description is free prose — so this is where a reader
        # already looks for "what may I pass", and it renders in every
        # consumer rather than needing one to understand a custom heading.
        choices = enum_choices.get(C.enum_doc_key(ctype))
        if choices:
            # The blank line is required: reST does not read a bullet
            # list that butts against the paragraph above it, so
            # without it a docs build renders one run-on sentence.
            desc += "\n\n" + "\n".join(
                f'- ``"{v}"`` — {d}' for v, d in choices if d
            )
        return desc

    # Parameters section: one entry per name in *ctor_names*, in its order
    # (gh-2992). What each says comes from where the argument is declared:
    # `--array-arg`, then init_params when present (they are what create()
    # actually takes — the #69 contract), else the state vars.
    params: dict[str, ClassParam] = {}
    for name, dt in array_args:
        params[name] = ClassParam(
            f"{name} : {_py(T._ARRAY_DTYPE[dt][0] + '[]')}",
            (_pdesc(name, "", True),),
        )
    if init_params:
        for name, ctype, dflt, *rest in init_params:
            # init_params 10-tuple minus (name, type, default) leaves rest =
            # (default_raw, real_type, real_create_fn, optional, create_fn,
            # required, doc) — optional lives at rest[3], not rest[4] (that
            # was create_fn, always falsy for a plain scalar so the "or None"
            # annotation was only silently wrong for an optional-array param).
            optional = rest[3] if len(rest) >= 4 else False
            required = rest[5] if len(rest) >= 6 else False
            manifest_doc = rest[6] if len(rest) >= 7 else ""
            rank_note = _coerce.rank_doc(
                _coerce.array_rank((name, ctype, dflt, *rest))
            )
            py_t = _py(ctype)
            if optional:
                py_t = f"{py_t} or None"
            # gh-515/gh-565: a path or bytes blob is required by construction,
            # whatever the flag says.
            if required or ctype == "path" or ctype == "bytes":
                # gh-266: no default — document it as a required parameter.
                params[name] = ClassParam(
                    f"{name} : {py_t}",
                    (_pdesc(name, manifest_doc, True, ctype, rank_note),),
                )
                continue
            if ctype.startswith("string_enum:"):
                py_d = f'"{dflt}"' if dflt else ""
            elif len(rest) > 7 and rest[7]:
                # gh-3159: a handle's default is C, named as written.
                py_d = str(rest[0])
            elif ctype in T._CTYPE_META or ctype.endswith("[]"):
                # gh-2703: a scalar's clause is a method param's (gh-2679),
                # so a `default_raw` constant -- C the signature can only
                # call `...` -- is named, as a literal `default` always was;
                # and a defaulted array's is `None`, as a method's is, not
                # the `...` its signature can only say.
                py_d = doc_default(
                    {
                        "type": ctype,
                        "default": dflt,
                        "default_raw": rest[0] if rest else "",
                    }
                )
            else:
                py_d = _py_default_stub(ctype, dflt) if dflt.strip() else ""
            # gh-515: a param with no default carries no ", default …" clause.
            # numpydoc already reads a bare `name : type` as having no default,
            # whereas the trailing `, default ` jm used to emit was neither
            # readable prose nor a literal anyone could copy into a call.
            params[name] = ClassParam(
                defaulted_ann(f"{name} : {py_t}", py_d),
                (_pdesc(name, manifest_doc, False, ctype, rank_note),),
            )
    elif state_vars and not no_state:
        for name, ctype, dflt in state_vars:
            # An array field is never a constructor argument (gh-2992).
            if _ARRAY_RE.match(ctype.strip()):
                continue
            py_t = _CTYPE_TO_PY.get(ctype, "Any")
            # gh-1488: a header constant is documented by its C name, as
            # the standalone peer in `_context/_state.py` does -- the
            # signature says `...`, and this is where that is explained.
            py_d = (
                dflt.strip()
                if T.is_c_only_default(ctype, dflt)
                else _py_default_stub(ctype, dflt)
            )
            # gh-1493: the field's manifest `doc`, as written.
            sdoc = "\n".join(
                authored_doc_lines((state_docs or {}).get(name, ""))
            )
            params[name] = ClassParam(
                # gh-2703: the one clause every face appends.
                defaulted_ann(f"{name} : {py_t}", py_d),
                (sdoc or f"{name} state variable.",),
            )

    def _close(trailer: list[str]) -> list[str]:
        """Hand summary + params + *trailer* to the shared layout (gh-747).

        ``blank_before_close`` keeps this producer's long-standing blank line
        after the ``Parameters`` block, which the other two callers do not
        emit — normalising it would rewrite the class docstring of every
        existing project for no benefit.
        """
        return class_docstring(
            summary,
            authored=authored or (),
            body=group_paragraphs(create_blk.body) if create_blk else (),
            params=[params[n] for n in ctor_names],
            raises=raises,
            warns=warns,
            tags=create_blk.tags if create_blk else (),
            trailer=trailer,
            blank_before_close=True,
        )

    # Examples section: construction + safe getter calls + reset demo
    scalar_getters: list[tuple[str, str]] = []
    if readback_vars and not no_state:
        for name, ctype, dflt in readback_vars:
            out = _doctest_out(ctype, dflt)
            if out is not None:
                scalar_getters.append((name, out))

    # Only emit a runnable construction example when every constructor
    # argument has a safe literal. An array/no-default arg renders as `...`
    # (ellipsis), which is not a valid call — emitting it would produce a
    # doctest that raises TypeError. A *required* init-param with no default
    # (gh-273) has no safe seed either, even when its type's zero literal is
    # non-empty (double -> "0.0"), so key off `required`, not the rendered
    # text. In either case skip the Examples block rather than ship a broken
    # example. (This suppression was previously only in the standalone
    # pyi_examples path; folding it here fixes the module path's latent copy
    # of the same gh-273 bug too.)
    # gh-624: a @code block on create() IS the class's example. jm's
    # synthesised "Create with defaults" demo is a fallback for a header that
    # says nothing, not something an author should have to override -- and it
    # can only ever demonstrate construction, never what the type is *for*.
    #
    # Checked before the suppression below on purpose: an object whose ctor jm
    # cannot fabricate a call for (an array arg, or a required init-param with
    # no default -- gh-273) previously got no Examples section at all, which is
    # exactly the object whose author most needs to show a real one.
    # The Examples section is passed to `class_docstring` as a ready-indented
    # trailer rather than built by it: these lines are doctests, and wrapping
    # or re-indenting them would break the very thing they assert.
    _authored = list(getattr(create_blk, "examples", None) or [])
    if _authored:
        # gh-691: the trailing blank line is load-bearing, not cosmetic. Under
        # a text-mode `.pyi` doctest run (pytest --doctest-glob='*.pyi', which
        # griffe-style consumers use) a doctest's expected output runs to the
        # next blank line -- so without one the last example swallows the
        # closing quotes AND the following declaration, and can never match.
        # The synthesised demo below has always emitted it; the authored path
        # added in gh-624 did not.
        return _close(
            ["    Examples", "    --------"]
            + [f"    {ln}".rstrip() for ln in _authored]
            + [""]
        )

    if "..." in py_create_args or Ctx._unseedable_required(init_params):
        return _close([])

    ex: list[str] = [
        "    Examples",
        "    --------",
        f"    {ctor_demo_label(init_params)}",
        "",
        *import_demo_lines(import_line),
        *ctor_demo_lines(Component, py_create_args),
    ]
    for name, out in scalar_getters[:3]:
        ex += [f"    >>> obj.get_{name}()", f"    {out}"]

    # The "reset restores defaults" demo assumes reset() restores the first
    # state var's declared default. *custom_reset* is
    # `Ctx.reset_is_authors` (gh-1882): a reset_impl (#51) may deliberately
    # preserve it, as a delay line keeps its `length`, so skip the demo.
    if scalar_getters and not custom_reset:
        first_name, first_out = scalar_getters[0]
        first_ct = next(ct for n, ct, _ in readback_vars if n == first_name)
        kind_map = {
            "float": "float",
            "double": "float",
            "float _Complex": "complex",
            "double _Complex": "complex",
        }
        kind = kind_map.get(first_ct, "int")
        set_val = (
            "0"
            if (kind == "int" and first_out != "0")
            else "42"
            if kind == "int"
            else "0.0"
            if first_out != "0.0"
            else "1.0"
        )
        ex += [
            "",
            "    Reset restores defaults:",
            "",
            f"    >>> obj.set_{first_name}({set_val})",
            "    >>> obj.reset()",
            f"    >>> obj.get_{first_name}()",
            f"    {first_out}",
        ]

    ex.append("")
    # gh-2844: an array init-param's constructor line reads `np.`.
    return _close(ensure_np_import(ex))


def class_docstring_block(
    obj: str,
    Component: str,
    state_vars: list,
    no_state: bool,
    init_params: list,
    import_line: str,
    py_create_args: str,
    *,
    csym: str,
    readback_vars: list,
    ctor_names: list,
    array_args: "Sequence[tuple[str, str]]" = (),
    doc_blocks: dict | None = None,
    manifest_doc: str = "",
    state_docs: "dict[str, str] | None" = None,
    custom_reset: bool = False,
    create_fn: str | None = None,
    raises: "Sequence[tuple[str, str]]" = (),
    warns: "Sequence[tuple[str, str]]" = (),
    enum_choices: "dict[str, list[tuple[str, str]]] | None" = None,
) -> str:
    """Assemble a component's class docstring block (the whole ``\"\"\"...\"\"\"``,
    4-space indented, ready to drop under ``class X:``).

    The single entry point for BOTH ``.pyi`` generators — the standalone
    ``COMPONENT_PYI`` template's ``<<class_docstring>>`` slot and the module
    aggregator — so the class summary and ``Parameters`` never drift between
    them (the recurring two-generator bug; see gh-446). Summary and params
    derive from the sacred ``<obj>_create`` Doxygen (``@brief`` -> summary,
    ``@param`` -> each ``Parameters`` entry) — or, when the object declares a
    ``create_fn`` override (gh-602), from *that* function's Doxygen instead,
    since it is the constructor ``tp_init`` actually calls. jm's own scaffold
    boilerplate is already filtered out of *doc_blocks* upstream
    (``_is_scaffold_brief``), so an un-enriched header falls back to the
    generic ``"<Component> component."`` and produces byte-identical output
    to the pre-unification template.

    gh-805 §F: *raises* and *warns* are the manifest-declared failure surface,
    derived once by `class_diagnostics` and passed in rather than read from a
    config here — this function has never taken a ``cfg``, and `class_runtime_doc`
    is derived from its output, so both faces get the sections from that one
    derivation for free.
    """
    create_blk = (doc_blocks or {}).get(CSYM.create_name(csym, create_fn))
    if create_blk is not None:
        # gh-3080: the note jm scaffolded on create() is C's lifecycle; the
        # Python object frees itself. Dropped here, by its exact sentence.
        create_blk = dc_replace(
            create_blk,
            tags=authored_tags(
                create_blk.tags, scaffold_destroy_fns(csym, obj)
            ),
        )
    brief = manifest_doc or (
        create_blk.brief if (create_blk and create_blk.brief) else ""
    )
    return "\n".join(
        _build_class_docstring(
            Component,
            state_vars,
            no_state,
            list(init_params),
            import_line,
            py_create_args,
            brief=brief,
            state_docs=state_docs,
            # gh-1493: the manifest `doc` is laid out as written; a header's
            # `@brief` (the fallback above) is still jm's to wrap.
            authored=authored_doc_lines(manifest_doc),
            custom_reset=custom_reset,
            create_blk=create_blk,
            raises=raises,
            warns=warns,
            enum_choices=enum_choices,
            readback_vars=readback_vars,
            ctor_names=ctor_names,
            array_args=array_args,
        )
    )


def class_diagnostics(
    cfg: dict, obj: str
) -> "tuple[list[tuple[str, str]], list[tuple[str, str]]]":
    """``(raises, warns)`` for *obj*'s class docstring, from the manifest.

    gh-805 §F. Four call sites build a class docstring from a `cfg`
    (`_glue`, `_stubs`'s module aggregator, `_object`'s ``tp_doc``, and
    `_bind`), and each would otherwise read `create_error` and `warnings` for
    itself. That is the two-generator shape gh-446 is named after — so the
    read happens once, here, and the sites pass the result through.

    Returns
    -------
    tuple
        ``(raises, warns)``, each a list of ``(class_name, description)``.
        Both empty for an object declaring neither, which is the common case
        and renders byte-identically to before gh-805 §F.
    """
    return (
        _create_raises_doc(
            C.create_error(cfg, obj),
            C.create_error_message(cfg, obj),
            # gh-2552: the text is the constructor's own when it gives one.
            why=C.object_create_why(cfg, obj),
            errno=C.create_errno(cfg, obj),  # gh-3208
        ),
        # gh-2534: the class's own properties, so a condition one of them
        # reads is documented by its Python name. `cfg` is the view overlay
        # for a view, so this is the surface the view binds.
        _warns_doc(C.warnings(cfg, obj), C.properties(cfg, obj)),
    )


def class_runtime_doc(
    obj: str,
    Component: str,
    state_vars: list,
    no_state: bool,
    init_params: list,
    import_line: str,
    py_create_args: str,
    *,
    csym: str,
    readback_vars: list,
    ctor_names: list,
    array_args: "Sequence[tuple[str, str]]" = (),
    doc_blocks: dict | None = None,
    manifest_doc: str = "",
    state_docs: "dict[str, str] | None" = None,
    custom_reset: bool = False,
    create_fn: str | None = None,
    raises: "Sequence[tuple[str, str]]" = (),
    warns: "Sequence[tuple[str, str]]" = (),
    enum_choices: "dict[str, list[tuple[str, str]]] | None" = None,
) -> list[str]:
    """The class docstring as runtime ``tp_doc`` lines (gh-642).

    Takes exactly the arguments :func:`class_docstring_block` takes and
    returns its text with the stub-only parts removed: the 4-space class
    indent and the ``\"\"\"`` delimiters. It is *derived from* that function
    rather than rebuilt beside it, which is the whole point — a class summary
    and ``Parameters`` block that agree between ``help(Obj)`` and ``Obj.pyi``
    by construction cannot drift the way the two ``.pyi`` generators once did
    (gh-446).

    The dedent is safe because the block's shape is fixed by its producer:
    line 0 is ``    \"\"\"<summary>``, the last line is ``    \"\"\"``, and every
    other non-blank line carries at least the class indent.

    Returns
    -------
    list of str
        Docstring lines with no indent and no delimiters, trailing blanks
        trimmed — ready for ``_build_ml_doc``.
    """
    lines = class_docstring_block(
        obj,
        Component,
        state_vars,
        no_state,
        init_params,
        import_line,
        py_create_args,
        doc_blocks=doc_blocks,
        manifest_doc=manifest_doc,
        state_docs=state_docs,
        custom_reset=custom_reset,
        create_fn=create_fn,
        raises=raises,
        warns=warns,
        enum_choices=enum_choices,
        csym=csym,
        readback_vars=readback_vars,
        ctor_names=ctor_names,
        array_args=array_args,
    ).split("\n")
    return docstring_body(lines, CLASS_INDENT)


#: The inputs of :func:`class_docstring_block` that carry authored text: a
#: header's Doxygen, the manifest's class `doc`, its state rows' `doc`, the
#: declared diagnostics and the enum choices. The init-params' own `doc` is
#: the fifth positional argument, cleared by :func:`_bare_init_params`.
_AUTHORED_CLASS_DOC_INPUTS = {
    "doc_blocks": None,
    "manifest_doc": "",
    "state_docs": None,
    "raises": (),
    "warns": (),
    "enum_choices": None,
}

#: Where `_config.init_params`' tuple carries the param's manifest `doc`.
_INIT_PARAM_DOC = 9


def _bare_init_params(init_params: list) -> list:
    """*init_params* with every manifest ``doc`` cleared.

    Examples
    --------
    >>> _bare_init_params([("n", "int", "0", "", "", "", False, "", False,
    ...                     "Count.", "", "")])[0][_INIT_PARAM_DOC]
    ''
    """
    return [
        (*p[:_INIT_PARAM_DOC], "", *p[_INIT_PARAM_DOC + 1 :])
        if len(p) > _INIT_PARAM_DOC
        else p
        for p in init_params
    ]


#: An init-param's own ``doc``: not a keyword of the builder but a field of
#: each row of its fifth positional argument.
INIT_PARAM_DOC_INPUT = "init_params.doc"

#: Every authored input, by name: the keywords above and the param docs.
CLASS_DOC_INPUTS = frozenset(_AUTHORED_CLASS_DOC_INPUTS) | {
    INIT_PARAM_DOC_INPUT
}

#: The inputs that are prose the MANIFEST declares for the class docstring.
#: `_docsync` replaces a sacred fragment's ``tp_doc`` whatever it holds only
#: on these (gh-1191): a declared failure or a header ``@brief`` builds the
#: block, but is no licence to overwrite a summary a human wrote there
#: (gh-805 §F's `test_a_hand_written_class_docstring_survives`).
MANIFEST_CLASS_DOC_INPUTS = frozenset(
    {"manifest_doc", "state_docs", INIT_PARAM_DOC_INPUT}
)


def class_doc_authored(
    *args,
    custom_reset: bool = False,
    inputs: "frozenset[str]" = CLASS_DOC_INPUTS,
    **kwargs,
) -> bool:
    """Whether authored *inputs* reach a class docstring (gh-2401).

    Takes exactly :func:`class_docstring_block`'s arguments, and answers by
    rendering it twice: as given, and with the *inputs* named (by default
    every one in `CLASS_DOC_INPUTS`) removed. The two differ exactly when
    some of that text reaches the ``.pyi``'s class docstring -- a manifest
    or header summary, a documented constructor parameter or state field, a
    declared ``Raises`` / ``Warns``, an enum's choices -- so the runtime
    ``tp_doc`` renders the full block from the same evidence the stub does:
    the gh-1177 question ("is anything authored") asked of the builder
    itself rather than of a list of inputs beside it.

    The one predicate for every runtime class docstring jm writes -- a
    standalone object's (`_glue.component_ctx`), a module object's and a
    view's (`_object`), `jm bind`'s -- and, asked of
    `MANIFEST_CLASS_DOC_INPUTS`, for whether `_docsync` may replace a
    sacred fragment's ``tp_doc``.

    Examples
    --------
    >>> args = ("o", "O", [("g", "double", "0.0")], False, [], "", "")
    >>> kw = {"csym": "o", "readback_vars": [], "ctor_names": ["g"]}
    >>> class_doc_authored(*args, **kw)
    False
    >>> class_doc_authored(*args, **kw, state_docs={"g": "Gain."})
    True
    >>> class_doc_authored(*args, **kw, raises=[("ValueError", "x")],
    ...                    inputs=MANIFEST_CLASS_DOC_INPUTS)
    False
    """
    # Positional, as every caller passes them: init_params is the fifth.
    bare = list(args)
    if INIT_PARAM_DOC_INPUT in inputs:
        bare[4] = _bare_init_params(bare[4])
    stripped = {
        k: v for k, v in _AUTHORED_CLASS_DOC_INPUTS.items() if k in inputs
    }
    return class_docstring_block(
        *args, custom_reset=custom_reset, **kwargs
    ) != class_docstring_block(
        *bare, custom_reset=custom_reset, **{**kwargs, **stripped}
    )


def _method_doc_lines(
    block,
    m_name: str,
    py_params: list[tuple[str, str]],
    ret_ann: str,
    override: str = "",
    raises: "list[tuple[str, str]] | None" = None,
    skeleton_fallback: bool = False,
    param_defaults: "dict[str, str] | None" = None,
    param_docs: "dict[str, str] | None" = None,
    authored_doc: str = "",
    none_when: str = "",
    ret_fields: "list[str] | None" = None,
) -> list[str]:
    """Return indented `.pyi` docstring lines for an object method.

    *none_when* is `_context._diagnostics.empty_is_none_doc` for the method,
    for the same reason as *raises* below (gh-2183); *ret_fields* is
    `_record.returns_fields`, for the same reason again (gh-2539).

    *skeleton_fallback* selects what an UNDOCUMENTED member falls back to.
    Every method caller now passes True -- object, module object and view
    alike -- because the runtime face of the same member always rendered the
    section skeleton, and a stub that collapsed to the name alone was the one
    face breaking gh-1042's "every parameter has an entry" (gh-1292). The
    summary's spelling is a separate question, answered once by
    `_docstring.name_summary` (gh-867).

    *raises* is `_context._diagnostics.raises_doc` for the method — the same
    list the standalone stub and the runtime ``PyMethodDef`` pass, because
    this is the second ``.pyi`` producer and wiring a value into one and not
    its sibling is the habit `tests/test_face_parity_gate.py` exists to catch
    (gh-869).
    """
    from ._docstring import render_numpy_doc

    return render_numpy_doc(
        block,
        m_name,
        py_params,
        ret_ann,
        override,
        indent=8,
        raises=raises,
        skeleton_fallback=skeleton_fallback,
        param_defaults=param_defaults,
        param_docs=param_docs,
        authored_doc=authored_doc,
        none_when=none_when,
        ret_fields=ret_fields,
    )


def _obj_stream_pyi(cfg: dict, obj: str) -> str:
    """Return the ``stream()`` / ``__iter__`` ``.pyi`` block for *obj*.

    Empty string when the object is not ``--streamable`` or has no resolvable
    block producer.  Reuses ``make_stream_ctx`` so the module ``.pyi`` matches
    the standalone ``component.pyi`` stub exactly (gh-203).
    """
    from ._context import make_stream_ctx

    Component = C.resolved_class_name(cfg, obj)
    return make_stream_ctx(
        obj,
        Component,
        Component,
        methods=C.methods(cfg, obj),
        arg_type=C.arg_type(cfg, obj),
        return_type=C.return_type(cfg, obj),
        **C.stream_options(cfg, obj),
    )["pyi_stream_methods"]


def _obj_stub(cfg: dict, obj: str, pkg: str = "", module: str = "") -> str:
    # gh-1591: every C name this stub reads a doc block by derives here --
    # the parent's stem for a view (gh-2406), which is what its binding calls.
    csym = stub_stem(cfg, obj)
    Component = C.resolved_class_name(cfg, obj)
    state_vars = C.state_vars(cfg, obj)
    arg_type = C.arg_type(cfg, obj)
    return_type = C.return_type(cfg, obj)
    # gh-994/gh-1951: a method a built-in keeps adds no member, as in the
    # binding (`make_methods_ctx`) and the standalone stub.
    _owned = cfg.get(obj, {}).get("_builtin_owned", frozenset())
    obj_methods = [
        m
        for m in C.resolved_methods(cfg, obj)  # gh-2889
        if m["name"] not in _owned
    ]
    obj_props = C.properties(cfg, obj)
    # gh-1997: the methods the author wrote in the object's `_extra.c`.
    _extra_rows = C.extra_methods(cfg, obj)
    _extra_names = {str(r.get("name") or "") for r in _extra_rows}
    # Doxygen blocks parsed from the sacred header, stashed on cfg by
    # _object._regenerate_module. Maps C function name -> DoxyBlock.
    doc_blocks = cfg.get(obj, {}).get("_doc_blocks", {}) or {}
    state_names = {n for n, _, _ in state_vars}
    ip = C.init_params(cfg, obj)
    no_step = C.is_no_step(cfg, obj)
    no_reset = C.is_no_reset(cfg, obj)
    no_state = C.is_no_state(cfg, obj)
    # Controllable per-call overrides (gh-240): step() shows them positional-
    # only (trailing `/`, since its binding rejects keyword calls); steps()
    # shows them keyword-capable. Empty unless a field is controllable.
    _ctrl = C.controllable_state_vars(cfg, obj)
    _ctrl_kw = "".join(f", {n}: {_py(ct)} = ..." for n, ct in _ctrl)
    _ctrl_posonly = ", /" if _ctrl else ""

    def _builtin_doc(
        cfn,
        py_params,
        ret_ann,
        fallback_doc,
        param_fallback="Input sample.",
        return_fallback="Output sample.",
    ):
        """Docstring lines for a built-in method: the header Doxygen for *cfn*
        when present (so reset/step/steps are documentable), else the canned
        summary *fallback_doc* over the full section skeleton.

        gh-867: the skeleton is the point. This used to return a bare
        ``\"\"\"<fallback_doc>\"\"\"``, so the same object documented LESS for
        living in a module -- `step` lost its `Parameters` and `Returns`
        entirely, and `steps` lost the second half of its summary. Since a
        module object is the common shape (nearly every doppler object is
        one), the abbreviated stub was what most users actually got.

        gh-877: the skeleton is no longer per built-in. It used to be, to
        mirror a standalone face that rendered sections for `step` and a bare
        summary for `steps` and `reset` -- correct for a parity fix, and an
        unsatisfying end state, since `steps` is where the types are least
        guessable and it was the one going without. Both faces now render the
        skeleton for every built-in.

        There is nothing to special-case for the shapes that have less to say:
        the renderer omits a section it cannot fill, so a member with no
        parameters gets no `Parameters` and a `None` return gets no `Returns`.
        `reset` has neither and so still renders its summary alone -- not an
        exception to the rule, but the rule applied to a member with nothing
        else to state.
        """
        blk = doc_blocks.get(cfn)
        if blk is not None:
            return _method_doc_lines(blk, cfn, py_params, ret_ann)
        from ._docstring import render_numpy_doc

        return render_numpy_doc(
            None,
            cfn,
            py_params,
            ret_ann,
            fallback_doc,
            indent=8,
            skeleton_fallback=True,
            param_fallback=param_fallback,
            return_fallback=return_fallback,
        )

    # gh-2992: what the constructor takes -- its keyword list, the doctest's
    # construction line, the `__init__` annotations -- from the derivation the
    # binding renders from, not a second one here. gh-2556: the construction
    # passes required params only, defaulted ones left to the binding.
    ctor = Ctx.make_state_ctx(
        obj,
        Component,
        state_vars,
        array_args=C.array_args(cfg, obj),
        no_state=no_state,
        init_params=list(ip),
        no_ctor_names=C.no_ctor_names(cfg, obj),
        create_fn=C.object_create_fn(cfg, obj),
        csym=csym,
        reset_impl=bool(Ctx.declared_reset_impl(cfg, obj)),  # gh-1882
    )
    py_create_args = ctor["py_create_args"]

    # gh-1208: one spelling, shared with every synthesized doctest on the
    # runtime face, so the two faces of a method cannot disagree about where
    # the class imports from. `...` stays the no-package fallback. gh-2054:
    # from the module's package, not its id.
    import_line = (
        class_import_line(
            pkg, Component, C.module_package_resolved(cfg, module)
        )
        if pkg
        else f"from ... import {Component}"
    )

    # Class docstring — same shared builder the standalone COMPONENT_PYI path
    # uses (class_docstring_block), so the two .pyi generators never drift.
    # gh-1882: whether to demo "reset restores defaults" is the one predicate
    # every reset() claim asks -- a reset_impl, init_params (the #69
    # contract) or gh-542's `no_reset` each make it a failing doctest under
    # `pytest --doctest-glob='*.pyi'`, not just stale prose.
    _raises, _warns = class_diagnostics(cfg, obj)
    doc_lines = class_docstring_block(
        obj,
        Component,
        state_vars,
        no_state,
        list(ip),
        import_line,
        py_create_args,
        doc_blocks=doc_blocks,
        manifest_doc=cfg.get(obj, {}).get("doc", ""),
        state_docs=C.state_docs(cfg, obj),
        custom_reset=Ctx.manifest_reset_is_authors(cfg, obj),
        create_fn=C.object_create_fn(cfg, obj),
        raises=_raises,
        warns=_warns,
        enum_choices=C.enum_choice_docs(cfg, doc_blocks),
        csym=csym,
        readback_vars=class_state_vars(cfg, obj),
        ctor_names=ctor["ctor_names"],
        array_args=C.array_args(cfg, obj),
    ).split("\n")
    # A generated object type is `Py_TPFLAGS_DEFAULT` — not `BASETYPE` — so it
    # cannot be subclassed at runtime; the stub says so with @final. (Composer
    # types, which do set BASETYPE, are stubbed on a separate path.)
    lines: list[str] = ["@final", f"class {Component}:"] + doc_lines

    # __init__
    # gh-530: init_params take precedence over state vars, because the runtime
    # constructor is init_params-based whenever both are declared (the gh-69
    # contract: init_params drive create(); scalar state stays internal, set
    # from defaults and reachable only via getters/setters). This ordering
    # mirrors the class docstring's Parameters block (_build_class_docstring,
    # which checks `if init_params:` first) -- the two had drifted, so an
    # object with both `[[state]]` and `[[init_params]]` documented the
    # init_params while the signature listed the state fields, and the two
    # halves of the same stub disagreed. The standalone `component.pyi` never
    # had this bug: `make_state_ctx` already overrides its signature slot with
    # the init_params one. This is the module-aggregated peer.
    # gh-1724: `--array-arg` entries lead the binding's kwlist, ahead of every
    # init-param (`_context/_state.py` parses them first). This generator did
    # not read them at all, so such an object fell through to
    # `(self, /, *args, **kwargs)`, which type-checks a `str` too.
    aa = C.array_args(cfg, obj)
    if ip:
        # gh-266: a required scalar has no default, so it is emitted without a
        # `= ...` placeholder and hoisted ahead of every defaulted parameter —
        # a default-less stub arg after a defaulted one is a syntax error, and
        # this mirrors the constructor's positional-before-`|` ordering.
        req_parts: list[str] = [
            f"{n}: {T.array_param_annotation(T._ARRAY_DTYPE[dt][0] + '[]')}"
            for n, dt in aa
        ]
        parts_init: list[str] = []
        for param in ip:
            n, t = param[0], param[1]
            dflt = param[2] if len(param) > 2 else ""
            optional = param[6] if len(param) > 6 else False
            required = param[8] if len(param) > 8 else False
            # gh-1724: every array -- required, defaulted, optional dispatch
            # -- is annotated by the one helper the standalone peer calls, so
            # the two cannot disagree and none admits `str`. A dtype-dispatch
            # array (`real_type` + `real_create_fn`) takes either element type.
            _real = (
                param[4] if len(param) > 5 and param[4] and param[5] else ""
            )
            _arr_ann = (
                T.array_param_annotation(t, also=_real)
                if t.endswith("[]")
                else ""
            )
            # gh-611 (module peer of _context/_state.py's arr_ip): a 1-D/2-D
            # array with NO declared default is a required positional in the
            # C ABI — the generated kwlist hoists it ahead of every defaulted
            # scalar (`_context/_state.py`'s `required_entries`) regardless of
            # the `required` flag, which is only ever consulted for scalars.
            # A defaulted array (`default = "[]"`, gh-611's def_arr_ip) is
            # genuinely optional and keeps its declared position below — only
            # the default-less array is hoisted here.
            is_required_array = t.endswith("[]") and not optional and not dflt
            # gh-845: a capsule init-param is required-POSITIONAL whatever its
            # nullability — `_context/_state.py`'s `required_entries` adds
            # every capsule with no `default_raw` (gh-3159), so the binding puts it before the
            # `|` either way. Tested directly rather than inferred from
            # `required`, which caught it only by accident while every capsule
            # was also mandatory. gh-805 §H made a nullable one `required =
            # false` and this fell through to the defaulted branch: the stub
            # then advertised `clock: Any = ...` for a positional the binding
            # demands, AND left it in declaration order behind a defaulted
            # scalar the kwlist hoists it above — so `Capn(4096)` bound 4096 to
            # `clock` while the stub promised `n`. Same accidental coupling as
            # `allow_none` and the (since removed) `explain_type_error` in
            # `_context/_parse.py`.
            capsule = param[10] if len(param) > 10 else ""
            # gh-515: a path is required-positional by construction (a
            # filesystem path has no sensible default), so it is hoisted with
            # the other default-less params rather than given a `= ...`.
            # gh-565: a bytes blob is required-positional for the same reason.
            if capsule:
                # gh-790/gh-845: `object`, not `Any` — the binding accepts the
                # capsule or anything exposing `._capsule`, and `Any` would
                # type-check the int a reader might try. `| None` when
                # nullable, and never a `= None`: accepting None and being
                # omittable are different axes. Matches the standalone
                # producer in `_context/_state.py`, which gh-805 §H fixed and
                # this one was missed by — jm has five `.pyi` producers.
                # gh-1224: an `object = "<comp>.<Class>"` reference resolves
                # to a real class (slot 19), so name it. Fixed in BOTH
                # producers in the same change -- the comment above is the
                # record of what happens when only one of them learns
                # something, and doing it again here would have been the
                # third time.
                _ocls = param[19] if len(param) > 19 else ""
                _base = _ocls or "object"
                if param[3]:
                    # gh-3159: omittable, so it keeps its declared place
                    # after the required ones, as in the kwlist.
                    parts_init.append(f"{n}: {_base} | None = ...")
                    continue
                req_parts.append(
                    f"{n}: {_base} | None" if not required else f"{n}: {_base}"
                )
            elif is_required_array:
                req_parts.append(f"{n}: {_arr_ann}")
            elif _arr_ann:
                # optional dispatch or defaulted `"[]"`: both omittable,
                # and both take None (gh-2945).
                parts_init.append(f"{n}: {_arr_ann}{T.OMITTABLE_ARRAY_SUFFIX}")
            elif t == "path" or t == "bytes" or required:
                req_parts.append(
                    f"{n}: {T.py_param_annotation(_py(t), t, '')}"
                )
            # gh-2697: no `optional` branch for a non-array. `optional` is
            # array dispatch, and `_config.load` refuses it anywhere else
            # (`init_param_optional_errors`); the `| None = None` this
            # rendered for a scalar was a signature no binding honoured.
            elif t.startswith("string_enum:"):
                # gh-2743: no default means required, hoisted with the other
                # default-less params as the binding's kwlist hoists it
                # (`_context/_state.py`'s `required_entries`). `= ...` here
                # promised an omittable argument the binding refuses.
                if dflt:
                    parts_init.append(f'{n}: {_py(t)} = "{dflt}"')
                else:
                    req_parts.append(f"{n}: {_py(t)}")
            else:
                # gh-1271: the real default, and the annotation that goes with
                # it. This branch emitted `= ...` for every defaulted scalar,
                # so the SAME object read `tag: str | None = None` standalone
                # and `tag: str = ...` inside a module -- the module-aggregated
                # peer of `_context/_state.py`'s line, exactly the divergence
                # the `if ip:` comment above is already the record of.
                # `_py_default_stub` falls back to `...` on its own when there
                # is no literal to seed (gh-515), so the sentinel still appears
                # where it should.
                parts_init.append(
                    f"{n}: {T.py_param_annotation(_py(t), t, dflt or '')}"
                    f" = {_py_default_stub(t, dflt or '')}"
                )
        init_params_str = ", ".join(req_parts + parts_init)
        lines.append(f"    def __init__(self, {init_params_str}) -> None: ...")
    elif ctor["ctor_names"] or (state_vars and not no_state):
        # No init_params: the `--array-arg`s, then the scalar state vars the
        # constructor takes. gh-2992: spelled by `make_state_ctx`, the
        # standalone stub's own producer. This peer listed `no_ctor` fields,
        # and dropped either the array args or the state.
        init_params_str = ", ".join(
            filter(None, ["self", ctor["init_params_pyi"]])
        )
        lines.append(f"    def __init__({init_params_str}) -> None: ...")
    else:
        lines.append("    def __init__(self, /, *args, **kwargs) -> None: ...")

    # gh-131: skip the built-in reset() stub when the user declared a
    # [[methods]] entry named "reset"; that entry's stub appears below in
    # the extra-methods loop and must not be duplicated here.
    # gh-542: `no_reset` removes it outright — the stub must not advertise a
    # method the extension does not define, or a type checker green-lights a
    # call that raises AttributeError at runtime.
    _user_has_reset = any(m["name"] == "reset" for m in obj_methods)
    if not _user_has_reset and not no_reset:
        lines += ["", "    def reset(self) -> None:"]
        lines += _builtin_doc(
            f"{csym}_reset", [], "None", "Reset state to post-create defaults."
        )

    # step() / steps()
    # gh-1951: a declared `steps` replaces the built-in's stub.
    _user_has_steps = any(m["name"] == "steps" for m in obj_methods)
    # gh-1724 (gh-1819): the array input and the caller's `out=` buffer are
    # spelled by the one helper, as on the standalone face; only the return
    # keeps the ndarray it is.
    _x_arr = T.array_param_annotation(arg_type)
    _out_buf = T.array_param_annotation(return_type, writable=True)
    if no_step:
        pass
    elif arg_type.endswith("[]") and return_type.endswith("[]"):
        # Blockwise (array-in / array-out): there is no step(); the object
        # exposes steps(x[, out]). A controllable state field adds an optional,
        # keyword-capable per-call override that defaults to the live field
        # (gh-240) — rendered as `name: <pytype> = ...` after `out`.
        ctrl = C.controllable_state_vars(cfg, obj)
        params = [
            "        self,",
            f"        x: {_x_arr},",
            f"        out: {_out_buf} | None = None,",
        ]
        params += [f"        {n}: {_py(ct)} = ..." for n, ct in ctrl]
        if not _user_has_steps:
            lines += [
                "",
                "    def steps(",
                *params,
                f"    ) -> NDArray[{_np(return_type)}]:",
            ]
            lines += _builtin_doc(
                f"{csym}_steps",
                [("x", _x_arr)],
                f"NDArray[{_np(return_type)}]",
                "Apply the blockwise transform to the input array.",
            )
    elif arg_type.endswith("[]"):
        lines += [
            "",
            f"    def step(self, x: {_x_arr}{_ctrl_kw}"
            f"{_ctrl_posonly}) -> {_py(return_type)}:",
        ]
        lines += _builtin_doc(
            f"{csym}_step",
            [("x", _x_arr)],
            _py(return_type),
            "Process one buffer of samples.",
        )
    elif arg_type != "void":
        lines += [
            "",
            f"    def step(self, x: {_py(arg_type)}{_ctrl_kw}"
            f"{_ctrl_posonly}) -> {_py(return_type)}:",
        ]
        lines += _builtin_doc(
            f"{csym}_step",
            [("x", _py(arg_type))],
            _py(return_type),
            (
                "Process one input sample."
                if return_type != "void"
                else "Consume one input sample (no output)."
            ),
        )
        if return_type != "void":
            if not _user_has_steps:
                lines += [
                    "",
                    f"    def steps(self, x: {_x_arr},"
                    f" out: {_out_buf} | None = None"
                    f"{_ctrl_kw})"
                    f" -> NDArray[{_np(return_type)}]:",
                ]
                lines += _builtin_doc(
                    f"{csym}_steps",
                    [("x", _x_arr)],
                    f"NDArray[{_np(return_type)}]",
                    # gh-867: the standalone face's exact wording. Two
                    # spellings of one canned summary is the same drift one
                    # layer down.
                    "Process a samples array. Returns ndarray, or fills out= if "
                    "supplied.",
                )
        else:
            if not _user_has_steps:
                lines += [
                    "",
                    f"    def steps(self, x: {_x_arr}{_ctrl_kw}) -> None:",
                ]
                lines += _builtin_doc(
                    f"{csym}_steps",
                    [("x", _x_arr)],
                    "None",
                    # gh-881: the standalone face's wording. These canned
                    # summaries drifted per shape; the standalone is the
                    # reference face, and for the void-return shapes it is also
                    # the accurate one.
                    "Process a block of input samples.",
                )
    else:
        lines += [
            "",
            f"    def step(self{_ctrl_kw}{_ctrl_posonly})"
            f" -> {_py(return_type)}:",
        ]
        lines += _builtin_doc(
            f"{csym}_step",
            [],
            _py(return_type),
            (
                "Generate one output sample from internal state."
                if return_type != "void"
                else "Advance state by one tick (no I/O)."
            ),
        )
        if return_type != "void":
            if not _user_has_steps:
                lines += [
                    "",
                    # gh-527 fixed this default on the standalone face only:
                    # without it `obj.steps()` type-checks against one stub
                    # and fails against the other, for the same object.
                    f"    def steps(self, n: int = 1{_ctrl_kw})"
                    f" -> NDArray[{_np(return_type)}]:",
                ]
                lines += _builtin_doc(
                    f"{csym}_steps",
                    [("n", "int")],
                    f"NDArray[{_np(return_type)}]",
                    "Generate n output samples.",
                    param_fallback="Number of samples to generate.",
                )
        else:
            if not _user_has_steps:
                lines += [
                    "",
                    f"    def steps(self, n: int = 1{_ctrl_kw}) -> None:",
                ]
                lines += _builtin_doc(
                    f"{csym}_steps",
                    [("n", "int")],
                    "None",
                    "Run n iterations.",  # gh-881: standalone wording
                    param_fallback="Number of iterations to run.",
                )

    # extra methods
    for m in obj_methods:
        m_name = m["name"]
        # gh-1018: the block belongs to the symbol this member actually BINDS,
        # which for a gh-1012 signature override is its `fn` and not the
        # derived `<component>_<name>`. The runtime face already renders from
        # the override's own block (`_object._make_view_ctx`), so keying the
        # stub on the member NAME made the two faces document different C
        # functions — and the .pyi documented the one it does not call, with
        # the parent's dtype in its Examples.
        #
        # The `<component>_<name>` fallback keeps every other project
        # byte-identical: an inherited view member resolves under its
        # parent's stem (gh-685, gh-2406), and a method whose `fn`
        # carries no Doxygen falls back to where it used to look rather than
        # silently losing its documentation.
        _blk = doc_blocks.get(C.method_c_symbol(csym, m)) or doc_blocks.get(
            f"{csym}_{m_name}"
        )
        # ...and the scaffold sentinel is judged against the member NAME, not
        # the symbol. jm writes its skeleton brief from the Python name
        # (`@brief block.`) while `parse_doxygen_block` recognises a scaffold
        # by the name it derives from the C symbol — the same string for every
        # method until gh-1012 made them differ (`rx_block_real` derives
        # `block_real`, which `@brief block.` does not match). Left alone, an
        # UNDOCUMENTED override renders its own skeleton as prose here while
        # `jm method` renders the name-based fallback, and the two paths
        # disagree about a file neither author touched.
        if _blk is not None and is_scaffold_doc(_blk, m_name):
            _blk = None
        if truthy(m.get("varargs")):
            # gh-1396: the one chain, shared with the binding and the report.
            _va_doc = method_doc(obj, m, doc_blocks, csym=csym)[0]
            lines += [
                "",
                f"    def {m_name}(self, *args: Any, **kwargs: Any) -> Any:",
                "        " + docstring_literal(_va_doc),
            ]
            continue
        if truthy(m.get("manual_stub")):
            # gh-1997: the peer of the same skip in `make_methods_ctx` -- an
            # `extra_methods` row of this name types the member, below.
            if m_name in _extra_names:
                continue
            lines += [
                "",
                f"    def {m_name}(self, *args: Any, **kwargs: Any) -> Any:",
                "        " + docstring_literal(MANUAL_STUB_DOC),
            ]
            continue
        # codec-pack method (gh-554): the SAME renderer the standalone stub
        # uses (via _codec.render_pack), so the two .pyi peers cannot drift.
        if _codec.is_codec_method(m):
            cdc = C.codecs(cfg).get(m["codec"])
            if cdc is not None:
                lines += ["", *_codec.render_method_pyi(m, cdc)]
            continue
        m_ret = m.get("return_type", "void")
        m_params = m.get("params", [])
        m_arg = m.get("arg_type", "void")
        m_var = truthy(m.get("variable_output", False))
        m_multi = m.get("multi_output", [])
        m_result_fields = m.get("result_fields", [])
        m_py_return_type = m.get("py_return_type", "")
        # gh-2259: peer of the batch reading in `make_methods_ctx` -- a batch
        # binding reads a BLOCK and parses `x` (or a count) and `out=` and no
        # declared param, so this stub describes exactly that.
        m_batch = truthy(m.get("batch"))
        if m_batch:
            m_params = []

        param_parts: list[str] = []
        # gh-385: a variable_output method consumes a *block* of arg_type
        # elements — its generated binding parses a numpy array (PyArray_FROM_
        # OTF) and passes PyArray_DATA as the input block, and its output is
        # already rendered as an NDArray below — so a non-array (element)
        # arg_type means an array input here, not a scalar.
        _x_ann = ""
        if m_arg != "void":
            # gh-1724: an array `x` is spelled by the one helper.
            _x_ann = (
                T.array_param_annotation(m_arg)
                if (m_var or m_batch or m_arg.endswith("[]"))
                else _py(m_arg)
            )
            param_parts.append(f"x: {_x_ann}")
        for p in m_params:
            # gh-432: a capsule param takes the named PyCapsule, a wrapper
            # exposing `_capsule`, or None (detach) unless it is declared
            # `required = true` (gh-2360).
            if p.get("capsule"):
                # gh-3117: with a `default` the binding lets it be left out.
                _cdflt = doc_default(p)
                param_parts.append(
                    f"{p['name']}: {capsule_annotation(p)}"
                    + (f" = {_cdflt}" if _cdflt else "")
                )
                continue
            # gh-1021: an enum param (type "int" plus an `enum` name) takes
            # the choice STRING, exactly as a module function's does — see
            # `fn_py_surface`, which spells the same two rules for the peer
            # surface. A stub saying `int` here is what let a manifest declare
            # an enum and hand the caller a TypeError.
            # gh-2736: `Literal[...]` of the choices, from the one EnumAnn the
            # Parameters list below and the standalone peer
            # (`_context._methods._stub_params`) build too.
            _pbase = (
                EnumAnn(C.enums(cfg).get(p["enum"]) or [])
                if p.get("enum")
                else _py(p["type"])
            )
            _pdflt = p.get("default") or ""
            # gh-1271: `str | None` where the binding takes `z`. Derived from
            # the same predicate the format char is, so the stub cannot
            # document a call the extension refuses.
            # gh-1733: an `out` / `mutable` array is the caller's buffer to
            # fill; its binding takes only a writable ndarray.
            _pann = T.py_param_annotation(
                _pbase, p["type"], _pdflt, writable=T.param_writable(p)
            )
            pann = f"{p['name']}: {_pann}"
            # gh-1426 A: a release's count defaults to the OUTSTANDING
            # borrow's -- a runtime value with no literal, so `...`. Asked of
            # `_borrow` rather than derived here, because the peer producer
            # in `_context/_methods` renders the same signature from the
            # render-time context and the two must not disagree about
            # whether this argument is required.
            if _borrow.is_release_count(m, p["name"]):
                param_parts.append(f"{pann} = ...")
                continue
            # gh-2945: an omittable array takes None, as on every face.
            if _coerce.defaulted_array(p):
                param_parts.append(pann + T.OMITTABLE_ARRAY_SUFFIX)
                continue
            # gh-240: a defaulted param renders as an optional kwarg.
            if p.get("default"):
                # An enum default is a choice string — quote it. Everything
                # else was emitted as the C literal *verbatim*, which is how
                # `count: int = 0U` and `p: float = 1.5f` reached the stub:
                # not a NameError but a SyntaxError, killing the whole file
                # for `mypy` and for `pytest --doctest-glob='*.pyi'`. That is
                # what `_py_default_stub` is for, and this producer was not
                # calling it (gh-1271).
                pann += f" = {repr(p['default']) if p.get('enum') else _py_default_stub(p['type'], _pdflt)}"
            param_parts.append(pann)

        if m_batch:
            # gh-2259: peer of the batch branch in `make_methods_ctx`'s
            # annotation chain, and first for the same reason: the binding
            # renders a batch method ahead of every other shape. This said
            # `complex` for an array of them.
            ret_ann = f"NDArray[{_np(m_ret)}]"
        elif _borrow.is_borrow(m):
            # gh-1312: peer of the borrow branch in `make_methods_ctx`'s
            # annotation chain -- a borrowed view is an ndarray of the
            # element type, not one element of it.
            #
            # Ahead of `py_return_type`: that key renames a type jm cannot
            # infer, and here jm knows the shape exactly. Letting it win
            # would let the annotation disagree with the array the binding
            # actually builds, which is the divergence this shape is
            # supposed to close.
            # gh-1310: the element type -- `record_dtype` names it when the
            # borrow carries one. Peer of the same call in the annotation
            # chain; both go through `_borrow.element_type`.
            # gh-1418: and `none_on_empty` makes it optional, exactly as in
            # the peer. gh-2183: both ask `optional_ann`, the predicate the
            # binding's `Py_RETURN_NONE` is emitted from.
            ret_ann = _optional_ann(
                m,
                (
                    "NDArray[Any]"
                    if m.get("record_dtype")
                    else f"NDArray[{_np(m_ret)}]"
                ),
            )
        elif m_py_return_type:
            ret_ann = m_py_return_type
        elif m_result_fields and not _record.is_record_array(
            m_var, m.get("record_dtype"), truthy(m.get("borrow"))
        ):
            # gh-244: a `single` method returns ONE record, not a list of them.
            # gh-646: and that record is a declared class, not a bare tuple —
            # `make_module_pyi` emits it from the same `_record` builder the
            # standalone stub and the C descriptor use.
            # gh-788: a `record_dtype` method carries `result_fields` too, but
            # they are the columns of ONE structured ndarray rather than a
            # list of per-row tuples — peer of the same guard in
            # make_methods_ctx, and the two must move together.
            field_types = ", ".join(_py(f["type"]) for f in m_result_fields)
            ret_ann = (
                _record.public_name(m)
                if truthy(m.get("single"))
                else f"list[tuple[{field_types}]]"
            )
        elif m_var:
            # gh-788: a structured row has no scalar numpy scalar-type to
            # name, so it annotates as NDArray[Any] — which is what `_np`
            # already yields for a type it does not know.
            all_rts = [m.get("record_dtype") or m_ret] + list(m_multi)
            ndarrays = [f"NDArray[{_np(rt)}]" for rt in all_rts]
            # gh-2183: peer of the same `optional_ann` in make_methods_ctx.
            ret_ann = _optional_ann(
                m,
                (
                    f"tuple[{', '.join(ndarrays)}]"
                    if len(ndarrays) > 1
                    else ndarrays[0]
                ),
            )
        elif truthy(m.get("status_return")) or m_multi or m.get("out_type"):
            # gh-529: peer of the `out_type` branch in
            # make_methods_ctx's return-annotation resolution -- a method
            # with out_type returns a fresh ndarray, not the scalar m_ret.
            # This is the module-aggregated .pyi; the standalone one lives in
            # _context/_methods.py, and the two are pinned together by
            # tests/test_gh529_method_out_type_pyi.py.
            # gh-432: a status alone binds as None (raise on failure).
            # gh-805 §B: `error_negative` is deliberately NOT folded in: the
            # int is the VALUE on success, so it falls through to the scalar.
            # gh-2250: the shape is the binding's own list, asked of the one
            # helper the peer asks -- a `multi_output` tuple read as the
            # bare scalar here.
            ret_ann = _fixed_result_ann(m, _py, lambda t: f"NDArray[{_np(t)}]")
        else:
            ret_ann = _py(m_ret)

        # gh-423: mirror make_methods_ctx's _enable_out (gh-219) here --
        # this loop is a separate stub generator for the
        # module-aggregated .pyi and was never taught the out=/_max_out()
        # shape, so it kept emitting the pre-#219 signature after that fix.
        # gh-1079: the same accessor the binding and the standalone `.pyi`
        # call. This file is the module-aggregated stub; the pair have already
        # been caught disagreeing about jm's own binding arguments twice
        # (gh-1042, gh-1051), so the predicate gets the same treatment the
        # count default and the count name did rather than a third copy.
        _stub_enable_out = _outbuf.enabled(
            variable_output=bool(m_var),
            multi_output=bool(m_multi),
            has_arg=m_arg != "void",
            params=m_params,
        )
        # gh-527: a variable_output method with no input to size from is the
        # generator shape -- make_methods_ctx seeds a leading `count` for it
        # (kwlist {"count", "out"} when an out= is offered, a positional "|n"
        # otherwise). The seed is `1` unless the method declares
        # `count_default`, which gh-657 made settable because that default is
        # the whole behaviour of the zero-arg call. The stub omitted it
        # entirely, so the call that actually works (`obj.run(4)`) failed to
        # type-check while `obj.run(out=...)` passed. `count` precedes `out`
        # to match the kwlist order. gh-2233: through the one predicate the
        # binding's faces ask, which `no_count` turns off.
        _stub_count_arg = _gluedoc.synthesizes_count(
            variable_output=m_var,
            arg_type=m_arg,
            params=m_params,
            no_count=truthy(m.get("no_count")),
        )
        # gh-1074: and what it is CALLED, from the same accessor the binding
        # and the standalone stub use. This file is the module-aggregated
        # `.pyi`; the pair have already been found disagreeing about jm's own
        # binding arguments twice (gh-1042, gh-1051), so the name gets the
        # same treatment as the default did rather than a third local copy.
        _count_kw = _gluedoc.count_kwarg_name(m.get("count_name", ""))
        if m_batch:
            # gh-2259: peer of the same override in `make_methods_ctx` -- a
            # batch binding takes `out=` always and a leading count when it
            # has no input (gh-222).
            _stub_count_arg, _stub_enable_out = m_arg == "void", True
        if _stub_count_arg:
            # gh-1051: `1` was hard-coded here while the comment above
            # described `count_default` and the standalone generator honoured
            # it — so the same method rendered two different defaults
            # depending on which .pyi writer produced the file, and the wrong
            # one was a length the kernel refuses.
            param_parts.append(
                f"{_count_kw}: int = "
                f"{_gluedoc.count_stub_default(m.get('count_default', ''))}"
            )
        # gh-1724: the caller's buffer, spelled by the one helper as a
        # writable array of the element the binding writes -- the same
        # `_outbuf.element` the standalone peer and the binding read.
        _out_ann = T.array_param_annotation(
            _outbuf.element(
                variable_output=bool(m_var),
                record_dtype=str(m.get("record_dtype", "") or "").strip(),
                borrow=truthy(m.get("borrow")),
                out_type=m.get("out_type") or "",
                return_type=m_ret,
            ),
            writable=True,
        )
        if _stub_enable_out:
            param_parts.append(f"out: {_out_ann} | None = None")

        sig = ", ".join(param_parts)
        # (name, annotation) for the Python-facing args, for the doc builder.
        _py_params: list[tuple[str, str]] = []
        if m_arg != "void":
            _py_params.append(("x", _x_ann))
        for p in m_params:
            # gh-1021 review: the SIGNATURE above was taught that an enum
            # param is a `str`; this list feeds the same stub's `Parameters`
            # block and was not, so one stub read
            # `def add(self, kind: str = 'rs')` over a doc line saying
            # `kind : int`. Two faces of one parameter disagreeing is the
            # defect gh-1021 exists to close, reappearing inside a single
            # generated file.
            if p.get("enum"):
                # gh-2379: carries the choices, so the prose is theirs.
                _ann = EnumAnn(C.enums(cfg).get(p["enum"]) or [])
            elif p.get("capsule"):
                _ann = capsule_annotation(p)
            else:
                _ann = T.py_param_annotation(
                    _py(p["type"]),
                    p["type"],
                    p.get("default") or "",
                    writable=T.param_writable(p),
                )
            # gh-2679: the default on the type line, as the peer in
            # `_context/_methods._stub_params` writes it.
            _py_params.append((p["name"], defaulted_ann(_ann, doc_default(p))))
        # gh-1042: the binding's own arguments, in the order the signature
        # above appends them. The peer in `_context/_methods` does the same,
        # and this file is the module-aggregated `.pyi` -- so a module object,
        # which is what doppler's ReedSolomon.generator is, was left with a
        # two-argument signature above no `Parameters` section when only this
        # generator had been fixed.
        #
        # They also have to be in this list to be documentABLE: it is what
        # filters the header's `@param` entries, so a name missing from it has
        # its authored description silently discarded.
        if _stub_count_arg:
            _py_params.append((_count_kw, "int"))
        if _stub_enable_out:
            _py_params.append(("out", f"{_out_ann} | None"))
        _doc = _method_doc_lines(
            _blk,
            m_name,
            _py_params,
            ret_ann,
            override=m.get("doc", ""),
            authored_doc=m.get("doc", ""),
            param_docs=authored_param_docs(m),
            raises=_raises_doc(m),
            none_when=_empty_is_none_doc(m),
            ret_fields=_record.returns_fields(
                m, doc_blocks, C.record_scope(cfg, obj)
            ),
            # gh-1292: the skeleton, as every other face of the same member
            # renders it -- the standalone stub and BOTH runtime docs. Without
            # it an undocumented method collapsed to its name here alone, so
            # a module object's `help()` listed parameters its stub did not.
            skeleton_fallback=True,
            param_defaults=_gluedoc.binding_param_docs(
                _count_kw,
                batch=m_batch,
                count=_stub_count_arg,
                out=_stub_enable_out,
                out_cols=bool(m.get("out_cols")),
                short_out=truthy(m.get("short_out")),
            ),
        )
        header = (
            f"    def {m_name}(self, {sig}) -> {ret_ann}:"
            if sig
            else f"    def {m_name}(self) -> {ret_ann}:"
        )
        lines += ["", header, *_doc]
        # gh-2259: no `_max_out()` sibling for a batch method's `out=`.
        if _stub_enable_out and not m_batch:
            # gh-607: mirror make_methods_ctx's `_max_out_count_param_ctx` —
            # `*_max_out()` now takes the same count the binding is about to
            # pass to the kernel; the all-scalar-params shape has none to
            # mirror and stays the original zero-arg form.
            _stub_moc_name: str | None = None
            _mo_extra = _outbuf.max_out_params(m.get("max_out_args"), m_params)
            if m_arg != "void":
                _stub_moc_name = "n_in"
            elif m_params:
                for p in m_params:
                    if p["type"].endswith("[]"):
                        _stub_moc_name = f"{p['name']}_len"
                        break
            elif not truthy(m.get("no_count")):
                # gh-2233: a `no_count` method's bound is the state's alone.
                _stub_moc_name = "n"
            # gh-761: the header's prototype overrides all of the above, the
            # same way it does for the binding — a state-only
            # `<obj>_<m>_max_out(<obj>_state_t *)` takes no count, and this
            # module-aggregated stub must say so too. Rendering it from the
            # method's own params is what let the stub and the binding
            # disagree on 48 of doppler's surfaces.
            # gh-1018: keyed on the bound symbol, as the member itself is.
            # A signature override's `_max_out` is its own function with its
            # own arity, and the parent's must not answer for it — so the
            # fallback applies only when the header knows nothing about the
            # bound name at all (a first scaffold), never to overrule a
            # declaration that exists.
            # gh-2680: both through the one spelling; the fallback is the
            # name-derived symbol, which a signature override inherits. A
            # NAMED capacity function has no fallback: the binding calls
            # it and nothing else, so its stub reads it and nothing else --
            # a leftover derived alias in the header must not answer.
            _mo_sym = C.method_max_out_symbol(csym, m)
            _mo_fallback = (
                _mo_sym
                if m.get("max_out_fn")
                else C.method_max_out_symbol(csym, {"name": m_name})
            )
            _mo_arity = (doc_blocks or {}).get(
                max_out_arity_key()
            ) or frozenset()
            _mo_key = (
                _mo_sym
                if (_mo_sym in _mo_arity or (doc_blocks or {}).get(_mo_sym))
                else _mo_fallback
            )
            if max_out_is_state_only(doc_blocks, _mo_key):
                _stub_moc_name = None
            # gh-684: header block wins; _gluedoc is the fallback. Same
            # lookup the standalone path uses, so the faces cannot drift.
            _mo_blk = doc_blocks.get(_mo_key) or doc_blocks.get(_mo_fallback)
            _mo_gm = _max_out_method(
                m_name,
                _stub_moc_name or "",
                int(m.get("max_out", 0) or 0),
                # gh-1996: the unit the binding answers in, read where the
                # binding reads it.
                _outbuf.interleave(m_arg != "void", m_params),
                c_fn=_mo_sym,
                extra=_mo_extra_doc(_py_params, _mo_extra),
            )
            if _mo_blk is not None:
                # gh-2343: through the constructor, which also records that
                # this body is the header's LINES, not jm's paragraphs. A
                # bare replace here left the blank-line spacing behind and
                # printed every wrapped source line as its own paragraph.
                _mo_gm = _mo_gm.with_header_block(_mo_blk)
            _mo_sig = (
                f"self, {_stub_moc_name}: int" if _stub_moc_name else "self"
            ) + mo_extra_sig(param_parts, _mo_extra)
            lines += ["", f"    def {m_name}_max_out({_mo_sig}) -> int:"]
            lines += _mo_gm.pyi_doc()

    # serializable (gh-400): state-blob triplet, sibling to reset. The module
    # .pyi is assembled here independently of make_methods_ctx's
    # pyi_extra_methods (which drives the standalone COMPONENT_PYI), so the
    # triplet must be emitted in both paths to keep the type stub complete.
    if C.is_serializable(cfg, obj):
        # gh-647: same prose as the standalone path and the runtime method
        # table, from the one definition in _gluedoc.
        # gh-2470: the declared set_state rows, as the standalone path
        # documents them (`serializable_triplet_parts`), prose included.
        from ._context._methods import set_state_raises_doc

        _ss_rows = C.set_state_status_errors(cfg, obj)
        _glue = glue_methods(Component, status_table=bool(_ss_rows))
        _ss_raises = set_state_raises_doc(_ss_rows)
        for _n, _sig in (
            ("state_bytes", "self) -> int"),
            ("get_state", "self) -> bytes"),
            ("set_state", "self, blob: bytes) -> None"),
        ):
            lines += ["", f"    def {_n}({_sig}:"]
            lines += _glue[_n].pyi_doc(
                raises=(_ss_raises or None) if _n == "set_state" else None
            )

    # gh-1997: the methods the author wrote in the object's `_extra.c`, after
    # the generated ones as their rows are -- through the one member emitter
    # the standalone stub and a composer's use.
    for _row in _extra_rows:
        lines += ["", *_extramethods.pyi_member(_row)]

    # State get_/set_ accessors. The module runtime emits these for every
    # non-opaque state var (via make_state_ctx, the same builder that generates
    # the standalone object), but this stub writer historically emitted none of
    # them — so `obj.get_gain()` was importable yet invisible to a type checker.
    # Reuse the ONE builder the standalone `.pyi` uses (state_accessor_stubs),
    # over the one table make_state_ctx renders the C rows from (gh-2928);
    # opaque fields (not in `state_vars`) get no accessor, matching the C.
    _acc_scalars, _acc_arrays = Ctx.state_accessor_vars(state_vars)
    # gh-684: the module-aggregated stub derives accessors too, from the
    # same blocks the standalone path uses.
    _acc_pyi = Ctx.state_accessor_stubs(
        _acc_scalars, _acc_arrays, csym, doc_blocks
    )
    if _acc_pyi:
        lines += _acc_pyi.rstrip("\n").lstrip("\n").split("\n")

    # Properties — rendered by make_properties_ctx, the same builder that emits
    # the C getset table and the standalone .pyi. This used to be an
    # independent second implementation, and the two had diverged in exactly
    # the way gh-446 warned about:
    #
    #   - It treated a property aliasing a state var as writable
    #     (`or p_name in state_names`), while the C emits NULL for the setter.
    #     The stub advertised `@x.setter` for a read-only property, so mypy
    #     passed and the assignment raised AttributeError at runtime. State
    #     vars produce no property at all, so the clause compensated for
    #     nothing — it just lied.
    #   - It annotated with `_py()`, which has no buf_field notion, so a
    #     `--buf-field` property was typed as a scalar instead of NDArray.
    #
    # One renderer means those can't drift again.
    _prop_pyi = Ctx.make_properties_ctx(
        obj,
        Component,
        obj_props,
        frozenset(state_names),
        doc_blocks=doc_blocks,
        enums=C.enums(cfg),  # gh-519: `enum` properties annotate as Literal
        codecs=C.codecs(cfg),  # gh-554: codec properties annotate as the union
        csym=csym,
    )["property_stubs_pyi"]
    if _prop_pyi:
        lines += _prop_pyi.rstrip("\n").split("\n")

    # Stream generator (gh-203): a streamable object grows stream()/__iter__.
    _stream_pyi = _obj_stream_pyi(cfg, obj)
    if _stream_pyi:
        lines.append(_stream_pyi.rstrip("\n"))

    # gh-541/gh-544: the teardown stubs come from the ONE builder the
    # standalone `.pyi` template also uses. There are two stub generators in
    # this repo (this one for module-aggregated types, `_context._methods` /
    # COMPONENT_PYI for standalone) and this repo has repeatedly shipped a fix
    # to only one of them — so this deliberately shares the renderer rather
    # than restating the method list. `pyi_destroy_methods` is
    # "\n    def <name>...\n" per name, whose split reproduces the previous
    # literal list exactly when nothing is declared.
    _dctx = Ctx.make_destroy_ctx(
        obj,
        Component,
        C.destroy_spec(cfg, obj),
        C.methods(cfg, obj),  # gh-856
        class_name=C.class_name(cfg, obj) or "",
        # gh-1326: this site consumes only `pyi_destroy_methods` (the PYTHON
        # names, which do not depend on the C symbol), so passing this changes
        # nothing today. Passed anyway rather than exempted: an exemption is a
        # thing to maintain, and this is already right if the stub ever reads a
        # slot that does carry the symbol.
        create_fn=C.object_create_fn(cfg, obj) or "",
        csym=csym,
        lends=_borrow.lends(cfg, obj),
    )
    lines += _dctx["pyi_destroy_methods"].split("\n")
    # gh-647: the context-manager protocol used to be the one part of the
    # generated surface with no docstring on either face, so `help()` showed
    # nothing at all for it.
    # gh-864: the MODULE-AGGREGATED stub is a second doc-face producer, and
    # gh-805 §H wired only the one in `_context/_destroy`. So a module object
    # with `exit` kept "releasing the X" / "Equivalent to calling destroy()"
    # here — false on both counts, over a body that finalizes and leaves the
    # object usable. jm has five `.pyi` producers; fixing one is how gh-747
    # happened, and this is the same shape again.
    #
    # gh-869: so it stopped being a producer. It used to rebuild the pair from
    # `glue_methods` — the same call `make_destroy_ctx` had *just* made, three
    # lines above, with the same arguments — and that second call is what kept
    # needing the same fix twice: __exit__'s declared `Raises` reached the
    # slot and not the restatement, so a module object documented no exception
    # over the identical raising body. The slots are read instead.
    lines += ["", f'    def __enter__(self) -> "{Component}":']
    lines += _dctx["pyi_enter_doc"].split("\n")
    # Signature from the same param list that drives the documented
    # Parameters section, so griffe never sees a documented name the
    # signature lacks.
    lines += ["", f"    def __exit__({_dctx['pyi_exit_sig']}) -> None:"]
    lines += _dctx["pyi_exit_doc"].split("\n")

    return "\n".join(lines)


# ── module-level function stub ────────────────────────────────────────────────


def fn_py_surface(
    fn: dict, enums: "dict | None" = None
) -> tuple[str, list[tuple[str, str]], list[str]]:
    """The Python-facing surface of one module free function.

    Returns the three things both faces need, derived once (gh-643). The
    ``.pyi`` stub below uses all three; ``_render.make_functions_ctx`` takes
    the first two to render the runtime ``PyMethodDef`` doc from the same
    header block, so ``help(fn)`` and ``fn`` in the stub cannot document
    different arguments or a different return type.

    Returns
    -------
    tuple
        ``(ret_ann, py_params, signature_parts)`` — the return annotation,
        the ``(name, annotation)`` pairs the ``Parameters`` section
        documents -- a defaulted one's annotation ending in its
        ``, default <value>`` clause (gh-2679) -- and the
        ``"name: ann = default"`` strings the stub signature needs.
    """
    out_type = fn.get("out_type")
    # gh-2683: scalar out params ARE the result -- the value for one, a
    # tuple in declared order for several -- and the caller does not pass
    # them. `scalar_out_why_not` has refused every shape where the C return
    # or an allocated output would compete with them.
    outs = [p for p in fn.get("params", []) if T.param_scalar_out(p)]
    if outs:
        anns = [_py(p["type"]) for p in outs]
        ret = anns[0] if len(anns) == 1 else f"tuple[{', '.join(anns)}]"
    elif _record.is_record(fn):
        # gh-2755: ONE record, the class `make_module_pyi` declares for it
        # -- the annotation a single-record method's stub carries.
        ret = _record.public_name(fn)
    elif truthy(fn.get("check_return")) and not out_type:
        # gh-363: the int status is consumed by a raise-on-non-zero; the Python
        # surface is "succeeds or raises", i.e. returns None. With an output
        # (gh-1704) the raise guards the count and the output is still what
        # comes back.
        ret = "None"
    elif out_type == "str":
        # gh-1180: the one out_type that is not an array of a C scalar.
        ret = "str"
    elif out_type:
        # Strip optional [param_name] length suffix (e.g. "float64[M]" → "float64")
        _ot_base = _re.sub(r"\[[A-Za-z_][A-Za-z_0-9]*\]$", "", out_type)
        # Resolve numpy dtype aliases (e.g. "float64" → "double") for _py().
        _ot_ctype = _DTYPE_TO_CTYPE.get(_ot_base, _ot_base)
        ret = _py(f"{_ot_ctype}[]")
    else:
        ret = _py(fn.get("return_type", "void"))
    # gh-240: a param with a `default` is optional — surface it in the stub
    # (`name: type = <default>`) so type-checkers and readers see the default.
    parts: list[str] = []
    py_params: list[tuple[str, str]] = []
    for p in T.fn_input_params(fn.get("params", [])):
        # gh-353: a path arg accepts str | os.PathLike (via _py, which now
        # spells it for every surface — gh-623); an enum arg (type "int" with
        # an `enum` name) accepts the choice string.
        if p.get("enum"):
            # gh-2379: carries the choices, so the prose is theirs.
            ann = EnumAnn((enums or {}).get(p["enum"]) or [])
        else:
            ann = _py(p["type"])
        # gh-1271: the same two corrections as the method producer above, and
        # for the same reason — this is that producer's peer, and the defect
        # was in both.
        ann = T.py_param_annotation(
            ann,
            p["type"],
            p.get("default") or "",
            writable=T.param_writable(p),
        )
        # gh-2679: the documented default rides on the type line; the
        # signature below spells the same one, or `...` for a constant.
        py_params.append((p["name"], defaulted_ann(ann, doc_default(p))))
        part = f"{p['name']}: {ann}"
        if _coerce.defaulted_array(p):
            # gh-2945: an omittable array takes None, as on every face.
            part += T.OMITTABLE_ARRAY_SUFFIX
        elif p.get("default") not in (None, ""):
            dflt = (
                repr(p["default"])
                if p.get("enum")
                else _py_default_stub(p["type"], p["default"])
            )
            part += f" = {dflt}"
        parts.append(part)
    return ret, py_params, parts


def fn_out_returns(fn: dict) -> list[str]:
    """What a function's ``Returns`` entry says about its out params.

    gh-2683. Both faces -- the ``.pyi`` (`_fn_stub`) and the runtime
    ``__doc__`` (`_render.make_functions_ctx`) -- hand this to the renderer
    as its *ret_fields*, so a stub and ``help()`` describe the same result.
    One out is the result itself, described by its ``doc``; several are a
    tuple, listed one entry per element in declared order. ``[]`` for a
    function with none.

    Examples
    --------
    >>> fn_out_returns({"params": [
    ...     {"name": "n", "type": "int", "out": True, "doc": "Count."}]})
    ['Count.']
    >>> fn_out_returns({"params": [
    ...     {"name": "a", "type": "int", "out": True},
    ...     {"name": "b", "type": "double", "out": True}]})
    ['A tuple of the out parameters, in order:', '', 'a : int', 'b : float']
    """
    from ._docstring import authored_doc_lines

    outs = [p for p in fn.get("params", []) if T.param_scalar_out(p)]
    if not outs:
        return []
    if len(outs) == 1:
        p = outs[0]
        return authored_doc_lines(str(p.get("doc") or "")) or [
            f"The ``{p['name']}`` the C function writes."
        ]
    return [
        "A tuple of the out parameters, in order:",
        "",
        *_record.field_entries(
            [
                _record.RecordField(
                    p["name"], p["type"], str(p.get("doc") or "")
                )
                for p in outs
            ]
        ),
    ]


def _module_fn_blocks(root, module: str) -> dict:
    """The Doxygen blocks of *module*'s header, for its function stubs.

    gh-384: free-function docstrings (incl. @code Examples) come from the
    module header Doxygen, same as object methods. Only when a project root
    is supplied (the apply/regenerate path); direct callers without a root
    keep the historical one-line stubs. Local import avoids a cycle
    (_object imports _stubs); the loader honours _object's apply-replay
    _DOC_ROOT_OVERRIDE just like the per-object blocks.
    """
    if root is None:
        return {}
    from ._object import _load_module_doc_blocks

    return _load_module_doc_blocks(root, module)


def _fn_block(cfg: dict, blocks: dict, fn: dict):
    """The header block documenting module function *fn*, or None.

    gh-1591: the header documents the C SYMBOL -- `<p>_<fn>` under a
    c_prefix -- so the block is found by the stem; keyed by the bare name,
    every module function's Doxygen fell off the stub in silence.
    """
    return blocks.get(CSYM.stem(cfg, fn["name"]))


def function_stub(cfg: dict, root, module: str, fn: dict) -> str:
    """Module function *fn*'s stub, as `make_module_pyi` writes it.

    gh-2103: `_docstring.manifest_docs_with_sections` asks THIS whether the
    function's `doc` gets a generated numpy section beside it, rather than
    restating `_fn_stub`'s rule: with no header Doxygen and no documented
    param it does not, and the `doc` duplicates nothing.
    """
    return _fn_stub(
        fn,
        _fn_block(cfg, _module_fn_blocks(root, module), fn),
        C.enums(cfg),
    )


def _fn_stub(fn: dict, block=None, enums: "dict | None" = None) -> str:
    name = fn["name"]
    doc = fn.get("doc", "")
    ret, py_params, parts = fn_py_surface(fn, enums)
    sig = f"def {name}({', '.join(parts)}) -> {ret}:"
    # gh-384: when the module header carries Doxygen for this free function,
    # synthesize the full numpy docstring (brief + params + a runnable Examples
    # doctest from @code), same as object methods. With no block, keep the
    # historical one-line stub so a manifest-only/scaffold rebuild is unchanged.
    # gh-1493: a param's manifest `doc` needs a Parameters section to live
    # in, so a documented param takes the full render even with no header.
    pdocs = authored_param_docs(fn)
    if block is not None or pdocs:
        from ._docstring import render_numpy_doc

        doc_lines = render_numpy_doc(
            block,
            name,
            py_params,
            ret,
            authored_doc=doc,
            param_docs=pdocs,
            indent=4,
            ret_fields=fn_out_returns(fn),
        )
        return f"{sig}\n" + "\n".join(doc_lines)
    # gh-1493: the manifest `doc` as written. This cut it to its first LINE,
    # while the runtime face beside it kept the whole text -- one function,
    # two answers. A one-line doc keeps its one-line stub.
    lines = authored_doc_lines(doc) or [name_summary(name)]
    return "\n".join([sig, *authored_docstring(lines, 4)])


# ── numpy import decision ─────────────────────────────────────────────────────


#: A ``"""..."""`` block. Stripped before asking whether the body uses a
#: name, so a name that appears only in prose does not pull in an import
#: that ruff would then call unused -- the opposite failure, on the same
#: line of code.
_DOCSTRING_RE = _re.compile(r"\"\"\"(?:.|\n)*?\"\"\"")


def _uses_any(body: str) -> bool:
    """True if the rendered stub *body* needs ``Any`` (gh-1443).

    **Asked of the rendered text, not of the declarations**, for the reason
    `_uses_os` gives one screen down -- and here the argument is stronger
    than "a list of surfaces goes stale". ``Any`` is the FALLBACK of both
    type maps::

        _CTYPE_TO_PY.get(ctype, "Any")
        _CTYPE_TO_NP.get(elem, "Any")

    so every C type jm does not know renders it. The set of surfaces that
    can produce ``Any`` is therefore unbounded by construction, and no
    enumeration of them can ever be complete.

    It enumerated two -- a varargs/manual_stub method (gh-428) and an
    ``object``-valued container property (gh-543) -- and missed the third:
    a method over a record element annotates ``NDArray[Any]``, which is
    doppler's ring. The stub imported ``final`` and not ``Any``, so
    ``rings.pyi`` referenced an undefined name twice and mypy rejected it.
    Both older sources render ``Any`` into the body too, so reading the
    text subsumes them rather than joining them.
    """
    return bool(_re.search(r"\bAny\b", _DOCSTRING_RE.sub("", body)))


def _uses_literal(body: str) -> bool:
    """True if the rendered stub *body* needs ``Literal``.

    Asked of the rendered text, as :func:`_uses_any` is. This enumerated
    the surfaces that annotate as ``Literal[...]`` -- a ``string_enum:``
    init param and (gh-519) an ``[[enum]]``-decoded property -- and
    gh-2736 added a third: a method's or module function's ``enum``
    parameter. A list of sources is a list that goes stale; the text
    cannot.

    >>> _uses_literal('def f(self, m: Literal["a", "b"]) -> None: ...')
    True
    >>> q = '"' * 3
    >>> _uses_literal("def f(self) -> None: " + q + "Literal[x]." + q)
    False
    """
    return bool(_re.search(r"\bLiteral\[", _DOCSTRING_RE.sub("", body)))


def _uses_os(body: str) -> bool:
    """Return True if the rendered stub *body* needs ``import os`` (gh-353).

    A path annotates as ``str | os.PathLike``, so the stub must import ``os``
    or the annotation is an undefined name.

    **Asked of the rendered text, not of the declarations.** This used to
    enumerate the surfaces that can carry a path -- module functions (gh-353)
    and object init-params (gh-623) -- and a list of surfaces is a list that
    goes stale: gh-1272 gave a path a third home, a method parameter, and this
    function had no arm for it. The stub then annotated
    ``meta_path: str | os.PathLike`` with no import, which is the same class
    of broken stub gh-515 and gh-1271 are about.

    The annotation is the only thing that can need the import, so reading the
    text answers the question exactly and cannot miss a fourth surface.
    """
    return _coerce.PATH_PY_TYPE in body


def numpy_imports(body: str) -> "list[str]":
    """The numpy import lines the rendered stub *body* needs (gh-1478).

    Asked of the rendered text, like :func:`_uses_os` and :func:`_uses_any`
    and for the same reason. This used to be a list of the declarations that
    can reach numpy -- non-void step types, array params, variable output --
    and the standalone peer did not ask at all: it imported both names
    unconditionally, so every ``--no-step`` object's stub carried two
    ``F401`` findings for ruff. Docstrings are ignored: a doctest that
    spells ``np.zeros`` needs numpy at run time, not in the stub.

    >>> numpy_imports("    def f(self) -> int: ...")
    []
    >>> numpy_imports("    def f(self) -> NDArray[np.float32]: ...")
    ['import numpy as np', 'from numpy.typing import NDArray']
    >>> numpy_imports("    def f(self) -> NDArray[Any]: ...")
    ['from numpy.typing import NDArray']

    ``npt`` is asked for too: every array parameter is ``npt.NDArray[...]``
    (``T.array_param_annotation``, gh-1724), and a stub naming ``npt`` without
    the import failed ``mypy`` (gh-1700). That spelling does not ask for the
    bare ``NDArray`` import, which would then be unused:

    >>> numpy_imports("    def f(self, h: npt.NDArray[np.uint8]) -> None: ...")
    ['import numpy as np', 'import numpy.typing as npt']
    """
    code = _DOCSTRING_RE.sub("", body)
    out = []
    if _re.search(r"\bnp\.", code):
        out.append("import numpy as np")
    if _re.search(r"\bnpt\.", code):
        out.append("import numpy.typing as npt")
    # Not `npt.NDArray`, which the `npt` import already covers (gh-1724).
    if _re.search(r"(?<!\.)\bNDArray\b", code):
        out.append("from numpy.typing import NDArray")
    return out


def positional_only(params: str, flags: str, lead: str = "") -> str:
    """A stub's parameter list, ending in ``/`` exactly when the binding's
    ``METH_*`` *flags* take no keywords (gh-2212).

    The one answer every stub writer asks, from the flags the method table
    registers, so a stub cannot accept ``f(x=...)`` where the binding
    raises ``TypeError`` -- nor refuse a keyword the binding takes. A
    ``METH_VARARGS`` or ``METH_O`` binding parses positionally; only
    ``METH_KEYWORDS`` takes names.

    Parameters
    ----------
    params : str
        The parameters a caller passes, comma-joined; ``""`` for none, which
        gets no ``/``.
    flags : str
        The row's flags, as the ``PyMethodDef`` spells them.
    lead : str, optional
        ``self`` or ``cls``, which no caller names, placed first.

    Examples
    --------
    >>> positional_only("x: float", "METH_VARARGS", "self")
    'self, x: float, /'
    >>> positional_only("x: float", "METH_VARARGS | METH_KEYWORDS", "self")
    'self, x: float'
    >>> positional_only("", "METH_VARARGS", "self")
    'self'
    """
    if params and "METH_KEYWORDS" not in flags:
        params += ", /"
    return ", ".join(p for p in (lead, params) if p)


def _from_names_sorted(stmt: str) -> str:
    """*stmt* with the names of a ``from x import ...`` in isort order."""
    if not stmt.startswith("from "):
        return stmt
    from ._pyfmt import member_key

    head, _, names = stmt.partition(" import ")
    ordered = sorted((n.strip() for n in names.split(",")), key=member_key)
    return f"{head} import {', '.join(ordered)}"


def _import_key(stmt: str) -> tuple:
    """Within one section: every ``import x`` first, then ``from x``, each
    by module, naturally ordered."""
    from ._pyfmt import natural_key

    return (stmt.startswith("from "), natural_key(stmt.split()[1]), stmt)


def import_head(
    std: "Sequence[str]" = (),
    third: "Sequence[str]" = (),
    first: "Sequence[str]" = (),
    local: "Sequence[str]" = (),
    *,
    future: "Sequence[str]" = (),
) -> "list[str]":
    """A stub's import lines, laid out in isort's sections (gh-2571).

    ruff's isort rule (``I001``) wants ``__future__``, the standard library,
    third-party, first-party (the project's own package) and relative
    imports as separate blocks one blank line apart, each sorted -- every
    ``import x`` before every ``from x``, by module -- with the names in each
    ``from`` sorted too. Each stub writer used to place its lines by hand,
    and several glued ``from typing`` to ``import numpy``. The caller says
    which section each line is in; this lays them out. An empty line or
    section is dropped, so a caller can pass a line it may not need.

    >>> import_head(
    ...     std=["from typing import final, Any", "import os"],
    ...     third=["from numpy.typing import NDArray", "import numpy as np"],
    ...     first=["from p.m import Fir"],
    ... )  # doctest: +NORMALIZE_WHITESPACE
    ['import os', 'from typing import Any, final', '',
     'import numpy as np', 'from numpy.typing import NDArray', '',
     'from p.m import Fir']
    """
    out: "list[str]" = []
    for section in (future, std, third, first, local):
        stmts = {_from_names_sorted(s) for s in section if s}
        if not stmts:
            continue
        if out:
            out.append("")
        out.extend(sorted(stmts, key=_import_key))
    return out


def party_of(imports: "Sequence[str]", pkg: str) -> "dict[str, list[str]]":
    """*imports* split into the ``import_head`` sections they belong in.

    Each is an import of a Python class jm resolved for a declaration (an
    ``object`` reference): relative, from the project's own package *pkg*,
    or from another package.

    >>> party_of(["from .a import A", "from p.m import B", "from q import C"],
    ...          "p")  # doctest: +NORMALIZE_WHITESPACE
    {'third': ['from q import C'], 'first': ['from p.m import B'],
     'local': ['from .a import A']}
    """
    out: "dict[str, list[str]]" = {"third": [], "first": [], "local": []}
    for imp in imports:
        mod = imp.split()[1]
        if mod.startswith("."):
            out["local"].append(imp)
        elif mod.split(".")[0] == pkg:
            out["first"].append(imp)
        else:
            out["third"].append(imp)
    return out


def prune_stub_imports(lines: "list[str]") -> "list[str]":
    """*lines* without the numpy imports and ``Any`` the stub never names.

    gh-1478. The ``handle``, ``capsule`` and ``composer`` stub writers start
    from a fixed import block, so a module whose surface never reaches numpy
    (or ``Any``) shipped an ``F401`` for ruff. They are asked the same two
    questions, of the same rendered text, as the object stubs:
    :func:`numpy_imports` and :func:`_uses_any`.

    >>> prune_stub_imports([
    ...     "from typing import Any, final",
    ...     "import numpy as np",
    ...     "from numpy.typing import NDArray",
    ...     "def f(x: int) -> NDArray[Any]: ...",
    ... ])  # doctest: +NORMALIZE_WHITESPACE
    ['from typing import Any, final',
     'from numpy.typing import NDArray',
     'def f(x: int) -> NDArray[Any]: ...']
    >>> prune_stub_imports(["from typing import Any", "def f() -> int: ..."])
    ['def f() -> int: ...']
    """
    body = "\n".join(
        ln for ln in lines if not ln.startswith(("import ", "from "))
    )
    need = set(numpy_imports(body))
    any_used = _uses_any(body)
    out = []
    for ln in lines:
        if ln in _NUMPY_IMPORT_LINES and ln not in need:
            continue
        if ln.startswith("from typing import ") and not any_used:
            names = [
                n.strip()
                for n in ln[len("from typing import ") :].split(",")
                if n.strip() != "Any"
            ]
            if not names:
                continue
            ln = "from typing import " + ", ".join(names)
        out.append(ln)
    return out


_NUMPY_IMPORT_LINES = (
    "import numpy as np",
    "import numpy.typing as npt",
    "from numpy.typing import NDArray",
)


# ── public entry point ────────────────────────────────────────────────────────


#: One ``{"name", <function, any cast>, <flags>,`` row of a ``PyMethodDef``
#: table, from its ``{`` -- in any layout a formatter gives it: split over
#: lines, a space inside the brace, a cast such as
#: ``(PyCFunction)(void (*)(void))`` before the function.
_PMD_ROW = _re.compile(
    r'\{\s*"(\w+)"\s*,\s*[^,"]+,\s*(METH_[A-Z_]+(?:\s*\|\s*METH_[A-Z_]+)*)\s*,'
)

#: The ``{NULL, ...}`` / ``{0}`` row that ends a table.
_PMD_SENTINEL = _re.compile(r"\{\s*(?:NULL|0)\b")


def method_table_flags(c_text: str) -> "dict[str, str]":
    """``{member: flags}`` for every ``PyMethodDef`` row in *c_text*.

    *c_text* is one type's rendered binding -- a standalone ``_ext.c`` or a
    module fragment, whose ``static PyMethodDef`` tables are read -- or the
    rows of one table on their own. The flags are the ones the extension
    registers, read rather than re-derived (gh-2212).

    Every entry is accounted for. The table is walked by brace on the
    code-masked text (`_docsync`'s walk, which strings and comments cannot
    confuse), and each entry but the ``{NULL, ...}`` sentinel must parse as
    a row. One that does not is a jm bug -- a layout this reader was never
    taught -- and raises, rather than leaving its member out and its stub
    unmarked.

    Raises
    ------
    RuntimeError
        Naming the entry that did not parse.

    Examples
    --------
    >>> method_table_flags('''
    ...     {"step",  (PyCFunction)Fir_step, METH_VARARGS,
    ...      "step(x)"},
    ...     {"steps", (PyCFunction)(void *)Fir_steps,
    ...      METH_VARARGS | METH_KEYWORDS, NULL},''')
    {'step': 'METH_VARARGS', 'steps': 'METH_VARARGS | METH_KEYWORDS'}
    >>> method_table_flags('''static PyMethodDef H_methods[] = {
    ...   { "op", (PyCFunction) (void (*) (void))H_op,
    ...     METH_VARARGS
    ...         | METH_KEYWORDS,
    ...     "op() -> None" },
    ...   { NULL, NULL, 0, NULL }
    ... };''')
    {'op': 'METH_VARARGS | METH_KEYWORDS'}
    >>> try:
    ...     method_table_flags('{"op", H_op, 3, NULL},')
    ... except RuntimeError as exc:
    ...     print('{"op", H_op, 3, NULL}' in str(exc))
    True
    """
    from ._docsync import _METHODS_RE, _code_mask, _entry_spans, _match_brace

    mask = _code_mask(c_text)
    bodies = []
    for m in _METHODS_RE.finditer(mask):
        close = _match_brace(mask, m.end() - 1)
        if close == -1:
            raise RuntimeError(
                "jm could not find the end of the PyMethodDef table at"
                f" {c_text[m.start() : m.end()]!r}"
            )
        bodies.append((m.end(), close))
    if not bodies:  # the rows of one table, without its declaration
        bodies = [(0, len(mask))]
    out: "dict[str, str]" = {}
    for start, end in bodies:
        for s, e in _entry_spans(mask, start, end):
            if _PMD_SENTINEL.match(mask, s):
                continue
            row = _PMD_ROW.match(c_text, s, e + 1)
            if row is None:
                raise RuntimeError(
                    "jm could not read this PyMethodDef row, so it cannot"
                    " tell its stub whether the binding takes keywords"
                    f" (gh-2212): {c_text[s : e + 1]!r}"
                )
            out[row.group(1)] = " ".join(row.group(2).split())
    return out


def mark_positional_only(
    pyi: str, flags_by_class: "dict[str, dict[str, str]]"
) -> str:
    """*pyi* with ``/`` closing the positional parameters of every method
    whose binding takes no keywords (gh-2212).

    An object's ``step``, ``set_<field>``, ``__exit__``, ``set_state`` and
    most declared methods register ``METH_VARARGS`` or ``METH_O``: they
    parse positionally, so ``obj.step(x=1.0)`` raises ``TypeError``. Their
    stubs named the parameters plainly, so a type checker accepted that
    call. Each member's flags come from *flags_by_class* -- ``{class:
    method_table_flags(<that class's rendered binding>)}`` -- so the stub
    is told by the table, and both stub writers (the standalone
    ``render_component_pyi`` and the module ``make_module_pyi``) call this
    one function rather than each deciding per shape. The key ``""`` holds
    the module's own table, for its top-level functions, which have no
    ``self`` to pass over.

    This is an adapter, not a second decision: it finds each member's
    positional parameters in the rendered text -- from the first one a
    caller names to the last one's default -- and hands that text and the
    member's flags to :func:`positional_only`, which alone decides whether
    a ``/`` closes it and where. A ``*args`` or keyword-only parameter after
    them is therefore left in place. A member is left as written when it is
    not in the table (a property accessor), or when the stub already ends
    its positional parameters with ``/``.

    Examples
    --------
    >>> stub = (
    ...     "class Fir:\\n"
    ...     "    def step(self, x: float) -> float: ...\\n"
    ...     "    def steps(self, x: float, out: int = ...) -> None: ...\\n"
    ...     "    def reset(self) -> None: ...\\n"
    ... )
    >>> print(mark_positional_only(stub, {"Fir": {
    ...     "step": "METH_VARARGS",
    ...     "steps": "METH_VARARGS | METH_KEYWORDS",
    ...     "reset": "METH_NOARGS"}}), end="")
    class Fir:
        def step(self, x: float, /) -> float: ...
        def steps(self, x: float, out: int = ...) -> None: ...
        def reset(self) -> None: ...
    >>> print(mark_positional_only(
    ...     "def apply(x: float, g: int = 3) -> float: ...\\n",
    ...     {"": {"apply": "METH_VARARGS"}}), end="")
    def apply(x: float, g: int = 3, /) -> float: ...
    """
    raw = pyi.encode("utf-8")
    # ast reports a line and a UTF-8 byte column; this is each line's start.
    starts = [0]
    for line in raw.split(b"\n"):
        starts.append(starts[-1] + len(line) + 1)
    edits: "list[tuple[int, int, str]]" = []
    tree = ast.parse(pyi)
    # (members, their flags, how many leading parameters no caller names)
    scopes = [(tree.body, flags_by_class.get("", {}), 0)] + [
        (node.body, flags_by_class.get(node.name, {}), 1)
        for node in tree.body
        if isinstance(node, ast.ClassDef)
    ]
    for body, flags, lead in scopes:
        for f in body:
            if not isinstance(f, ast.FunctionDef) or f.decorator_list:
                continue  # a property's accessor is no PyMethodDef row
            a = f.args
            if f.name not in flags or a.posonlyargs or len(a.args) <= lead:
                continue
            first = a.args[lead]
            last = a.defaults[-1] if a.defaults else a.args[-1]
            lo = starts[first.lineno - 1] + first.col_offset
            hi = starts[(last.end_lineno or 1) - 1] + (
                last.end_col_offset or 0
            )
            params = raw[lo:hi].decode("utf-8")
            edits.append((lo, hi, positional_only(params, flags[f.name])))
    for lo, hi, text in sorted(edits, reverse=True):
        raw = raw[:lo] + text.encode("utf-8") + raw[hi:]
    return raw.decode("utf-8")


def view_doc_blocks(
    cfg: dict, obj: str, view: dict, doc_blocks: "dict | None"
) -> dict:
    """*obj*'s header blocks as *view* documents them (gh-2498, gh-2528).

    A view's members call the parent's C functions, so the parent's blocks
    are theirs (gh-685) -- except where the view writes a method's ``doc``.
    There the view's text is the WHOLE docstring: a
    `_docstring.verbatim_block` at the member's C name, which both renderers
    return as written, with nothing of the header appended. One rule for
    every kind of view method entry, each keyed at the C name its member's
    doc is looked up by:

    - an override of a parent member (gh-2498): `_config.view_member_doc_keys`,
      so a declared method, a built-in such as ``reset`` and a generated
      ``<m>_max_out`` accessor are reached the same way;
    - a method the view adds, or re-binds with ``fn`` (gh-2528): the C
      function it binds, `_config.method_c_symbol`. That function's header
      block is shared -- with the parent, and with every other view binding
      the same ``fn`` -- which is exactly why the view's text must not be
      merged into it. Before, only the summary line was the view's.

    The map returned is the VIEW's: a copy of the parent's, never changed in
    place. The parent's class renders from the original, and a second view
    binding the same ``fn`` builds its own copy, so neither sees this view's
    text; an entry with no ``doc`` keeps the header's docstring.

    Refused: a ``doc`` keyed at a C name another member of this view's class
    also looks its docstring up by, since the text could then not be the one
    member's alone.

    The binding (`_object._make_view_ctx`) and this module's stub
    (`view_overlay`) both call it, so the two faces cannot be given
    different text.
    """
    from . import _csym
    from ._docstring import verbatim_block
    from ._report import Refusal

    out = dict(doc_blocks or {})
    keys = C.view_member_doc_keys(cfg, obj)
    stem = _csym.stem(cfg, obj)
    own = C.view_methods(view)
    gone = C.view_exclude_methods(view) | {m.get("name") for m in own}
    # {C name: the members of the view's class that look their doc up
    # there} -- the parent's members the view keeps, then its own entries.
    bound: "dict[str, set[str]]" = {}
    for name, key in keys.items():
        if name not in gone and name.removesuffix("_max_out") not in gone:
            bound.setdefault(key, set()).add(name)
    placed: "list[tuple[str, dict]]" = []
    for m in own:
        if C.is_view_override(cfg, obj, m):
            key = keys.get(m.get("name", ""))
        else:
            key = C.method_c_symbol(stem, m)
        if key:
            bound.setdefault(key, set()).add(m["name"])
            if m.get("doc"):
                placed.append((key, m))
    for key, m in placed:
        others = sorted(bound[key] - {m["name"]})
        if others:
            raise Refusal(
                f"view '{view.get('class_name')}' of '{obj}': the doc of "
                f"'{m['name']}' cannot be its own docstring, because "
                f"{', '.join(others)} also look theirs up at C function "
                f"'{key}'. Bind the members to distinct C functions, or "
                "drop the doc."
            )
        out[key] = verbatim_block(str(m["doc"]))
    return out


def class_state_vars(cfg: dict, comp: str) -> list:
    """The state fields the class Examples of *comp* may read back.

    *comp* is a component, or the synthetic id `view_overlay` renders a view
    as. An Examples line such as ``obj.get_gain()`` claims what the field
    holds after construction, which jm knows only where jm writes the
    constructor. A view's is a C function jm scaffolds as ``return NULL``
    and the author writes, whether the view takes its parent's arguments or
    its own ``init_params`` (gh-2928, gh-2959). So a view reads nothing
    back, and demonstrates no ``reset()`` either, on either face -- the
    binding (`_object._make_view_ctx`) asks here too. Nor does an object
    whose constructor body the manifest supplies (``create_impl``).

    This is the Examples' list only. The ``Parameters`` block, the members
    and the accessors come from ``C.state_vars``.

    >>> cfg = {"rc": {"state": [{"name": "g", "type": "double"}]}}
    >>> len(class_state_vars(cfg, "rc"))
    1
    >>> view = {"class_name": "MRC", "create_fn": "rc_m"}
    >>> synth, over = view_overlay(cfg, "rc", view)
    >>> class_state_vars(over, synth), len(C.state_vars(over, synth))
    ([], 1)
    >>> cfg["rc"]["create_impl"] = "obj->g = 3.0;"
    >>> class_state_vars(cfg, "rc")
    []
    """
    if cfg.get(comp, {}).get("_view") or Ctx.declared_create_impl(cfg, comp):
        return []
    return C.state_vars(cfg, comp)


def view_overlay(cfg: dict, obj: str, view: dict) -> "tuple[str, dict]":
    """The synthetic component a view is rendered as: ``(name, cfg)``.

    gh-504 renders a view by overlaying its surface on its parent and
    handing the result to the ordinary object path under a synthetic
    name. Every rule in here -- which members are excluded, which are
    overridden, whose doc blocks answer, whose `create_fn` -- was learned
    from a bug (gh-685, gh-648, gh-1160, gh-1177, gh-761), so it exists
    once and is CALLED rather than restated.

    `jm status --docs` is the second caller (gh-1398 follow-on): a view's
    members are the parent's until the overlay says otherwise, and a
    report that walked the parent's list instead would miss an excluded
    member and mis-attribute an overridden one.

    Returns
    -------
    tuple of (str, dict)
        The synthetic component name, and a cfg carrying it.
    """
    excl = C.view_exclude_properties(view)
    excl_m = C.view_exclude_methods(view)
    synth = f"{obj}__view_{view['class_name'].lower()}"
    overlay = dict(cfg.get(obj, {}))
    overlay["class_name"] = view["class_name"]
    # gh-2959: its constructor is the author's (`class_state_vars`).
    overlay["_view"] = True
    if view.get("init_params"):
        # The view's constructor takes its own params: it shares the
        # parent's state struct but builds it differently. `_obj_stub` takes
        # `__init__` from `init_params` whenever there are any, so `state`
        # stays: the binding reads the parent's for the accessors and the
        # per-call overrides, and dropping it here left both out of the stub
        # (gh-2928).
        overlay["init_params"] = view["init_params"]
    # gh-504: the view's surface = parent minus excludes, with the
    # view's OWN members merged over by name (override) or appended
    # (add) — same merge as _make_view_ctx, so the .pyi matches the C.
    own_props = C.view_properties(view)
    own_prop_names = {p["name"] for p in own_props}
    overlay["properties"] = [
        p
        for p in C.properties(cfg, obj)
        if p["name"] not in excl and p["name"] not in own_prop_names
    ] + own_props
    # gh-1997: a view does not inherit the parent's `extra_methods`. Its
    # binding renders none (`_object._make_view_ctx`), because each row's
    # function is written against the parent's struct.
    overlay.pop("extra_methods", None)
    # gh-2498: what the view's entries MEAN -- a doc-only `reset` is the
    # built-in's doc, not a new method -- read the one way the binding does.
    own_methods = C.resolved_view_methods(cfg, obj, view)
    own_method_names = {m["name"] for m in own_methods}
    overlay["methods"] = [
        m
        for m in C.methods(cfg, obj)
        if m["name"] not in excl_m and m["name"] not in own_method_names
    ] + own_methods
    # gh-685: a view's methods call the PARENT's C functions, so the
    # parent's header blocks are theirs. They were re-keyed under the
    # synthetic id for `_obj_stub` to look up, along with the gh-761
    # `_max_out` arity set and the gh-1400 struct map, each a re-key of its
    # own; since gh-2406 the stub looks a view up under its parent's stem
    # (`stub_stem`), so the parent's blocks answer as they stand.
    overlay["_doc_blocks"] = view_doc_blocks(
        cfg, obj, view, cfg.get(obj, {}).get("_doc_blocks", {}) or {}
    )
    # gh-648: the view's own `doc=` owns its class docstring. Every
    # other overlay key was set and this one was not, so a view whose
    # class-level semantics genuinely differ from its parent's --
    # doppler's Acquisition / BurstAcquisition, MatchedDDC /
    # MatchedDdcr: two front doors over one core -- described itself
    # correctly at runtime (`tp_doc` reads the view `doc=`) and
    # inherited the parent's text in the stub beside it.
    #
    # Absent, the parent's `doc` stays in the overlay, so a view that
    # declares nothing is unchanged.
    if view.get("doc"):
        overlay["doc"] = view["doc"]
    # gh-1160: and its `create_fn`, which was the one key still
    # missing. `_obj_stub` resolves the constructor through
    # `C.object_create_fn(cfg_v, synth)`, which reads this key and
    # otherwise falls back to `<synth>_create` -- a synthetic name no
    # header declares. So every lookup for the view's CLASS docstring
    # missed and it fell back to the generic "<Class> component.",
    # even though `_doc_blocks` above already carried the real block
    # under the real name.
    #
    # Exactly the gh-685 bug one member up: that fixed the same miss
    # for a view's inherited METHODS and left the constructor, which
    # is the one member a view does not inherit.
    # Unguarded, like the four other readers of this key: `_view`
    # refuses a view without a `create_fn` at declaration, and
    # `_make_view_ctx` subscripts it directly. A `.get()` here would
    # be a fifth reader disagreeing about whether it can be absent,
    # and the branch could never be taken.
    overlay["create_fn"] = view["create_fn"]
    # gh-1177: a view's PARAMS inherit from the parent's `create()`;
    # its SUMMARY does not. The asymmetry is the whole rule, and it
    # is not arbitrary -- the two constructors take the same argument
    # list (that is what makes a view a view), so the parent's
    # `@param` prose describes the view's parameters exactly. What
    # differs is what the class IS, which is why gh-648/gh-1160 make
    # the summary its own.
    #
    # Setting `create_fn` above is what exposed this. Before it, the
    # lookup resolved `<synth>_create`, which the (since removed) re-key
    # aliases to the parent's block -- so a view inherited the
    # parent's `@param`s *and* (wrongly) its summary. Fixing the
    # summary took the parameters with it: doppler measured 22
    # init-param descriptions replaced by name stubs in 0.70.0, on
    # views whose own `create_fn` carries no Doxygen.
    overlay["_doc_blocks"] = inherit_ctor_params(
        overlay["_doc_blocks"],
        view["create_fn"],
        C.object_create_name(cfg, obj),
    )
    # gh-2406 / gh-2408: the overlay is a copy of the PARENT's table, so
    # every key the view's binding (`_object._make_view_ctx`) reads from the
    # view rather than the parent must be set here too, or the stub describes
    # the parent while the runtime describes the view. Four were not:
    #
    # - `create_error` / `create_error_message`: the binding raises the
    #   view's (gh-580, inherited from the parent per key when undeclared),
    #   and the stub's Raises quoted the parent's message (gh-2408).
    # - `warnings`: a view carries its OWN, never the parent's (gh-509), and
    #   the stub's Warns listed the parent's.
    # - `streamable` / `async_stream`: a view's binding renders no stream,
    #   and the stub advertised `stream()` / `__iter__` it does not have.
    #
    # Each reads through the resolver the binding calls, so the two cannot
    # resolve inheritance differently.
    overlay["create_error"] = C.view_create_error(cfg, obj, view)
    overlay["create_error_message"] = C.view_create_error_message(
        cfg, obj, view
    )
    overlay["warnings"] = C.view_warnings(view)
    # gh-2552: and `create_why`, which is the view's own and never the
    # parent's -- the binding passes `_why` to the view's create_fn only.
    # gh-3208: inherited, each on its own.
    own_errno = C.view_create_errno(view)
    if own_errno is not None:
        overlay["create_errno"] = own_errno
    if "create_filename" in view:
        overlay["create_filename"] = view["create_filename"]
    overlay.pop("create_why", None)
    if C.view_create_why(view):
        overlay["create_why"] = True
    overlay.pop("streamable", None)
    overlay.pop("async_stream", None)
    # gh-1951: and the built-ins its binding kept, from the same place.
    overlay["_builtin_owned"] = overlay.get("_view_owned", {}).get(
        view["class_name"], frozenset()
    )
    # gh-2406: and the C stem. The binding renders a view under its PARENT's
    # stem (gh-1591): it calls `<parent>_set_rate`, not a function named for
    # the synthetic id, which no header declares. A stub that derived its
    # stem from `synth` named that nonexistent function in every text that
    # spells a C symbol -- a property setter's Raises first. `stub_stem`
    # reads this back.
    overlay["_csym"] = CSYM.stem(cfg, obj)
    return synth, {**cfg, synth: overlay}


def stub_stem(cfg: dict, comp: str) -> str:
    """The C stem the binding of *comp* calls, for a stub to spell.

    *comp* is a component, or the synthetic id `view_overlay` renders a view
    as. A view's binding calls its PARENT's functions (gh-1591), so its stem
    is the parent's, carried on the overlay; a component's is
    `_csym.stem`'s.

    >>> cfg = {"project": {"c_prefix": "dp"}, "rc": {}}
    >>> stub_stem(cfg, "rc")
    'dp_rc'
    >>> synth, cfg_v = view_overlay(
    ...     cfg, "rc", {"class_name": "MRC", "create_fn": "dp_rc_m"}
    ... )
    >>> synth, stub_stem(cfg_v, synth)
    ('rc__view_mrc', 'dp_rc')
    """
    return cfg.get(comp, {}).get("_csym") or CSYM.stem(cfg, comp)


def make_module_pyi(cfg: dict, module: str, root=None) -> str:
    """Return the full __init__.pyi content for *module*.

    Example output (module='dsp', objects=['filt'], functions=['apply'])::

        # dsp/__init__.pyi — type stubs for the dsp C extension.
        import numpy as np
        from numpy.typing import NDArray

        class Filt:
            def __init__(self, coeff: float = ...) -> None: ...
            def step(self, x: float) -> float: ...
            def steps(self, x: NDArray[np.float32]) -> NDArray[np.float32]: ...
            def reset(self) -> None: ...
            @property
            def gain(self) -> float: ...
            @gain.setter
            def gain(self, value: float) -> None: ...

        def apply(x: float) -> float: ...
    """
    pkg = C.project_name(cfg)
    objects = C.module_objects(cfg, module)
    # gh-2516: the views registered here over ANOTHER module's object, each
    # as the overlay it renders from. They are this stub's classes as much
    # as its own objects' views are, so every import they need is asked of
    # their overlay below. Empty unless a view names this module.
    _foreign = [
        view_overlay(cfg, parent, view)
        for parent, view in C.module_views(cfg, module)
        if parent not in objects
    ]
    # The .pyi sits beside the .so at src/<pkg>/<pypath>/<leaf>.pyi — or, when
    # the module declares a gh-523 `package`, inside that package instead.
    mp = C.module_paths(module)
    out_pkg = C.module_package_resolved(cfg, module)

    # gh-1272: decided AFTER the body exists — see `_uses_os`. The slot is
    # remembered here so the import still lands in its historical position
    # (after `Sequence`, before numpy) and no existing stub churns.
    # gh-203: a streamable object's stub references Callable + Iterator.
    _stream_pyi = [_obj_stream_pyi(cfg, o) for o in objects]
    needs_stream = any(_stream_pyi)
    # gh-3172: `stream_hooks = false` leaves `on_block` out.
    needs_callable = any("Callable[" in s for s in _stream_pyi)
    # An async-streamable object's stub also references AsyncIterator (its
    # `__aiter__`). The module import assembly omitted it, so an async stream
    # in a module emitted `-> AsyncIterator[...]` with no import -- an
    # undefined name (the standalone template's stream slot never had this
    # gap; only the module-aggregated peer did). Caught by the stub-conformance
    # gate's async-stream shape.
    needs_async = any(C.is_async_stream(cfg, o) for o in objects)
    # gh-554: a codec-pack method's variant arg is typed with the codec's
    # Python union in `Sequence` form (it accepts a scalar or any sequence), so
    # `Sequence` must be imported whenever the module has one — else the stub
    # references an undefined name (the same class of gap as needs_async).
    _codec_tbl = C.codecs(cfg)
    needs_sequence = any(
        "Sequence["
        in _codec.codec_py_union(_codec_tbl[m["codec"]], seq="Sequence")
        for o, ocfg in [(o, cfg) for o in objects] + _foreign
        for m in C.methods(ocfg, o)
        if _codec.is_codec_method(m) and m.get("codec") in _codec_tbl
    )
    parts: list[str] = [
        f"# {out_pkg}/{mp.leaf}.pyi — type stubs for the {module} C extension."
    ]
    # Every object class is @final (a Py_TPFLAGS_DEFAULT extension type cannot
    # be subclassed), so `final` is imported whenever the module has objects.
    needs_final = bool(objects or _foreign)
    # gh-1443: `Any` is decided from the rendered body, so the import head
    # cannot be written until the body exists; it goes here, laid out by
    # `import_head` (gh-2571).
    _head_slot = len(parts)
    functions = C.resolved_functions(cfg, module)  # gh-2889
    # gh-384: header Doxygen for free functions, stashed transiently on cfg by
    # build_component_ctxs() (mirrors the per-object _doc_blocks). Empty when
    # the module has no header / hand-written function comments.
    fn_doc_blocks = _module_fn_blocks(root, module)

    if objects or _foreign:
        parts.append("")
    # gh-646: a single-record method annotates its return with the record's own
    # class, so every such class is declared here, above the object classes
    # that reference it. Deduplicated across the whole module: two objects
    # returning the same record declare it once.
    # gh-2755: each member with the doc blocks its own C descriptor reads
    # -- an object's methods and views their object's, a foreign view its
    # overlay's, a function the module header's -- in the order the
    # aggregator registers them (every object, then every view, then the
    # functions), so the first claim on a name wins on both faces. A map
    # merged across them documented a record in the stub that its
    # descriptor left bare.
    _rec_imports = C.record_imports(cfg, module)
    _rec_block = _record.pyi_classes_of(
        [
            (m, cfg.get(obj, {}).get("_doc_blocks", {}))
            for obj in objects
            for m in C.resolved_methods(cfg, obj)
        ]
        # Then every home view's own methods, after ALL the objects, as the
        # aggregator registers them (`build_component_ctxs` appends the
        # views last). A view's own method is stubbed on the view class
        # below and can return a record the parent never does; leaving it
        # out would emit a `-> ToneMetrics` annotation with no ToneMetrics
        # declared.
        + [
            (n, cfg.get(obj, {}).get("_doc_blocks", {}))
            for obj in objects
            for v in C.views(cfg, obj)
            if C.view_module(cfg, obj, v) == module
            for n in C.resolved_methods(cfg, obj, C.view_methods(v))
        ]
        # gh-2516: a view over another module's object returns what its
        # overlay's methods do, the parent's and its own.
        + [
            (m, vcfg[synth].get("_doc_blocks", {}))
            for synth, vcfg in _foreign
            for m in C.resolved_methods(cfg, synth, C.methods(vcfg, synth))
        ]
        # gh-2755: and a module function returning one record.
        + [(fn, fn_doc_blocks) for fn in functions],
        # gh-3157: a record another module defines is imported below.
        _rec_imports,
    )
    if _rec_block:
        if not (objects or _foreign):
            # gh-2755: a functions-only module's record class needs the
            # blank line an object's stub gets above.
            parts.append("")
        parts.append(_rec_block)
        needs_final = True
    # gh-2344: the enum values the aggregator publishes, one per Python name.
    # Read the same way the aggregator reads its objects' entries (first
    # object to name an enum wins, and only what its fragment defines), so
    # the stub declares exactly what the extension adds.
    from ._object import _view_frag_id

    _enum_pub = _enumc.module_publication(
        [
            _enumc.fragment_publication(
                root,
                C.module_paths(module).cname,
                obj,
                enum_publication(
                    obj,
                    C.resolved_class_name(cfg, obj),
                    C.methods(cfg, obj),
                    C.properties(cfg, obj),
                    C.enums(cfg),
                ),
            )
            for obj in objects
        ]
        # gh-2516: and every view this module registers, after the objects,
        # as the aggregator walks them: a view's fragment publishes the enums
        # its surface uses too, which for a view over another module's
        # object are this module's only source of them.
        + [
            _enumc.fragment_publication(
                root,
                C.module_paths(module).cname,
                _view_frag_id(view),
                enum_publication(
                    synth,
                    view["class_name"],
                    C.methods(vcfg, synth),
                    C.properties(vcfg, synth),
                    C.enums(cfg),
                ),
            )
            for parent, view in C.module_views(cfg, module)
            for synth, vcfg in [view_overlay(cfg, parent, view)]
        ]
    )
    if _enum_pub:
        parts.append(_enumc.publish_pyi(_enum_pub).rstrip("\n"))
        parts.append("")
    for obj in objects:
        parts.append(_obj_stub(cfg, obj, pkg=pkg, module=module))
        parts.append("")
        # gh-504: each view is a second class over the same core. Render it via
        # the same _obj_stub, driven by an overlay cfg key that swaps in the
        # view's class_name / init_params / (filtered) properties. The synthetic
        # key must never reach output: a .pyi DOES spell C symbols (a setter's
        # Raises names the function), which is why the overlay carries the
        # parent's stem (gh-2406).
        for view in C.views(cfg, obj):
            # gh-2516: a view naming another module is that module's class.
            if C.view_module(cfg, obj, view) != module:
                continue
            # gh-504: one definition of a view's surface, in
            # `view_overlay`; this renders what it returns.
            synth, cfg_v = view_overlay(cfg, obj, view)
            parts.append(_obj_stub(cfg_v, synth, pkg=pkg, module=module))
            parts.append("")
    # gh-2516: then the views other modules' objects register here, after
    # every own class, in the order the aggregator registers them.
    for synth, cfg_v in _foreign:
        parts.append(_obj_stub(cfg_v, synth, pkg=pkg, module=module))
        parts.append("")

    for fn in functions:
        parts.append(
            _fn_stub(fn, _fn_block(cfg, fn_doc_blocks, fn), C.enums(cfg))
        )
        parts.append("")

    # strip trailing blank line
    while parts and parts[-1] == "":
        parts.pop()

    # gh-744: the module aggregator's own exit, matching
    # `_render.render_component_pyi` for the standalone stub. Both stub
    # producers reflow, so neither face of the drift gate sees raw text.
    from ._pyfmt import reflow_pyi

    # gh-1272: the annotation is the only thing that can need `os`, so the
    # rendered body is what gets asked. A list of surfaces that can carry a
    # path is a list that goes stale, and it did — a method parameter was the
    # third surface and had no arm.
    body = "\n".join(parts[_head_slot:])
    needs_any = _uses_any(body)
    typing_names = [
        name
        for name, needed in (
            ("Any", needs_any),
            ("AsyncIterator", needs_async),
            ("Callable", needs_callable),
            ("final", needs_final),
            ("Iterator", needs_stream),
            ("Literal", _uses_literal(body)),
        )
        if needed
    ]
    parts[_head_slot:_head_slot] = import_head(
        std=[
            f"from typing import {', '.join(typing_names)}"
            if typing_names
            else "",
            "from collections.abc import Sequence" if needs_sequence else "",
            "import os" if _uses_os(body) else "",
        ],
        third=numpy_imports(body),
        first=_record.pyi_imports(_rec_imports),
    )
    # gh-2513: a module with objects gets its import/body separator above;
    # a functions-only module did not, so its imports ran straight into the
    # first `def`, and `ruff format` inserted the blank line ruff wants. The
    # separator is placed here, once the import block is final, and only
    # when there are imports to separate, so an import-free stub keeps its
    # bytes.
    if not objects:
        n = 1
        while n < len(parts) and parts[n].startswith(("import ", "from ")):
            n += 1
        if 1 < n < len(parts) and parts[n] != "":
            parts.insert(n, "")
    # gh-2212: positional-only where each class's row takes no keywords,
    # told by the fragment that class renders to -- through the one
    # function the standalone stub (`_render.render_component_pyi`) asks.
    # A copy of the manifest, because building the contexts stashes header
    # docs on it, which this stub must not start reading.
    import copy

    from . import _render as R
    from ._object import build_component_ctxs

    # With no project root there is no header to read, here or for the
    # stub above, so the contexts are built in their header-free form. The
    # module's own functions are told by the table the aggregator renders
    # for them (key "").
    _cname = C.module_paths(module).cname
    _flags = {
        c["Component"]: method_table_flags(R.render_module_ext_fragment(c))
        for c in build_component_ctxs(
            root,
            copy.deepcopy(cfg),
            module,
            pkg,
            force_fallback=root is None,
        )
    }
    _flags[""] = method_table_flags(
        R.make_functions_ctx(
            _cname,
            "".join(w.title() for w in _cname.split("_")),
            list(functions),
            C.enums(cfg),
            owner=cfg,
        )["module_methods_def"]
    )
    return reflow_pyi(mark_positional_only("\n".join(parts), _flags)) + "\n"
